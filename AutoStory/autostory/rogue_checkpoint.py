"""Evidence required to continue a standard theme directly on its current map."""
from __future__ import annotations

from .common import read_json
from .home_observation import blocked_overlay
from .rogue_evidence import key

TERMINAL = {"GamePass", "RoguelikeSettlement", "MissionFailedFlag", "MissionFailedFlag2",
            "Abandon", "AbandonConfirm", "ExitThenAbandon"}


def bound(events, theme, resumed):
    chain = [e for e in events if e.get("taskchain") == "Roguelike"]
    ids = [e.get("taskid") for e in chain if e.get("msg") == 10001]
    begins = [e.get("first") for e in chain if key(e) == "Begin"]
    return (len(ids) == 1 and type(ids[0]) is int and ids[0] > 0
            and all(e.get("taskid") == ids[0] for e in chain)
            and not any(e.get("msg") in (0, 1) for e in events)
            and begins == [[theme + "@Roguelike@Begin"]]
            and sum(key(e) == "StartExplore" for e in chain) == int(not resumed))


def titles(maa, theme):
    cfg = read_json(maa / "resource/tasks/Roguelike" / (theme + ".json"))
    return cfg[theme + "@Roguelike@NextLevel"]["text"]


def floor_after(events, theme, allowed, previous=""):
    if not bound(events, theme, bool(previous)) or any(key(e) in TERMINAL for e in events):
        return None
    # A second recovery of the exact same map without progress would loop forever.
    floor, advanced = previous, False
    for event in events:
        if key(event) == "NextLevel":
            floor = event.get("details", {}).get("result", {}).get("text")
        elif key(event) == "StageInfo":
            advanced = True
    if floor in allowed and (not previous or previous != floor or advanced):
        return floor
    return None


def on_map(v, im, theme, floor, allowed):
    if not floor or floor not in allowed or im.shape[:2] != (720, 1280):
        return False
    rows = v.texts(im)
    if blocked_overlay(rows) or any(w in t["text"] for t in rows for w in
            ("放弃", "是否", "结束探索", "开始探索", "继续探索", "选择分队",
             "初始招募", "验证", "重试", "重新连接", "返回首页", "确定")):
        return False
    labels = [t["text"] for t in rows if t.get("score", 0) >= .90]
    if [label for label in labels if label in allowed] != [floor] or "编队" not in labels:
        return False
    prefix = theme + "@Roguelike@"
    # Intro cards also show a floor name. Require a theme-specific map node.
    roi = (90, 85, 1170, 525)
    if any(v.match(im, prefix + name, roi, .94) for name in
           ("StageCombatOps", "StageEncounter", "StageEmergencyOps", "StageBoons")):
        return True
    # Mizuki's trader also matches Phantom at 0.9402. Check the competing
    # template in the same spot, even when the floor OCR appears confident.
    trader = v.match(im, prefix + "StageTrader", roi, .96)
    if not trader:
        return False
    if theme in ("Phantom", "Mizuki"):
        other = "Phantom" if theme == "Mizuki" else "Mizuki"
        x, y = int(trader["x"]), int(trader["y"])
        rival = v.match(im, other+"@Roguelike@StageTrader", (x-85, y-40, 170, 80), .90)
        if rival and trader["score"] - rival["score"] < .03:
            return False
    return True


def observe(v, im, theme, floor, allowed):
    from . import sami_network as network
    modal = network.dialog(v, im)
    if modal:
        return modal
    if on_map(v, im, theme, floor, allowed):
        return "map"
    if any(word in t["text"] for t in v.texts(im) for word in
           ("开始探索", "继续探索", "放弃", "终端", "验证", "登录", "维护", "是否", "账号")):
        raise RuntimeError("未确认同主题原局地图，保留现场")
    return None
