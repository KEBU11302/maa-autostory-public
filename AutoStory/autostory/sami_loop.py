"""Run native Sami one verified entrance at a time."""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time

import cv2
import care
from . import blackflow_loop as loop, blackflow_navigation as nav, workflow
from .blackflow_stats import key
from .common import DATA, ROOT, MAA, DeviceLock, arm_stop_threshold, now, settings, write_json, read_json
from .core import Core
from . import sami_native
from .runtime_state import TaskLock, clear_claim, make_identity, task_lock_path, task_running, write_claim

BASE = DATA / "sami"
MAX_DIFFICULTY = 15
DIFFICULTY_STATE = BASE / "difficulty.json"
ACCEPTED_NS = None
PARAMS = dict(theme="Sami", mode=0, difficulty=-1, squad="指挥分队", roles="稳扎稳打",
              core_char_list=[dict(name="维什戴尔", use_support=True)], starts_count=1,
              use_nonfriend_support=True,
              investment_enabled=False, stop_at_max_level=False, stop_at_final_boss=False,
              refresh_trader_with_dice=False)


def reservation():
    reason = loop.reservation()
    if reason == "基建换班" and sami_native.rotation_disabled():
        return loop.reservation(skip_rotation=True)
    return reason


def check():
    loop.check()
    if (BASE / "STOP").exists():
        raise InterruptedError("已暂停银凇探索")
    if ACCEPTED_NS is not None:
        try:
            stopped = (BASE / "stop-current").stat().st_mtime_ns >= ACCEPTED_NS
        except FileNotFoundError:
            stopped = False
        if stopped:
            raise InterruptedError("已停止当前银凇连刷")


def difficulty_state():
    try:
        raw = read_json(DIFFICULTY_STATE, None)
    except (OSError, ValueError):
        raw = None
    state = raw if isinstance(raw, dict) else {}
    target = state.get("target")
    cleared = state.get("highest_cleared")
    history = state.get("history")
    if type(target) is not int or not 0 <= target <= MAX_DIFFICULTY:
        target = None
    if type(cleared) is not int or not 0 <= cleared <= MAX_DIFFICULTY:
        cleared = 0
    if not isinstance(history, list):
        history = []
    last = state.get("last") if isinstance(state.get("last"), dict) else None
    return {"target": target, "highest_cleared": cleared, "history": history,
            "last": last}


def record_settlement(event, run_id=None):
    """Remember a verified settlement; raise the target only after a clear."""
    details = event.get("details") if isinstance(event, dict) else None
    if not isinstance(details, dict):
        return None
    difficulty = details.get("difficulty")
    passed = details.get("game_pass")
    if type(difficulty) is not int or not 0 <= difficulty <= MAX_DIFFICULTY:
        return None
    if type(passed) is not bool:
        return None
    state = difficulty_state()
    previous = state.get("last") or {}
    if (run_id and previous.get("run_id") == run_id
            and previous.get("difficulty") == difficulty
            and previous.get("game_pass") is passed):
        return None
    target = state["target"] if state["target"] is not None else difficulty
    cleared = max(state["highest_cleared"], difficulty if passed else 0)
    if passed:
        target = min(MAX_DIFFICULTY, max(target, cleared + 1))
    entry = {"at": now(), "run_id": run_id, "difficulty": difficulty,
             "game_pass": passed}
    history = (state["history"] + [entry])[-50:]
    write_json(DIFFICULTY_STATE,
               {"target": target, "highest_cleared": cleared, "last": entry,
                "history": history, "updated": now()})
    return {"target": target, "highest_cleared": cleared, "last": entry}


LEVEL_CROPS = ((468, 522, 1050, 1245), (460, 530, 1045, 1235))


