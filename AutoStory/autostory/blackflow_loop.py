"""Keep MaaCore BlackFlow running between verified settlements."""
from __future__ import annotations

import argparse
import datetime as dt
import math
import json
import shutil
import subprocess
import sys
import time
import uuid

import care
import shift243 as shift
from . import blackflow as bf
from . import rogue_host as host, sami_network as network
from .rogue_supervisor import BACKOFF
from .blackflow_recovery import paused_floor, shop_timeout
from .blackflow_watch import MAP_STALL
from .blackflow_report import write_page
from .common import (DATA, MAA, ROOT, DeviceLock, arm_stop_threshold,
                     check_stop, now, read_json, settings, write_json)
from .runtime_state import (TaskBusy, TaskLock, identity_alive, make_identity, process_creation_marker,
                            task_lock_path, task_running)

BASE = bf.BASE
STATE = BASE / "loop.json"
STOP = BASE / "STOP"


def check():
    check_stop()
    if STOP.exists() or (care.ROOT / "PAUSE").exists():
        raise InterruptedError("已收到停止信号")


def delay(seconds):
    until = time.monotonic() + seconds
    while True:
        check()
        left = until - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 1))


def settled(result):
    # A victory and a defeat both count. Never infer either from process exit.
    s = result.get("settlement") or {}
    return (result.get("state") == "done" and result.get("started") == 1
            and result.get("entry_difficulty") == bf.TARGET
            and not result.get("conflicting_flags") and result.get("aligned") is True
            and ((s.get("difficulty") == bf.TARGET and type(s.get("game_pass")) is bool)
                 or (not s and result.get("confirmed_defeat") is True)))


def missed_summary(folder, row):
    """Check a missing first failure screen without fabricating a settlement."""
    battles = row.get("battles") or []
    if not (row.get("state") == "done" and row.get("started") == 1
            and row.get("entry_difficulty") == bf.TARGET and row.get("core_seen")
            and row.get("aligned") and not row.get("conflicting_flags")
            and row.get("settlement") is None and battles and battles[-1].get("ended")
            and battles[-1].get("outcome") == "loss"
            and battles[-1].get("evidence") == "MissionFailedFlag2"):
        return False
    events = [json.loads(line) for line in (folder / "events.ndjson").read_text(
        encoding="utf8").splitlines() if line]
    if len(events) < 2 or events[-2].get("what") != "RoguelikeCombatEnd":
        return False
    last = events[-1]
    details = last.get("details", {})
    match = details.get("result", {})
    if not (last.get("msg") == 20002 and last.get("taskchain") == "Roguelike"
            and details.get("task") == "MissionFailedFlag2" and match.get("score", 0) >= .90
            and match.get("template") == "BlackFlow@Roguelike@MissionFailedFlag2.png"):
        return False
    from .blackflow_recovery import callback_records
    for _, record in callback_records(folder / "maa/debug/asst.log", ["SubTaskCompleted "]):
        if (record.get("pre_task") == "BlackFlow@Roguelike@MissionFailedFlag2"
                and record.get("details", {}).get("task") == "ClickToStartPointAfterFailed"):
            return True
    return False


def mismatched_loss(folder, row):
    """A verified defeat can end a run without trusting the settlement OCR."""
    s = row.get("settlement") or {}
    battles = row.get("battles") or []
    if not (row.get("state") == "done" and row.get("started") == 1
            and row.get("entry_difficulty") == bf.TARGET and row.get("core_seen")
            and row.get("aligned") and not row.get("conflicting_flags")
            and s.get("game_pass") is False and s.get("difficulty") != bf.TARGET
            and battles and battles[-1].get("outcome") == "loss" and battles[-1].get("ended")):
        return False
    events = [json.loads(line) for line in (folder / "events.ndjson").read_text(
        encoding="utf8").splitlines() if line]
    if len(events) < 3 or events[-2].get("what") != "RoguelikeSettlement" or events[-2].get("details") != s:
        return False
    for e, task in [(events[-3], "MissionFailedFlag"), (events[-1], "MissionFailedFlag2")]:
        d = e.get("details", {})
        match = d.get("result", {})
        if not (e.get("msg") == 20002 and e.get("taskchain") == "Roguelike" and d.get("task") == task
                and match.get("score", 0) >= .90 and match.get("template") == f"BlackFlow@Roguelike@{task}.png"):
            return False
    return True


