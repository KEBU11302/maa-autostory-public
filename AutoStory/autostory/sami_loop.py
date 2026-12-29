"""Run native Sami one verified entrance at a time."""
import argparse
import datetime as dt
import json
import re
import os
import traceback
from contextlib import nullcontext
import shutil
import subprocess
import sys
import time

import cv2
import care
from . import blackflow_loop as loop, blackflow_navigation as nav, workflow
from .blackflow_stats import key
from .common import DATA, ROOT, MAA, DeviceLock, arm_stop_threshold, now, settings, write_json, read_json
from .core import Core, CoreTaskError
from . import sami_native, sami_network as network
from .sami_input import InputWatch
from . import rogue_host as host, rogue_supervisor as supervisor
from .runtime_state import TaskBusy, TaskLock, clear_claim, make_identity, task_lock_path, task_running, write_claim

BASE = DATA / "sami"
MAX_DIFFICULTY = 15
CONFIRM_LIMIT = 6
BOONS_LIMIT = 3
SAMI_BEGIN = "Sami@Roguelike@Begin"
DIFFICULTY_STATE = BASE / "difficulty.json"
ACCEPTED_NS = None
ATTEMPT = os.environ.get("AUTOSTORY_ROGUE_ATTEMPT", "")
RESTORE = os.environ.get("AUTOSTORY_ROGUE_RESTORE", "")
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
    supervisor.check_parent()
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


def reenter(d, v, im, *, before_input=check):
    initial = nav.step(v, im)
    steps = (2,) if initial and initial[0] == 2 else (1, 2)
    if steps[0] == 1:
        care.balance(im)
    for expected in steps:
        action = stable_entry_step(d, v, expected)
        before_input()
        d.tap(*action[1:], 2)
    def themes():
        texts = v.texts(d.shot())
        return not nav.blocked_overlay(texts) and nav.fixed_regions(texts, (
            ("集成战略", (100, 450, 345, 545)), ("查看全部主题", (405, 460, 635, 550)),
            ("长期探索", (720, 620, 945, 714))))
    care.need(themes() and themes(), "未确认主题列表入口")
    before_input()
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
        before_input()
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
    if (not {"科考记录", "继续探索", "放弃本次探索", ticket["date"]} <= labels
            or (ticket.get("legacy_limit") and "开始探索" in labels)
            or [t["text"] for t in v.texts(floor) if t["score"] > .8] != [ticket["floor"]]):
        return False
    displayed = level_of(v, im)
    return displayed is not None and ticket.get("difficulty", displayed) in (-1, displayed)


def limit_portal(v, frame, evidence):
    if frame.shape[:2] != (720, 1280) or not saved_portal(v, frame, evidence):
        return False
    texts = v.texts(frame)
    return (not nav.blocked_overlay(texts)
            and not any(w in t["text"] for w in ("是否", "登录", "重试", "放弃招募", "确认") for t in texts)
            and bool(nav.fixed_regions(texts, (
                ("继续探索", (980, 550, 1280, 718)), ("放弃本次探索", (975, 289, 1278, 392)),
                (evidence["date"], (1060, 380, 1265, 432)),
                (evidence["floor"], (1080, 420, 1260, 469))))))


def recover_legacy_portal(d, v, evidence, prior):
    """One bounded transition under the existing task and device locks. Never start a run."""
    proof = BASE / "legacy" / evidence["run_id"]
    with InputWatch() as inputs:
        def guard():
            check()
            d.guard()
            care.need(not inputs.active.is_set() and not reservation() and not task_running(DATA)
                      and not (BASE / "resume.json").exists() and read_json(BASE / "state.json") == prior,
                      "原局或操作权变化，保留现场")

        guard()
        other = d.shot()
        care.need(limit_portal(v, other, evidence), "旧存档二次核对失败")
        proof.mkdir(parents=True, exist_ok=False)
        write_json(proof / "prior.json", prior)
        care.need(cv2.imwrite(str(proof / "portal.png"), other), "无法保存旧存档入口证据")
        guard()
        d.tap(1136, 616, 4)
        guard()
        resume = recover_recruit(d, v, proof, evidence["date"], evidence["floor"], inputs)
        care.need(resume and resume["run_id"] == evidence["run_id"], "旧存档画面未确认，停止操作")
        guard()
        token = dict(evidence, **resume)
        write_json(proof / "recovery.json", token)
        write_json(BASE / "resume.json", token)
        write_json(BASE / "state.json", dict(prior, state="blocked", updated=now(),
                                           message="原任务达到招募次数上限，已核对存档并等待续接"))
        print(now(), "已恢复旧存档续接记录", token["floor"], token["live"], flush=True)


def has_floor_header(texts, floor):
    # OCR can merge temperature digits with the name and misread 昧 as 味.
    return any(560 < t["x"] < 750 and t["y"] < 100
               and t["text"].replace("味明冻土", "昧明冻土").endswith(floor) for t in texts)


def live_scene(texts, floors):
    if nav.blocked_overlay(texts) or any(word in t["text"] for t in texts for word in
            ("是否", "重试", "重新登录", "放弃探索", "不要了", "确认离开", "验证")):
        return None
    # Full-frame OCR can merge the board icon with its label.
    texts = [dict(t, text="密文板") if t["text"] == "?密文板" else t for t in texts]
    hits = [f for f in floors if has_floor_header(texts, f)]
    if len(hits) != 1 or not nav.fixed_regions(texts, (
            ("目标生命值", (145, 0, 300, 65)), ("密文板", (715, 630, 910, 715)),
            ("编队", (1010, 635, 1160, 720)))):
        return None
    if nav.fixed_regions(texts, (("已领取所有奖励", (500, 395, 785, 469)),)):
        return hits[0], "collected"
    fog_rows = [t["y"] for t in texts if t["text"] == "诡秘的预感"
                and t["score"] >= .9 and 120 < t["y"] < 610]
    if (fog_rows and max(fog_rows) - min(fog_rows) >= 60) or any(
            t["text"] in ("作战", "紧急作战", "得偿所愿", "不期而遇", "诡意行商", "险路恶敌")
            and 120 < t["y"] < 610 for t in texts):
        return hits[0], "map"
    return None