def level_of(v, im):
    """OCR the 挑战自然 level on the Sami portal, or None when unclear.

    The numeric badge sits at x~1080-1105, y~478-506, left of 挑战自然. The
    original 460:530/1045:1235 crop dropped the single glyph "7" on the real
    D7 portal while still reading "挑战自然"; the first crop now includes the
    whole badge with headroom, and the old bounds remain as a fallback.
    """
    for y0, y1, x0, x1 in LEVEL_CROPS:
        level = cv2.resize(im[y0:y1, x0:x1], None, fx=4, fy=4)
        texts = []
        for item in v.texts(level):
            if float(item.get("score", 0) or 0) <= .9:
                continue
            texts.append(str(item.get("text", "")).strip())
        names = [text for text in texts if "挑战自然" in text]
        digits = [text for text in texts if re.fullmatch(r"[0-9]{1,2}", text)]
        if len(names) != 1 or len(digits) != 1:
            continue
        value = int(digits[0])
        if 0 <= value <= MAX_DIFFICULTY:
            return value
    return None


def run_params(ticket, target):
    """Resume never changes difficulty; a fresh run asks MAA for the target.

    D4 retry / D5 / D6 / D7 -> 远程 (sniper/medic recruit -2, advancement -1):
    the current D4 roster reached 5F without 提丰/水陈 and 5F 生人勿近 is the
    known failure point; 远程 improves EW/提丰/纯艾 access, and at D6+ the
    4*+ hope +1 makes the discount more valuable. 特训 is the fallback.
    """
    squad = PARAMS["squad"]
    if not ticket and type(target) is int:
        squad = "远程战术分队"
    return dict(PARAMS, squad=squad, difficulty=-1 if ticket else target)


def settlement_message(ticket, target, settlement):
    """Human-readable end-of-run message; flags a requested level that did not apply."""
    if not isinstance(settlement, dict) or type(settlement.get("difficulty")) is not int:
        return "本轮结束，复核入口"
    result = "通关" if settlement.get("game_pass") is True else "未通关"
    text = f"本轮结束 · 挑战自然 {settlement['difficulty']} {result}"
    if not ticket and type(target) is int and settlement["difficulty"] != target:
        text += f"（目标 {target} 未生效）"
    return text


def portal_labels(v, im):
    labels = set()
    for t in v.texts(im):
        if t["score"] <= .85:
            continue
        label = t["text"]
        if (re.fullmatch(r"[0-9]{1,3}\s*科考记录", label)
                and 1000 < t.get("x", 0) < 1260 and 12 < t.get("y", 0) < 104):
            label = "科考记录"
        labels.add(label)
    return labels


def portal(v, im):
    if not v.match(im, "Sami@Roguelike@StartExplore", (951, 533, 329, 187), .94):
        return False
    labels = portal_labels(v, im)
    return ({"科考记录", "常规行动", "开始探索"} <= labels and
            level_of(v, im) is not None)


def stable_entry_step(d, v, expected):
    previous = None
    for _ in range(6):
        check()
        d.guard()
        current = nav.step(v, d.shot())
        if current and current[0] == expected and current == previous:
            return current
        previous = current
        time.sleep(.35)
    raise RuntimeError(f"无法连续确认银凇导航步骤 {expected}，保留现场")


def reenter(d, v, im):
    initial = nav.step(v, im)
    steps = (2,) if initial and initial[0] == 2 else (1, 2)
    if steps[0] == 1:
        care.balance(im)
    for expected in steps:
        action = stable_entry_step(d, v, expected)
        check()
        d.tap(*action[1:], 2)
    def themes():
        texts = v.texts(d.shot())
        return not nav.blocked_overlay(texts) and nav.fixed_regions(texts, (
            ("集成战略", (100, 450, 345, 545)), ("查看全部主题", (405, 460, 635, 550)),
            ("长期探索", (720, 620, 945, 714))))
    care.need(themes() and themes(), "未确认主题列表入口")
    check()
    d.tap(490, 504, 2)
    def cards():
        texts = v.texts(d.shot())
        if nav.blocked_overlay(texts):
            return []
        return [(t["text"], round(t["x"])) for t in texts if t["score"] > .90
                and 390 < t["y"] < 443 and 45 < t["x"] < 1235]
    for i in range(6):
        row, second = cards(), cards()
        hits = [x for title, x in row if title == "科考记录"]
        again = [x for title, x in second if title == "科考记录"]
        check()
        if len(hits) == len(again) == 1 and abs(hits[0]-again[0]) <= 6:
            d.tap(hits[0], 415, 3)
            return
        stable = {title for title, x in row if len(title) >= 4 and
                  any(name == title and abs(x-y) <= 6 for name, y in second)}
        if hits or again or len(stable) < 2:
            time.sleep(1)
            continue
        care.need(i < 5, "未找到银凇主题")
        d.swipe(600, 605, 150, 605) if not i else d.swipe(150, 605, 600, 605)
        time.sleep(1)
    raise RuntimeError("未能稳定识别银凇入口")