def verify_return(folder, row):
    if settled(row):
        return True
    if not missed_summary(folder, row) and not mismatched_loss(folder, row):
        return False
    with TaskLock(task_lock_path(DATA)), DeviceLock():
        check()
        care.idle()
        care.need(not task_running(DATA), "其他任务占用")
        d = care.LocalDevice()
        vision = bf.navigation.reader()
        for i in (1, 2):
            delay(.8)
            d.guard()
            frame = d.shot(folder / f"portal-verified-{i}.png")
            if not bf.portal(frame, MAA) or bf.navigation.difficulty(vision, frame) != bf.TARGET:
                return False
        write_json(folder / "return_verified.json", dict(at=now(), reason="MissionFailedFlag2",
                                                       portal=True, difficulty=bf.TARGET))
        return True


def handoff(clock, rotation, training, care_done):
    """Reserve the home screen for existing jobs, without starting them here."""
    sec = clock.timestamp()
    if rotation.get("enabled"):
        if shift.due(rotation, sec) in ("rest", "switch"):
            return "基建换班"
        due = rotation["switch_at"] if rotation["mid_done"] else rotation["rest_at"]
        if math.ceil(due / 900) * 900 - sec <= 12 * 60:
            return "基建换班"
    minute = clock.hour * 60 + clock.minute
    for hour in (8, 20):
        offset = minute - 60 * hour
        if -25 <= offset < 0 or (0 <= offset < 35 and not care_done):
            return "早晚托管"
    if training and (training.get("active") or training.get("queue") or training.get("pending")):
        eta = training.get("next_check_after")
        eligible = dt.datetime.fromisoformat(eta).timestamp() if eta else 0
        for hour in range(2, 24, 3):
            appointment = clock.replace(hour=hour, minute=40, second=0, microsecond=0).timestamp()
            if appointment >= eligible and -20*60 <= sec - appointment < 12*60:
                return "训练室"
    return ""


def reservation(*, skip_rotation=False):
    clock = dt.datetime.fromisoformat(now())
    care_state = read_json(care.ROOT / care.slot(clock) / "result.json", {})
    rotation = {} if skip_rotation or shift.PAUSE.exists() else read_json(shift.STATE, {})
    mastery = DATA / "mastery"
    training = {} if (mastery / "PAUSE").exists() else read_json(mastery / "state.json", {})
    return handoff(clock, rotation, training, care_state.get("state") == "done")


def prepare(yield_home):
    """Observe only the original account's home or the verified idle theme entrance."""
    with TaskLock(task_lock_path(DATA)), DeviceLock():
        check()
        care.idle()
        cfg = settings()
        care.need(not task_running(DATA) and cfg.get("device") == care.SERIAL
                  and cfg.get("mumu", {}).get("index") == 0
                  and cfg["mumu"].get("name") == "明日方舟", "设备配置变更或任务占用")
        d, launched = host.connect(check_idle)
        d.guard()
        vision = bf.navigation.reader()
        im = host.wake_cached(d, vision, check_idle, launched=launched)
        if bf.portal(im, MAA):
            care.need(bf.navigation.difficulty(vision, im) == bf.TARGET, "保密等级变化")
            if not yield_home:
                return
            check()
            care.need(bf.portal(d.shot(), MAA), "入口已变化")
            d.tap(260, 39, 1.5)
            shift.setup()
            shift.b.d, shift.b.v = d, vision
            shift.scheduled = True
            care.need(shift.scene(d.shot()) == "quick", "首页菜单未确认")
            check()
            d.tap(92, 275, 4)
            im = d.shot()
        care.balance(im)
        if not yield_home:
            check()
            bf.navigation.enter(d, vision, lambda a: bf.portal(a, MAA),
                                lambda: care.startup.foreground(d) == care.startup.GAME)


def check_idle():
    check()
    care.idle()
    if task_running(DATA):
        raise host.WaitForHost("等待其他任务")