def formation_editor(v, im):
    texts = v.texts(im)
    return bool(not nav.blocked_overlay(texts)
                and not any(word in t["text"] for t in texts for word in
                            ("是否", "重试", "登录", "放弃", "验证", "断开"))
                and nav.fixed_regions(texts, (("密文板", (300, 630, 490, 714)),
                                              ("清空选择", (840, 630, 1050, 715)),
                                              ("确认", (1060, 630, 1275, 715)),
                                              ("技能", (0, 285, 175, 385))))
                and any(t["text"] == "维什戴尔" and t["score"] >= .90
                        and 360 < t["x"] < 1260 and 90 < t["y"] < 625 for t in texts))


def ready_formation(v, im, *, empty=False):
    texts = v.texts(im)
    if empty:
        count = v.texts(cv2.resize(im[663:706, 160:243], None, fx=3, fy=3))
        roster = (len(count) == 1 and count[0]["score"] >= .95
                  and re.fullmatch(r"0/(?:[1-9]|1[0-2])", count[0]["text"].strip()))
    else:
        roster = any(t["text"] == "维什戴尔" and t["score"] >= .9
                     and 90 < t["y"] < 625 for t in texts)
    return bool(not nav.blocked_overlay(texts)
                and not any(word in t["text"] for t in texts for word in
                            ("是否", "重试", "登录", "放弃", "验证", "断开"))
                and nav.fixed_regions(texts, (("快捷编队", (850, 0, 1190, 95)),
                                              ("开始行动", (920, 605, 1279, 720)),
                                              ("编队上限", (0, 640, 165, 720))))
                and roster
                and v.match(im, "Roguelike@QuickFormation", (817, 0, 402, 146), .93)
                and v.match(im, "Roguelike@StartAction", (930, 582, 350, 138), .93))


def formation_floor(events, fallback):
    # ReturnToMap and StageEnterBattleAgain are pre-action steps in this chain.
    last = next((key(e) for e in reversed(events) if e.get("msg") == 20002 and key(e)
                 and key(e) not in ("ReturnToMap", "StageEnterBattleAgain")), "")
    if last not in ("FormationConfirm", "QuickFormation"):
        return None
    return next((e["details"].get("result", {}).get("text") for e in reversed(events)
                 if key(e) == "NextLevel"), fallback)


def same_interruption(a, b, scene):
    if a.shape != b.shape:
        return False
    diff = cv2.absdiff(a, b)
    if scene == "empty":
        # Empty slots pulse. Compare the two fixed control bars; OCR also checks 0/N.
        return diff[:75].mean() < 5 and diff[646:].mean() < 5
    return diff.mean() <= 5


def live_ticket(d, v, folder, date, floors, formation=None):
    # After stopping MaaCore only observe. Never send input during the handoff.
    if (BASE / "resume.json").exists() or care.startup.foreground(d) != care.startup.GAME:
        return None
    im = d.shot()
    if formation in floors and ready_formation(v, im):
        scene = (formation, "formation")
    elif formation in floors and formation_editor(v, im):
        scene = (formation, "editor")
    elif formation in floors and ready_formation(v, im, empty=True):
        scene = (formation, "empty")
    else:
        scene = live_scene(v.texts(im), floors)
    if not scene or not same_interruption(im, d.shot(), scene[1]):
        return None
    if not cv2.imwrite(str(folder / "interrupted.png"), im):
        return None
    return dict(run_id=folder.name, date=date, floor=scene[0], live=scene[1], after=time.time()+100)


def stalled_floor(error, ticket):
    """Recover only a failed NextLevel transition, once until another node completes."""
    if error.task != "Roguelike" or any(e.get("msg") in (0, 1) for e in error.events):
        return None
    events = [e for e in error.events if e.get("taskchain") == error.task
              and e.get("taskid") == error.task_id]
    failures = [e for e in events if e.get("msg") == 20000]
    if (not failures or failures[-1].get("pre_task") != "Sami@Roguelike@NextLevel"
            or not any(e.get("msg") == 10000 for e in events)):
        return None
    completed = [e for e in events if key(e)]
    if not completed or key(completed[-1]) != "NextLevel":
        return None
    if ticket.get("level_retry") and not any(key(e) in (
            "CloseEvent", "MissionCompletedFlag", "GetDropCompleted") for e in completed):
        return None
    return completed[-1]["details"].get("result", {}).get("text")


def recover_map(d, v, folder, date, floors, error, ticket):
    floor = stalled_floor(error, ticket)
    if floor not in floors:
        return None
    check()
    d.guard()
    resume = live_ticket(d, v, folder, date, [floor])
    if not resume or resume["live"] != "map" or not saved_interruption(v, d.shot(), resume):
        return None
    check()
    d.guard()
    return dict(resume, after=time.time(), level_retry=True)