def saved_portal(v, im, ticket):
    labels = portal_labels(v, im)
    floor = cv2.resize(im[420:465, 1080:1240], None, fx=4, fy=4)
    return ({"科考记录", "继续探索", "放弃本次探索", ticket["date"]} <= labels
            and [t["text"] for t in v.texts(floor) if t["score"] > .8] == [ticket["floor"]]
            and level_of(v, im) is not None)


def live_scene(texts, floors):
    if nav.blocked_overlay(texts) or any(word in t["text"] for t in texts for word in
            ("是否", "重试", "重新登录", "放弃探索", "不要了", "确认离开", "验证")):
        return None
    # Full-frame OCR can merge the board icon and misread 昧 as 味.
    texts = [dict(t, text="密文板") if t["text"] == "?密文板" else t for t in texts]
    hits = [f for f in floors if any(t["text"].replace("味明冻土", "昧明冻土").endswith(f)
                                    and 560 < t["x"] < 750
                                    and t["y"] < 100 for t in texts)]
    if len(hits) != 1 or not nav.fixed_regions(texts, (
            ("目标生命值", (145, 0, 300, 65)), ("密文板", (715, 630, 910, 715)),
            ("编队", (1010, 635, 1160, 720)))):
        return None
    if nav.fixed_regions(texts, (("已领取所有奖励", (500, 395, 785, 469)),)):
        return hits[0], "collected"
    if any(t["text"] in ("作战", "紧急作战", "得偿所愿", "不期而遇", "诡意行商", "险路恶敌")
           and 120 < t["y"] < 610 for t in texts):
        return hits[0], "map"
    return None


def live_ticket(d, v, folder, date, floors):
    # After stopping MaaCore only observe. Never send input during the handoff.
    if (BASE / "resume.json").exists() or care.startup.foreground(d) != care.startup.GAME:
        return None
    im = d.shot()
    scene = live_scene(v.texts(im), floors)
    if not scene or cv2.absdiff(im, d.shot()).mean() > 5:
        return None
    if not cv2.imwrite(str(folder / "interrupted.png"), im):
        return None
    return dict(run_id=folder.name, date=date, floor=scene[0], live=scene[1], after=time.time()+100)


def saved_interruption(v, im, ticket):
    if not re.fullmatch("[a-f0-9]{32}", ticket.get("run_id", "")) or im.shape[:2] != (720, 1280):
        return False
    reference = BASE / ticket["run_id"] / ("loot_pause.png" if ticket.get("loot") else "recruit_pause.png")
    if ticket.get("live"):
        reference = reference.with_name("interrupted.png")
    if not reference.is_file():
        return False
    ref = cv2.imread(str(reference))
    if ref is None or ref.shape != im.shape or cv2.absdiff(im, ref).mean() > 5:
        return False
    if ticket.get("live"):
        return live_scene(v.texts(im), [ticket["floor"]]) == (ticket["floor"], ticket["live"])
    if ticket.get("loot"):
        texts = v.texts(im)
        return bool(not nav.blocked_overlay(texts)
                    and v.match(im, "Roguelike@DropsFlag", (875, 601, 152, 119), .91)
                    and any(t["text"].endswith(ticket["floor"]) and t["y"] < 105 for t in texts)
                    and any(t["text"] in ("收下", "选择") and 470 < t["y"] < 590 for t in texts)
                    and any("不要了" in t["text"] and "走了" in t["text"] for t in texts))
    if ticket.get("recruit") == "ready":
        texts = v.texts(im)
        return bool(not nav.blocked_overlay(texts)
                    and nav.fixed_regions(texts, (("初始招募", (545, 0, 790, 85)),
                                                  ("探索", (1080, 275, 1280, 375)),
                                                  ("冰原", (1080, 341, 1280, 430))))
                    and v.match(im, "Sami@Roguelike@EnterAfterRecruit", (1078, 234, 202, 239), .94))
    if not v.match(im, "Roguelike@ChooseOperConfirm", (1016, 602, 264, 118), .93):
        return False
    texts = v.texts(im)
    return bool(not nav.blocked_overlay(texts) and nav.fixed_regions(texts, (
        ("选择助战", (978, 0, 1210, 69)), ("希望", (435, 0, 560, 69)),
        ("招募", (552, 89, 740, 195)), ("分支+", (179, 275, 360, 390)))))


