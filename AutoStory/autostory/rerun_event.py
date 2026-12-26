"""Unrealized Realities rerun. The archive and the live event use different zone IDs."""
from datetime import datetime
import re

from . import active_event as event
from .common import DATA, check_stop, log, read_json
from .campaign import stage_info
from .event_story import finish_story
from .navigation import detail_mode
from .startup import GAME, foreground

OPEN = datetime(2026, 12, 16, 4, tzinfo=event.CST)
CLOSE = datetime(2026, 12, 26, 4, tzinfo=event.CST)
STORIES = DATA/'events/act47sre_stories'


def require_open(instant=None):
    if not OPEN <= (instant or datetime.now(event.CST)) < CLOSE:
        raise RuntimeError('「未许之地·复刻」关卡未开放，已停止')


def controls(texts):
    return bool(tab_group(texts))


def tab_group(texts):
    # The selected tab expands. Verify both labels in the same layout.
    for group,left,right in [('UR',1000,1190),('UR-EX',939,1133)]:
        if (event.near(texts,'天空生活展会',left,680,26)
                and event.near(texts,'逃离哥伦比亚',right,680,26)):
            return group


def menu(texts):
    # OCR sometimes joins the round icon on the left to the EXPO caption.
    # Normalize just that reading before the uniqueness and position checks.
    texts = [dict(t, text='天空生活展会') if t['text'] in ('?天空生活展会','？天空生活展会')
             else t for t in texts]
    return all(event.near(texts, name, x, y) for name, x, y in [
        ('天空生活展会', 1115, 410), ('浮空舱检修单', 368, 578), ('未许之地', 632, 619)])


def terminal(texts):
    return bool(event.near(texts, '终端', 88, 671) and
                any('未许之地' in t['text'] and 160 < t['x'] < 411 and 305 < t['y'] < 400 for t in texts))


def zone(texts):
    if not controls(texts):
        return None
    groups = {'UR-EX' if t['text'].startswith('UR-EX-') else 'UR' for t in texts
              if 85 < t['y'] < 610 and re.fullmatch(r'UR-(?:EX-|ST-|TR-)?[1-8]', t['text'])}
    if len(groups) == 1 and tab_group(texts) in groups:
        return groups.pop()


def event_screen(device, vision):
    require_open()
    if foreground(device) != GAME:
        return False
    texts = vision.texts(device.shot())
    return bool(menu(texts) or terminal(texts) or zone(texts) or event.pending_formals(event.RERUN_ROUTE))


def enter_zone(nav, group):
    require_open()
    if group not in event.RERUN_ZONES:
        raise ValueError(group)

    def tap(x, y, delay):
        check_stop()
        require_open()
        if foreground(nav.d) != GAME:
            raise RuntimeError('游戏已不在前台')
        nav.d.tap(x, y, delay)

    _, texts = nav.observe()
    if detail_mode(texts):
        if not any(re.search(r'UR-(?:EX-|TR-)?[1-8]$', t['text']) for t in texts):
            raise RuntimeError('当前详情不属于未许之地')
        nav.close_detail()
        _, texts = nav.observe()
    if event.near(texts, '终端', 967, 160) and event.near(texts, '仓库', 1195, 620):
        tap(961, 161, 1.2)
        _, texts = nav.await_state(lambda im, ts: terminal(ts), '核对终端未许之地入口')
    if terminal(texts):
        tap(283, 393, 2)
        _, texts = nav.await_state(lambda im, ts: menu(ts), '未许之地活动主页')
    here = zone(texts)
    if not here and not menu(texts):
        _, texts = nav.await_state(lambda im, ts: menu(ts) or zone(ts),
                                   '重新确认活动分区标签与关卡编号', attempts=5)
        here = zone(texts)
    if here == group:
        return
    if menu(texts):
        if group == 'UR-EX' and any('后解锁' in t['text'] for t in texts):
            raise RuntimeError('逃离哥伦比亚尚未开放')
        x, y = (1115, 404) if group == 'UR' else (960, 550)
    elif here:
        x, y = (939 if group == 'UR' else 1190), 664
    else:
        raise RuntimeError('未确认未许之地入口或分区，不点击')
    tap(x, y, 1.7)
    nav.await_state(lambda im, ts: zone(ts) == group, '核对分区 '+group)


