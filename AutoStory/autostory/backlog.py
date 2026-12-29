"""Recheck individual unfinished operations across chapters, without a collection scan."""
from .active_event import RejectedSkills, full_clear, confirm_settlement
from .campaign import catalogue, execution_blockers, permanent_book
from .common import DATA, check_stop, log, now, read_json, settings, write_json
from .controller import assert_execution_unlocked, formal_limit, formal_limit_reached, resume_budget
from .navigation import MapResourcesUnavailable, StageNotFound
from .navigation_errors import ChapterEntryUnavailable
from .navigation_recovery import locate
from .recovery import PracticeBudgetExhausted, StateIntegrityError
from .run_ledger import limit_reached, optional_limit, validate_stages
from .startup import GAME, foreground
from .story_zones import on_target_map

PENDING = ('uncleared', 'partial')
UNRESOLVED = ('formal_reserved', 'formal_started', 'mode_mismatch')


def affordable(row, cost, stage):
    if type(cost) is not int or cost < 0 or cost != stage.get('cost'):
        raise StateIntegrityError('关卡消耗与目录不符，未开战')
    if type(row.get('displayed_cost')) is not int or row['displayed_cost'] != cost:
        raise StateIntegrityError('关卡详情未确认实际消耗，未开战')
    if type(row.get('sanity')) is not int or row['sanity'] < 0:
        raise StateIntegrityError('理智读数不明确，未开战')
    return row['sanity'] >= cost


def queue(book, progress):
    permanent = permanent_book(book)
    profiles = permanent['profiles']
    targets, blocked = [], {}
    for key, row in progress.items():
        if row.get('state') not in PENDING:
            continue
        code, mode = row['code'], row.get('mode', 'normal')
        if key != code + ':' + mode:
            raise StateIntegrityError('进度索引与关卡难度不一致')
        stage = permanent['stages'].get(key)
        if not stage:
            if key not in book['stages']:
                blocked[key] = '本机目录缺少此关或难度'
            continue
        group = stage['group']
        reasons = execution_blockers(stage)
        if (group not in profiles or code not in profiles[group]['codes']
                or (stage['code'], stage['mode']) != (code, mode)):
            reasons.append('章节与地图索引不一致')
        cost = stage.get('cost')
        if type(cost) is not int or cost < 0:
            reasons.append('目录未确认理智消耗')
        if reasons:
            blocked[key] = '，'.join(reasons)
        else:
            targets.append(stage)
    # Chapter order and map order keep R8, M8 and JT8 on the same map.
    order = {group: i for i, group in enumerate(profiles)}
    targets.sort(key=lambda s: (s['kind'] != 'main', not s.get('zone_id'),
                               order[s['group']], profiles[s['group']]['codes'].index(s['code']), s['mode']))
    return targets, blocked


def budget(previous, config):
    caps = dict(limit=formal_limit(config),
                practice_limit=optional_limit(config.get('max_practice_attempts_per_run')))
    sanity = config.get('max_sanity_per_run', 200)
    if type(sanity) is not int or sanity < 0:
        raise StateIntegrityError('旧关补打预算无效')
    fresh = dict(sanity=sanity, count=0, practice_count=0, **caps)
    if previous is None:
        return fresh
    if not isinstance(previous, dict) or previous.get('status') not in ('running','stopped','finished'):
        raise StateIntegrityError('旧关补打检查点损坏')
    old = previous['budget']
    validate_stages(old)
    for item in old.get('stages', {}).values():
        if any(a['phase'] in UNRESOLVED for a in item['attempts']):
            raise StateIntegrityError('上次旧关正式作战尚未确认，禁止自动重发')
    if previous['status'] == 'finished':
        return fresh
    ledger = resume_budget(old, config)
    ledger['sanity'] = min(sanity, ledger['sanity'])
    for name, cap in caps.items():
        if cap is not None:
            ledger[name] = min(cap, ledger[name]) if ledger.get(name) is not None else cap
    return ledger


def open_attempts(ledger):
    return [(key, a) for key, item in ledger.get('stages', {}).items()
            for a in item['attempts'] if a.get('phase') in UNRESOLVED]


