"""Guarded entry to BlackFlow. Never use the user's pinned shortcut."""
from __future__ import annotations

import time

from .common import check_stop, log
from .home_observation import blocked_overlay, fixed_regions, home_regions, navigation_regions


def reader():
    from rapidocr_onnxruntime import RapidOCR
    from .vision import Vision
    return Vision(ocr=RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1))


def difficulty(vision, image):
    """Read the label and shield together, then read the shield in isolation."""
    import cv2
    if image.shape[:2] != (720, 1280):
        return None
    def zoom(crop):
        return vision.texts(cv2.resize(crop, None, fx=4, fy=4))
    pair = zoom(image[451:531, 1040:1234])
    if not fixed_regions(pair, (("保密等级", (255, 60, 735, 260)),)):
        return None
    shield = zoom(image[467:513, 1056:1099])
    if len(shield) != 1 or shield[0]["score"] < .95:
        return None
    number = shield[0]["text"]
    if (number.isascii() and number.isdigit() and len(number) <= 2
            and fixed_regions(pair, ((number, (45, 65, 251, 255)),))):
        return int(number)
    return None


def initial_tickets(vision, image):
    if image.shape[:2] != (720, 1280):
        return False
    texts = vision.texts(image)
    labels = (("初始招募", (570, 5, 785, 75)), ("重装招募券", (258, 293, 445, 360)),
              ("术师招募券", (545, 293, 735, 360)), ("狙击招募券", (834, 293, 1025, 360)))
    return bool(not blocked_overlay(texts) and fixed_regions(texts, labels) and all(
        vision.match(image, "BlackFlow@Roguelike@Recruit", (x-115, 465, 230, 110), .92)
        for x in (351, 640, 929)))


def opening_action(vision, image, roles):
    """Only the special inhibitor overlay or an unselected named card."""
    if image.shape[:2] != (720, 1280):
        return None
    texts = vision.texts(image)
    if blocked_overlay(texts) or not fixed_regions(texts, (("选择招募组合", (535, 5, 815, 78)),)):
        return None
    if fixed_regions(texts, (("特殊抑制器", (545, 240, 705, 300)),
                             ("目标生命上限+2，回复2目标生命", (545, 296, 865, 345)))):
        import cv2
        cross = cv2.cvtColor(image[532:568, 628:664], cv2.COLOR_BGR2GRAY)
        if all((line > 115).sum() >= 24 for line in (cross.diagonal(), cross[:, ::-1].diagonal())):
            return (646, 550)
        return None
    hits = [t for t in texts if t["text"] == roles and t["score"] >= .95
            and 140 < t["x"] < 1140 and 458 < t["y"] < 481]
    if len(hits) == 1 and not any("你确定" in t["text"] for t in texts):
        return (round(hits[0]["x"]), 365)
    return None


def selected_roles(vision, image, roles):
    """Find the confirmation on the selected card, not an adjacent unselected role."""
    if image.shape[:2] != (720, 1280):
        return None
    texts = vision.texts(image)
    if blocked_overlay(texts) or not fixed_regions(texts, (("选择招募组合", (535, 5, 815, 78)),)):
        return None
    hits = [t for t in texts if t["text"].replace(" ", "") == roles and t["score"] >= .92
            and 140 < t["x"] < 1140 and 375 < t["y"] < 455]
    if len(hits) != 1:
        return None
    x = round(hits[0]["x"])
    prompts = [t for t in texts if t["text"].strip("？? ") == "你确定要这么做"
               and t["score"] >= .90 and abs(t["x"] - x) <= 26 and 517 < t["y"] < 564]
    if len(prompts) != 1:
        return None
    roi = [x - 126, 492, 252, 171]
    hit = vision.match(image, "BlackFlow@Roguelike@LastRewardConfirm", tuple(roi), .92)
    if hit and abs(hit["x"] - x) <= 25 and 550 < hit["y"] < 610:
        return roi
    return None


def idle_map(vision, image, title):
    if (not title or image.shape[:2] != (720, 1280)
            or not vision.match(image, "BlackFlow@Roguelike@MapZoomIn", (24, 468, 62, 153), .90)):
        return False
    texts = vision.texts(image)
    return not blocked_overlay(texts) and bool(fixed_regions(texts, (
        (title, (510, 0, 790, 55)), ("行动力", (1080, 54, 1240, 125)),
        ("零件箱", (685, 624, 820, 703)), ("编队", (1040, 650, 1170, 719)))))


