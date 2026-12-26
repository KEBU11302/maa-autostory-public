"""Account-bound progress for the installed act56side campaign.

Only the live Chinese banner and the two zone selectors can initiate navigation.
Normal chapters and their checkpoints are never used to resume this campaign.
"""
from datetime import datetime, timedelta, timezone
import os
import re

from .campaign import catalogue, stage_info, execution_blockers
from .common import DATA, check_stop, log, now, read_json, write_json
from .controller import assert_execution_unlocked
from .event_story import finish_story, map_controls
from .navigation import detail_mode
from .run_ledger import validate_stages
from .startup import GAME, foreground

ROUTE = (('DS', 'normal'), ('DS-EX', 'normal'), ('DS-EX', 'raid'))
ZONES = {'DS': 'act56side_zone1', 'DS-EX': 'act56side_zone2'}
RERUN_ZONES = {'UR': 'act47sre_zone1', 'UR-EX': 'act47sre_zone2'}
RERUN_ROUTE = (('UR', 'normal'), ('UR-EX', 'normal'), ('UR-EX', 'raid'))
CST = timezone(timedelta(hours=8))
OPEN = datetime(2026, 12, 2, 7, tzinfo=CST)
CLOSE = datetime(2026, 12, 16, 4, tzinfo=CST)


def require_open(instant=None):
    if not OPEN <= (instant or datetime.now(CST)) < CLOSE:
        raise RuntimeError('「星星不愿入睡」关卡未开放，已停止，不使用同名旧关卡')


def near(texts, label, x, y, radius=45):
    matches = [t for t in texts if t['text'] == label
               and abs(t['x']-x) <= radius and abs(t['y']-y) <= radius]
    return matches[0] if len(matches) == 1 else None


def event_menu(texts):
    return bool(near(texts, '美梦时间', 1056, 651) and near(texts, '嬉闹惊梦', 1201, 562)
                and near(texts, '小仙女的赠礼', 546, 660))


def banner(texts):
    if not (near(texts, '终端', 967, 161) and near(texts, '仓库', 1195, 621)):
        return None
    return next((t for t in texts if re.fullmatch('星星不[愿恩][入人]睡', t['text'])
                 and 1070 < t['x'] < 1225 and 186 < t['y'] < 249), None)


def current_zone(texts):
    if not map_controls(texts):
        return None
    zones = set()
    for t in texts:
        if 85 < t['y'] < 610 and re.fullmatch(r'DS-(?:EX-|TR-|ST-)?[1-8]', t['text']):
            zones.add('DS-EX' if t['text'].startswith('DS-EX-') else 'DS')
    return zones.pop() if len(zones) == 1 else None


def event_screen(device, vision):
    """Recognize event screens which generic startup mistakes for settlement."""
    require_open()
    if foreground(device) != GAME:
        return False
    texts = vision.texts(device.shot())
    return bool(event_menu(texts) or current_zone(texts) or pending_formals())


def enter_zone(nav, group):
    require_open()
    if group not in ZONES:
        raise ValueError(group)
    check_stop()
    if foreground(nav.d) != GAME:
        raise RuntimeError('游戏已不在前台')
    _, texts = nav.observe()
    if detail_mode(texts):
        if not any(re.search(r'DS-(?:EX-|TR-)?[1-8]$', t['text']) for t in texts):
            raise RuntimeError('当前关卡不属于本次活动')
        nav.close_detail()
        _, texts = nav.observe()
    if banner(texts):
        nav.d.tap(1157, 184, 1.5)
        _, texts = nav.await_state(lambda im, ts: event_menu(ts), '进入星星不愿入睡')
    zone = current_zone(texts)
    if zone == group:
        return
    if event_menu(texts):
        if group == 'DS-EX' and any('后解锁' in t['text'] for t in texts):
            raise RuntimeError('嬉闹惊梦尚未解锁')
        x, y = (1056, 651) if group == 'DS' else (1201, 562)
    elif zone:
        x, y = (955, 688) if group == 'DS' else (1120, 688)
    else:
        raise RuntimeError('未核对到本期活动，请从游戏首页或活动地图启动')
    check_stop()
    if foreground(nav.d) != GAME:
        raise RuntimeError('前台已切换，未进入分区')
    nav.d.tap(x, y, 1.5)
    nav.await_state(lambda im, ts: current_zone(ts) == group, '进入活动分区 '+group)


