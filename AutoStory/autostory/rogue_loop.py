"""Guarded launches from an idle exploration page. Default action is a local preview."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time

from . import rogue_policy as policy
from .common import DATA, MAA, ROOT, DeviceLock, arm_stop_threshold, now, read_json, write_json
from .rogue_evidence import key
from .runtime_state import TaskLock, clear_claim, make_identity, task_lock_path, task_running, write_claim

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


def guards(theme):
    return {theme + "@Roguelike@" + task: {"action": "Stop", "next": []} for task in STOP_TASKS}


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


def verified_settlement(events, target):
    settlements = [e.get("details") for e in events if key(e) == "RoguelikeSettlement"]
    if len(settlements) != 1 or sum(key(e) == "StartExplore" for e in events) != 1:
        return None
    order = [key(e) for e in events if key(e) in ("StartExplore", "RoguelikeSettlement", "StageInfo")]
    if order[0] != "StartExplore" or order[-1] != "RoguelikeSettlement":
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
    from .core import Core
    from .rogue_watch import ProgressWatch
    params = parameters(theme, target)
    base = DATA / theme.lower()
    arm_stop_threshold(accepted)
    def check():
        loop.check()
        check_session(accepted)

    with TaskLock(task_lock_path(DATA)), DeviceLock():
        check()
        if task_running(DATA) or loop.reservation():
            raise RuntimeError("其他任务正在执行或即将到期，停止开局")
        if shutil.disk_usage(DATA).free < 2 * 1024**3:
            raise RuntimeError("磁盘剩余不足 2 GiB")
        device = care.LocalDevice()
        vision = nav.reader()
        verify_portal(device, vision, theme, check)
        identity = make_identity("roguelike", theme)
        folder = base / identity["run_id"]
        folder.mkdir(parents=True)
        write_json(folder / "params.json", params)
        prepared = policy.prepare(folder, MAA, params, policy.file_version(MAA / "MaaCore.dll"))
        write_json(folder / "overlay/resource/tasks/protect.json", guards(theme))
        events, watch = [], ProgressWatch()
        progress, fighting = time.monotonic(), False

        def status(state, message):
            write_json(base / "state.json", dict(identity, state=state, message=message, updated=now()))
            print(now(), policy.THEMES[theme], message, flush=True)

        def hook(event):
            nonlocal progress, fighting
            task = key(event)
            if task in STOP_TASKS:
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
                device.guard()
                last = t

        core = None
        write_claim(DATA, identity)
        try:
            status("running", "核对原生入口")
            core = Core(device, user_dir=folder / "maa", overlay=folder / "overlay")
            verify_portal(device, vision, theme, check)
            if loop.reservation():
                raise RuntimeError("已有任务预约，不再开局")
            core.run("Roguelike", params, 5400, hook, poll)
            core.close()
            core = None
            result = verified_settlement(events, target)
            if result is None:
                raise RuntimeError("未取得唯一且难度一致的结算，停止连刷")
            row = policy.record(folder, prepared)
            if not row["aligned"] or not row["core_seen"]:
                raise RuntimeError("战斗或开局记录无法核实，停止连刷")
            status("done", f'难度 {result["difficulty"]} · ' + ("通关" if result["game_pass"] else "未通关"))
        except BaseException as exc:
            status("blocked", str(exc))
            raise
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
        return 0
    if args.theme not in STANDARD:
        parser.error("请选择 Phantom、Mizuki、Sarkaz 或 JieGarden。黑流、银凇使用专属入口。")
    if args.worker is not None:
        try:
            run_once(args.theme, args.difficulty, args.worker)
        except InterruptedError as exc:
            print(str(exc))
            return 10
        return 0
    accepted = time.time_ns()
    with TaskLock(DATA / "rogue_standard.lock"):
        for _ in range(args.runs):
            code = subprocess.call([sys.executable, "-B", "-X", "utf8", "-u", "-m",
                                    "autostory.rogue_loop", "--run", "--theme", args.theme,
                                    "--difficulty", str(args.difficulty), "--worker", str(accepted)], cwd=ROOT)
            if code:
                return 0 if code == 10 else code
    return 0


if __name__ == "__main__":
    sys.exit(main())