def crash_record(folder, accepted):
    """Rebuild only this parent's interrupted log, never manufacture a settlement."""
    state = read_json(folder / "state.json", {})
    active = read_json(folder.parent / "loop.json", {})
    if (state.get("state") != "running" or state.get("folder") != folder.name
            or active.get("current") != folder.name or active.get("state") != "running"
            or active.get("accepted_ns") != accepted or state.get("accepted_ns") != accepted
            or state.get("chapter") != "BlackFlow" or not state.get("pid_created")
            or identity_alive(state) or state.get("mode") != active.get("mode")
            or (folder / "next.json").exists() or (folder / "result.json").exists()
            or (folder / "terminal.json").exists()
            or state.get("version") != bf.run_engine(folder, True, preview=True)[1]):
        return None
    params = read_json(folder / "params.json")
    if params != bf.parameters("mechanic", continuous=True):
        return None
    check()
    result = bf.process_run(folder, params, state["version"], "error", state["started"], state["mode"])
    write_json(folder / "state.json", dict(state, state="error", updated=now(), message="工作进程异常退出"))
    return result


def recover_host(folder, accepted, floor):
    """Release both locks between attempts. Never follow a new run after the handoff."""
    failures = 0
    vision = bf.navigation.reader()
    titles = read_json(MAA / "resource/tasks/Roguelike/BlackFlow.json")["BlackFlow@Roguelike@NextLevel"]["text"]
    original = read_json(folder / "state.json")
    def guard():
        check_idle()
        if reservation():
            raise host.WaitForHost("等待其他任务")
        active = read_json(folder.parent / "loop.json", {})
        if (active.get("current") != folder.name or active.get("accepted_ns") != accepted
                or active.get("state") != "running" or original.get("accepted_ns") != accepted
                or original.get("state") != "error" or identity_alive(original)
                or read_json(folder / "state.json") != original or (folder / "next.json").exists()
                or (folder / "terminal.json").exists()):
            raise RuntimeError("黑流原局状态变化，停止恢复")
    def observe(im):
        dialog = network.dialog(vision, im)
        if dialog:
            return dialog
        if bf.navigation.idle_map(vision, im, titles[floor-1]):
            return "map"
        if bf.portal(im, MAA):
            raise RuntimeError("黑流已返回入口，未自动开始新局")
    while True:
        check()
        if reservation() or task_running(DATA) or shift.busy():
            delay(15)
            continue
        try:
            with TaskLock(task_lock_path(DATA)), DeviceLock():
                d, launched = host.connect(guard)
                if not floor:
                    raise RuntimeError("已核实原设备，黑流缺少可恢复地图证据")
                if launched:
                    host.wake_cached(d, vision, guard, launched=True)
                network.recover(d, guard, observe, None, lambda kind, im: kind, lambda *args: None)
                guard()
                return
        except Exception as exc:
            if not host.transient(exc) and not isinstance(exc, TaskBusy):
                raise
            delay(BACKOFF[min(failures, len(BACKOFF)-1)])
            failures += 1


def wait_for_map(folder, floor):
    """Observe only. Never launch, switch apps, or send input while waiting."""
    titles = read_json(MAA / "resource/tasks/Roguelike/BlackFlow.json")["BlackFlow@Roguelike@NextLevel"]["text"]
    vision = bf.navigation.reader()
    for _ in range(60):
        delay(5)
        if task_running(DATA) or shift.busy():
            continue
        try:
            with TaskLock(task_lock_path(DATA)), DeviceLock():
                check()
                if task_running(DATA) or shift.busy():
                    continue
                d = care.LocalDevice()
                if d.serial != care.SERIAL or care.startup.foreground(d) != care.startup.GAME:
                    continue
                if bf.navigation.idle_map(vision, d.shot(), titles[floor - 1]):
                    return
        except InterruptedError:
            raise
        except (TaskBusy, ConnectionError, OSError):
            continue
    raise RuntimeError("未等到原局楼层地图，保留现场")