def saved_map(v, im, ticket):
    ref = cv2.imread(str(BASE / ticket["run_id"] / "map.png"))
    if ref is None or im.shape != ref.shape:
        return False
    # Full-frame OCR may return an icon glyph glued to the label ("?密文板").
    # Requiring the three labels as substrings keeps the idle-map gate strict
    # without failing on that harmless prefix.
    labels = [t["text"] for t in v.texts(im)]
    return (all(any(name in text for text in labels)
                for name in ("目标生命值", "密文板", "编队"))
            and cv2.absdiff(im[:105], ref[:105]).mean() < 12
            and cv2.absdiff(im[105:600], ref[105:600]).mean() < 18)


def floor_intro(v, im, ticket):
    texts = v.texts(im)
    return (not nav.blocked_overlay(texts)
            and any(t["text"] == "TEMP." and 480 < t["y"] < 536 for t in texts)
            and any(t["text"] == ticket["floor"] and t["score"] > .85
                    and 560 < t["x"] < 730 and 540 < t["y"] < 604 for t in texts)
            and any("当前状态" in t["text"] and t["y"] < 90 for t in texts))


class YieldMap(Exception):
    pass


class UserActive(InterruptedError):
    pass


def return_home(d, v):
    check()
    d.tap(260, 39, 1.5)
    shift = loop.shift
    shift.setup()
    shift.b.d, shift.b.v, shift.scheduled = d, v, True
    care.need(shift.scene(d.shot()) == "quick", "未确认快捷菜单")
    check()
    d.tap(92, 275, 4)
    care.balance(d.shot())
    (BASE / "yielded").touch()


def park(d, v, folder, date, floors):
    check()
    d.guard()
    im = d.shot(folder / "map.png")
    token = dict(run_id=folder.name, date=date, after=time.time()+60)
    care.need(saved_map(v, im, token) and saved_map(v, d.shot(), token), "未确认空闲地图")
    check()
    d.tap(44, 34, 2)
    im = d.shot(folder / "saved.png")
    crop = cv2.resize(im[420:465, 1080:1240], None, fx=4, fy=4)
    hits = [t["text"] for t in v.texts(crop) if t["text"] in floors]
    care.need(len(hits) == 1, "未核实存档楼层")
    token["floor"] = hits[0]
    care.need(saved_portal(v, im, token) and saved_portal(v, d.shot(), token), "存档入口变化")
    write_json(BASE / "resume.json", token)
    return_home(d, v)


