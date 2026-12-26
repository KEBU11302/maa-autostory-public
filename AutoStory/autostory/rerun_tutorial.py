"""Zero-sanity fixed formation for UR-TR-1."""
import time
import re
import cv2
from .active_event import full_clear, near
from .campaign import stage_info
from .common import check_stop, log, now, write_json
from .event_tutorial import guard, has_dialogue
from .navigation import header_matches
from .rerun_event import STORIES, require_open, controls

CODE = 'UR-TR-1'


def tutorial_detail(labels):
    return (near(labels, '开始行动', 1178, 658) and near(labels, '高空适应症', 904, 130)
            and near(labels, '0', 1217, 688, 20)
            and header_matches([t for t in labels if 775 < t['x'] < 1050 and 65 < t['y'] < 113], CODE))


def save_result(nav, base, row):
    if not full_clear(row, CODE, 'normal'):
        raise RuntimeError('教学关未确认三星')
    write_json(STORIES/CODE/'result.json',dict(completed=True,at=now(),code=CODE,
                                              detail=row,evidence=str(base)))
    nav.close_detail()
    log('UR-TR-1 已核实三星')


def play_tutorial(nav):
    require_open()
    info = stage_info(CODE)
    if (info.get('stage_id') != 'act47side_tr01' or info['cost'] != 0 or not info['predefined']
            or info.get('zone_id') != 'act47sre_zone1'):
        raise RuntimeError('未确认教学关或固定编队与零理智条件')
    guard(nav)
    row = nav.find(CODE, max_swipes=6)
    base = STORIES/CODE/str(time.time_ns())
    if full_clear(row, CODE, 'normal'):
        save_result(nav, base, row)
        return
    _, labels = nav.observe()
    write_json(base/'detail.json',labels)
    if (row.get('cost') != 0 or row.get('state') not in ('partial','uncleared')
            or not tutorial_detail(labels)):
        raise RuntimeError('教学关的编号、理智或初始状态未确认')
    guard(nav)
    nav.d.tap(1178, 658, 1.7)
    _, squad = nav.await_state(lambda im, ts: fixed_squad(ts), '高空适应症固定编队')
    write_json(base/'fixed.json', squad)
    guard(nav)
    nav.d.tap(1104, 521, 3)
    log('UR-TR-1 固定编队已确认，自动处理浮空教学')
    finish_battle(nav, base)


def fixed_squad(labels):
    return (all(near(labels, name, x, y) for name, x, y in [
        ('本次行动配置不可更改', 630, 692), ('末药', 209, 339), ('坚雷', 364, 338),
        ('蚀清', 210, 628), ('开始', 1105, 496), ('行动', 1104, 546)]))


def counter(labels):
    values = [int(m[1]) for t in labels if 521<t['x']<638 and 5<t['y']<62
              and (m := re.fullmatch(r'([0-5])/0?5',t['text'].replace(' ','')))]
    return values[0] if len(values)==1 else None


def ready_cards(frame):
    if frame.shape != (720,1280,3):
        return False
    # The first slot has Myrrh's red hair. The portrait textures in the
    # other two slots distinguish available cards from the blank HUD.
    b,g,r = cv2.split(frame[630:712,930:1038].astype('int16'))
    return (bool((r>g+60).mean()>.29) and
            all(frame[625:709,x:x+78].std()>48 for x in (950,1070,1190)))


def leave_victory(nav, base):
    # The first input can reveal the drops instead of closing the result.
    taps = 0
    for _ in range(14):
        guard(nav)
        frame = nav.d.shot()
        labels = nav.v.texts(frame)
        if controls(labels):
            save_result(nav,base,nav.find(CODE,max_swipes=4))
            return
        if (taps < 3 and header_matches(labels,CODE)
                and nav.v.match(frame,'StageDrops-Stars-3',(30,240,310,160),.88)):
            cv2.imencode('.png',frame)[1].tofile(str(base/f'victory-{taps}.png'))
            guard(nav)
            nav.d.tap(1255,180,2.1)
            taps+=1
        else:
            time.sleep(.65)
    raise RuntimeError('教学结算未返回天空生活展会')


def finish_battle(nav, base):
    deployed = False
    clicks = 0
    previous = None
    for index in range(220):
        check_stop()
        frame = nav.d.shot()
        ts = nav.v.texts(frame)
        count = counter(ts)
        dialogue = has_dialogue(ts)
        cards = ready_cards(frame)
        state = (count,dialogue,cards)
        if previous != state or dialogue or index%12==0:
            cv2.imencode('.png',frame)[1].tofile(str(base/f'{index:03}.png'))
            write_json(base/f'{index:03}.json',dict(at=now(),state=state,texts=ts))
            previous = state
        if header_matches(ts,CODE):
            if nav.v.match(frame,'StageDrops-Stars-3',(30,240,310,160),.88):
                leave_victory(nav,base)
                return
            if nav.v.match(frame,'StageDrops-Stars-2',(30,240,310,160),.93):
                raise RuntimeError('高空适应症未满星，保留现场')
        if not deployed and count in (0,1,2) and dialogue and clicks<42:
            guard(nav)
            nav.d.tap(650,535,.75)
            clicks+=1
        elif not deployed and count in (1,2) and cards:
            guard(nav)
            # Corroserum attacks in a line. Use the lower lane, not the
            # connecting tile above it where the targets never pass.
            time.sleep(.8)
            for x,y in [(489,413),(471,410),(501,404)]:
                guard(nav)
                nav.d.swipe(1215,662,x,y,duration=305)
                facing=nav.d.shot(base/f'face-{x}-{y}.png')
                words={t['text'] for t in nav.v.texts(facing)}
                if not any('蚀清' in word for word in words):
                    if ready_cards(facing) and '1X' in words:
                        continue
                    raise RuntimeError('未确认蚀清选中或朝向，保留教学画面')
                guard(nav)
                nav.d.swipe(x,y,x+172,y,duration=270)
                after=nav.d.shot(base/'deploy.png')
                if ready_cards(after):
                    raise RuntimeError('部署后干员卡仍在，保留教学画面')
                log('UR-TR-1 已部署蚀清')
                guard(nav)
                nav.d.swipe(1097,663,521,311,duration=330)
                support=nav.d.shot(base/'support.png')
                if any('末药' in t['text'] and t['x']<120 for t in nav.v.texts(support)):
                    guard(nav)
                    nav.d.swipe(521,311,698,311,duration=240)
                    nav.d.shot(base/'healing.png')
                    log('UR-TR-1 已尝试部署末药，等待结算')
                deployed = True
                break
            if not deployed:
                raise RuntimeError('教学无法确定部署格，已停止')
        else:
            time.sleep(.5)
    raise RuntimeError('UR-TR-1 未确认三星，保留当前画面')