def leave_stalled_shop(floor):
    titles = read_json(MAA / "resource/tasks/Roguelike/BlackFlow.json")["BlackFlow@Roguelike@NextLevel"]["text"]
    title = titles[floor - 1]
    with TaskLock(task_lock_path(DATA)), DeviceLock():
        check()
        care.idle()
        care.need(not task_running(DATA), "其他任务占用")
        d = care.LocalDevice()
        v = bf.navigation.reader()
        for label in ("离开", "确认离开"):
            for _ in range(2):
                check()
                d.guard()
                im = d.shot()
                if bf.navigation.idle_map(v, im, title):
                    return
                texts = v.texts(im)
                def hit(word, x1, y1, x2, y2):
                    return any(t["text"] == word and t["score"] >= .90 and x1 < t["x"] < x2
                               and y1 < t["y"] < y2 for t in texts)
                care.need(not bf.navigation.blocked_overlay(texts) and hit(title, 510, 0, 790, 55)
                          and hit("售卖", 960, 95, 1100, 170) and hit("购买", 1100, 95, 1250, 170)
                          and hit(label, 1100, 490, 1270, 600), "商店退出按钮未核实")
            check()
            d.tap(1190, 545, 2)


def single(folder, accepted, *, paused=False, adaptive=False):
    cmd = [sys.executable, "-X", "utf8", "-u", "-m", "autostory.blackflow",
           "--run", "--adaptive" if adaptive else "--native", "--continuous", "--child", folder.name,
           "--opening", "mechanic", "--accepted", str(accepted), "--serial", care.SERIAL]
    flags = ("--resume-paused",) if paused else (None, "--resume-opening", "--resume-map")
    for flag in flags:
        if flag and not paused:
            ticket = read_json(folder / ("retry.json" if flag == "--resume-opening" else "retry_map.json"))
            if not ticket or ticket.get("serial") != care.SERIAL:
                continue
        check()
        before = (folder / "events.ndjson").stat().st_size if paused else 0
        try:
            subprocess.run(cmd + ([flag, folder.name] if flag else []), cwd=ROOT, check=True)
        except subprocess.CalledProcessError:
            check()
            result = read_json(folder / "result.json", {})
            if not result and not flag:
                result = crash_record(folder, accepted) or {}
            if result.get("state") != "error" or (paused and (folder / "events.ndjson").stat().st_size <= before):
                raise
            floor = paused_floor(folder, result, care.SERIAL)
            interruption = read_json(folder / "state.json", {}).get("message")
            if interruption in ("设备或游戏不在前台", "等待网络恢复", "工作进程异常退出"):
                recover_host(folder, accepted, floor)
            if not floor:
                raise
            if interruption != MAP_STALL and shop_timeout(folder):
                print(now(), "行商购买确认超时，核实商店后离开", flush=True)
                leave_stalled_shop(floor)
            print(now(), "核对原局地图后续接一次", flush=True)
            return single(folder, accepted, paused=True, adaptive=adaptive)
    return read_json(folder / "result.json", {})