def prepare_proxy(nav, code, times):
    """仅在复刻开放期内，对准已三星的普通活动关卡并核对整批理智。"""
    from .common import assert_gui_idle
    require_open()
    if not re.fullmatch(r'UR-[1-8]', code) or type(times) is not int or not 1 <= times <= 99:
        raise ValueError('非普通活动战斗关卡或次数无效')
    info = stage_info(code, 'normal')
    cost = info.get('cost')
    if (info.get('zone_id') != event.RERUN_ZONES['UR'] or info.get('code') != code
            or not info.get('active_only') or type(cost) is not int or cost <= 0):
        raise RuntimeError('活动关卡目录异常')
    if event.pending_formals(event.RERUN_ROUTE):
        raise RuntimeError('活动有未核实的正式作战，先恢复结算')
    enter_zone(nav, 'UR')
    row = nav.find(code, max_swipes=12, mode='normal')
    if (not event.full_clear(row, code, 'normal') or row.get('displayed_cost') != cost
            or row.get('cost') != cost or '代理指挥' not in ''.join(row.get('texts', []))):
        raise RuntimeError(f'{code} 关卡、三星、代理指挥或消耗核对失败')
    sanity = row.get('sanity')
    if type(sanity) is not int or sanity < times * cost:
        raise RuntimeError(f'{code} 理智不足或无法确认，当前 {sanity}，需要 {times * cost}')
    check_stop()
    assert_gui_idle()
    require_open()
    if foreground(nav.d) != GAME:
        raise RuntimeError('游戏已不在前台')
    log(f'{code} 已核对三星和代理指挥，{sanity} 理智，计划消耗 {times * cost}')
    return {k: row[k] for k in ('code','mode','stars','sanity','displayed_cost')}


def affordable_raid(balance, normal, pending):
    """Only consider verified EX normals in this rerun, never another event's progress."""
    if type(balance) is not int or balance < 0:
        return None
    choices = []
    for i in pending:
        code = f'UR-EX-{i}'
        info = stage_info(code,'raid')
        cost = info.get('cost')
        if (event.full_clear(normal.get(code),code,'normal') and info.get('active_only')
                and info.get('group')=='UR-EX' and info.get('zone_id')==event.RERUN_ZONES['UR-EX']
                and type(cost) is int and 0 < cost <= balance):
            choices.append((cost,i))
    return min(choices)[1] if choices else None


def finish_remaining(nav, runner, shortage):
    # Normal EX prices are nondecreasing. If the next one is too expensive,
    # an earlier stage can still have an affordable, unlocked challenge.
    balance = shortage.balance
    if not re.fullmatch('UR-EX-[1-8]',shortage.code or ''):
        return str(shortage)
    blocked = set()
    if shortage.mode=='raid' and isinstance(shortage,event.NoSuitablePlan):
        blocked.add(int(shortage.code[-1]))
    elif shortage.mode!='normal':
        return str(shortage)
    normal = read_json(event.campaign_path('UR-EX','normal'),{}).get('results',{})
    moved = []
    for _ in range(8):
        pending = [i for i in event.remaining('UR-EX','raid') if i not in blocked]
        index = affordable_raid(balance,normal,pending)
        if index is None:
            break
        code = f'UR-EX-{index}'
        if code in moved:
            raise RuntimeError('突袭断点未更新，禁止重复开战')
        require_open()
        check_stop()
        log(f'{shortage}，改查已解锁的 {code} 突袭')
        # push obtains a fresh detail and checks the displayed price again
        # before rehearsal and before reserving the paid entry.
        try:
            event.push(nav,runner,'UR-EX','raid',index,index)
        except event.NoSuitablePlan as rejected:
            if (rejected.code,rejected.mode)!=(code,'raid'):
                raise
            blocked.add(index)
            balance = rejected.balance
            log(f'{code} 突袭没有适用作业，本轮不重复检索')
            continue
        except event.InsufficientSanity as new_shortage:
            return str(new_shortage)
        row = read_json(event.campaign_path('UR-EX','raid'),{}).get('results',{}).get(code)
        if not event.full_clear(row,code,'raid'):
            raise RuntimeError(f'{code} 突袭未取得满星详情')
        moved.append(code)
        balance = row.get('sanity')
    if not moved:
        return str(shortage)
    left = f'当前理智 {balance}' if type(balance) is int else '理智需重新读取'
    return f'{shortage}。已核实突袭 {"、".join(moved)}，{left}，下次从 {shortage.code} 继续'


def run_event(nav, runner):
    require_open()
    event.assert_execution_unlocked()
    event.verify_open_result(nav, runner, event.RERUN_ROUTE)
    try:
        pending = event.remaining('UR', 'normal')
        if 1 in pending:
            enter_zone(nav, 'UR')
            finish_story(nav, 'UR-ST-1', 'UR-1')
            event.push(nav, runner, 'UR', 'normal', 1, 1)
        if not read_json(STORIES/'UR-TR-1/result.json', {}).get('completed'):
            enter_zone(nav, 'UR')
            from .rerun_tutorial import play_tutorial
            play_tutorial(nav)
        for group, mode in event.RERUN_ROUTE:
            pending = event.remaining(group, mode)
            if pending:
                enter_zone(nav, group)
                event.push(nav, runner, group, mode, min(pending), 8)
            if event.remaining(group, mode):
                raise RuntimeError(f'{group} {mode} 尚有未满星关卡')
            if group == 'UR' and not read_json(STORIES/'UR-ST-3/result.json', {}).get('completed'):
                enter_zone(nav, group)
                finish_story(nav, 'UR-ST-3')
    except event.InsufficientSanity as exc:
        return dict(state='budget_exhausted', message=finish_remaining(nav,runner,exc))
    except event.NoSuitablePlan as exc:
        return dict(state='partial', message=finish_remaining(nav,runner,exc))
    return dict(state='done', message='未许之地普通、EX、突袭共 24 场和教学关已满星')