def campaign_path(group, mode):
    if (group, mode) in RERUN_ROUTE:
        return DATA/'events'/RERUN_ZONES[group]/mode/'run.json'
    if (group, mode) not in ROUTE:
        raise ValueError('活动分区或难度错误')
    return DATA/'events'/ZONES[group]/mode/'run.json'


def full_clear(row, code, mode):
    return (isinstance(row, dict) and row.get('code') == code and row.get('mode') == mode
            and row.get('state') == 'cleared' and row.get('stars') == (4 if mode == 'raid' else 3))


def remaining(group, mode):
    state = read_json(campaign_path(group, mode), {})
    codes = catalogue()['profiles'][group]['codes']
    return [i for i, code in enumerate(codes, 1)
            if not full_clear(state.get('results', {}).get(code), code, mode)]


def read_sanity(texts):
    values = [int(m.group(1)) for t in texts if (m := re.fullmatch(r'(\d{1,4})/\d{1,3}', t))]
    return values[0] if len(values) == 1 else None


def raid_priority(code):
    """Prefer the same stage's proven roster, still repeat the raid rehearsal."""
    from .controller import pending_priority as candidate_priority
    normal = read_json(campaign_path(code.rsplit('-',1)[0],'normal'),{})
    row = normal.get('results',{}).get(code)
    if not full_clear(row,code,'normal'):
        return candidate_priority
    history = normal.get('budget',{}).get('stages',{}).get(code+':normal',{}).get('attempts',[])
    passed = {a['job_id'] for a in history if a['phase']=='verified' and a.get('result')=='three_star'}
    failed = {a['job_id'] for a in history if a['phase']=='practice_failed'}
    def rank(candidate):
        job = candidate['id']
        return (0 if job in passed else 2 if job in failed else 1, candidate_priority(candidate))
    return rank


class EventDeferred(RuntimeError):
    def __init__(self, message, *, balance=None, code=None, mode=None):
        super().__init__(message)
        self.balance, self.code, self.mode = balance, code, mode


class InsufficientSanity(EventDeferred):
    pass


class NoSuitablePlan(EventDeferred):
    pass


def exhausted_safely(results,ledger,code,mode):
    """A targeted search ended before any paid attempt. Never infer this from text."""
    if not results or not isinstance(results[-1],dict):
        return False
    last=results[-1]
    if (last.get('result')!='skipped' or last.get('skip_kind')!='no_candidates'
            or (last.get('code'),last.get('mode'))!=(code,mode)):
        return False
    attempts=ledger.get('stages',{}).get(code+':'+mode,{}).get('attempts',[])
    return all(a.get('phase')=='practice_failed' and a.get('recovered') is True
               and 'sanity_reserved' not in a for a in attempts)


def requirements(doc):
    operators = list(doc.get('opers', []))
    for group in doc.get('groups', []):
        if len(group['opers']) == 1:
            operators.extend(group['opers'])
    for op in operators:
        skill = op.get('skill')
        level = op.get('requirements', {}).get('skill_level')
        if type(skill) is int and 1 <= skill <= 3 and type(level) is int and 1 <= level <= 10:
            yield op['name'], skill, level


class RejectedSkills:
    """Keep direct MaaCore rejections for one roster snapshot and workflow."""
    def __init__(self, box, path=None):
        from .attempts import roster_fingerprint
        self.path = path or DATA/'events/act56side_stories/rejected-skills.json'
        self.identity = [roster_fingerprint(box), box.get('syncTime')]
        data = read_json(self.path, {})
        self.rows = data['rows'] if data.get('identity') == self.identity else []

    def remember(self, doc, exc):
        if (getattr(exc,'failure_kind',None) != 'formation_rejected'
                or getattr(exc,'game_result',None) != 'not_started'
                or not getattr(exc,'recovered',False)):
            return
        from pathlib import Path
        proof = read_json(Path(exc.evidence)/'before.json', {})
        rejected = proof.get('proof',{}).get('rejected',{}).get('details',{}).get('opers',{})
        unavailable = {op.get('name') for ops in rejected.values() for op in ops if op.get('reason') == 'Unavailable'}
        missing = {e['details'].get('oper_name') for e in proof.get('events',[])
                   if e.get('what') == 'BattleFormationOperUnavailable'
                   and e.get('details',{}).get('requirement_type') == 'skill_level'}
        for name, skill, level in requirements(doc):
            if name in missing & unavailable:
                self.rows.append(dict(name=name, skill=skill, level=level, evidence=str(exc.evidence)))
        write_json(self.path, dict(identity=self.identity, rows=self.rows))

    def reason(self, doc):
        for name, skill, level in requirements(doc):
            if any(r['name'] == name and r['skill'] == skill and r['level'] <= level for r in self.rows):
                return f'{name} 的 {skill} 技能要求等级 {level}，当前快照已确认不满足'

    def allowed_groups(self, doc):
        """Keep slots and requirements intact. Only prune proven skill conflicts."""
        if not self.rows or not doc.get('groups'):
            return doc
        groups = []
        changed = False
        for group in doc['groups']:
            choices = [op for op in group['opers'] if not self.reason({'opers':[op]})]
            changed |= len(choices) != len(group['opers'])
            groups.append(dict(group, opers=choices))
        # An empty group still occupies its slot and match_job rejects it.
        return dict(doc, groups=groups) if changed else doc


