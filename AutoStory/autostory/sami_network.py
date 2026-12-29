"""Bounded network recovery for an existing Sami run. Never start a new run."""
from __future__ import annotations

import time
import unicodedata
from dataclasses import dataclass

import cv2

from . import mumu, startup, startup_controls
from .common import DeviceUnavailableError, is_transient_device_error
from .home_observation import blocked_overlay, fixed_regions, home_regions
from .rogue_evidence import key
from .rogue_host import WaitForHost


class NetworkPause(Exception):
    """Tell the worker to stop and drain MaaCore before any recovery input."""


def stopped_events(core, delivered, guard, *, timeout=15.0, quiet=.6):
    """Stop is asynchronous. Wait for the worker AND its callback queue, without device I/O."""
    original = core.events
    start = time.monotonic()
    stable_since = None
    seen = delivered
    prefix = original[:delivered]
    chains = [e for e in prefix if e.get("msg") == 10001 and e.get("taskchain") == "Roguelike"]
    if (len(prefix) != delivered or len(chains) != 1
            or type(chains[0].get("taskid")) is not int or chains[0]["taskid"] < 1):
        raise RuntimeError("无法确认原局任务编号，取消重连")
    task, device = chains[0]["taskid"], chains[0].get("uuid")
    while True:
        guard()
        running = core.asst.running()
        now = time.monotonic()
        if core.events is not original or len(original) < seen or original[:delivered] != prefix:
            raise RuntimeError("内核回调记录已更换，取消重连")
        count = len(original)
        if count != seen:
            for event in original[seen:count]:
                if (event.get("msg") not in (10000, 10002, 10003, 10004, 20000, 20001, 20002, 20003, 20004)
                        or event.get("taskchain") != "Roguelike" or type(event.get("taskid")) is not int
                        or event["taskid"] != task
                        or event.get("uuid") != device):
                    raise RuntimeError("停止期间出现其他任务或设备回调，取消重连")
            seen = count
            stable_since = None
        if now - start >= timeout:
            detail = "内核未停止" if running else "内核回调未稳定"
            raise WaitForHost(f"{detail}，取消重连，等待原进程退出后复核")
        if running:
            stable_since = None
        elif stable_since is None:
            stable_since = now
        elif now - stable_since >= quiet:
            # Any subsequent callback invalidates this snapshot before the next input.
            return original[:count]
        time.sleep(.1)


@dataclass(frozen=True)
class Context:
    floor: str
    stage: str
    ended: bool
    date: str
    difficulty: int
    # Optional so previously saved checkpoints still load without granting
    # the new recovery path.
    battle_started: bool = False


def context(events, ticket, floors, date, target):
    chain = [e for e in events if e.get("taskchain") == "Roguelike"]
    ids = [e.get("taskid") for e in chain if e.get("msg") == 10001]
    if (len(ids) != 1 or type(ids[0]) is not int or ids[0] < 1
            or any(e.get("msg") in (0, 1) for e in events)
            or any(e.get("taskid") != ids[0] for e in chain)
            or sum(key(e) == "StartExplore" for e in chain) != int(not ticket)
            or sum(key(e) == "Begin" and e.get("first") == ["Sami@Roguelike@Begin"]
                   for e in chain) != 1):
        return None
    floor = ticket.get("floor")
    stage, ended, advanced = "", False, False
    entry_device, battle_started = None, False
    confirmed_floor, previous_floor = False, None
    for e in chain:
        task, details = key(e), e.get("details", {})
        if task in ("Abandon", "AbandonConfirm", "ExitThenAbandon", "GamePass",
                    "MissionFailedFlag", "MissionFailedFlag2", "RoguelikeSettlement"):
            return None
        if task == "NextLevel":
            result = details.get("result") or {}
            floor = result.get("text")
            # A post-sync run can cross a floor through events without fighting.
            # Repeated clicks on the original floor never renew its retry.
            score = result.get("score")
            trusted = (e.get("msg") == 20002 and e.get("first") == ["Sami@Roguelike@Begin"]
                       and floor in floors and ticket.get("floor") in floors and floor != ticket["floor"]
                       and isinstance(score, (float, int)) and not isinstance(score, bool) and .90 <= score <= 1)
            confirmed_floor = trusted and previous_floor == floor
            previous_floor = floor if trusted else None
            stage, ended = "", False
            entry_device, battle_started = None, False
        elif task == "StageInfo":
            stage = details.get("name")
            if not isinstance(stage, str) or not stage.strip():
                return None
            ended, advanced = False, True
            battle_started = (isinstance(entry_device, str) and bool(entry_device)
                              and e.get("uuid") == entry_device and e.get("msg") == 20003
                              and e.get("class") == "asst::RoguelikeBattleTaskPlugin"
                              and e.get("subtask") == "RoguelikeBattleTask")
            entry_device = None
        elif task == "RoguelikeCombatEnd":
            ended = bool(stage)
            entry_device, battle_started = None, False
        elif task in ("GetDropCompleted", "StageEnterBattleAgain"):
            stage, ended = "", False
            battle_started = False
            entry_device = (e.get("uuid") if task == "StageEnterBattleAgain" and e.get("msg") == 20002
                            and e.get("first") == ["Sami@Roguelike@Begin"] else None)
    if floor not in floors or (ticket.get("network_retry") and not (advanced or confirmed_floor)):
        return None
    return Context(floor, stage, ended, date, target, battle_started)