def recover_settlement(nav, runner, previous, book, report):
    if not previous:
        return
    ledger = previous['budget']
    validate_stages(ledger)
    pending = open_attempts(ledger)
    if not pending:
        return
    if len(pending) != 1 or previous.get('status') not in ('running', 'stopped'):
        raise StateIntegrityError('旧关正式作战记录冲突，禁止重复执行')
    key, attempt = pending[0]
    stage = permanent_book(book)['stages'].get(key)
    if (not stage or execution_blockers(stage) or not stage.get('cost')
            or previous.get('current') != key or key not in previous['queue']
            or key != stage['code'] + ':' + stage['mode']):
        raise StateIntegrityError('上次旧关作战记录与当前地图不一致')
    row = confirm_settlement(nav,runner,stage['group'],stage['code'],stage['mode'],stage,attempt)
    previous['results'][key] = dict(status='cleared', row=row, recovered=True)
    previous['at'] = now()
    write_json(report, previous)
    log(f'{key} 已恢复上次结算并核实满星，未重复开战')


def run_backlog(nav, runner, run_id=None):
    assert_execution_unlocked()
    report = DATA/'backlog.json'
    previous = read_json(report)
    book = catalogue()
    recover_settlement(nav, runner, previous, book, report)
    ledger = budget(previous, settings())
    targets, blocked = queue(book, read_json(DATA/'progress.json', {}))
    for name in ('chapter-checkpoint.json', 'campaign-results.json'):
        other = read_json(DATA/name, {}).get('budget', {})
        for key, _ in open_attempts(other):
            if key in book['stages']:
                blocked[key] = '其他推图任务的正式开战尚未核实，禁止重复执行'
    for key, item in ledger.get('stages', {}).items():
        if any(a['phase'] == 'formal_failed' and a.get('game_result') != 'not_started'
               and a.get('sanity_reserved',0) > 0 for a in item['attempts']):
            blocked[key] = '本轮已发生正式作战失败，先处理其他关卡'
    targets = [s for s in targets if s['code']+':'+s['mode'] not in blocked]
    # Keep the chapter/map order within each tier. After an interruption,
    # give untouched stages their first turn before reopening tried ones.
    if previous and previous['status'] != 'finished':
        attempts = ledger.get('stages', {})
        targets.sort(key=lambda s: attempts.get(s['code']+':'+s['mode'], {}).get('practice_count', 0) > 0)
    box = read_json(DATA/'operators.json', {})
    if targets and not (box.get('done') and box.get('own_opers')):
        box = runner.core.refresh_box()
        if not box.get('done') or not box.get('own_opers'):
            raise StateIntegrityError('旧关补打需要已完成的干员快照')
    runner.recover_previous_failures()
    if previous:
        runner.history_call('recover_checkpoints', [previous['budget']])
    known = RejectedSkills(box, DATA/'backlog-rejected-skills.json')
    saved = {k: getattr(runner, k, None) for k in
             ('campaign_checkpoint','event_filter','event_rejection','group_filter')}
    results = {}
    state = dict(status='running', run_id=run_id, budget=ledger, results=results, blocked=blocked,
                 queue=[s['code']+':'+s['mode'] for s in targets])
    if previous and previous['status'] != 'finished':
        results.update(previous.get('results', {}))

    def save():
        state['at'] = now()
        write_json(report, state)

    runner.campaign_checkpoint = save
    runner.event_filter, runner.event_rejection = known.reason, known.remember
    runner.group_filter = known.allowed_groups
    current, available = None, None
    unavailable, deferred = {}, {}
    state['deferred'] = deferred
    try:
        save()
        log(f'旧关补打，共 {len(targets)} 个待核对目标，另有 {len(blocked)} 个缺少目录或专用支持')
        # One first pass with at most two attempts per target, then finish
        # untried jobs under the same ledger. A user limit is never raised.
        first_pass = len(targets)
        for index, stage in enumerate(targets):
            check_stop()
            assert_execution_unlocked()
            group, code, mode, cost = (stage[k] for k in ('group','code','mode','cost'))
            key = code + ':' + mode
            if group in unavailable:
                blocked[key] = unavailable[group]
                continue
            if formal_limit_reached(ledger) or limit_reached(ledger['practice_count'], ledger['practice_limit']):
                deferred[key] = '本轮作战或演习次数已达上限'
                continue
            if cost > ledger['sanity'] or (available is not None and available < cost):
                deferred[key] = f'需要 {cost} 理智，当前理智或本轮余额不足'
                continue
            if foreground(nav.d) != GAME:
                raise RuntimeError('前台已不在游戏内，停止旧关补打')
            state['current'] = key
            save()
            runner.current_prefix, runner.current_code, runner.current_mode = group, code, mode
            runner.phase = 'navigation'
            log(f'旧关补打，正在现场核对 {key}')
            try:
                if current != group:
                    if current is not None:
                        nav.close_detail()
                    current = None
                    if not on_target_map(*nav.observe(), group, book['profiles']):
                        nav.enter(group)
                    current = group
                row = locate(nav, code, mode)
            except (ChapterEntryUnavailable, MapResourcesUnavailable) as exc:
                unavailable[group] = blocked[key] = str(exc)
                current = None
                continue
            except StageNotFound as exc:
                blocked[key] = str(exc)
                continue
            if (row.get('code'), row.get('mode')) != (code, mode):
                raise StateIntegrityError('现场关卡或难度与旧记录不一致，未开战')
            if full_clear(row, code, mode):
                results[key] = dict(status='already_cleared', row=row)
                save()
                continue
            if row.get('state') not in PENDING:
                blocked[key] = '现场未确认可补打，保留识别结果'
                continue
            if type(row.get('cost')) is not int or row['cost'] != cost:
                raise StateIntegrityError('现场理智消耗与目录不一致，未开战')
            if cost:
                available = row.get('sanity')
                if not affordable(row, cost, stage):
                    deferred[key] = f'需要 {cost} 理智，实际剩余 {available}'
                    continue
            before = ledger['sanity']
            rotate = index < first_pass and any(
                other['cost'] <= before and (available is None or other['cost'] <= available)
                for other in targets[index+1:])
            try:
                outcomes = runner.run(group, box=box, budget_state=ledger, current_map=True,
                                      pending_only=True, target=(code, mode), check_balance=True,
                                      yield_after=2 if rotate else None)
            except PracticeBudgetExhausted as exc:
                deferred[key] = str(exc)
                continue
            if available is not None:
                available -= before - ledger['sanity']
            row = read_json(DATA/'progress.json', {}).get(key)
            verified = full_clear(row, code, mode)
            prior = results.get(key, {}).get('outcomes', [])
            results[key] = dict(status='cleared' if verified else 'unfinished', row=row, outcomes=prior+outcomes)
            if not verified and rotate and outcomes and outcomes[-1]['result']=='deferred':
                targets.append(stage)
                log(f'{code} 已试过两份作业，先推进其他关卡，剩余候选保留到本轮末尾')
            elif not verified:
                blocked[key] = next((o['reason'] for o in reversed(outcomes) if o.get('reason')), '本次未取得满星证据')
            save()
        total = sum(r['status'] in ('cleared','already_cleared') for r in results.values())
        summary = dict(verified=total, blocked=blocked, deferred=deferred, battles=ledger['count'])
        message = (f'旧关补打已核实满星 {total} 个，正式作战 {ledger["count"]} 次，'
                   f'额度不足待续 {len(deferred)} 个，受阻 {len(blocked)} 个')
        if not targets and not blocked and not total:
            message += '。当前没有已记录的未通关目标，未扫描关卡不计入'
        state.update(status='finished', current=None, deferred=deferred, message=message)
        save()
        log(message)
        return dict(state='budget_exhausted' if deferred else 'partial' if blocked else 'done',
                    message=message, summary=dict(backlog=summary))
    except BaseException as exc:
        state.update(status='stopped', reason=str(exc))
        save()
        raise
    finally:
        for k, v in saved.items():
            setattr(runner, k, v)
