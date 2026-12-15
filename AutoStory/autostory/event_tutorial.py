"""Fixed squad, zero-sanity DS-TR-1 tutorial. All coordinates are 1280x720."""
import re
import time

from .campaign import stage_info
from .common import DATA, check_stop, log, now, write_json
from .navigation import header_matches
from .startup import GAME, foreground
from .active_event import full_clear, near, require_open

CODE = 'DS-TR-1'
CARDS = (('米格鲁', 1097, 748, 390, 0, -153),
         ('爱丽丝', 1218, 850, 377, -165, 0),
         ('杜宾', 1218, 744, 478, 0, -155))


def fixed_squad(labels):
    words = {t['text'] for t in labels}
    return ({'本次行动配置不可更改', '米格鲁', '爱丽丝', '杜宾'} <= words
            and near(labels, '开始', 1104, 496) and near(labels, '行动', 1104, 546))


def tutorial_detail(labels):
    return (near(labels, '开始行动', 1178, 658) and near(labels, '幻想集', 903, 130)
            and near(labels, '0', 1217, 688, 20)
            and header_matches([t for t in labels if 775 < t['x'] < 1050 and 65 < t['y'] < 113], CODE))


def battle_state(labels):
    header = ''.join(t['text'] for t in labels if t['y'] < 70 and 420 < t['x'] < 780)
    counter = re.search(r'([0-6])/0?6', header.replace(' ', ''))
    if not counter:
        return None
    return int(counter.group(1))


def has_dialogue(labels):
    # Battle cards and operator skill descriptions must never act as dialogue.
    # This tutorial shows the speaker as an avatar and an audio filename.
    # Text lies in a dark band well above the deployment bar.
    return any(234 < t['x'] < 1010 and 506 < t['y'] < 568
               and '剩余可放置' not in t['text']
               and len(re.findall('[\u4e00-\u9fff]',t['text'])) >= 2 for t in labels)


def cards_visible(labels):
    xs = [t['x'] for t in labels if 905 < t['x'] < 1279 and 550 < t['y'] < 655
          and re.fullmatch(r'\D?(?:15|18|24)\D?', t['text'])]
    return len(xs) >= 2 and max(xs)-min(xs) > 80


def guard(nav):
    check_stop()
    if foreground(nav.d) != GAME:
        raise RuntimeError('已离开游戏，停止教学操作')


def deploy(nav, base):
    guard(nav)
    for i, (name, x, tx, ty, dx, dy) in enumerate(CARDS):
        guard(nav)
        nav.d.swipe(x, 662, tx, ty, duration=390)
        nav.d.swipe(tx, ty, tx+dx, ty+dy, duration=235)
        nav.d.shot(base/f'deploy-{i}.png')
        log(f'{CODE} 教学编队已尝试部署{name}')


def play_tutorial(nav):
    require_open()
    info = stage_info(CODE)
    if info.get('stage_id') != 'act56side_tr01' or info['cost'] != 0 or not info['predefined']:
        raise RuntimeError('未确认固定编队及零理智条件')
    guard(nav)
    row = nav.find(CODE, max_swipes=9)
    root = DATA/'events/act56side_stories'/CODE
    base = root/str(time.time_ns())
    if not full_clear(row, CODE, 'normal'):
        _, labels = nav.observe()
        if row.get('cost') != 0 or row.get('state') not in ('partial','uncleared') or not tutorial_detail(labels):
            raise RuntimeError('教学关的编号、理智或初始状态未确认')
        guard(nav)
        nav.d.tap(1178, 658, 1.5)
        nav.await_state(lambda im, ts: fixed_squad(ts), 'DS-TR-1 固定编队')
        guard(nav)
        nav.d.tap(1104, 521, 2)
        log('DS-TR-1 开始零理智教学，等待战斗与对话')
        finish_battle(nav, base)
        return
    save_result(nav, root, base, row)


def finish_battle(nav, base):
    deployed = False
    last = None
    clicks = 0
    deadline = time.monotonic() + 300
    idx = 0
    while time.monotonic() < deadline:
        check_stop()
        idx += 1
        frame = nav.d.shot()
        ts = nav.v.texts(frame)
        count = battle_state(ts)
        dialogue = has_dialogue(ts)
        cards = cards_visible(ts)
        words = ' '.join(t['text'] for t in ts)
        victory = header_matches(ts, CODE) and nav.v.match(frame, 'StageDrops-Stars-3', (30,240,310,160), .88)
        state = (count, dialogue, cards, bool(victory))
        if state != last or idx % 8 == 1 or dialogue:
            import cv2
            base.mkdir(exist_ok=True,parents=True)
            cv2.imencode('.png',frame)[1].tofile(str(base/f'{idx:03}.png'))
            write_json(base/f'{idx:03}.json',dict(at=now(),texts=ts,state=state))
            last = state
        if victory:
            guard(nav)
            nav.d.tap(1255, 180, 1.5)
            break
        if '任务失败' in words or '行动失败' in words or (header_matches(ts,CODE)
                and nav.v.match(frame,'StageDrops-Stars-2',(30,240,310,160),.93)):
            raise RuntimeError('教学未满星，保留画面以核对站位')
        if dialogue and count in (0,1,2) and not deployed and clicks < 55:
            guard(nav)
            nav.d.tap(642, 537, .55)
            clicks += 1
        elif not deployed and count is not None and count >= 2 and cards:
            deploy(nav, base)
            deployed = True
        else:
            time.sleep(.48)
    else:
        raise RuntimeError('教学未出现三星结算，保留画面')
    leave_tutorial(nav, base)


def leave_tutorial(nav, base):
    from .event_story import map_controls
    from .navigation import is_settlement
    for _ in range(10):
        frame, ts = nav.observe()
        if map_controls(ts):
            break
        if (is_settlement(ts) and header_matches(ts, CODE) and
                nav.v.match(frame, 'StageDrops-Stars-3', (30,240,310,160), .88)):
            guard(nav)
            nav.d.tap(1255, 180, 1.6)
        else:
            time.sleep(.8)
    else:
        raise RuntimeError('教学关结算后未确认回到活动地图')
    row = nav.find(CODE, max_swipes=3)
    if not full_clear(row, CODE, 'normal'):
        raise RuntimeError('教学结算后未读到三星关卡详情')
    save_result(nav, base.parent, base, row)


def save_result(nav, root, base, row):
    write_json(root/'result.json',dict(completed=True, at=now(), code=CODE, detail=row, evidence=str(base)))
    nav.close_detail()
    log('DS-TR-1 已核实三星')