def step(vision, image):
    if image.shape[:2] != (720, 1280):
        return None
    texts = vision.texts(image)
    if blocked_overlay(texts):
        return None
    if home_regions(texts) and fixed_regions(texts, (("终端", (875, 95, 1055, 230)),)):
        return 1, 966, 160
    if navigation_regions(texts)[0] == "terminal":
        tab = vision.match(image, "Roguelike@IntegratedStrategies", (760, 606, 270, 114), .90)
        if tab:
            return 2, round(tab["x"]), round(tab["y"])
    if fixed_regions(texts, (("集成战略", (100, 450, 345, 545)),
                             ("查看全部主题", (405, 460, 635, 550)),
                             ("长期探索", (720, 620, 945, 714)))):
        titles = [t for t in texts if t["text"].replace(" ", "").endswith("黑流树海")
                  and t["score"] >= .90 and 90 < t["x"] < 485 and 160 < t["y"] < 330]
        if len(titles) == 1:
            return 3, round(titles[0]["x"]), round(titles[0]["y"])
    return None


def enter(device, vision, is_portal, in_game, *, navigate=True):
    def shot():
        check_stop()
        if not in_game():
            raise RuntimeError("游戏不在前台，停止导航")
        return device.shot()

    last = 0
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        image = shot()
        if is_portal(image):
            return image
        if not navigate:
            break
        action = step(vision, image)
        if action and (not last or action[0] == last + 1):
            if step(vision, shot()) != action or not in_game():
                raise RuntimeError("入口画面发生变化，停止导航")
            last, x, y = action
            check_stop()
            log("黑流树海 · 进入" + ("终端", "集成战略", "黑流树海")[last-1])
            device.tap(x, y, 1.5)
            deadline = time.monotonic() + 12
        elif not last:
            break
        else:
            time.sleep(.45)
    raise RuntimeError("未确认黑流树海开始探索页，保留当前画面和已有探索")


def reward_badge(image):
    """Green notification in the top-right corner of the BlackFlow level control."""
    import cv2
    if image.shape[:2] != (720, 1280):
        return False
    hsv = cv2.cvtColor(image[15:54, 1185:1224], cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (30, 95, 170), (49, 255, 255))
    return cv2.countNonZero(mask[14:25, 14:25]) >= 60


def reward_page(vision, image):
    texts = vision.texts(image)
    if blocked_overlay(texts):
        return None
    if (fixed_regions(texts, (("获得物资", (530, 100, 750, 210)),))
            and vision.match(image, "ItemObtainedIcon", (464, 0, 378, 246), .93)):
        return "received"
    if not fixed_regions(texts, (("如何提升等级", (1070, 5, 1260, 80)),
                                 ("距离解码进展", (865, 49, 1065, 115)))):
        return None
    if fixed_regions(texts, (("一键领取", (1040, 595, 1260, 707)),)):
        return "claim"
    if any("领取" in t["text"] and "已领取" not in t["text"] for t in texts):
        return None
    return "track"


def collect(device, vision, is_portal, in_game):
    """Only claim free level rewards. No exploration or purchase controls."""
    def observe():
        check_stop()
        if not in_game():
            raise RuntimeError("游戏不在前台，停止领取")
        image = device.shot()
        if is_portal(image):
            return "badge" if reward_badge(image) else "portal"
        return reward_page(vision, image)

    def tap(expected, x, y):
        if observe() != expected or not in_game():
            raise RuntimeError("奖励画面发生变化，保留现场")
        check_stop()
        device.tap(x, y, 1.7)

    if observe() != "badge":
        return False
    tap("badge", 1120, 48)
    page = observe()
    if page == "claim":
        tap("claim", 1160, 650)
        tap("received", 640, 639)
    elif page != "track":
        raise RuntimeError("未识别到黑流树海等级奖励页，保留现场")
    tap("track", 46, 38)
    if observe() != "portal":
        raise RuntimeError("未能确认领取后返回开始探索页，保留现场")
    if page == "claim":
        log("黑流树海 · 已领取等级奖励并返回入口")
    return page == "claim"
