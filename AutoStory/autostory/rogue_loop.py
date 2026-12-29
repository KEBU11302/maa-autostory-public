"""Guarded launches from an idle exploration page. Default action is a local preview."""
from __future__ import annotations

import argparse
import json
import os
import traceback
import shutil
import subprocess
import sys
import time

from . import rogue_policy as policy
from . import rogue_checkpoint as proof, rogue_host as host, rogue_supervisor as supervisor
from . import sami_network as network
from .common import DATA, MAA, ROOT, DeviceLock, arm_stop_threshold, now, read_json, write_json
from .rogue_evidence import key
from .runtime_state import TaskBusy, TaskLock, clear_claim, make_identity, task_lock_path, task_running, write_claim

STANDARD = ("Phantom", "Mizuki", "Sarkaz", "JieGarden")
STOP_TASKS = ("Continue", "Abandon", "AbandonConfirm", "ExitThenAbandon")


def check_session(accepted):
    try:
        if (DATA / "rogue_standard.stop").stat().st_mtime_ns >= accepted:
            raise InterruptedError("已停止当前主题连刷，保留现场")
    except FileNotFoundError:
        pass


def parameters(theme, difficulty=-1):
    if theme not in STANDARD:
        raise ValueError(theme)
    return dict(theme=theme, mode=0, difficulty=difficulty, starts_count=1,
                squad="指挥分队", roles="稳扎稳打", core_char_list=[dict(name="维什戴尔", use_support=True)],
                use_nonfriend_support=True, investment_enabled=False, refresh_trader_with_dice=False,
                stop_at_max_level=False, stop_at_final_boss=False)


def guards(theme, *, resume=False):
    prefix = theme + "@Roguelike@"
    rules = {prefix + task: {"action": "Stop", "next": []} for task in STOP_TASKS}
    if resume:
        rules[prefix+"StartExplore"] = {"action": "Stop", "next": [], "onErrorNext": []}
        rules[prefix+"Begin"] = {"next": [prefix+"Stages"], "onErrorNext": []}
        rules[prefix+"Stages"] = {"onErrorNext": []}
    return rules


def portal(vision, image, theme, maa=MAA):
    """Require a theme-specific start image and a second, independent landmark."""
    if theme not in STANDARD or image.shape[:2] != (720, 1280):
        return False
    prefix = theme + "@Roguelike@"
    cfg = read_json(maa / "resource/tasks/Roguelike" / (theme + ".json"))
    def hit(task, default, score):
        roi = cfg.get(prefix + task, {}).get("roi", default)
        return bool(vision.match(image, prefix + task, tuple(roi), score))
    if not hit("StartExplore", (1026, 470, 254, 248), .94):
        return False
    # JieGarden's native Abandon ROI is a 43x43 colour probe, not a search
    # rectangle. Search both icon variants with room for small layout shifts.
    abandon = ("Abandon", "Abandon2") if theme == "JieGarden" else ("Abandon",)
    if (vision.match(image, prefix + "Continue", (920, 450, 360, 270), .85)
            or any(vision.match(image, prefix + task, (980, 195, 300, 280), .87) for task in abandon)):
        return False
    from .home_observation import blocked_overlay
    texts = vision.texts(image)
    if blocked_overlay(texts):
        return False
    labels = {t["text"] for t in texts if t.get("score", 0) >= .85}
    if any("继续探索" in label or "放弃探索" in label for label in labels):
        return False
    titles = cfg.get(prefix + "SelectTheme", {}).get("text", [])
    return (any(title in label for title in titles for label in labels)
            or hit("ChooseDifficulty", (1064, 294, 216, 170), .92))


def verify_portal(device, vision, theme, check):
    for _ in range(2):
        check()
        device.guard()
        if not portal(vision, device.shot(), theme):
            raise RuntimeError("未确认所选主题的空闲开始探索页，保留现场")
        time.sleep(.4)


def verified_settlement(events, target, *, theme=None, resumed=False):
    if theme and not proof.bound(events, theme, resumed):
        return None
    settlements = [e.get("details") for e in events if key(e) == "RoguelikeSettlement"]
    if len(settlements) != 1 or sum(key(e) == "StartExplore" for e in events) != int(not resumed):
        return None
    order = [key(e) for e in events if key(e) in ("StartExplore", "RoguelikeSettlement", "StageInfo")]
    if (not resumed and order[0] != "StartExplore") or order[-1] != "RoguelikeSettlement":
        return None
    result = settlements[0]
    if (not isinstance(result, dict) or type(result.get("difficulty")) is not int
            or type(result.get("game_pass")) is not bool
            or target >= 0 and target != result["difficulty"]):
        return None
    return result