def carry_completed_losses(state, costs):
    """Separate settled retries on already cleared maps from first-clear slots.

    A paid loss still stops its run. On a later push a loss followed by a
    verified clear must not consume another map's single first-clear slot.
    Keep all attempt records and never release an unverified reservation.
    """
    ledger, mode = state['budget'], state['mode']
    archived = ledger.get('settled_retries', {})
    if not isinstance(archived,dict):
        raise RuntimeError('活动重试记录格式错误')
    slots = {}
    for code, cost in costs.items():
        if not full_clear(state.get('results',{}).get(code),code,mode):
            continue
        key = f'{code}:{mode}'
        attempts = ledger.get('stages',{}).get(key,{}).get('attempts',[])
        cleared = [j for j,a in enumerate(attempts)
                   if a.get('phase')=='verified' and a.get('sanity_reserved')==cost
                   and a.get('result')==('four_star' if mode=='raid' else 'three_star')]
        if len(cleared)!=1:
            continue
        expected = 'BattleStartRaid' if mode=='raid' else 'BattleStartNormal'
        for j,a in enumerate(attempts[:cleared[0]]):
            event = a.get('start_event',{})
            if (a.get('phase')!='formal_failed' or a.get('sanity_reserved')!=cost
                    or 'sanity_released' in a or a.get('game_result')=='not_started'
                    or not a.get('evidence') or a.get('start_task')!=expected
                    or event.get('msg')!=20002 or event.get('details',{}).get('task')!=expected):
                continue
            slots[f'{key}:{j}'] = cost
    if any(slots.get(k)!=v for k,v in archived.items()):
        raise RuntimeError('活动重试记录与历史不一致')
    new = {k:v for k,v in slots.items() if k not in archived}
    if not new:
        return
    count = ledger['count']-len(new)
    sanity = ledger['sanity']+sum(new.values())
    done = [c for c in costs if full_clear(state['results'].get(c),c,mode)]
    if count<len(done) or sanity>sum(v for c,v in costs.items() if c not in done):
        raise RuntimeError('活动累计消耗与已通关记录不符')
    ledger.update(count=count,sanity=sanity,settled_retries=slots)
    log(f'已通关关卡的 {len(new)} 次历史失败单独记账，后续首通预算 {sanity} 理智')