def recruit_floor(events, ticket, floors):
    """Only retry a post-battle recruitment in this worker's own Sami chain."""
    chain = [e for e in events if e.get("taskchain") == "Roguelike"]
    starts = [e.get("taskid") for e in chain if e.get("msg") == 10001]
    if (len(starts) != 1 or type(starts[0]) is not int or starts[0] <= 0
            or any(e.get("msg") in (0, 1, 10000) for e in events)
            or any(e.get("taskid") != starts[0] or key(e) == "RoguelikeSettlement" for e in chain)):
        return None
    steps = [e for e in chain if e.get("msg") == 20002 and e.get("first") == [SAMI_BEGIN]
             and key(e) != "NextAfterLoadingText"]
    names = [key(e) for e in steps]
    if (not names or names[0] != "Begin" or names.count("Begin") != 1
            or names.count("StartExplore") != int(not ticket)):
        return None
    # exec_times accumulates across ALL recruits. Count only the final streak.
    end = len(names)
    while end and names[end-1] == "RecruitWithoutButton":
        end -= 1
    limit = next((e for e in reversed(chain) if e.get("msg") in (20002, 20003)), {})
    exhausted = (len(names) - end == 10 and key(limit) == "ExceededLimit"
                 and limit.get("first") == [SAMI_BEGIN]
                 and limit.get("details", {}).get("task") == "RecruitWithoutButton"
                 and limit["details"].get("exec_times") == limit["details"].get("max_times") == 10)
    start = end
    while start and names[start-1] == "ChooseOperConfirm":
        start -= 1
    if (start < 2 or end == start or (end - start < CONFIRM_LIMIT and not exhausted)
            or names[start-2:start] != ["ChooseOperFlag", "ChooseOper"]):
        return None
    # No inherited win. Only a new battle in this worker renews the retry.
    floor = ticket.get("floor")
    phase = None
    for e in chain:
        if e is steps[start-2]:
            break
        task = key(e)
        if task == "StageInfo":
            phase = "battle" if e.get("details", {}).get("name") else None
        elif task == "RoguelikeCombatEnd":
            phase = "end" if phase == "battle" else None
        elif e.get("first") != [SAMI_BEGIN]:
            continue
        elif task == "NextLevel":
            floor = e["details"].get("result", {}).get("text")
            phase = None
        elif task == "MissionCompletedFlag":
            phase = "won" if phase == "end" else None
        elif task == "DropsFlag" and phase == "won":
            phase = "rewards"
        # StartAction completes *after* the combat plugin returns on guard1.
        elif task in ("GetDropCompleted", "StageEnterBattleAgain", "MissionFailedFlag", "GamePass"):
            phase = None
    return floor if phase == "rewards" and floor in floors else None


def reward_scene(v, im, floor):
    """Distinguish in-run recruit, loot and map. A matching button alone is ambiguous."""
    if im.shape[:2] != (720, 1280):
        return None
    texts = v.texts(im)
    if nav.blocked_overlay(texts) or any(word in t["text"] for t in texts for word in (
            "是否", "重试", "登录", "断开", "验证", "提交", "至神经", "放弃探索", "放弃招募", "确认离开",
            "开始探索", "继续探索", "探索结束", "选择助战", "初始招募")):
        return None
    if v.match(im, "Roguelike@ChooseOperConfirm", (1016, 602, 264, 118), .93):
        # The opening support picker has the same confirm button, but no board.
        labels = [dict(t, text="密文板") if t["text"] == "?密文板" else t for t in texts]
        if (not any(t["text"] in ("目标生命值", "编队") for t in texts)
                and nav.fixed_regions(labels, (("希望", (435, 0, 560, 69)),
                                               ("技能", (0, 286, 170, 382)),
                                               ("分支+", (179, 275, 360, 390)),
                                               ("密文板", (300, 630, 480, 713)),
                                               ("确认招募", (1060, 630, 1275, 715))))
                and any(t["text"] == "招募" and t["score"] >= .90
                        and 420 < t["x"] < 1260 and 95 < t["y"] < 610 for t in texts)):
            return "recruit"
        return None
    if not has_floor_header(texts, floor):
        # The temperature and the final glyph of 积冰岩骸 can merge in fog.
        # Require the complete name, never a prefix match or a guessed floor.
        if floor != "积冰岩骸" or not any(t["text"].endswith("积冰岩")
                and 560 < t["x"] < 750 and t["y"] < 100 for t in texts):
            return None
        badge = v.texts(cv2.resize(im[39:95, 625:738], None, fx=4, fy=4))
        if len(badge) != 1 or badge[0]["text"] != floor or badge[0]["score"] < .9:
            return None
        texts = [*texts, dict(text=floor, x=681, y=67, score=badge[0]["score"])]
    if any("不要了" in t["text"] and "走了" in t["text"] for t in texts):
        if (v.match(im, "Roguelike@DropsFlag", (875, 601, 152, 119), .91)
                and any(t["text"] in ("收下", "选择") and t["score"] >= .9
                        and 470 < t["y"] < 590 for t in texts)):
            return "loot"
        return None
    scene = live_scene(texts, [floor])
    return scene[1] if scene else None


def recover_recruit(d, v, folder, date, floor, inputs):
    """Read only, after MaaCore has stopped. Never click the previous selection."""
    def guard():
        check()
        d.guard()
        care.need(not inputs.active.is_set() and not (BASE / "resume.json").exists()
                  and care.startup.foreground(d) == care.startup.GAME, "招募复核被打断，保留现场")

    guard()
    im = d.shot()
    scene = reward_scene(v, im, floor)
    if not scene:
        return None
    time.sleep(.45)
    guard()
    current = d.shot()
    if not same_interruption(im, current, scene) or reward_scene(v, current, floor) != scene:
        return None
    guard()
    if not cv2.imwrite(str(folder / "interrupted.png"), current):
        return None
    return dict(run_id=folder.name, date=date, floor=floor, live=scene,
                recruit_retry=True, after=time.time()+5)


def supporter_result(v, frame, identity):
    if not identity or frame is None or frame.shape[:2] != (720, 1280):
        return False
    full = v.texts(frame)
    if (nav.blocked_overlay(full) or any(t["text"] in ("希望", "确认招募", "重试", "继续探索", "开始探索")
                                        or "提交" in t["text"] or "是否" in t["text"] for t in full)):
        return False
    panel = cv2.resize(frame[460:640, 490:970], None, fx=2, fy=2)
    labels = [t for t in v.texts(panel) if t["score"] >= .93]
    name, english = identity
    return bool(nav.fixed_regions(labels, (
        ("SUPPORTER", (5, 0, 480, 150)), ("辅助", (10, 85, 490, 250)),
        (name, (410, 0, 950, 235)), (english, (390, 180, 950, 350)))))