def supervise(accepted, after, marker, first, resume=None, *, adaptive=False):
    arm_stop_threshold(accepted)
    BASE.mkdir(parents=True, exist_ok=True)
    explicit_restart = False
    info = dict(make_identity("blackflow_loop", "BlackFlow"), completed=0, wins=0,
                opening="机械师", accepted_ns=accepted, mode="focused" if adaptive else "native")
    if resume:
        prior = read_json(STATE, {})
        if (not bf.re_full_id(resume) or prior.get("state") != "blocked"
                or prior.get("current") != resume or prior.get("opening") != "机械师"):
            raise RuntimeError("未找到指定的中断局")
        prior_mode = prior.get("mode", "native")
        if prior_mode not in ("native", "focused") or (adaptive and prior_mode != "focused"):
            raise RuntimeError("续接不能切换部署模式，请保留原局配置")
        info["mode"] = prior_mode
        adaptive = prior_mode == "focused"
        previous = read_json(BASE / resume / "state.json", {})
        info.update(completed=prior["completed"], wins=prior["wins"], current=resume,
                    resume_from_ns=previous.get("accepted_ns", prior["accepted_ns"]), started=prior["started"])
        row = read_json(BASE / resume / "result.json", {})
        if mismatched_loss(BASE / resume, row):
            care.need(bf.results(BASE)[-1] == row, "已有更新的探索记录")
            info["completed"] += 1
            info.pop("resume_from_ns")
            explicit_restart = True
            resume = None
    def note(state, message, **kw):
        info.update(state=state, message=message, updated=now(), **kw)
        write_json(STATE, info)
        try:
            write_page(STATE.parent)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print("进度页更新失败", exc, flush=True)
        print(info["updated"], message, flush=True)
    try:
        check()
        if after:
            note("waiting", "等待正在运行的同一批次自然结束", previous=after)
            while process_creation_marker(after) == marker:
                delay(5)
            check()
            history = bf.results(BASE)
            if not history or history[-1]["started_at"] < first or not settled(history[-1]):
                raise RuntimeError("原批次未确认结算，保留现场")
        yielding = ""
        failures = 0
        while True:
            check()
            reason = "" if resume else reservation()
            # One explicitly requested restart may use the first five minutes
            # of the pre-care buffer. Never skip an actual appointment.
            if explicit_restart and reason == "早晚托管":
                clock = dt.datetime.fromisoformat(now())
                if clock.hour in (7, 19) and 35 <= clock.minute < 40:
                    reason = ""
            if reason and yielding:
                delay(15)
                continue
            if task_running(DATA) or shift.busy():
                note("waiting", "其他任务或用户正在操作，等待空闲")
                delay(30)
                continue
            if shutil.disk_usage(BASE).free < 2 * 1024**3:
                raise RuntimeError("磁盘剩余不足 2 GiB，暂停写入战斗记录")
            try:
                if not resume:
                    prepare(bool(reason))
            except TaskBusy:
                delay(15)
                continue
            except Exception as exc:
                if not host.transient(exc):
                    raise
                note("waiting", str(exc))
                delay(BACKOFF[min(failures, len(BACKOFF)-1)])
                failures += 1
                continue
            failures = 0
            yielding = reason
            if reason:
                note("waiting", "已回首页让行：" + reason)
                delay(15)
                continue
            check()
            folder = BASE / (resume or uuid.uuid4().hex)
            explicit_restart = False
            label = "自适应连刷" if adaptive else "MAA 原版探索"
            note("running", label + " " + folder.name, current=folder.name)
            if resume:
                row = single(folder, accepted, paused=True, adaptive=adaptive)
                info.pop("resume_from_ns", None)
                resume = None
            else:
                row = single(folder, accepted, adaptive=adaptive)
            if not verify_return(folder, row):
                raise RuntimeError("本局结算不明，保留探索，禁止重复开局")
            won = (row.get("settlement") or {}).get("game_pass") is True
            note("between", "本局已通关" if won else "本局已结束，检查下一局入口",
                 completed=info["completed"]+1, wins=info["wins"]+int(won))
            delay(4)
    except InterruptedError as exc:
        note("stopped", str(exc))
    except Exception as exc:
        if STOP.exists() or (DATA/"STOP").exists() and (DATA/"STOP").stat().st_mtime_ns >= accepted:
            note("stopped", "已停止，不再开局")
            return
        note("blocked", str(exc))
        raise


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--adaptive", action="store_true", help="仅在原版反复失利的地图试用自适应部署")
    parser.add_argument("--preview", action="store_true", help="只读预览自适应部署，不连接模拟器")
    parser.add_argument("--after", type=int)
    parser.add_argument("--marker", type=int)
    parser.add_argument("--first")
    parser.add_argument("--resume-current")
    args = parser.parse_args(argv)
    if args.preview:
        from .blackflow_report import LABELS
        if trial := bf.run_engine(None, False, preview=True)[0]:
            from .tactics_native import preview_message
            print(preview_message(trial))
        plan = bf.focus_plan(bf.results(BASE), bf.parameters("mechanic", continuous=True),
                             bf.binary_version(), MAA)
        print(f"机械师开局 · 保密等级 {bf.TARGET} · {len(plan)} 张候选地图 · 离线预览")
        for name, row in plan.items():
            print(f'{name}  原版 {row["native_losses"]} 负 / {row["native_total"]} 场'
                  f'  → {LABELS[row["variant"]]}  {row["reason"]}')
        return
    if args.after and (args.resume_current or not (args.marker and args.first)):
        parser.error("交接需核实原进程和首局时间")
    with TaskLock(BASE / "loop.lock"):
        supervise(time.time_ns(), args.after, args.marker, args.first, args.resume_current,
                  adaptive=args.adaptive)


if __name__ == "__main__":
    main()