def dialog(v, im):
    """Fast negative path. OfflineConfirm is also used by unrelated pop-ups."""
    if im.shape[:2] != (720, 1280):
        return None
    hit = v.match(im, "OfflineConfirm", (310, 409, 648, 165), .96)
    if (not isinstance(hit, dict) or hit.get("score", 0) < .96
            or abs(hit.get("x", 0)-634) > 5 or abs(hit.get("y", 0)-491) > 5):
        return None
    rows = v.texts(im)
    lines = [dict(t, text=unicodedata.normalize("NFKC", t["text"]).replace(" ", ""))
             for t in rows if t["text"].strip()]
    if len(lines) == 1 and any(startup_controls._unique(
            lines, message, (620, 320, 660, 346)) for message in (
                "数据已更新,即将进行同步", "当前信号不稳定,连接超时,请重新同步")):
        return "sync"
    if (len(lines) == 2 and startup_controls._unique(
            lines, "与神经网络连接丢失,请重新连接", (620, 296, 660, 322))
            and fixed_regions(lines, (("(错误号:0)", (545, 326, 738, 392)),))):
        return "offline"
    return None


def probe(d, v, *, guard=None):
    try:
        if not d.ready():
            return "adb"
        if guard is None:
            guard = d.guard
        guard()
        return dialog(v, d.shot())
    except DeviceUnavailableError as exc:
        if not transport_loss(d, exc):
            raise
        return "adb"


def transport_loss(d, exc):
    # Modern adb includes the serial between "device" and "not found".
    return (is_transient_device_error(exc)
            or getattr(exc, "adb_stderr", "") == f"error: device '{d.serial}' not found")


def reconnect(d, profile, serial, guard):
    """Only attach to the same already-running local MuMu. Never restart ADB."""
    if (d.serial != serial or not serial.startswith("127.0.0.1:")
            or profile.get("index") != 0 or profile.get("name") != "明日方舟"):
        raise RuntimeError("原模拟器身份不符，停止重连")
    for wait in (0, 2, 5):
        for _ in range(wait):
            guard()
            time.sleep(1)
        guard()
        if mumu.resolve(d.adb, profile, launch=False) != serial:
            raise RuntimeError("MuMu 端口已变化，未切换设备")
        try:
            devices = d.raw("devices", timeout=4).decode("utf8", "replace").splitlines()
            states = [row.split()[1] for row in devices if len(row.split()) >= 2
                      and row.split()[0] == serial]
            if states not in ([], ["offline"], ["device"]):
                raise RuntimeError("模拟器未授权或状态异常，停止重连")
            if states != ["device"]:
                guard()
                d.raw("connect", serial, timeout=5)
            if d.ready(timeout=4):
                guard()
                d.guard()
                return
        except DeviceUnavailableError as exc:
            if not transport_loss(d, exc):
                raise
    raise WaitForHost("原模拟器 ADB 重连失败，等待原设备")


def victory(v, im, texts, ctx):
    if not ctx.stage or not (ctx.ended or ctx.battle_started is True) or not fixed_regions(texts, (
            ("作战", (50, 394, 180, 453)), ("成功通过", (0, 489, 380, 620)),
            ("目标生命值", (615, 110, 797, 290)), ("指挥等级", (615, 228, 797, 415)))):
        return False
    if not v.match(im, "Roguelike@ExitThenAbandon", (0, 0, 180, 110), .94):
        return False
    titles = [t for t in texts if 78 < t["x"] < 310 and 450 < t["y"] < 489]
    if len(titles) != 1:
        return False
    title = titles[0]
    if not ctx.ended:
        # A worker can yield before CombatEnd. Require an exact independent
        # title crop on each frame, never the fuzzy fallback used after CombatEnd.
        if title["text"] != ctx.stage or title["score"] < .95:
            return False
        crop = v.texts(cv2.resize(im[446:492, 74:336], None, fx=2, fy=2))
        return len(crop) == 1 and crop[0]["text"] == ctx.stage and crop[0]["score"] >= .95
    if title["text"] == ctx.stage and title["score"] >= .9:
        return True
    # guard1's recorded 咫尺天涯 frame misreads only the first glyph. Require
    # the exact known OCR error AND a separate high-confidence suffix crop.
    if ctx.stage == "咫尺天涯" and title["text"] == "哭尺天涯" and title["score"] >= .8:
        suffix = v.texts(cv2.resize(im[444:494, 110:235], None, fx=3, fy=3))
        return len(suffix) == 1 and suffix[0]["text"] == "尺天涯" and suffix[0]["score"] >= .97
    return False