def run_once(theme, target, accepted):
    import care
    from . import blackflow_loop as loop, blackflow_navigation as nav
    from .core import Core, CoreTaskError
    from .rogue_watch import ProgressWatch
    attempt = os.environ.get("AUTOSTORY_ROGUE_ATTEMPT", "")
    restore = os.environ.get("AUTOSTORY_ROGUE_RESTORE", "")
    params = parameters(theme, -1 if restore else target)
    base = DATA / theme.lower()
    arm_stop_threshold(accepted)
    def check():
        supervisor.check_parent()
        loop.check()
        check_session(accepted)

    def available():
        check()
        if task_running(DATA) or loop.reservation() or loop.shift.busy():
            raise host.WaitForHost("等待其他任务或模拟器空闲")
        care.idle()
        if restore and supervisor.owned(base, theme, accepted, restore) != prior:
            raise RuntimeError("原局身份或结算状态已变化")

    with TaskLock(task_lock_path(DATA)), DeviceLock():
        prior = supervisor.owned(base, theme, accepted, restore) if restore else None
        if restore and (not prior or prior.get("target") != target):
            raise RuntimeError("续接身份或难度变化")
        available()
        if shutil.disk_usage(DATA).free < 2 * 1024**3:
            raise RuntimeError("磁盘剩余不足 2 GiB")
        device, launched = host.connect(available)
        vision = nav.reader()
        allowed = proof.titles(MAA, theme)
        floor = (prior or {}).get("checkpoint")
        if launched:
            host.wake_cached(device, vision, available, launched=True)
        if restore:
            if floor not in allowed:
                raise RuntimeError("缺少同局楼层证据，已核实原设备")
            network.recover(device, available,
                            lambda im: proof.observe(vision, im, theme, floor, allowed),
                            None, lambda kind, im: kind, lambda *args: None)
        else:
            verify_portal(device, vision, theme, available)
        identity = make_identity("roguelike", theme)
        identity.update(session_ns=accepted, attempt=attempt, target=target)
        folder = base / identity["run_id"]
        folder.mkdir(parents=True)
        write_json(folder / "params.json", params)
        ticket = dict(run_id=prior["run_id"], floor=floor) if restore else None
        if ticket:
            write_json(folder / "resumed.json", ticket)
        prepared = policy.prepare(folder, MAA, params, policy.file_version(MAA / "MaaCore.dll"), ticket)
        if not prepared:
            raise RuntimeError("续接作业版本缺失")
        write_json(folder / "overlay/resource/tasks/protect.json", guards(theme, resume=bool(restore)))
        events, watch = [], ProgressWatch()
        progress, fighting = time.monotonic(), False

        def status(state, message):
            write_json(base / "state.json", dict(identity, state=state, message=message, updated=now()))
            print(now(), policy.THEMES[theme], message, flush=True)

        def hook(event):
            nonlocal progress, fighting
            task = key(event)
            if task in proof.TERMINAL:
                identity.update(terminal=True, checkpoint=None)
                status("running", task)
            if task in STOP_TASKS or (restore and task == "StartExplore"):
                raise RuntimeError("检测到已有存档，停止操作")
            if event.get("msg") == 20002 and not fighting:
                watch.action(task, (event.get("details") or {}).get("action"), time.monotonic())
            if task not in ("StartExplore", "StageInfo", "StageInfoError", "RoguelikeCombatEnd",
                            "MissionCompletedFlag", "MissionFailedFlag", "MissionFailedFlag2",
                            "RoguelikeSettlement", "NextLevel"):
                return
            events.append(event)
            with (folder / "events.ndjson").open("a", encoding="utf8") as out:
                print(json.dumps(event, ensure_ascii=False), file=out)
            if task == "StartExplore" and sum(key(e) == task for e in events) > 1:
                raise RuntimeError("重复开局，停止操作")
            identity["event_bytes"] = (folder / "events.ndjson").stat().st_size
            identity["checkpoint"] = proof.floor_after(core.events.copy(), theme, allowed, floor)
            if task != "NextLevel":
                progress, fighting = time.monotonic(), task == "StageInfo"
                watch.reset(None, progress)
            status("running", task + " " + str(event.get("details", {}).get("name", "")))

        last = 0
        def poll():
            nonlocal last
            check()
            t = time.monotonic()
            if t - progress > 780 or not fighting and watch.repeated(t):
                raise RuntimeError("探索停滞，保留现场")
            if t - last >= 6:
                if network.probe(device, vision):
                    raise host.WaitForHost("等待网络或原设备")
                last = t

        core = None
        write_claim(DATA, identity)
        try:
            status("running", "核对原生入口")
            core = Core(device, user_dir=folder / "maa", overlay=folder / "overlay")
            core.rogue_terminal = folder / "terminal.json"
            if restore:
                for _ in range(2):
                    check()
                    device.guard()
                    if not proof.on_map(vision, device.shot(), theme, floor, allowed):
                        raise RuntimeError("原局地图变化，停止续接")
                    time.sleep(.4)
            else:
                verify_portal(device, vision, theme, check)
            check()
            if loop.reservation():
                raise RuntimeError("已有任务预约，不再开局")
            core.run("Roguelike", params, 5400, hook, poll)
            core.close()
            result = verified_settlement(core.events, target, theme=theme, resumed=bool(restore))
            core = None
            if result is None:
                raise RuntimeError("未取得唯一且难度一致的结算，停止连刷")
            row = policy.record(folder, prepared)
            if not row["aligned"] or (not restore and not row["core_seen"]):
                raise RuntimeError("战斗或开局记录无法核实，停止连刷")
            status("done", f'难度 {result["difficulty"]} · ' + ("通关" if result["game_pass"] else "未通关"))
        except BaseException as exc:
            if core and not identity.get("terminal") and isinstance(exc, CoreTaskError):
                core.close()
                try:
                    if network.probe(device, vision):
                        exc = host.WaitForHost("等待网络或原设备")
                except Exception as probe_error:
                    exc = probe_error
            retry = host.transient(exc)
            status("waiting" if retry else "blocked", str(exc))
            if retry and core and identity.get("checkpoint"):
                core.close()
                try:
                    policy.record(folder, prepared)
                except (OSError, ValueError, KeyError):
                    print("缺少完整部署日志，不纳入选策")
            raise exc
        finally:
            try:
                if core:
                    core.close()
            finally:
                clear_claim(DATA, identity["run_id"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", choices=tuple(policy.THEMES))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--run", action="store_true")
    action.add_argument("--preview", action="store_true")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--difficulty", type=int, default=-1)
    parser.add_argument("--worker", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.runs < 1 or args.difficulty < -1 or args.difficulty > 15:
        parser.error("局数必须为正整数，难度范围为 -1 到 15")
    if not args.run:
        for name in [args.theme] if args.theme else policy.THEMES:
            book = policy.catalog(MAA, name, "维什戴尔")
            note = ("黑流使用独立选策" if name == "BlackFlow" else
                    f'可调整核心顺序 {len(book["priority"])} 张')
            print(f'{policy.THEMES[name]} ({name}) · MAA 作业 {len(book["original"])} 张 · {note}')
            if args.theme == "BlackFlow":
                from . import blackflow as bf
                from .rogue_review import review
                history = bf.results(bf.BASE)
                choices = bf.focus_plan(history, bf.parameters("mechanic", continuous=True),
                                        bf.binary_version(), MAA)
                for item in review(DATA, "blackflow")["focus"]:
                    if item["difficulty"] != bf.TARGET or item["opener"] != "机械师":
                        continue
                    row = choices.get(item["name"])
                    observed = f'{item["name"]} · 复盘 {item["wins"]} 胜 {item["losses"]} 负'
                    if row:
                        print(observed, f'· 同版本原版 {row["native_losses"]} 负 / {row["native_total"]} 场',
                              f'· {row["variant"]} · {row["reason"]}')
                    else:
                        print(observed, "· 暂无已核实的替代作业")
            elif args.theme in STANDARD and args.difficulty >= 0:
                plan = policy.decide(DATA/name.lower(), book, parameters(name, args.difficulty),
                                     policy.file_version(MAA / "MaaCore.dll"))
                for stage, row in plan["records"].items():
                    print(f'{stage} · 同版本原版 {row["losses"]} 负 / {row["native"]} 场 · {row["reason"]}')
        return 0
    if args.theme not in STANDARD:
        parser.error("请选择 Phantom、Mizuki、Sarkaz 或 JieGarden。黑流、银凇使用专属入口。")
    if args.worker is not None:
        try:
            run_once(args.theme, args.difficulty, args.worker)
        except InterruptedError as exc:
            print(str(exc))
            return supervisor.STOPPED
        except Exception as exc:
            if host.transient(exc) or isinstance(exc, TaskBusy):
                print(str(exc), flush=True)
                return host.RETRY
            traceback.print_exc()
            return supervisor.BLOCKED
        return 0
    from . import blackflow_loop as loop
    accepted = time.time_ns()
    arm_stop_threshold(accepted)

    def check():
        check_session(accepted)
        loop.check()

    with TaskLock(DATA / "rogue_standard.lock"):
        parent = supervisor.Supervisor(DATA / args.theme.lower(), args.theme, accepted, check)
        completed = 0
        while completed < args.runs:
            check()
            if loop.reservation() or task_running(DATA) or loop.shift.busy():
                parent.wait("等待其他任务", 15)
                continue
            code = subprocess.call([sys.executable, "-B", "-X", "utf8", "-u", "-m",
                                    "autostory.rogue_loop", "--run", "--theme", args.theme,
                                    "--difficulty", str(args.difficulty), "--worker", str(accepted)],
                                   cwd=ROOT, env=parent.environment())
            if parent.retry(code):
                continue
            if code:
                return 0 if code == supervisor.STOPPED else code
            completed += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