def finish_delayed_recruit(d, v, folder, ticket, inputs, events):
    from . import sami_legacy
    if (type(ticket.get("difficulty")) is not int or not 0 <= ticket["difficulty"] <= MAX_DIFFICULTY
            or not sami_legacy.delayed_recruit(events, ticket, CONFIRM_LIMIT)):
        return None
    identity = sami_legacy.chosen_supporter(folder, read_json(MAA / "resource/battle_data.json")["chars"])
    evidence = folder / "promotion.png"
    if not identity:
        return None

    def guard():
        check()
        d.guard()
        care.need(not inputs.active.is_set() and not reservation() and not (BASE / "resume.json").exists(),
                  "招募结果复核被打断，保留现场")

    # Only dismiss a positively identified, completed promotion. Never tap the recruit button.
    for _ in range(0 if evidence.exists() else 8):
        guard()
        frame = d.shot()
        if supporter_result(v, frame, identity):
            guard()
            second = d.shot()
            if not supporter_result(v, second, identity):
                return None
            guard()
            care.need(cv2.imwrite(str(evidence), second), "招募结果证据保存失败")
            d.tap(1215, 42, 2)
            break
        time.sleep(.5)
    if not evidence.exists() or not supporter_result(v, cv2.imread(str(evidence)), identity):
        return None
    # Reloaded post-battle recruitment can return through the previous victory page.
    # Bind it to the original victory and never count that callback a second time.
    victory = prior_victory(ticket)
    result_path = folder / "promotion-victory.png"
    for _ in range(4):
        guard()
        frame = d.shot()
        if (victory and not result_path.exists()
                and network.victory(v, frame, v.texts(frame), victory)):
            guard()
            second = d.shot()
            if not network.victory(v, second, v.texts(second), victory):
                return None
            guard()
            care.need(cv2.imwrite(str(result_path), second), "旧关卡胜利证据保存失败")
            d.tap(630, 630, 1.5)
            continue
        token = recover_recruit(d, v, folder, ticket["date"], ticket["floor"], inputs)
        if token:
            if token["live"] not in ("loot", "map", "collected"):
                return None
            return dict(token, difficulty=ticket["difficulty"], promoted=identity[0])
        time.sleep(.6)
    return None


def prior_victory(ticket):
    parent = ticket.get("run_id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", parent):
        return None
    path = BASE / parent / "events.ndjson"
    if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
        return None
    from .rogue_checkpoint import TERMINAL
    events = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]
    if (len(events) < 3 or any(key(e) in TERMINAL for e in events)
            or list(map(key, events[-3:])) != ["StageInfo", "RoguelikeCombatEnd", "MissionCompletedFlag"]):
        return None
    level = next((e["details"].get("result", {}).get("text") for e in reversed(events)
                  if key(e) == "NextLevel"), None)
    if level != ticket["floor"]:
        return None
    return network.Context(level, events[-3]["details"]["name"], True, ticket["date"], ticket["difficulty"])


def returned_to_start(d, v, events, inputs):
    # Some failed runs return to the portal without the settlement plugin.
    # Preserve continuous play only with both the exit path and the real portal.
    last = next((key(e) for e in reversed(events) if e.get("msg") == 20002
                 and e.get("first") == [SAMI_BEGIN]), "")
    if last not in ("ClickToStartPointAfterFailed", "ClickToStartPoint"):
        return False
    for _ in range(2):
        check()
        d.guard()
        im = d.shot()
        if inputs.active.is_set() or not portal(v, im) or nav.blocked_overlay(v.texts(im)):
            return False
    return not inputs.active.is_set()