def push(nav, runner, group, mode, first, last):
    rerun = group in RERUN_ZONES
    if rerun:
        from .rerun_event import require_open as check_window
    else:
        check_window = require_open
    check_window()
    state_file = campaign_path(group, mode)
    profile = catalogue()['profiles'][group]
    codes = profile['codes']
    if not profile.get('active_only') or not 1 <= first <= last <= len(codes):
        raise ValueError('关卡序号超出本期活动范围')
    costs = {c: stage_info(c, mode)['cost'] for c in codes}
    budget = sum(costs.values())
    if not all(type(n) is int and n > 0 for n in costs.values()):
        raise ValueError('本活动需要逐关确认理智')
    state = read_json(state_file, dict(group=group, mode=mode,
        budget=dict(sanity=budget, count=0, limit=len(codes), practice_count=0, practice_limit=None),
        results={}))
    ledger = state['budget']
    validate_stages(ledger)
    if ((state['group'], state['mode']) != (group, mode) or not 0 <= ledger['sanity'] <= budget
            or ledger['limit'] != len(codes) or ledger['count'] > ledger['limit']):
        raise RuntimeError('活动检查点不一致')

    def save():
        state.update(at=now(), pid=os.getpid())
        write_json(state_file, state)

    for item in ledger.get('stages', {}).values():
        if any(a['phase'] in ('formal_reserved', 'formal_started', 'mode_mismatch') for a in item['attempts']):
            raise RuntimeError('上次活动正式开战未核实，禁止自动重复')
    if rerun:
        carry_completed_losses(state,costs)
    box = read_json(DATA/'operators.json', {})
    if not box.get('done') or not box.get('own_opers'):
        raise RuntimeError('活动需要已完成的干员快照')
    runner.recover_previous_failures()
    known = RejectedSkills(box, DATA/'events/act47sre_stories/rejected-skills.json') if rerun else RejectedSkills(box)
    previous_filter = getattr(runner, 'group_filter', None)
    runner.group_filter = known.allowed_groups
    runner.event_filter, runner.event_rejection = known.reason, known.remember
    previous = getattr(runner, 'campaign_checkpoint', None)
    runner.campaign_checkpoint = save
    state.update(status='running', reason='')
    try:
        for code in codes[first-1:last]:
            check_stop()
            check_window()
            assert_execution_unlocked()
            info = stage_info(code, mode)
            zones = RERUN_ZONES if rerun else ZONES
            if execution_blockers(info) or not info.get('active_only') or info['zone_id'] != zones[group]:
                raise RuntimeError(f'{code} 暂不支持')
            if full_clear(state['results'].get(code), code, mode):
                continue
            if foreground(nav.d) != GAME:
                raise RuntimeError('前台已不在游戏内')
            state['code'] = code
            save()
            if code == 'DS-2':
                nav.close_detail()
                finish_story(nav, 'DS-ST-2', 'DS-2')
            if code == 'UR-5':
                nav.close_detail()
                finish_story(nav, 'UR-ST-2', 'UR-5')
            log(f'核对限时活动 {code} {mode}，本区剩余预算 {ledger["sanity"]}')
            row = nav.find(code, max_swipes=6, mode=mode)
            if row.get('code') != code or row.get('mode') != mode or row.get('cost') != costs[code]:
                raise RuntimeError(f'{code} 关卡或消耗未确认')
            if full_clear(row, code, mode):
                state['results'][code] = row
                save()
                continue
            if row['state'] not in ('partial', 'uncleared'):
                raise RuntimeError('未确认首通状态')
            sanity = row.get('sanity') if rerun else read_sanity(row['texts'])
            if type(sanity) is not int or sanity < 0:
                raise RuntimeError(f'{code} 理智读数不明确，保留详情')
            if sanity < costs[code]:
                raise InsufficientSanity(f'{code} 需要 {costs[code]} 理智，现有 {sanity}。已保留断点',
                                         balance=sanity,code=code,mode=mode)
            check_window()
            if mode == 'raid':
                runner.event_rank = raid_priority(code)
            results = runner.run(group, box=box, budget_state=ledger, current_map=True,
                                 pending_only=True, target=(code, mode), check_balance=rerun)
            write_json(state_file.parent/(code+'-attempts.json'), results)
            if rerun and group=='UR-EX' and exhausted_safely(results,ledger,code,mode):
                raise NoSuitablePlan(f'{code} 已无可用作业，保留断点',
                                     balance=sanity,code=code,mode=mode)
            row = read_json(DATA/'progress.json')[code+':'+mode]
            if not full_clear(row, code, mode):
                raise RuntimeError(f'{code} 尚未确认满星，保留进度')
            state['results'][code] = row
            save()
        if group == 'DS' and last == 8:
            nav.close_detail()
            finish_story(nav, 'DS-ST-3')
        state['status'] = 'done'
    except BaseException as exc:
        state.update(status='stopped', reason=str(exc))
        raise
    finally:
        runner.event_filter = runner.event_rejection = runner.event_rank = None
        runner.group_filter = previous_filter
        runner.campaign_checkpoint = previous
        save()


def pending_formals(route=ROUTE):
    entries = []
    for group, mode in route:
        file = campaign_path(group, mode)
        state = read_json(file, {})
        for key, item in state.get('budget',{}).get('stages',{}).items():
            for a in item['attempts']:
                if a.get('phase') in ('formal_reserved','formal_started','mode_mismatch'):
                    entries.append((group, mode, key, state, a))
    return entries


