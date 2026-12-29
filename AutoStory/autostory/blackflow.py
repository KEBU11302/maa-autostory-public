"""One isolated MaaCore process per BlackFlow run. Default action is an offline preview."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import uuid

from . import workflow
from . import blackflow_navigation as navigation
from .blackflow_plans import (DYNAMIC_STAGES, adjust_routing, build_overlay, candidates,
                              dynamic_plan, fingerprint, pace_defeat, policy_id)
from .blackflow_stats import focus_decision, key, samples, select, summarize
from .blackflow_watch import MAP_STALL, ProgressWatch
from .blackflow_recovery import TARGET, map_overlay, opening_overlay, retryable_map, retryable_opening
from .common import (DATA, MAA, ROOT, DeviceLock, arm_stop_threshold, assert_gui_idle,
                     check_stop, log, now, read_json, write_json)
from .core import Core, CoreTaskError, require_deployment_task
from .runtime_state import TaskLock, clear_claim, make_identity, task_running, write_claim

BASE = DATA / "blackflow"
OPENINGS = {
    "wine": ("指挥分队", "取长补短", "酒神", True),
    "mechanic": ("特勤分队", "稳扎稳打", "机械师", False),
}


def parameters(opening, *, continuous=False):
    squad, roles, name, support = OPENINGS[opening]
    # Preserve the selected difficulty. Only a matching settlement enters the comparison.
    return dict(theme="BlackFlow", mode=0, difficulty=-1, squad=squad, roles=roles,
                core_char_list=[dict(name=name, use_support=support)],
                use_nonfriend_support=support, investment_enabled=False, starts_count=1,
                stop_at_max_level=not continuous, stop_at_final_boss=False,
                blackflow_strategy="ending1", refresh_trader_with_dice=False)


def profile_id(params, version):
    return fingerprint([params, version])


def focus_plan(history, params, version, maa, overlay=None):
    """Share one selector between the offline preview and a fresh loop child."""
    profile = profile_id(params, version)
    policy = policy_id(maa)
    past = list(samples(history, profile, TARGET, include_rejections=True, focused=True, policy=policy))
    decisions = {}

    def choose(name, revision):
        row = focus_decision(past, name, revision)
        decisions[name] = row
        return row["variant"]

    if overlay is None:
        for name, revision, _ in candidates(maa, focused=True):
            choose(name, revision)
        return decisions
    manifest = build_overlay(maa, overlay, choose, focused=True)
    for name, plan in manifest.items():
        plan.update(decision=decisions[name], policy=policy)
    return manifest


def results(base):
    rows = [read_json(p) for p in base.glob("*/result.json")]
    return sorted(rows, key=lambda r: r["started_at"])


def portal(image, maa):
    import cv2
    import numpy as np
    folder = maa / "resource/template/Roguelike/BlackFlow"
    def score(name, roi):
        template = folder / ("BlackFlow@Roguelike@" + name + ".png")
        t = cv2.imdecode(np.fromfile(template, dtype=np.uint8), cv2.IMREAD_COLOR)
        if t is None or any(i < j for i, j in zip(roi.shape, t.shape)):
            return -1
        return float(cv2.matchTemplate(roi, t, cv2.TM_CCOEFF_NORMED).max())
    return (image.shape[:2] == (720, 1280) and
            score("StartExplore", image[530:, 958:]) >= .88 and
            score("Continue", image[530:, 900:]) < .85 and score("Abandon", image) < .88)


def binary_version():
    with (MAA / "MaaCore.dll").open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:16]


def run_engine(folder, resume, *, preview=False):
    from . import tactics_native, sami_native
    trial = tactics_native.select("BlackFlow", folder, folder if resume else None, preview=preview)
    return trial, sami_native.digest(trial / "MaaCore.dll")[:16] if trial else binary_version()


def process_run(folder, params, version, state, started_at, mode="adaptive"):
    manifest = read_json(folder / "manifest.json", {})
    locations = {}
    dynamic = set()
    for path in (folder / "overlay/resource/roguelike/BlackFlow/autopilot").glob("*.json"):
        plan = read_json(path)
        if plan and plan.get("stage_name") == path.stem and path.stem in manifest:
            if path.stem in DYNAMIC_STAGES and plan == dynamic_plan(path.stem):
                dynamic.add(path.stem)
            else:
                locations[path.stem] = [step["location"] for step in plan.get("deploy_plan", [])
                                        for _ in step["groups"]]
    path = folder / "events.ndjson"
    events = []
    if path.exists():
        with path.open(encoding="utf8") as f:
            events = [json.loads(line) for line in f if line.strip()]
    debug = folder / "maa/debug/asst.log"
    if debug.is_file():
        with debug.open(encoding="utf8", errors="replace") as f:
            summary = summarize(events, f, manifest, locations, dynamic=dynamic)
    else:
        summary = summarize(events, (), manifest)
    opener = params["core_char_list"][0]["name"]
    if state == "done" and (folder / "hud").is_dir():
        try:
            from .blackflow_hp import annotate
            annotate(folder, MAA, summary["battles"])
        except Exception as error:
            # Optional HUD analysis must never discard the callback/settlement evidence.
            summary["hp_error"] = str(error)
    entry = read_json(folder / "entry.json", {})
    if manifest and (policy := next(iter(manifest.values())).get("policy")):
        summary["policy"] = policy
    summary.update(entry_difficulty=entry.get("difficulty"), route=entry.get("route", "standard"),
                   state=state, mode=mode, started_at=started_at, version=version, opener=opener,
                   profile=profile_id(params, version), core_seen=opener in summary["opening_recruits"],
                   resumed=(folder / "resumed.json").is_file() or (folder / "map_resumed.json").is_file())
    write_json(folder / "result.json", summary)
    return summary


def can_repeat(result, returned=False):
    if (result["state"] != "done" or result["started"] != 1 or not result["core_seen"]
            or not result["aligned"] or result.get("conflicting_flags") or result.get("entry_difficulty") != TARGET):
        return False
    s = result["settlement"]
    if s is None:
        return returned and bool(result.get("confirmed_defeat"))
    return s.get("difficulty") == TARGET and s.get("game_pass") is False


def run_one(folder, args):
    from .device import Device
    from .startup import GAME, foreground
    from .blackflow_report import publish

    check_stop()
    assert_gui_idle()
    if task_running(DATA):
        raise RuntimeError("已有任务运行")
    require_deployment_task(MAA)
    continuous = getattr(args, "continuous", False)
    if continuous:
        import care
        care.idle()
        d = care.LocalDevice()
        d.guard()
    else:
        d = Device()
    if args.serial and d.serial != args.serial:
        raise RuntimeError("模拟器发生变化，停止后续探索")
    if foreground(d) != GAME:
        raise RuntimeError("游戏不在前台")
    params = parameters(args.opening, continuous=continuous)
    paused = getattr(args, "resume_paused", None)
    resume_map = getattr(args, "resume_map", None) or paused
    tickets = False
    resume = getattr(args, "resume_opening", None) or resume_map
    # Use a hash of the running binary as the version boundary even for custom builds.
    trial, version = run_engine(folder, resume)
    save_report = None
    if trial:
        from . import tactics_native
        save_report = tactics_native.bind_report()
    policy_version = binary_version() if trial and not resume else version
    history = results(BASE)
    mode = "native" if args.native else ("focused" if continuous else "adaptive")
    if resume:
        previous = read_json(folder / "result.json", {})
        if mode == "focused" and previous.get("policy") and previous["policy"] != policy_id(MAA):
            raise RuntimeError("黑流资源已变化，停止续接并保留原局")
        if (not history or history[-1] != previous or previous.get("version") != version
                or previous.get("mode") != mode or read_json(folder / "params.json") != params):
            raise RuntimeError("无法核对同一局的断点，保留现场")
        history.pop()
        vision = navigation.reader()
        if paused and retryable_opening(folder, previous, d.serial, paused=True):
            resume_map = None
            tickets = (folder / "resumed.json").exists()
        if resume_map:
            if paused:
                from .blackflow_recovery import paused_floor
                floor = paused_floor(folder, previous, d.serial)
            else:
                floor = retryable_map(folder, previous, d.serial)
            titles = read_json(MAA / "resource/tasks/Roguelike/BlackFlow.json")["BlackFlow@Roguelike@NextLevel"]["text"]
            if not floor or not navigation.idle_map(vision, d.shot(), titles[floor - 1]) or foreground(d) != GAME:
                raise RuntimeError("未确认规划中断时的楼层，保留现场")
            map_overlay(folder)
            last_line = (folder / "events.ndjson").read_text(encoding="utf8").splitlines()[-1]
            write_json(folder / "last_resume_event.json", json.loads(last_line))
            write_json(folder / "map_resumed.json", previous)
        elif tickets:
            if params["roles"] != "稳扎稳打" or not navigation.initial_tickets(vision, d.shot()) or foreground(d) != GAME:
                raise RuntimeError("未核实初始招募券")
            prefix = "BlackFlow@Roguelike@"
            write_json(folder / "overlay/resource/tasks/roles_retry.json", {
                prefix + "Begin": {"next": [prefix + "RecruitMain"]},
                prefix + "StartExplore": {"action": "Stop", "next": []},
            })
        else:
            if not retryable_opening(folder, previous, d.serial, paused=bool(paused)):
                raise RuntimeError("未确认招募中断，保留现场")
            if continuous:
                for close in (True, False):
                    action = navigation.opening_action(vision, d.shot(), params["roles"])
                    if not action or (action == (646, 550)) != close:
                        continue
                    if action != navigation.opening_action(vision, d.shot(), params["roles"]):
                        raise RuntimeError("招募画面发生变化")
                    care.idle()
                    d.guard()
                    d.tap(*action, 2)
            roi = navigation.selected_roles(vision, d.shot(), params["roles"])
            if not roi or foreground(d) != GAME:
                raise RuntimeError("招募组合或确认提示不匹配，保留现场")
            opening_overlay(folder, roi)
            write_json(folder / "resumed.json", previous)
    else:
        write_json(folder / "params.json", params)
    if resume:
        manifest = read_json(folder / "manifest.json")
    elif mode == "focused":
        manifest = focus_plan(history, params, policy_version, MAA, folder / "overlay")
    else:
        past = list(samples(history, profile_id(params, policy_version), TARGET, include_rejections=True))
        def choose(name, revision):
            return "native" if args.native else select(past, name, revision)
        manifest = build_overlay(MAA, folder / "overlay", choose)
        if continuous:
            policy = policy_id(MAA)
            for entry in manifest.values():
                entry["policy"] = policy
    if not resume:
        write_json(folder / "manifest.json", manifest)
    if not manifest:
        raise RuntimeError("未找到兼容地图，未开局")
    route = "standard"
    if not resume and mode == "adaptive" and pace_defeat(MAA, folder / "overlay"):
        log("黑流树海 · 失败后首次翻页等待结算加载")
    if not resume and mode == "adaptive" and adjust_routing(MAA, folder / "overlay"):
        route = "no_employ_bonus"
        log("黑流树海 · 应急助力只执行离开，本局取消该节点的额外优先级")
    ident = make_identity("roguelike", "BlackFlow")
    ident.update(accepted_ns=args.accepted, folder=folder.name, version=version, mode=mode)
    state, message = "running", "黑流树海 · 准备探索"
    core = None
    last, progress, repeats, starts = 0, time.monotonic(), 0, 0
    battle, fighting, captured = -1, False, 0
    watch = ProgressWatch() if mode == "focused" else None
    if resume:
        starts = 1
        ident["started"] = previous["started_at"]
        battle = len(previous["battles"]) - 1
        message = "黑流树海 · 重新规划当前楼层" if resume_map else "黑流树海 · 恢复已选招募组合"
    returned = False
    more = False
    def collect_rewards():
        return navigation.collect(d, vision, lambda im: portal(im, MAA), lambda: foreground(d) == GAME)

    updated = True
    live = history
    def status():
        nonlocal updated, live
        info = dict(**ident, state=state, message=message, updated=now())
        if state != "running":
            info["finished"] = now()
        write_json(DATA / "status.json", info)
        write_json(folder / "state.json", info)
        if state == "running":
            workflow.update("auto_jobs", message=message)
            if updated or fighting or (starts and battle == -1):
                live = history + [process_run(folder, params, version, state, ident["started"], mode)]
                updated = False
            publish(BASE, live, message, active=True, target=TARGET)

    def hook(e):
        nonlocal message, progress, repeats, starts, updated
        nonlocal battle, fighting, captured
        k = key(e)
        if not k:
            return
        data = e.get("details") or {}
        if k in ("Abandon", "AbandonConfirm", "ExitThenAbandon"):
            raise RuntimeError("检测到放弃探索，已保护存档并停止")
        if k == "StartExplore":
            if resume and data.get("action") == "DoNothing":
                log("黑流树海 · 已恢复开局招募状态")
                return
            starts += 1
            if starts > 1:
                raise RuntimeError("超过单局上限")
            message = "选择分队和招募干员"
        elif k == "StageInfo":
            battle += 1
            fighting, captured = True, 0
            message = "作战中 · " + data["name"]
        elif k in ("RoguelikeCombatEnd", "StageInfoError"):
            fighting = False
        elif k == "BlackFlowRoutingDecision":
            fighting = False
            message = f"第 {data.get('floor')} 层 · {data.get('node_name')}"
        elif k in ("MissionCompletedFlag", "MissionFailedFlag", "RoguelikeSettlement"):
            fighting = False
            message = {"MissionCompletedFlag": "单关通过", "MissionFailedFlag": "等待结算",
                       "RoguelikeSettlement": "已读取本局结算"}[k]
        if e["msg"] == 20002:
            if watch and not fighting:
                watch.action(k, data.get("action"), time.monotonic())
            repeats = repeats + 1 if k == "NextLevel" else 0
            if repeats >= 12:
                raise RuntimeError("连续识别楼层，保留现场")
        if k in ("StartExplore", "StageInfo", "RoguelikeCombatEnd", "BlackFlowRoutingDecision",
                 "StageInfoError", "RoguelikeSettlement", "MissionFailedFlag2", "MissionFailedFlag",
                 "MissionCompletedFlag"):
            progress = time.monotonic()
            if watch:
                watch.reset(data if k == "BlackFlowRoutingDecision" else None, progress)
            item = {field: e[field] for field in ("time", "msg", "taskchain", "details", "what") if field in e}
            updated = True
            with (folder / "events.ndjson").open("a", encoding="utf8") as out:
                out.write(json.dumps(item, ensure_ascii=False) + "\n")
            log("黑流树海 " + k + " " + message)

    def map_still_idle(floor):
        titles = read_json(MAA / "resource/tasks/Roguelike/BlackFlow.json")["BlackFlow@Roguelike@NextLevel"]["text"]
        return (len(titles) >= floor and navigation.idle_map(vision, d.shot(), titles[floor - 1])
                and foreground(d) == GAME)

    def poll():
        nonlocal last, captured
        t = time.monotonic()
        if continuous:
            # A foreground window plus any recent desktop input is not evidence
            # of a takeover. Check that heuristic between games in the supervisor.
            if (BASE / "STOP").exists() or (care.ROOT / "PAUSE").exists():
                raise InterruptedError("已收到暂停信号，保留当前探索")
        if t - progress > 780:
            raise RuntimeError("长时间未收到关卡进展，保留现场")
        if t - last >= (6 if fighting else 10):
            last = t
            if not d.ready() or foreground(d) != GAME:
                raise RuntimeError("设备或游戏不在前台")
            if continuous and not fighting and starts == 1:
                from .sami_network import dialog
                if dialog(vision, d.shot()):
                    raise RuntimeError("等待网络恢复")
            if watch and not fighting:
                reason = watch.check(t, map_still_idle)
                if reason:
                    if reason == MAP_STALL:
                        write_json(folder / "idle_map.json", dict(
                            accepted_ns=args.accepted, route=watch.route))
                    raise RuntimeError(reason)
            if fighting and captured < 100:
                from .blackflow_hp import capture
                capture(folder, battle, d.shot(), time.time_ns())
                captured += 1
            status()

    write_claim(DATA, ident)
    try:
        workflow.begin(ident["run_id"], "BlackFlow")
        status()
        if not resume:
            vision = navigation.reader()
            entry = navigation.enter(d, vision, lambda im: portal(im, MAA),
                                     lambda: foreground(d) == GAME, navigate=not args.serial)
            if navigation.difficulty(vision, entry) != TARGET:
                raise RuntimeError("未确认保密等级 5，未开始探索")
            if args.collect:
                collect_rewards()
        check_stop()
        core = Core(d, overlay=folder / "overlay", user_dir=folder / "maa",
                    **({"native_home": trial} if trial else {}))
        if continuous:
            core.rogue_terminal = folder / "terminal.json"
        if resume_map:
            if (not navigation.idle_map(vision, d.shot(folder / "map.png"), titles[floor - 1])
                    or foreground(d) != GAME):
                raise RuntimeError("楼层已变化，停止恢复")
            log(f"黑流树海 · 从第 {floor} 层地图重新规划")
        elif tickets:
            if not navigation.initial_tickets(vision, d.shot()) or foreground(d) != GAME:
                raise RuntimeError("初始招募页发生变化")
            write_json(folder / "tickets_resumed.json", previous)
            log("黑流树海 · 同局初始招募券已核实，继续招募")
        elif resume:
            second = navigation.selected_roles(vision, d.shot(folder / "roles.png"), params["roles"])
            if second != roi or foreground(d) != GAME:
                raise RuntimeError("招募组合已变化，停止恢复")
            log("黑流树海 · 从同一局招募确认页继续 " + params["roles"])
        else:
            before = d.shot(folder / "before.png")
            if (not portal(before, MAA) or navigation.difficulty(vision, before) != TARGET
                    or foreground(d) != GAME):
                raise RuntimeError("开局前画面发生变化")
            write_json(folder / "entry.json", {"difficulty": TARGET, "route": route})
        check_stop()
        core.run("Roguelike", params, timeout=5400, event_hook=hook, poll_hook=poll)
        state, message = "done", "探索任务结束"
    except BaseException as exc:
        state = "stopped" if isinstance(exc, InterruptedError) else "error"
        message = str(exc)
        if continuous:
            from .rogue_host import transient
            if transient(exc):
                message = "设备或游戏不在前台"
        if not resume and isinstance(exc, CoreTaskError):
            preliminary = process_run(folder, params, version, state, ident["started"], mode)
            if retryable_opening(folder, preliminary, d.serial):
                write_json(folder / "retry.json", {"serial": d.serial})
                message = "招募确认中断，核对当前组合后尝试恢复一次"
                return
        raise
    finally:
        try:
            if core:
                core.close()
                if save_report:
                    save_report(folder, "BlackFlow")
            result = process_run(folder, params, version, state, ident["started"], mode)
            if state == "done":
                s = result["settlement"]
                if result["confirmed_defeat"] and s is None:
                    message = "已确认失败，缺少完整结算，停止后续探索"
                    if foreground(d) == GAME:
                        after = d.shot(folder / "after.png")
                        returned = portal(after, MAA) and navigation.difficulty(vision, after) == TARGET
                        if returned:
                            message = "已确认失败并返回入口，结算缺失，本局不计入胜率"
                            if not result["core_seen"]:
                                message += "，未核实指定开局干员，停止连刷"
                elif not s and not resume_map and retryable_map(folder, result, d.serial):
                    message = "选路中断，已保护存档，将重新规划一次"
                    write_json(folder / "retry_map.json", {"serial": d.serial})
                elif not s or result["started"] != 1:
                    message = "未得到完整新局结算，停止后续探索"
                elif s.get("difficulty") != TARGET:
                    message = "实际难度不符，本局不参与优化，停止后续探索"
                elif s.get("game_pass"):
                    message = "结局通关，停止后续探索"
                elif not result["core_seen"]:
                    message = "已结算，未核实指定开局干员，停止后续探索"
                elif result.get("conflicting_flags") or not result["aligned"]:
                    message = "战斗记录不一致，停止后续探索"
                else:
                    message = "本局已结算，未通关"
                more = can_repeat(result, returned)
                completed = (result["started"] == 1 and (returned or
                             (s and s.get("difficulty") == TARGET and type(s.get("game_pass")) is bool)))
                if args.collect and completed:
                    try:
                        if collect_rewards():
                            message += "，已领取等级奖励"
                    except Exception as error:
                        # Preserve the completed battle results, but never start
                        # another exploration from an uncertain reward screen.
                        more = False
                        state = "stopped" if isinstance(error, InterruptedError) else "error"
                        message += f"，领取已停止（{error}）"
            status()
            publish(BASE, history + [result], message, target=TARGET)
            log(message)
        finally:
            try:
                workflow.end("finished" if state == "done" else state, message)
            finally:
                clear_claim(DATA, ident["run_id"])
    if state == "error":
        raise RuntimeError(message)
    write_json(folder / "next.json", {"continue": more, "serial": d.serial})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="从首页、终端、主题选择或黑流树海入口运行")
    parser.add_argument("--collect", action="store_true", help="检查黑流树海等级奖励，单独使用时仅从主题入口领取")
    parser.add_argument("--runs", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--opening", choices=OPENINGS, default="wine")
    deployment = parser.add_mutually_exclusive_group()
    deployment.add_argument("--native", action="store_true", help="对照组，仅使用原版部署")
    deployment.add_argument("--adaptive", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--continuous", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--accepted", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--serial", help=argparse.SUPPRESS)
    parser.add_argument("--child", help=argparse.SUPPRESS)
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument("--resume-opening", help=argparse.SUPPRESS)
    recovery.add_argument("--resume-map", help=argparse.SUPPRESS)
    recovery.add_argument("--resume-paused", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.adaptive and not args.continuous:
        parser.error("自适应连刷请从 autostory.blackflow_loop 启动")
    if args.continuous and not (args.child and (args.native or args.adaptive) and args.run
                                and args.opening == "mechanic" and not args.collect
                                and args.serial == "127.0.0.1:16384"):
        parser.error("连续模式请从 autostory.blackflow_loop 启动")
    if args.resume_paused and not args.continuous:
        parser.error("仅允许从连刷控制器续接")
    resuming = args.resume_opening or args.resume_map or args.resume_paused
    if resuming and (not args.run or not re_full_id(resuming) or args.child and args.child != resuming):
        parser.error("invalid opening")
    if args.collect and not args.run:
        from .device import Device
        from .startup import GAME, foreground
        arm_stop_threshold(time.time_ns())
        with TaskLock(DATA / "alltasks.lock"), DeviceLock():
            check_stop()
            assert_gui_idle()
            if task_running(DATA):
                raise RuntimeError("已有任务运行")
            d = Device()
            if foreground(d) != GAME or not portal(d.shot(), MAA):
                raise RuntimeError("未确认黑流树海开始探索页，未领取")
            if not navigation.collect(d, navigation.reader(), lambda im: portal(im, MAA), lambda: foreground(d) == GAME):
                log("黑流树海 · 未发现可领取等级奖励")
        return
    if not args.run:
        from .blackflow_report import publish
        history = results(BASE)
        names = [n for n, _, _ in candidates(MAA)]
        print(f"可用候选地图 {len(names)} 张，已记录 {len(history)} 局。未启动游戏。")
        if not task_running(DATA):
            publish(BASE, history, "离线报告", target=TARGET)
        return
    if args.child:
        if not re_full_id(args.child) or not args.accepted:
            parser.error("invalid trial")
        arm_stop_threshold(args.accepted)
        with TaskLock(DATA / "alltasks.lock"), DeviceLock():
            folder = BASE / args.child
            if not resuming:
                folder.mkdir(parents=True, exist_ok=False)
            run_one(folder, args)
        return
    accepted = time.time_ns()
    arm_stop_threshold(accepted)
    serial = ""
    for index in range(args.runs):
        check_stop()
        resume = resuming if not index else None
        token = resume or uuid.uuid4().hex
        # MaaCore configuration is process-global. A clean child is required for rollback.
        cmd = [sys.executable, "-u", "-m", "autostory.blackflow", "--run", "--child", token,
               "--accepted", str(accepted), "--opening", args.opening, "--serial", serial]
        if args.native:
            cmd.append("--native")
        if args.collect:
            cmd.append("--collect")
        extra = ["--resume-map" if args.resume_map else "--resume-opening", token] if resume else []
        subprocess.run(cmd + extra, cwd=ROOT, check=True)
        if not resume and (retry := read_json(BASE / token / "retry.json")):
            check_stop()
            cmd[cmd.index("--serial") + 1] = retry["serial"]
            subprocess.run(cmd + ["--resume-opening", token], cwd=ROOT, check=True)
        if not (resume and args.resume_map) and (retry := read_json(BASE / token / "retry_map.json")):
            check_stop()
            cmd[cmd.index("--serial") + 1] = retry["serial"]
            subprocess.run(cmd + ["--resume-map", token], cwd=ROOT, check=True)
        decision = read_json(BASE / token / "next.json", {})
        if not decision.get("continue"):
            break
        serial = decision["serial"]


def re_full_id(token):
    return len(token) == 32 and all(c in "0123456789abcdef" for c in token)


if __name__ == "__main__":
    main()