def saved_interruption(v, im, ticket):
    if not re.fullmatch("[a-f0-9]{32}", ticket.get("run_id", "")) or im.shape[:2] != (720, 1280):
        return False
    reference = BASE / ticket["run_id"] / ("loot_pause.png" if ticket.get("loot") else "recruit_pause.png")
    if ticket.get("live"):
        reference = reference.with_name("interrupted.png")
    if ticket.get("legacy_limit"):
        reference = BASE / "legacy" / ticket["run_id"] / "interrupted.png"
    if not reference.is_file():
        return False
    ref = cv2.imread(str(reference))
    if ref is None or not same_interruption(im, ref, ticket.get("live")):
        return False
    if ticket.get("recruit_retry") or ticket.get("network_retry"):
        return (ticket.get("live") in ("recruit", "loot", "map", "collected")
                and reward_scene(v, im, ticket["floor"]) == ticket["live"])
    if ticket.get("live") == "editor":
        return formation_editor(v, im)
    if ticket.get("live") in ("formation", "empty"):
        return ready_formation(v, im, empty=ticket["live"] == "empty")
    if ticket.get("live"):
        return live_scene(v.texts(im), [ticket["floor"]]) == (ticket["floor"], ticket["live"])
    if ticket.get("loot"):
        texts = v.texts(im)
        return bool(not nav.blocked_overlay(texts)
                    and v.match(im, "Roguelike@DropsFlag", (875, 601, 152, 119), .91)
                    and has_floor_header(texts, ticket["floor"])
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


class RecruitStall(Exception):
    pass


class UserActive(InterruptedError):
    pass


def active_probe(d, v, inputs):
    """Read-only check while MaaCore owns this run and InputWatch monitors gestures."""
    def guard():
        check()
        if inputs.active.is_set():
            raise UserActive(inputs.reason + "，已停止银凇")
        care.assert_gui_idle()
        care.need(d.serial == care.SERIAL and care.startup.foreground(d) == care.startup.GAME,
                  "模拟器前台有变化")

    return network.probe(d, v, guard=guard)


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
    # The confirm template remains visible under the server's submission overlay.
    # Check the native loading-text wait before any further tap.
    confirm = prefix + "ChooseOperConfirm"
    # An explicit theme task loses the implicit base template name in MaaCore.
    # Keep the real ClickSelf action and ROI as well as the shared image.
    rules[confirm] = {
        "template": "Roguelike@ChooseOperConfirm.png", "action": "ClickSelf",
        "roi": [1016, 602, 264, 118], "postDelay": 1200,
        "next": [confirm + "@NextAfterLoadingText", prefix + "RecruitSkip", prefix + "TraderRandomShopping",
                 prefix + "StageEncounterGiveUpRecruitConfirm", confirm, prefix + "RecruitWithoutButton"]}
    # A delayed server response leaves the green node's entry button visible.
    boons = prefix + "StageBoonsEnter"
    rules[boons] = dict(config[boons], postDelay=1500,
                        next=[boons + "@NextAfterLoadingText", *config[boons]["next"]])
    # The opening hand sometimes matches DropsFlag before the map button.
    chain = list(config[prefix+"RecruitWithoutButton"]["next"])
    if prefix+"EnterAfterRecruit" not in chain and prefix+"DropsFlag" in chain:
        chain.insert(chain.index(prefix+"DropsFlag"), prefix+"EnterAfterRecruit")
        rules[prefix+"RecruitWithoutButton"] = {"next": chain}
    if ticket:
        first = "ChooseOperFlag" if ticket.get("recruit") or ticket.get("live") == "recruit" else "Stages"
        if ticket.get("recruit") == "ready":
            first = "EnterAfterRecruit"
        if ticket.get("loot") or ticket.get("live") == "loot":
            first = "DropsFlag"
        if ticket.get("live") in ("formation", "empty", "editor"):
            # Keep the inherited Roguelike@QuickFormation template and skill chain.
            first = "QuickFormation"
        rules[prefix+"Begin"] = {"next": [prefix+first], "onErrorNext": []}
        rules[prefix+"StartExplore"] = {"action": "Stop", "next": []}
        if ticket.get("recruit_retry") or ticket.get("network_retry"):
            for name in ("Abandon", "AbandonConfirm", "ExitThenAbandon"):
                rules[prefix+name] = {"action": "Stop", "next": [], "onErrorNext": []}
    return nodes, rules, config[prefix+"NextLevel"]["text"]


def host_guard():
    check()
    if reservation() or loop.shift.busy():
        raise host.WaitForHost("等待其他任务或模拟器空闲")
    care.idle()


def restore_scene(d, v, folder, ctx, guard, status, cfg, incident=None):
    def portal_matches(im):
        return (type(ctx.difficulty) is int
                and saved_portal(v, im, dict(date=ctx.date, floor=ctx.floor))
                and level_of(v, im) == ctx.difficulty)

    def observe(im):
        return network.classify(v, im, ctx, portal_matches,
                                lambda frame: reward_scene(v, frame, ctx.floor),
                                lambda frame: floor_intro(v, frame, dict(floor=ctx.floor)))

    def persist(kind, im):
        guard()
        if kind == "victory":
            path = folder / "after-sync.png"
            care.need(cv2.imwrite(str(path), im), "未能保存同步结果")
            write_json(folder / "sync_recovery.json", dict(success=True, stage=ctx.stage,
                       at=now(), evidence=str(path.relative_to(BASE))))
            return
        frame = d.shot()
        care.need(same_interruption(im, frame, kind) and observe(frame) == kind,
                  "重连后原局画面变化，保留现场")
        care.need(cv2.imwrite(str(folder / "interrupted.png"), frame), "无法保存网络续接画面")
        return dict(run_id=folder.name, date=ctx.date, floor=ctx.floor, live=kind,
                    network_retry=True, difficulty=ctx.difficulty, after=time.time()+5)

    def restore_adb():
        status("adb")
        network.reconnect(d, cfg["mumu"], care.SERIAL, guard)

    if incident == "adb":
        restore_adb()
    elif incident:
        status(incident)
    return network.recover(d, guard, observe,
                             lambda im: reenter(d, v, im, before_input=guard), persist, status,
                             reconnect_once=None if incident == "adb" else restore_adb)


def restore_worker():
    """Recovery gets both locks but never constructs a native task or starts a run."""
    prior = supervisor.owned(BASE, "Sami", ACCEPTED_NS, RESTORE)
    care.need(prior is not None, "原工作进程、结算记录或续接状态已变化")
    folder = BASE / prior["run_id"]
    ident = make_identity("roguelike", "Sami", run_id=prior["run_id"])
    write_claim(DATA, ident)
    try:
        with InputWatch() as inputs:
            def guard():
                host_guard()
                care.need(not inputs.active.is_set(), "用户接管，停止恢复")
                care.need(supervisor.owned(BASE, "Sami", ACCEPTED_NS, RESTORE) == prior,
                          "原局已变化，停止恢复")

            def status(kind, count=0):
                print(now(), "复核原局", kind, count, flush=True)

            d, _ = host.connect(guard)
            care.need(prior.get("checkpoint"), "已核实原设备，缺少可信楼层记录，保留现场")
            ctx = network.Context(**prior["checkpoint"])
            care.need(ctx.floor in overlay_rules({})[2] and type(ctx.difficulty) is int
                      and 0 <= ctx.difficulty <= MAX_DIFFICULTY
                      and re.fullmatch(r"[0-9]{4}/[0-9]{2}/[0-9]{2}", ctx.date),
                      "原局记录不完整，保留现场")
            resume = restore_scene(d, nav.reader(), folder, ctx, guard, status, settings())
            guard()
            write_json(BASE / "resume.json", resume)
            write_json(BASE / "state.json", dict(prior, state="blocked", updated=now(),
                       message=f"网络已恢复，已复核{ctx.floor} · 等待续接原局"))
            return 0
    except BaseException as exc:
        if supervisor.owned(BASE, "Sami", ACCEPTED_NS, RESTORE) == prior:
            state = "waiting" if host.transient(exc) else "blocked"
            write_json(BASE / "state.json", dict(prior, state=state, updated=now(), message=str(exc)))
        raise
    finally:
        clear_claim(DATA, ident["run_id"])


def run(*, from_home=False, adaptive=False):
    check()
    cfg = settings()
    care.need(not task_running(DATA) and cfg["device"] == care.SERIAL and
              cfg["mumu"]["index"] == 0 and cfg["mumu"]["name"] == "明日方舟", "设备或任务变化")
    if ATTEMPT:
        if reservation() and not (from_home or RESTORE or (BASE / "yielded").exists()):
            # A verified idle entrance can still yield to home. Never wake a
            # closed app during another task's appointment.
            d, launched = care.LocalDevice(), False
            d.guard()
            v = nav.reader()
            if not (BASE / "resume.json").exists() and portal(v, d.shot()) and portal(v, d.shot()):
                check()
                return_home(d, v)
                return 0
            raise host.WaitForHost("等待其他任务")
        d, launched = host.connect(host_guard)
    else:
        d, launched = care.LocalDevice(), False
    d.guard()
    v = nav.reader()
    ticket = read_json(BASE / "resume.json", {})
    if ticket:
        prior = read_json(BASE / "state.json", {})
        care.need(prior.get("state") == "blocked" and prior.get("run_id") == ticket["run_id"],
                  "探索记录已变化")
    im = host.wake_cached(d, v, host_guard, launched=launched) if ATTEMPT else d.shot()
    legacy = None
    if not ticket:
        prior = read_json(BASE / "state.json", {})
        if prior.get("state") == "done" and prior.get("message") == "本轮结束，复核入口":
            from . import sami_legacy
            legacy = sami_legacy.candidate(BASE, prior, overlay_rules({})[2], recruit_floor,
                                           sami_native.resolve_native()[0])
    interrupted = ticket.get("recruit") or ticket.get("loot") or ticket.get("live")
    def entrance(frame):
        if legacy and limit_portal(v, frame, legacy):
            return True
        if interrupted:
            return saved_interruption(v, frame, ticket)
        if ticket.get("intro"):
            return floor_intro(v, frame, ticket)
        return saved_portal(v, frame, ticket) if ticket else portal(v, frame)
    if not entrance(im):
        care.need(not interrupted, "中断页面已变化，保留现场")
        care.need(from_home or launched or ticket or (BASE / "yielded").exists(), "未确认银凇入口，保留现场")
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
    if legacy and limit_portal(v, im, legacy):
        recover_legacy_portal(d, v, legacy, prior)
        return 0
    legacy = None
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
    if ATTEMPT:
        ident.update(session_ns=ACCEPTED_NS, attempt=ATTEMPT)
    date = ticket.get("date", ident["started"][:10].replace("-", "/"))
    folder = BASE / ident["run_id"]
    folder.mkdir()
    params = run_params(ticket, target)
    write_json(folder / "params.json", params)
    last = progress = time.monotonic()
    starts = int(bool(ticket))
    confirms = boons_entries = 0
    settlement = None
    phase = "partial"
    watch, fighting = None, False
    message = f"银凇止境 · 挑战自然 {target}" if not ticket else "续接原局"

    def update(state):
        write_json(BASE / "state.json", dict(**ident, state=state, updated=now(), message=message))
        print(now(), message, flush=True)

    delivered = 0

    def recover_network(incident):
        nonlocal message
        def ownership():
            check()
            care.need(not inputs.active.is_set(), "用户操作中，停止网络恢复")
            care.need(d.serial == care.SERIAL, "模拟器串号已改变，取消重连")
            care.need(not (BASE / "resume.json").exists(), "已有续接记录，取消重连")
            if reservation():
                raise host.WaitForHost("等待其他任务")

        message = "网络恢复 · 等待内核停止并核对回调"
        update("running")
        before = time.monotonic()
        events = network.stopped_events(core, delivered, ownership)
        print(now(), f"内核停止已确认，等待 {time.monotonic()-before:.2f} 秒，"
              f"补收 {len(events)-delivered} 条回调", flush=True)
        for event in events[delivered:]:
            hook(event)
        if settlement is not None:
            return
        date = ticket.get("date", ident["started"][:10].replace("-", "/"))
        ctx = network.context(events, ticket, floors, date, ticket.get("difficulty", target))
        if ATTEMPT:
            ident["checkpoint"] = vars(ctx) if ctx else None
            if not ctx and incident == "adb":
                raise host.WaitForHost("原设备离线，待核实原局")
        care.need(ctx is not None, "网络中断，原局证据不足或重连后未推进，保留现场")

        def guard():
            ownership()
            care.idle()
            care.need(not core.asst.running(), "内核重新运行，取消重连")
            care.need(core.events == events, "交接后又收到内核回调，取消重连")
            care.need(not (folder / "terminal.json").exists(), "原局已结束，取消重连")

        def status(kind, count=0):
            nonlocal message
            label = {"adb": "核实原模拟器连接", "sync": "同步游戏数据", "offline": "等待网络重连",
                     "boons": "复核得偿所愿入口",
                     "saved": "继续原局存档", "intro": "核实原楼层", "home": "返回银凇入口",
                     "victory": "核实单关胜利", "login": "唤醒已登录游戏"}[kind]
            message = f"网络恢复 · {label}" + (f"（第 {count} 次）" if count else "")
            update("running")

        resume = restore_scene(d, v, folder, ctx, guard, status, cfg, incident)
        guard()
        write_json(BASE / "resume.json", resume)
        message = f"网络已恢复，已复核{ctx.floor} · 等待续接原局"
        update("blocked")

    def poll():
        nonlocal last
        check()
        if inputs.active.is_set():
            raise UserActive(inputs.reason + "，已停止银凇")
        if confirms >= CONFIRM_LIMIT and settlement is None:
            raise RecruitStall()
        if boons_entries >= BOONS_LIMIT and settlement is None:
            raise network.NetworkPause("boons")
        if watch and not fighting and watch.repeated(time.monotonic()):
            raise RuntimeError("银凇操作持续重复，停止并保留现场")
        if time.monotonic() - progress > 780:
            raise RuntimeError("探索长时间无进展")
        if time.monotonic() - last > 6:
            if starts == 1 and settlement is None:
                incident = active_probe(d, v, inputs)
                if incident:
                    raise network.NetworkPause(incident)
            else:
                d.guard()
            last = time.monotonic()

    def hook(e):
        nonlocal starts, progress, message, settlement, fighting, confirms, boons_entries, delivered
        delivered += 1
        if (e.get("msg") == 20001 and e.get("taskchain") == "Roguelike"
                and e.get("details", {}).get("task") in nodes and reservation()):
            raise YieldMap()
        k = key(e)
        if e.get("msg") == 20002 and e.get("first") == [SAMI_BEGIN] and k != "NextAfterLoadingText":
            confirms = confirms + 1 if k == "ChooseOperConfirm" else 0
            boons_entries = boons_entries + 1 if k == "StageBoonsEnter" else 0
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
        if ATTEMPT and k in ("Abandon", "AbandonConfirm", "ExitThenAbandon", "GamePass",
                             "MissionFailedFlag", "MissionFailedFlag2", "RoguelikeSettlement"):
            ident.update(terminal=True, checkpoint=None)
            update("running")
        if k in ("Abandon", "AbandonConfirm", "ExitThenAbandon"):
            raise RuntimeError("停止放弃探索")
        if k not in ("StartExplore", "StageInfo", "MissionCompletedFlag", "MissionFailedFlag",
                     "RoguelikeSettlement", "RoguelikeCombatEnd", "NextLevel",
                     "GetDropCompleted", "StageEnterBattleAgain"):
            return
        if k == "StartExplore":
            starts += 1
            care.need(starts == 1, "重复开局")
        if k == "RoguelikeSettlement":
            care.need(settlement is None and isinstance(e.get("details"), dict), "结算重复或缺失")
            settlement = e["details"]
        if k != "NextLevel":
            progress = time.monotonic()
            fighting = k == "StageInfo"
            if watch:
                watch.reset(None, progress)
        message = k + " " + str(e.get("details", {}).get("name", ""))
        with (folder / "events.ndjson").open("a", encoding="utf8") as stream:
            print(json.dumps(e, ensure_ascii=False), file=stream)
        if ATTEMPT:
            ident["event_bytes"] = (folder / "events.ndjson").stat().st_size
            ctx = network.context(core.events.copy(), ticket, floors, date,
                                  ticket.get("difficulty", target))
            ident["checkpoint"] = vars(ctx) if ctx else None
        update("running")

    from . import tactics_native
    parent = BASE / ticket["run_id"] if ticket else None
    trial = tactics_native.select("Sami", folder, parent)
    save_report = tactics_native.bind_report() if trial else None
    baseline, reason = sami_native.resolve_native()
    native = trial or baseline
    if trial:
        reason = tactics_native.version_for(trial)
    prepared = None
    if adaptive or (ticket and re.fullmatch("[a-f0-9]{32}", ticket["run_id"])
                    and (BASE / ticket["run_id"] / "rogue_plan.json").is_file()):
        from . import rogue_policy
        reference = rogue_policy.file_version((baseline or MAA) / "MaaCore.dll") if trial and not ticket else None
        prepared = rogue_policy.prepare(folder, MAA, params, rogue_policy.file_version(
            (native or MAA) / "MaaCore.dll"), ticket, reference_engine=reference)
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
        write_json(folder / "engine.json", {"path": str(native or MAA), "reason": reason})
        print(now(), "银凇内核", native or MAA, reason, flush=True)
        core = Core(d, user_dir=folder / "maa", overlay=folder / "overlay", native_home=native)
        if ATTEMPT:
            core.rogue_terminal = folder / "terminal.json"
        d.guard()
        care.need(entrance(d.shot(folder / "entry.png")), "开局入口已变化")
        if interrupted:
            check()
            d.guard()
            care.need(saved_interruption(v, d.shot(), ticket), "中断现场已变化")
            if ticket.get("live") == "editor":
                check()
                d.tap(49, 35, 1.5)
                for _ in range(2):
                    d.guard()
                    frame = d.shot()
                    care.need(ready_formation(v, frame) or ready_formation(v, frame, empty=True),
                              "退出干员选择后未确认快捷编队")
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
            d.guard()
            with InputWatch() as inputs:
                incident = None
                try:
                    core.run("Roguelike", params, 5400, hook, poll)
                except network.NetworkPause as pause:
                    incident = str(pause)
                except CoreTaskError:
                    if starts != 1 or settlement is not None or inputs.active.is_set():
                        raise
                    core.close()
                    incident = network.probe(d, v)
                    if not incident:
                        raise
                except RecruitStall:
                    # Core.run stops and drains callbacks before propagating.
                    print(now(), "连续确认招募，停止内核并复核原局", flush=True)
                care.need(starts == 1, "未确认开局")
                if settlement is None:
                    core.close()
                if settlement is None and not incident:
                    time.sleep(.6)
                    check()
                    care.need(not inputs.active.is_set(), "用户操作中，保留现场")
                    # A task-chain completion (10002) can mean that a click
                    # limit was exhausted. Never treat it as a run result.
                    late = [e for e in core.events if key(e) == "RoguelikeSettlement"]
                    for event in late:
                        hook(event)
                if settlement is None:
                    events = core.events.copy()
                    floor = recruit_floor(events, ticket, floors)
                    if not floor and not incident and ticket.get("recruit_retry") and "difficulty" in ticket:
                        resume = finish_delayed_recruit(d, v, folder, ticket, inputs, events)
                        if resume:
                            care.need(events == core.events and not inputs.active.is_set(), "回调或用户输入变化")
                            write_json(BASE / "resume.json", resume)
                            message = f'已确认{resume["promoted"]}招募结果，等待续接原局'
                            update("blocked")
                            return 0
                    if not floor and not incident:
                        incident = network.probe(d, v)
                    if incident:
                        recover_network(incident)
                        if settlement is None:
                            return 0
                    elif floor:
                        date = ticket.get("date", ident["started"][:10].replace("-", "/"))
                        resume = recover_recruit(d, v, folder, date, floor, inputs)
                        care.need(resume and not inputs.active.is_set() and events == core.events,
                                  "招募停滞，未确认稳定的原局页面，保留现场")
                        difficulty = ticket.get("difficulty") if ticket else target
                        if type(difficulty) is int and 0 <= difficulty <= MAX_DIFFICULTY:
                            resume["difficulty"] = difficulty
                        write_json(BASE / "resume.json", resume)
                        label = {"recruit": "重新选人", "loot": "领取战利品",
                                 "map": "继续地图", "collected": "退出已领取页面"}[resume["live"]]
                        message = f"招募停滞，已复核{floor} · 等待续接原局（{label}）"
                    else:
                        care.need(returned_to_start(d, v, events, inputs) and events == core.events,
                                  "未取得整局结算，无法确认可续接的原局，保留现场")
                        message = "无整局结算，已复核银凇入口，战绩和难度不变"
                    if settlement is None:
                        update("blocked" if floor else "unverified")
                        return 0
        except CoreTaskError as error:
            if starts != 1 or settlement is not None or inputs.active.is_set():
                raise
            core.close()
            date = ticket.get("date", ident["started"][:10].replace("-", "/"))
            resume = recover_map(d, v, folder, date, floors, error, ticket)
            if not resume:
                raise
            write_json(BASE / "resume.json", resume)
            message = "切层识别失败，已复核原局地图 · " + resume["floor"]
            update("blocked")
            return 0
        except UserActive as exc:
            core.close()
            check()
            print(now(), str(exc), flush=True)
            date = ticket.get("date", ident["started"][:10].replace("-", "/"))
            formation = formation_floor(core.events, ticket.get("floor"))
            resume = live_ticket(d, v, folder, date, floors, formation) if starts == 1 and not settlement else None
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
        start_ids = [e.get("taskid") for e in core.events if e.get("msg") == 10001
                     and e.get("taskchain") == "Roguelike"]
        results = [e for e in core.events if key(e) == "RoguelikeSettlement"]
        care.need(len(start_ids) == len(results) == 1 and type(start_ids[0]) is int
                  and results[0].get("taskid") == start_ids[0]
                  and record_settlement(results[0], ident["run_id"]), "整局结算无效，保留现场")
        message = settlement_message(ticket, target, settlement)
        update("done")
        phase = "finished"
    except BaseException as exc:
        message = str(exc)
        if ATTEMPT and core and not settlement:
            ctx = network.context(core.events.copy(), ticket, floors, date,
                                  ticket.get("difficulty", target))
            ident["checkpoint"] = vars(ctx) if ctx else None
        update("waiting" if ATTEMPT and host.transient(exc) else "blocked")
        raise
    finally:
        try:
            if core:
                core.close()
                if save_report:
                    save_report(folder, "Sami")
            if prepared and core:
                try:
                    rogue_policy.record(folder, prepared)
                except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                    print(now(), "本段部署证据不完整，跳过学习", exc, flush=True)
            workflow.end(phase if not sys.exc_info()[0] else "error", message)
        finally:
            clear_claim(DATA, ident["run_id"])
    return 0


def worker(from_home, *, adaptive=False):
    # A late care run can outlast its reservation. It owns the task lock
    # without publishing a worker claim, so task_running alone misses it.
    lock = TaskLock(task_lock_path(DATA))
    while True:
        check()
        if reservation() and (from_home or (BASE / "yielded").exists()):
            time.sleep(15)
            continue
        if task_running(DATA) or loop.shift.busy():
            time.sleep(10)
            continue
        if lock.acquire():
            break
        slot = care.slot(dt.datetime.fromisoformat(now()))
        if read_json(care.ROOT / slot / "result.json", {}).get("state") != "running":
            raise TaskBusy("已有后台任务正在运行")
        time.sleep(10)
    try:
        check()
        with DeviceLock():
            if RESTORE:
                return restore_worker()
            return run(from_home=from_home, adaptive=True) if adaptive else run(from_home=from_home)
    finally:
        lock.release()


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
        from . import tactics_native
        if trial := tactics_native.select("Sami", None, preview=True):
            print(tactics_native.preview_message(trial))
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
            return supervisor.STOPPED
        except Exception as exc:
            if host.transient(exc) or isinstance(exc, TaskBusy):
                print(now(), str(exc), flush=True)
                return host.RETRY
            traceback.print_exc()
            return supervisor.BLOCKED
    with TaskLock(BASE / "loop.lock"):
        parent = supervisor.Supervisor(BASE, "Sami", accepted, check)
        allow_home = args.from_home
        while True:
            check()
            ticket = read_json(BASE / "resume.json", {})
            due = reservation()
            if ((ticket and time.time() < ticket["after"]) or
                    (due and (ticket or parent.restore or allow_home or (BASE / "yielded").exists()))):
                parent.wait("等待其他任务" if due else "等待续接", 15)
                continue
            if task_running(DATA) or loop.shift.busy():
                parent.wait("等待其他任务", 10)
                continue
            care.need(shutil.disk_usage(BASE).free > 2 * 1024**3, "磁盘不足")
            command = [sys.executable, "-X", "utf8", "-u", "-m", "autostory.sami_loop", str(accepted)]
            if args.adaptive:
                command.append("--adaptive")
            if allow_home:
                command.append("--from-home")
            notice = parent.announce("核实原局", reason="复核原实例、楼层及存档") if parent.restore else nullcontext()
            with notice:
                rc = subprocess.call(command, cwd=ROOT, env=parent.environment())
            if parent.retry(rc):
                continue
            allow_home = False
            if rc:
                return 0 if rc == supervisor.STOPPED else rc
            host.delay(5, check)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except InterruptedError as exc:
        print(now(), str(exc), flush=True)
        sys.exit(0)