def overlay_rules(ticket):
    prefix = "Sami@Roguelike@"
    config = read_json(MAA / "resource/tasks/Roguelike/Sami.json")
    nodes = {name[len(prefix):] for name in config[prefix+"Stages_default"]["next"]
             if name.startswith(prefix+"Stage") and not name.startswith(prefix+"Stages")}
    rules = {prefix+"FoldartalGainNextLevel": {"next": [prefix+"NextLevel#next", prefix+"Stages"]},
             prefix+"Stages": {"onErrorNext": []}, prefix+"DropsFlag": {"onErrorNext": []}}
    for name in sorted(nodes):
        rules[prefix+name] = {"preDelay": 1200}
    # The opening hand sometimes matches DropsFlag before the map button.
    chain = list(config[prefix+"RecruitWithoutButton"]["next"])
    if prefix+"EnterAfterRecruit" not in chain and prefix+"DropsFlag" in chain:
        chain.insert(chain.index(prefix+"DropsFlag"), prefix+"EnterAfterRecruit")
        rules[prefix+"RecruitWithoutButton"] = {"next": chain}
    if ticket:
        first = "ChooseOperFlag" if ticket.get("recruit") else "Stages"
        if ticket.get("recruit") == "ready":
            first = "EnterAfterRecruit"
        if ticket.get("loot"):
            first = "DropsFlag"
        rules[prefix+"Begin"] = {"next": [prefix+first], "onErrorNext": []}
        rules[prefix+"StartExplore"] = {"action": "Stop", "next": []}
    return nodes, rules, config[prefix+"NextLevel"]["text"]