def verify_open_result(nav, runner, route=ROUTE):
    """Resume *only* a visible paid settlement with a matching start callback."""
    entries = pending_formals() if route == ROUTE else pending_formals(route)
    if not entries:
        return
    if len(entries) != 1:
        raise RuntimeError('存在多条未核实的正式作战，禁止继续')
    group, mode, key, state, a = entries[0]
    code = state['code']
    info = stage_info(code, mode)
    if (state['mode'] != mode or state['group'] != group or key != code+':'+mode
            or info.get('zone_id') != (RERUN_ZONES if route == RERUN_ROUTE else ZONES)[group]):
        raise RuntimeError('正式开战凭据不完整，禁止重复执行')
    row = confirm_settlement(nav, runner, group, code, mode, info, a)
    state.update(at=now(),status='recovered',reason='')
    state['results'][code] = row
    write_json(campaign_path(group,mode),state)
    log(f'{code} 恢复了上次正式作战的满星结果，未重复开战')


def confirm_settlement(nav, runner, group, code, mode, info, a):
    """Only consume the same paid settlement. This function cannot launch a job."""
    import hashlib
    from .navigation import is_settlement, header_matches
    from .run_ledger import transition
    trial = read_json(DATA/'trial.json', {})
    expected = 'BattleStartRaid' if mode == 'raid' else 'BattleStartNormal'
    event = a.get('start_event', {})
    job = a['job_id']
    result = 'four_star' if mode == 'raid' else 'three_star'
    if (a.get('phase') != 'formal_started'
            or a.get('sanity_reserved') != info.get('cost') or a.get('start_task') != expected
            or event.get('msg') != 20002 or event.get('details',{}).get('task') != expected
            or trial.get('code') != code or trial.get('mode') != mode or trial.get('result') != result
            or trial.get('job') != job or not re.fullmatch(r'(?:[1-9]\d*|ext-[a-f0-9]{64})',str(job))
            or not a['at'] <= trial.get('at','') < event.get('time','')
            or hashlib.sha256((DATA/'jobs'/f'{job}.json').read_bytes()).hexdigest() != trial.get('sha256')):
        raise RuntimeError('正式开战凭据不完整，禁止重复执行')
    check_stop()
    frame = nav.d.shot()
    labels = nav.v.texts(frame)
    if (foreground(nav.d) != GAME or not is_settlement(labels) or not header_matches(labels,code)
            or any('演习' in t['text'] for t in labels)):
        raise RuntimeError('上次正式开战未核实，需要同关的正式结算画面，禁止重复开战')
    runner.current_prefix, runner.current_code, runner.current_mode = group, code, mode
    if not runner.result(code,False,mode):
        raise RuntimeError('正式结算未满星，不重试')
    runner.exit_result()
    row = nav.find(code,mode=mode)
    if not full_clear(row,code,mode) or row.get('cost') != a['sanity_reserved']:
        raise RuntimeError('结算与地图读数未同时核实')
    transition(a,'verified',result=result,evidence=row['evidence'],verified_after_recovery=True)
    runner.history_call('record',code,mode,job,a['job_sha'],a['team_sha'],'passed',evidence=row['evidence'])
    return row


def run_event(nav, runner):
    require_open()
    assert_execution_unlocked()
    verify_open_result(nav, runner)
    try:
        for group, mode in ROUTE:
            pending = remaining(group, mode)
            if group == 'DS':
                intro = DATA/'events/act56side_stories'
                if not read_json(intro/'DS-TR-1/result.json', {}).get('completed'):
                    from .event_tutorial import play_tutorial
                    enter_zone(nav, group)
                    if len(pending) == 8:
                        finish_story(nav, 'DS-ST-1', 'DS-TR-1')
                    play_tutorial(nav)
                if not pending and not read_json(intro/'DS-ST-3/result.json', {}).get('completed'):
                    enter_zone(nav, group)
                    finish_story(nav, 'DS-ST-3')
            if pending:
                enter_zone(nav, group)
                push(nav, runner, group, mode, min(pending), 8)
            if remaining(group, mode):
                raise RuntimeError(f'{group} {mode} 仍有未满星关卡')
    except InsufficientSanity as exc:
        return dict(state='budget_exhausted', message=str(exc))
    return dict(state='done', message='星星不愿入睡普通、EX 及突袭共 24 场和教学关已满星')