def review_page(texts, ctx):
    """A result page is a reason to stop looking for the map, never a win or an input."""
    if not any(t["text"].lstrip("^") == "查看数据回溯" and t["score"] >= .85
               and 75 < t["x"] < 230 and 15 < t["y"] < 70 for t in texts):
        return False
    return bool(fixed_regions(texts, (
        ("TRAPPEDIN", (430, 119, 649, 170)), ("驻足在" + ctx.floor, (230, 196, 525, 264)),
    )) or fixed_regions(texts, (
        ("通过层数", (195, 155, 410, 226)), ("领袖战斗次数", (745, 225, 1050, 290)),
        ("获得物品数", (730, 155, 1040, 225)), ("挑战自然" + str(ctx.difficulty), (700, 350, 960, 425)),
    )))


def classify(v, im, ctx, saved_portal, reward_scene, floor_intro):
    if im.shape[:2] != (720, 1280):
        raise RuntimeError("重连画面尺寸变化")
    kind = dialog(v, im)
    if kind:
        return kind
    texts = v.texts(im)
    if not texts:
        return None
    if blocked_overlay(texts):
        raise RuntimeError("重连遇到暂停或兑换弹窗，保留现场")
    # Report only the category, never log OCR of account details.
    for label, words in (
            ("账号或验证提示", ("异地", "其他设备", "其它设备", "验证", "密码", "重新登录", "账号异常")),
            ("维护提示", ("维护",)),
            ("确认弹窗", ("是否", "源石兑换", "放弃探索")),
            ("未通过核验的网络提示", ("重新连接", "重试", "连接超时", "重新同步", "即将进行同步")),
            ("新局入口", ("开始探索",))):
        if any(w in t["text"] for t in texts for w in words):
            raise RuntimeError(f"重连遇到{label}，保留现场")
    if review_page(texts, ctx):
        return "review"
    if any(t["text"] == "成功通过" for t in texts):
        if not ctx.ended and ctx.battle_started and startup.classify(texts, startup.GAME)["state"] == "attention":
            raise RuntimeError("战斗结果页有额外提示，保留现场")
        return "victory" if victory(v, im, texts, ctx) else None
    if any(t["text"] == "继续探索" for t in texts):
        if not saved_portal(im):
            raise RuntimeError("重连后存档日期、楼层或难度不一致")
        return "saved"
    if home_regions(texts):
        return "home"
    if floor_intro(im):
        return "intro"
    scene = reward_scene(im)
    if scene:
        return scene
    page = startup.classify(texts, startup.GAME)
    if page["state"] == "attention":
        raise RuntimeError("重连遇到需人工处理的提示，保留现场")
    if page["state"] == "login_start":
        button = startup_controls.start_button(im, texts, v)
        if button:
            return ("login", button["text"], int(button["x"]), int(button["y"]))
    return None


def recover(d, guard, observe, navigate, persist, report, *, reconnect_once=None, timeout=180):
    """Only called with a stopped core and both locks held. Require fresh pairs."""
    deadline = time.monotonic() + timeout
    previous = None
    attempts = {}
    next_try = {}
    while time.monotonic() < deadline:
        guard()
        try:
            d.guard()
            im = d.shot()
        except DeviceUnavailableError as exc:
            # A failed tap may already have reached Android. Only reconnect
            # around read-only probes, never replay the failed input.
            if not reconnect_once or not transport_loss(d, exc):
                raise
            reconnect_once()
            previous = reconnect_once = None
            continue
        state = observe(im)
        if not state or state != previous:
            previous = state
            time.sleep(.5 if state else 1)
            continue
        guard()
        d.guard()
        if time.monotonic() >= deadline:
            break
        if state == "review":
            raise RuntimeError("连续两帧识别到银凇整局回顾，停止续接，未改写战绩")
        if state in ("map", "collected", "loot", "recruit"):
            return persist(state, im)
        kind = state[0] if isinstance(state, tuple) else state
        # Resource START and cached-account wake-up are consecutive pages.
        # Count by label rather than coordinates so jitter never grants a retry.
        step = state[:2] if kind == "login" else kind
        now = time.monotonic()
        if now < next_try.get(step, 0):
            time.sleep(.5)
            continue
        count = attempts.get(step, 0)
        if count >= {"offline": 3, "victory": 2}.get(kind, 1):
            if kind == "offline":
                raise WaitForHost("重复断网，等待网络恢复")
            raise RuntimeError("重复出现同一重连页面，保留现场")
        attempts[step] = count + 1
        if kind == "home":
            navigate(im)
        else:
            if kind == "victory":
                persist(kind, im)
            buttons = {"offline": (640, 491), "sync": (640, 491), "saved": (1136, 616),
                       "intro": (640, 580), "victory": (630, 630)}
            point = state[2:] if kind == "login" else buttons[kind]
            guard()
            d.tap(*point, .5)
        report(kind, count+1)
        next_try[step] = time.monotonic() + ((5, 15, 30)[count] if kind == "offline" else 3)
        # Only suppress repeats of the *same* action. Other transitions may
        # advance as soon as the new screen has been confirmed.
        previous = None
    if previous == "offline" or (attempts.get("offline") and previous is None):
        raise WaitForHost("等待网络恢复超时")
    raise RuntimeError("等待网络或原局恢复超时，保留现场")