def run(*, from_home=False, adaptive=False):
    check()
    cfg = settings()
    care.need(not task_running(DATA) and cfg["device"] == care.SERIAL and
              cfg["mumu"]["index"] == 0 and cfg["mumu"]["name"] == "明日方舟", "设备或任务变化")
    d = care.LocalDevice()
    d.guard()
    v = nav.reader()
    ticket = read_json(BASE / "resume.json", {})
    if ticket:
        prior = read_json(BASE / "state.json", {})
        care.need(prior.get("state") == "blocked" and prior.get("run_id") == ticket["run_id"],
                  "探索记录已变化")
    im = d.shot()
    interrupted = ticket.get("recruit") or ticket.get("loot") or ticket.get("live")
    def entrance(frame):
        if interrupted:
            return saved_interruption(v, frame, ticket)
        if ticket.get("intro"):
            return floor_intro(v, frame, ticket)
        return saved_portal(v, frame, ticket) if ticket else portal(v, frame)
    if not entrance(im):
        care.need(not interrupted, "中断页面已变化，保留现场")
        care.need(from_home or ticket or (BASE / "yielded").exists(), "未确认银凇入口，保留现场")
        check()
        d.guard()
        reenter(d, v, im)
        for _ in range(5):
            check()
            d.guard()
            im = d.shot()
            if entrance(im):
                break
            time.sleep(.4)
        else:
            raise RuntimeError("未核实银凇止境入口，保留现场")
    (BASE / "yielded").unlink(missing_ok=True)
    if reservation():
        care.need(not interrupted, "已有任务预约，保留中断现场")
        care.need(entrance(d.shot()), "入口已变化")
        return_home(d, v)
        return 0
    displayed = None if ticket else level_of(v, im)
    if not ticket:
        care.need(displayed is not None, "未识别银凇止境当前难度")
    state = difficulty_state()
    target = state["target"] if state["target"] is not None else displayed
    if not ticket:
        care.need(type(target) is int and 0 <= target <= MAX_DIFFICULTY, "难度状态无效")
    ident = make_identity("roguelike", "Sami")
    folder = BASE / ident["run_id"]
    folder.mkdir()
    params = run_params(ticket, target)
    write_json(folder / "params.json", params)
    last = progress = time.monotonic()
    starts = int(bool(ticket))
    settlement = None
    watch, fighting = None, False
    message = f"银凇止境 · 挑战自然 {target}" if not ticket else "续接原局"

    def update(state):
        write_json(BASE / "state.json", dict(**ident, state=state, updated=now(), message=message))
        print(now(), message, flush=True)

    def poll():
        nonlocal last
        check()
        if loop.shift.busy():
            raise UserActive("模拟器正在使用，已停止银凇")
        if watch and not fighting and watch.repeated(time.monotonic()):
            raise RuntimeError("银凇操作持续重复，停止并保留现场")
        if time.monotonic() - progress > 780:
            raise RuntimeError("探索长时间无进展")
        if time.monotonic() - last > 6:
            care.need(d.ready() and care.startup.foreground(d) == care.startup.GAME, "游戏前台变化")
            last = time.monotonic()

    def hook(e):
        nonlocal starts, progress, message, settlement, fighting
        if (e.get("msg") == 20001 and e.get("taskchain") == "Roguelike"
                and e.get("details", {}).get("task") in nodes and reservation()):
            raise YieldMap()
        k = key(e)
        if watch and not fighting and k and e.get("msg") == 20002:
            watch.action(k, (e.get("details") or {}).get("action"), time.monotonic())
        if k in ("SamiFormationGuard", "SamiSkillGuard"):
            with (folder / "guard.ndjson").open("a", encoding="utf8") as stream:
                print(json.dumps(e, ensure_ascii=False), file=stream)
            detail = e.get("details", {})
            label = "编队" if k == "SamiFormationGuard" else "技能页"
            result = "已确认" if detail.get("confirmed") else "未确认，已记录"
            print(now(), label, detail.get("name", ""), result, flush=True)
            return
        if k in ("Abandon", "AbandonConfirm", "ExitThenAbandon"):
            raise RuntimeError("停止放弃探索")
        if k not in ("StartExplore", "StageInfo", "MissionCompletedFlag", "MissionFailedFlag",
                     "RoguelikeSettlement", "RoguelikeCombatEnd", "NextLevel"):
            return
        if k == "StartExplore":
            starts += 1
            care.need(starts == 1, "重复开局")
        if k == "RoguelikeSettlement":
            settlement = e.get("details") if isinstance(e.get("details"), dict) else None
            record_settlement(e, ident["run_id"])
        if k != "NextLevel":
            progress = time.monotonic()
            fighting = k == "StageInfo"
            if watch:
                watch.reset(None, progress)
        message = k + " " + str(e.get("details", {}).get("name", ""))
        with (folder / "events.ndjson").open("a", encoding="utf8") as stream:
            print(json.dumps(e, ensure_ascii=False), file=stream)
        update("running")

    prepared = None
    if adaptive or (ticket and re.fullmatch("[a-f0-9]{32}", ticket["run_id"])
                    and (BASE / ticket["run_id"] / "rogue_plan.json").is_file()):
        from . import rogue_policy
        native, reason = sami_native.resolve_native()
        prepared = rogue_policy.prepare(folder, MAA, params, rogue_policy.file_version(
            (native or MAA) / "MaaCore.dll"), ticket)
        if prepared:
            from .rogue_watch import ProgressWatch
            watch = ProgressWatch()
            print(now(), "银凇优先开局核心", "、".join(prepared[0]["selected"]) or "沿用原版作业", flush=True)
    core = None
    write_claim(DATA, ident)
    try:
        workflow.begin(ident["run_id"], "Sami")
        nodes, rules, floors = overlay_rules(ticket)
        write_json(folder / "overlay/resource/tasks/sami_resume.json", rules)
        if not prepared:
            native, reason = sami_native.resolve_native()
        write_json(folder / "engine.json", {"path": str(native or MAA), "reason": reason})
        print(now(), "银凇内核", native or MAA, reason, flush=True)
        core = Core(d, user_dir=folder / "maa", overlay=folder / "overlay", native_home=native)
        d.guard()
        care.need(entrance(d.shot(folder / "entry.png")), "开局入口已变化")
        if interrupted:
            check()
            d.guard()
            care.need(saved_interruption(v, d.shot(), ticket), "中断现场已变化")
            if ticket.get("live") == "collected":
                check()
                d.tap(640, 529, 2)
                for _ in range(2):
                    d.guard()
                    care.need(live_scene(v.texts(d.shot()), floors) == (ticket["floor"], "map"),
                              "奖励页关闭后未确认原局地图")
            (BASE / "resume.json").rename(folder / "resumed.json")
            message = "续接原局 · " + (ticket["floor"] if ticket.get("live") else
                                    "战利品" if ticket.get("loot") else "招募干员")
        elif ticket:
            check()
            if not ticket.get("intro"):
                d.tap(1136, 616, 4)
            if floor_intro(v, d.shot(), ticket) and floor_intro(v, d.shot(), ticket):
                check()
                d.tap(640, 580, 3)
            for _ in range(2):
                d.guard()
                care.need(saved_map(v, d.shot(), ticket), "原局地图未确认，保留现场")
            (BASE / "resume.json").rename(folder / "resumed.json")
            message = "续接原局 · " + ticket["floor"]
        update("running")
        try:
            core.run("Roguelike", params, 5400, hook, poll)
        except UserActive:
            core.close()
            check()
            date = ticket.get("date", ident["started"][:10].replace("-", "/"))
            resume = live_ticket(d, v, folder, date, floors) if starts == 1 and not settlement else None
            if not resume:
                raise
            write_json(BASE / "resume.json", resume)
            message = "模拟器正在使用，等待空闲后复核原局"
            update("blocked")
            return 0
        except YieldMap:
            core.close()
            time.sleep(1)
            park(d, v, folder, ticket.get("date", ident["started"][:10].replace("-", "/")), floors)
            message = "已保存银凇探索，等待定时任务"
            update("blocked")
            return 0
        care.need(starts == 1, "未确认开局")
        message = settlement_message(ticket, target, settlement)
        update("done")
    except BaseException as exc:
        message = str(exc)
        update("blocked")
        raise
    finally:
        try:
            if core:
                core.close()
            if prepared and core:
                try:
                    rogue_policy.record(folder, prepared)
                except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                    print(now(), "本段部署证据不完整，跳过学习", exc, flush=True)
            workflow.end("finished" if not sys.exc_info()[0] else "error", message)
        finally:
            clear_claim(DATA, ident["run_id"])
    return 0


def worker(from_home, *, adaptive=False):
    # Wait without holding either game lock once the previous run yielded.
    while reservation() and (from_home or (BASE / "yielded").exists()):
        check()
        time.sleep(15)
    while task_running(DATA) or loop.shift.busy():
        check()
        time.sleep(10)
    with TaskLock(task_lock_path(DATA)), DeviceLock():
        return run(from_home=from_home, adaptive=True) if adaptive else run(from_home=from_home)


def main(argv=None):
    global ACCEPTED_NS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worker_ns", type=int, nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--from-home", action="store_true", help="首次也允许从已核实的游戏首页进入银凇")
    parser.add_argument("--adaptive", action="store_true", help="按同难度战绩优化原作业核心干员顺序")
    parser.add_argument("--preview", action="store_true", help="只读预览银凇新局选策")
    args = parser.parse_args(argv)
    if args.preview:
        from . import rogue_policy
        target = difficulty_state()["target"]
        native, _ = sami_native.resolve_native()
        return rogue_policy.preview_sami(BASE, MAA, run_params({}, target), native or MAA)
    accepted = args.worker_ns if args.worker_ns is not None else time.time_ns()
    ACCEPTED_NS = accepted
    arm_stop_threshold(accepted)
    BASE.mkdir(exist_ok=True)
    if args.worker_ns is not None:
        try:
            return worker(args.from_home, adaptive=True) if args.adaptive else worker(args.from_home)
        except InterruptedError as exc:
            print(now(), str(exc), flush=True)
            return 10
    with TaskLock(BASE / "loop.lock"):
        allow_home = args.from_home
        while True:
            check()
            ticket = read_json(BASE / "resume.json", {})
            if ticket and (time.time() < ticket["after"] or reservation()):
                time.sleep(15)
                continue
            if task_running(DATA) or loop.shift.busy():
                time.sleep(10)
                continue
            care.need(shutil.disk_usage(BASE).free > 2 * 1024**3, "磁盘不足")
            command = [sys.executable, "-X", "utf8", "-u", "-m", "autostory.sami_loop", str(accepted)]
            if args.adaptive:
                command.append("--adaptive")
            if allow_home:
                command.append("--from-home")
            rc = subprocess.call(command, cwd=ROOT)
            allow_home = False
            if rc:
                return 0 if rc == 10 else rc
            time.sleep(5)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except InterruptedError as exc:
        print(now(), str(exc), flush=True)
        sys.exit(0)
