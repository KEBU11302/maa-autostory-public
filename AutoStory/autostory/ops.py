"""Read-only operations overview for AutoStory's independent loops.

The scheduled loops each keep their own small state file.  This module
merges those files into one JSON snapshot and one offline HTML page so a
blocked or failed loop is visible without reading four logs.

Safety contract: collecting a snapshot only reads files.  It never connects
to the emulator, never takes a task/device lock, never starts or stops a
task and never deletes anything.  The only optional outbound action is an
explicitly configured webhook in ``ops.json`` (disabled by default).
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path
from urllib import request as urllib_request
from urllib.parse import urlsplit

from . import __version__
from . import duty, sami_native
from .common import DATA, ROOT, read_json, write_json
from .runtime_state import identity_alive, reconcile_status

SEVERITY_ORDER = {'ok': 0, 'info': 0, 'running': 1, 'warn': 2, 'error': 3}
OVERALL_LABELS = {'ok': '正常', 'running': '运行中', 'warning': '需要留意', 'error': '需要处理'}
SHIFT_LOG_ENTRY = re.compile(r'(?m)^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) ')
SAMI_MONITOR_MAX_AGE = dt.timedelta(seconds=90)
CARE_MISSING_AFTER = dt.timedelta(minutes=20)
MASTERY_OVERDUE = dt.timedelta(minutes=45)
SHIFT_OVERDUE = dt.timedelta(minutes=90)


# --- small read-only helpers ----------------------------------------------

def _read(path, default=None):
    """JSON read that cannot turn a corrupt state file into a crash."""
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return default


def _tail(path, limit=65536):
    try:
        with Path(path).open('rb') as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - limit))
            return stream.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def _stamp(value):
    """Return an aware +08:00 datetime for an ISO string or epoch seconds."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(float(value), duty.CST)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        try:
            return duty.local(dt.datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _hm(at, moment):
    if at is None:
        return '未知时间'
    if at.date() == moment.date():
        return at.strftime('%H:%M')
    return at.strftime('%m-%d %H:%M')


def _age(at, moment):
    if at is None:
        return ''
    seconds = max(0, int((moment - at).total_seconds()))
    if seconds < 60:
        return '刚刚'
    if seconds < 3600:
        return f'{seconds // 60} 分钟前'
    if seconds < 86400:
        return f'{seconds // 3600} 小时 {(seconds % 3600) // 60} 分钟前'
    return f'{seconds // 86400} 天 {(seconds % 86400) // 3600} 小时前'


def _slot_short(slot):
    """``20261224-08`` -> ``12-24 08:00``."""
    try:
        return duty.care_appointment(slot).strftime('%m-%d %H:%M')
    except (ValueError, AttributeError):
        return str(slot)


def _quarter(at):
    """Round a shift due time up to the next 15-minute tick (what shift243 sees)."""
    if at is None:
        return None
    return dt.datetime.fromtimestamp(math.ceil(at.timestamp() / 900) * 900, duty.CST)


def _alert(key, level, message):
    return {'key': key, 'level': level, 'message': message}


def _task(tid, label, severity, state_label, message, *, updated=None,
          detail='', link=None, alerts=()):
    return {
        'id': tid,
        'label': label,
        'severity': severity,
        'state_label': state_label,
        'message': message,
        'updated': updated.isoformat(timespec='seconds') if updated else None,
        'detail': detail,
        'link': link,
        'alerts': [dict(item, task=tid, label=label) for item in alerts],
    }


# --- one reader per loop ----------------------------------------------------

def worker_task(data, moment):
    raw = _read(Path(data) / 'status.json')
    effective, _running = reconcile_status(raw, data)
    state = effective.get('state') or 'idle'
    run_id = effective.get('run_id') or ''
    updated = _stamp(effective.get('updated') or effective.get('finished')
                     or effective.get('started'))
    action = effective.get('action') or ''
    chapter = effective.get('chapter') or ''
    target = ' '.join(part for part in (action, chapter) if part)
    if state == 'running':
        if action == 'roguelike':
            theme = {'Sami': '银凇止境', 'BlackFlow': '黑流树海'}.get(chapter, '集成战略')
            return _task('worker', '后台任务', 'running', '运行中', f'{theme}正在使用模拟器',
                         updated=updated, detail=f'本局编号 {run_id[:12]}' if run_id else '')
        message = effective.get('message') or (f'{target} 正在执行' if target else '后台任务正在执行')
        return _task('worker', '推图任务', 'running', '运行中', message, updated=updated,
                     detail=f'run {run_id[:12]}' if run_id else '')
    if state == 'error':
        return _task('worker', '推图任务', 'error', '出错',
                     effective.get('message') or '后台任务出错', updated=updated,
                     alerts=[_alert(f'worker:error:{run_id}', 'error',
                                    f"出错：{effective.get('message') or '详见活动日志'}")])
    if state == 'interrupted':
        message = effective.get('message') or '后台任务中断，进度保存在上次检查点'
        return _task('worker', '推图任务', 'warn', '已中断', message, updated=updated,
                     alerts=[_alert(f'worker:interrupted:{run_id}', 'warn', f'中断：{message}')])
    if state == 'stopped':
        return _task('worker', '推图任务', 'info', '已停止',
                     effective.get('message') or '任务已停止，进度已保存', updated=updated)
    if state in ('done', 'partial', 'budget_exhausted'):
        return _task('worker', '推图任务', 'ok', '上一轮结束',
                     effective.get('message') or '上一轮任务已结束', updated=updated)
    return _task('worker', '推图任务', 'ok', '空闲',
                 effective.get('message') or '没有运行中的推图任务', updated=updated)


def _care_result(record):
    """Each item is a batch, and requested runs are not evidence of clears."""
    fights = record.get('fights', [])
    verified = 0
    uncertain = not isinstance(fights, list)
    if uncertain:
        fights = []
    spent = record.get('spent', 0)
    if type(spent) is not int or spent < 0:
        spent, uncertain = 0, True
    reserved = 0
    # A prior attempt carries its own explicit reservation.
    prior_summary = None
    prior = record.get('prior_attempt')
    if isinstance(prior, dict):
        paid, held = prior.get('verified_spent'), prior.get('unverified_reserved')
        if (type(paid) is int and paid >= 0 and type(held) is int and held >= 0
                and paid + held == record.get('prior_budget')):
            prior_summary = prior.get('summary')
            fights = [prior_summary, *fights]
            spent += paid
            reserved = held
            uncertain |= held > 0
        else:
            uncertain = True
    elif record.get('prior_budget'):
        uncertain = True
    current = record.get('current')
    if isinstance(current, dict) and str(record.get('step', '')).startswith('fight-'):
        detail = record.get('detail')
        cost = detail.get('displayed_cost') if isinstance(detail, dict) else None
        count, requested = current.get('verified'), current.get('requested')
        if (type(cost) is int and cost > 0 and current.get('stage') == detail.get('code')
                and type(count) is int and type(requested) is int and 0 <= count <= requested):
            fights = [*fights, dict(current, cost=cost)]
            spent += count * cost
        else:
            uncertain = True
    for batch in fights:
        count = batch.get('verified') if isinstance(batch, dict) else None
        requested = batch.get('requested', count) if isinstance(batch, dict) else None
        if (type(count) is not int or type(requested) is not int
                or not 0 <= count <= requested):
            uncertain = True
            continue
        verified += count
        if batch is not prior_summary and 'started' in batch:
            started, cost = batch['started'], batch.get('cost')
            if type(started) is int and count <= started <= requested and type(cost) is int and cost > 0:
                reserved += (started - count) * cost
            else:
                uncertain = True
        if requested != count or batch.get('issues'):
            uncertain = True
    if not verified and spent:
        uncertain = True
    text = f'已核实 {verified} 场，消耗 {spent} 理智'
    if type(record.get('remaining')) is int:
        text += f'，剩 {record["remaining"]}'
    if reserved:
        uncertain = True
        text += f'，另有 {reserved} 理智的结算待核实'
    elif uncertain:
        text += '，部分批次待核实'
    return text, uncertain


def care_task(data, moment):
    base = Path(data) / 'care'
    expected = duty.care_slot(moment)
    appointment = duty.care_appointment(expected)
    try:
        next_at = duty.next_care(moment)
    except Exception:  # pragma: no cover - defensive only
        next_at = None
    next_text = f'下一时段 {_hm(next_at, moment)}' if next_at else ''

    if (base / 'PAUSE').exists():
        return _task('care', '早晚托管', 'info', '已暂停', '早晚托管已暂停（runtime/care/PAUSE）',
                     detail=next_text)

    def evaluated(slot, record):
        updated = _stamp((record or {}).get('updated'))
        state = (record or {}).get('state')
        title = _slot_short(slot)
        if state == 'done':
            summary, uncertain = _care_result(record)
            if uncertain:
                return _task('care', '早晚托管', 'warn', '待核实', f'{title} {summary}',
                             updated=updated, detail=next_text,
                             alerts=[_alert(f'care:result:{slot}', 'warn', f'{title} 代理结算待核实')])
            return _task('care', '早晚托管', 'ok', '已完成', f'{title} {summary}', updated=updated,
                         detail=next_text)
        progress = ''
        if record and any(record.get(k) for k in ('fights', 'spent', 'current', 'prior_attempt')):
            progress = ' · ' + _care_result(record)[0]
        if state == 'running':
            return _task('care', '早晚托管', 'running', '运行中',
                         f"{title} 进行中：{record.get('step') or '准备'}{progress}", updated=updated,
                         detail=next_text)
        if state in ('stopped', 'error', 'interrupted'):
            reason = (record or {}).get('error') or (record or {}).get('step') or '未知原因'
            message = f'{title} 已停止：{reason}'
            return _task('care', '早晚托管', 'warn', '已停止', message + progress, updated=updated,
                         detail=next_text,
                         alerts=[_alert(f'care:failed:{slot}', 'warn', message)])
        return _task('care', '早晚托管', 'warn', '结果不明', f'{title} 没有可用的结果记录',
                     updated=updated, detail=next_text,
                     alerts=[_alert(f'care:result:{slot}', 'warn', f'{title} 结果不明')])

    # A future directory must not mask a missed slot. Avoid opening the
    # entire history on every refresh, including when paused.
    if (base / expected).is_dir():
        record = _read(base / expected / 'result.json')
        return evaluated(expected, record if isinstance(record, dict) else None)

    start = _read(base / 'starts' / f'{expected}.json')
    if (isinstance(start, dict) and start.get('action') == 'care'
            and start.get('chapter') == expected):
        title = _slot_short(expected)
        updated = _stamp(start.get('updated'))
        state = start.get('state')
        error = str(start.get('error') or '')[:240]
        if state in ('starting', 'retry') and start.get('pid_created') and identity_alive(start):
            label = '等待重试' if state == 'retry' else '启动检查中'
            message = f"{title} {label}（第 {start.get('attempt', '?')} 次）"
            return _task('care', '早晚托管', 'running', label,
                         f'{message} {error}'.rstrip(), updated=updated, detail=next_text)
        if state == 'stopped':
            message = f"{title} 启动后停止，{error or '原因不明'}"
        elif state in ('starting', 'retry'):
            message = f'{title} 启动进程已退出或身份无法核实，未发现执行结果'
        else:
            message = f'{title} 有启动记录，未发现执行结果'
        return _task('care', '早晚托管', 'warn', '启动后停止' if state == 'stopped' else '结果不明',
                     message, updated=updated, detail=next_text,
                     alerts=[_alert(f'care:preflight:{expected}', 'warn', message)])

    # No record for the slot that should have run by now.
    overdue = moment >= appointment + CARE_MISSING_AFTER
    if overdue:
        title = _slot_short(expected)
        return _task('care', '早晚托管', 'warn', '未执行', f'{title} 时段没有启动或执行记录',
                     detail=next_text,
                     alerts=[_alert(f'care:missing:{expected}', 'warn',
                                    f'{title} 时段没有启动或执行记录')])
    latest_slot = duty.care_slot(appointment - dt.timedelta(hours=12))
    latest = _read(base / latest_slot / 'result.json')
    if isinstance(latest, dict):
        previous = evaluated(latest_slot, latest)
        state = latest.get('state')
        if state == 'running':
            return previous
        if state in ('stopped', 'error', 'interrupted'):
            # Keep one alert for the old failure, plus the upcoming slot note.
            previous['detail'] = f'下一时段 {_hm(duty.next_care(moment), moment)}'
            return previous
        previous['detail'] = f'等待 {_hm(appointment, moment)} 时段'
        return previous
    return _task('care', '早晚托管', 'info', '等待', f'等待 {_hm(appointment, moment)} 时段',
                 detail=next_text)


def _shift_error(text):
    """One timestamp per log call, including a whole chained traceback."""
    entries = SHIFT_LOG_ENTRY.split(text)
    for i in range(len(entries) - 2, 0, -2):
        body = entries[i + 1].strip()
        if body.startswith('Traceback (most recent call last)'):
            return {'at': _stamp(entries[i]), 'message': body.splitlines()[-1].strip()[:200]}
        if any(marker in body for marker in ('已回读队列', '宿舍已确认', '已确认队列')):
            return None
    return None


def _shift_job_disabled(data):
    # A copied report or test fixture has no relation to this machine's scheduler.
    return Path(data).resolve() == DATA.resolve() and sami_native.rotation_disabled()


def shift_task(data, moment):
    base = Path(data) / 'shift243'
    state = _read(base / 'schedule.json')
    if not isinstance(state, dict) or not state:
        return _task('shift243', '基建 243 换班', 'info', '未建立', '尚未建立排班记录')
    updated = _stamp(state.get('rested_at') or state.get('switched_at'))
    if (base / 'PAUSE').exists():
        return _task('shift243', '基建 243 换班', 'info', '已暂停', '排班已暂停（runtime/shift243/PAUSE）',
                     updated=updated)
    if not state.get('enabled'):
        return _task('shift243', '基建 243 换班', 'info', '已停用', '自动排班已停用', updated=updated)
    if _shift_job_disabled(data):
        return _task('shift243', '基建 243 换班', 'info', '已停用',
                     'Windows 换班计划任务已停用，保留原班表', updated=updated)
    timestamp = moment.timestamp()
    phase = duty.shift_phase(state, timestamp)
    label = {1: 'A', 2: 'B'}.get(state.get('active'), '?')
    next_event = duty.shift_next(state, timestamp)
    kind_cn = {'switch': '换班', 'rest': '整理宿舍'}
    if phase in ('switch', 'rest'):
        due_key = 'switch_at' if phase == 'switch' else 'rest_at'
        due = _stamp(state.get('switched_at' if state.get('pending_rest') else due_key))
        overdue = (moment - due).total_seconds() if due else 0
        message = (f"当前 {label} 班，已到{kind_cn[phase]}时间"
                   + (f"（原定 {_hm(due, moment)}）" if due else ''))
        severity = 'warn' if overdue > SHIFT_OVERDUE.total_seconds() else 'ok'
        alerts = []
        if overdue > SHIFT_OVERDUE.total_seconds():
            alerts.append(_alert(f'shift:overdue:{phase}', 'warn',
                                 f'已超过 90 分钟未完成：{message}'))
        state_label = '待换班' if phase == 'switch' else '待整理宿舍'
        detail = ''
    else:
        if next_event:
            at = _quarter(dt.datetime.fromtimestamp(next_event[1], duty.CST))
            message = f'当前 {label} 班，下次{kind_cn[next_event[0]]} {_hm(at, moment)}'
            detail = f'上次换班 {_hm(_stamp(state.get("switched_at")), moment)}'
        else:
            message = f'当前 {label} 班，下一安排未知'
            detail = ''
        severity = 'ok'
        state_label = '运行中'
        alerts = []
    error = _shift_error(_tail(base / 'rotation.log'))
    if error:
        severity = 'warn'
        message += f"；最近异常（{_hm(error['at'], moment)}）"
        detail = (detail + '；' if detail else '') + error['message']
        stamp = error['at'].isoformat() if error['at'] else str(error['message'])
        alerts.append(_alert(f'shift:error:{stamp}', 'warn',
                             f"最近异常：{error['message']}"))
    return _task('shift243', '基建 243 换班', severity, state_label, message,
                 updated=updated, detail=detail, alerts=alerts)


def mastery_task(data, moment):
    state = _read(Path(data) / 'mastery' / 'state.json')
    if not isinstance(state, dict) or not state:
        return _task('mastery', '训练室专精', 'info', '未建立', '没有训练室记录')
    updated = _stamp(state.get('observed'))
    if (Path(data) / 'mastery' / 'PAUSE').exists():
        return _task('mastery', '训练室专精', 'info', '已暂停', '训练室任务已暂停',
                     updated=updated)
    next_at = _stamp(state.get('next_check_after'))
    active = state.get('active') if isinstance(state.get('active'), list) else []
    queue = state.get('queue') if isinstance(state.get('queue'), list) else []
    pending = state.get('pending')
    parts = []
    if active:
        parts.append(f'当前 {active[0]}')
    if queue:
        parts.append(f'队列 {len(queue)}')
    if pending:
        parts.append('有待领取')
    if next_at:
        parts.append(f'下次检查 {_hm(next_at, moment)}')
    message = '；'.join(parts) or '没有待办训练'
    alerts = []
    severity = 'ok'
    state_label = '运行中' if active else '空闲'
    overdue = bool(next_at and moment > next_at + MASTERY_OVERDUE and (active or queue or pending))
    if overdue:
        severity = 'warn'
        state_label = '待检查'
        alerts.append(_alert(f'mastery:overdue:{state.get("next_check_after")}', 'warn',
                             f'已超过计划 45 分钟：{_hm(next_at, moment)}'))
    return _task('mastery', '训练室专精', severity, state_label, message,
                 updated=updated, alerts=alerts)


def blackflow_task(data, moment):
    loop = _read(Path(data) / 'blackflow' / 'loop.json')
    if not isinstance(loop, dict) or not loop:
        return _task('blackflow', '黑流树海连刷', 'info', '未启用', '没有连刷记录')
    state = loop.get('state')
    updated = _stamp(loop.get('updated'))
    message = loop.get('message') or ''
    completed = loop.get('completed') or 0
    wins = loop.get('wins') or 0
    detail = f'已完成 {completed} 局，通关 {wins} 局'
    link = '../blackflow/实时进度.html' if (Path(data) / 'blackflow/实时进度.html').is_file() else None
    alive = identity_alive(loop) if state in ('running', 'between', 'waiting') else None
    alerts = []
    severity = 'info'
    label = '已停止'
    if state in ('running', 'between'):
        severity, label = 'running', '运行中'
        message = message or '黑流树海探索进行中'
    elif state == 'waiting':
        severity, label = 'ok', '等待让行'
        message = message or '等待其他任务或用户操作结束'
    elif state == 'blocked':
        severity, label = 'warn', '已阻塞'
        alerts.append(_alert('blackflow:blocked', 'warn',
                             f'已停止：{message or "状态阻塞"}'))
    elif state == 'stopped':
        severity, label = 'info', '已停止'
    else:
        severity, label = 'info', '空闲'
    if state in ('running', 'between', 'waiting') and alive is False:
        severity, label = 'warn', '进程已退出'
        alerts.append(_alert(f'blackflow:stale:{loop.get("run_id") or "unknown"}', 'warn',
                             f'循环状态为 {state}，但记录的工作进程已退出'))
    return _task('blackflow', '黑流树海连刷', severity, label, message or '无消息',
                 updated=updated, detail=detail, link=link, alerts=alerts)


def _sami_progress(sample):
    """Consume the monitor's settled rows, including resumed fights, once."""
    fights = sample.get('fights')
    if not isinstance(fights, list):
        fights = []
    rows = [row for row in fights if isinstance(row, list) and len(row) == 3
            and all(isinstance(field, str) for field in row)]
    parts = []
    floor = sample.get('floor')
    if isinstance(floor, str) and floor:
        parts.append(floor)
    if not rows:
        return '', parts
    results = [row[2] for row in rows]
    manual = results.count('胜利（手动接管）')
    wins = results.count('胜利') + manual
    parts.append(f"本局 {wins} 胜 {results.count('失败')} 负")
    if manual:
        parts.append(f'含手动 {manual} 场')
    _, stage, result = rows[-1]
    if result not in ('作战中', '待结算', '待核实'):
        return '', parts
    message = f'{stage} · {result}'
    kills = sample.get('kills')
    if result == '作战中' and isinstance(kills, str) and kills:
        message += f' · 击杀 {kills}'
    return message, parts


def _sami_live(base, state, moment, updated, message, detail):
    run = state.get('run_id')
    sample = _read(base / 'monitor.json')
    alerts = []
    link = None
    label = '运行中'
    if run and isinstance(sample, dict) and sample.get('run') == run:
        at = _stamp(sample.get('at'))
        if (not at or abs(moment - at) > SAMI_MONITOR_MAX_AGE
                or sample.get('watching') is False):
            label = '监控过期'
            alerts.append(_alert(f'sami:monitor:{run}', 'warn',
                                 '探索进程仍在，实时监控已停止或时间异常。请核对监控进程。'))
        elif sample.get('state') == 'running' and (not updated or at >= updated):
            current, parts = _sami_progress(sample)
            message = current or message
            detail = ' · '.join(filter(None, [detail, *parts]))
            updated = at
            if (base / '银凇实时进度.html').is_file():
                link = '../sami/银凇实时进度.html'
            if sample.get('health') == '长时间没有进展，需核实':
                label = '进展待核实'
                alerts.append(_alert(f'sami:stalled:{run}', 'warn',
                                     '监控仍在更新，但长时间没有进展。请核对战斗画面和日志。'))
    if not alerts and updated and moment - updated > dt.timedelta(minutes=13):
        label = '进展待核实'
        alerts.append(_alert(f'sami:stalled:{run}', 'warn',
                             '超过 13 分钟未收到新进度，请核对探索记录和游戏画面。'))
    return _task('sami', '银凇止境托管', 'warn' if alerts else 'running', label, message,
                 updated=updated, detail=detail, link=link, alerts=alerts)


def sami_task(data, moment):
    base = Path(data) / 'sami'
    state = _read(base / 'state.json')
    resume = _read(base / 'resume.json')
    parent = _read(base / 'supervisor.json')
    if (isinstance(parent, dict) and parent.get('action') == 'supervisor'
            and parent.get('chapter') == 'Sami' and identity_alive(parent)):
        try:
            stopped = (base / 'stop-current').stat().st_mtime_ns >= parent.get('session_ns', 0)
        except FileNotFoundError:
            stopped = False
        if stopped or (base / 'STOP').exists():
            return _task('sami', '银凇止境托管', 'info', '已停止', '已收到停止信号')
        return _task('sami', '银凇止境托管', 'info', parent.get('label') or '等待恢复',
                     parent.get('message') or '已释放设备，等待复核', updated=_stamp(parent.get('updated')))
    if not isinstance(state, dict) or not state:
        return _task('sami', '银凇止境托管', 'info', '未启用', '没有银凇止境记录')
    updated = _stamp(state.get('updated'))
    message = str(state.get('message') or '').strip()
    kind = state.get('state')
    same_save = (kind == 'blocked' and state.get('run_id') and isinstance(resume, dict)
                 and resume.get('run_id') == state['run_id'] and resume.get('floor'))
    detail = ''
    if same_save:
        detail = f"存档 {resume.get('date', '')} · {resume.get('floor')}"
    difficulty = _read(base / 'difficulty.json')
    if isinstance(difficulty, dict):
        bits = []
        target = difficulty.get('target')
        cleared = difficulty.get('highest_cleared')
        if type(target) is int:
            bits.append(f'目标 挑战自然 {target}')
        if type(cleared) is int and cleared > 0:
            bits.append(f'已通关最高 {cleared}')
        if bits:
            detail = ' · '.join(bits + ([detail] if detail else []))
    alerts = []
    severity, label = 'info', '空闲'
    if (base / 'STOP').exists():
        return _task('sami', '银凇止境托管', 'info', '已停止', '已收到停止信号', updated=updated,
                     detail=detail)
    # stop-current is a timestamped request scoped to one accepted run. A
    # leftover file cannot decide the status of a newer exploration.
    if kind == 'stopped' or (kind == 'blocked' and message == '已停止当前银凇连刷'):
        return _task('sami', '银凇止境托管', 'info', '已停止', message or '探索已停止',
                     updated=updated, detail=detail)
    parked = kind == 'blocked' and message.startswith('已保存银凇探索')
    if parked:
        if same_save:
            severity, label = 'info', '已存盘待续'
        else:
            severity, label = 'warn', '存档待核实'
            message = '找不到与本局匹配的续接记录，请先核对原局入口'
            alerts.append(_alert('sami:save', 'warn', message))
    elif same_save and resume.get('live') and '等待空闲后复核原局' in message:
        severity, label = 'info', '等待让行'
    elif (same_save and resume.get('recruit_retry') is True
          and message.startswith('招募停滞，已复核')):
        severity, label = 'info', '招募待续接'
    elif (same_save and resume.get('network_retry') is True
          and message.startswith('网络已恢复，已复核')):
        severity, label = 'info', '重连待续接'
    elif kind == 'running':
        if identity_alive(state):
            message = {'StartExplore': '开始探索', 'MissionCompletedFlag': '上一场胜利',
                       'MissionFailedFlag': '上一场失败', 'NextLevel': '进入新楼层',
                       'RoguelikeCombatEnd': '战斗结束，等待结算',
                       'RoguelikeSettlement': '探索结算中'}.get(message, message.replace('StageInfo ', '作战中 · '))
            return _sami_live(base, state, moment, updated, message or '正在探索', detail)
        severity, label = 'warn', '进程已退出'
        alerts.append(_alert(f'sami:stale:{state.get("run_id") or "unknown"}', 'warn',
                             '状态为 running，但记录的工作进程已退出'))
    elif kind == 'waiting':
        severity, label = 'warn', '恢复待核实'
        alerts.append(_alert('sami:waiting', 'warn', '未确认主循环仍在等待，请核实原局'))
    elif kind == 'blocked':
        severity, label = 'warn', '已阻塞'
        alerts.append(_alert('sami:blocked', 'warn',
                             f'已停止：{message or "状态阻塞"}'))
    elif kind == 'error':
        severity, label = 'warn', '出错'
        alerts.append(_alert('sami:error', 'warn', f'出错：{message or "未知原因"}'))
    elif kind == 'unverified' or (kind == 'done' and message == '本轮结束，复核入口'):
        severity, label = 'warn', '结算未核实'
        if kind == 'done':
            message = '旧记录没有整局结算，请核对当前探索进度'
        alerts.append(_alert('sami:unverified', 'warn', message))
    elif kind == 'done':
        severity, label = 'ok', '本轮结束'
    return _task('sami', '银凇止境托管', severity, label, message or '无消息',
                 updated=updated, detail=detail, alerts=alerts)


def disk_task(data, moment):
    try:
        free = shutil.disk_usage(str(data)).free
    except OSError:
        return _task('disk', '磁盘空间', 'info', '未知', '无法读取磁盘剩余空间')
    gib = free / (1024 ** 3)
    severity = 'warn' if free < 2 * 1024 ** 3 else 'ok'
    alerts = []
    if severity == 'warn':
        alerts.append(_alert('disk:low', 'warn', f'磁盘剩余仅 {gib:.1f} GiB，低于 2 GiB 保护线'))
    return _task('disk', '磁盘空间', severity, '充足' if severity == 'ok' else '偏低',
                 f'磁盘剩余 {gib:.1f} GiB', alerts=alerts)


# --- aggregation ------------------------------------------------------------

def _next_events(data, moment):
    events = []
    try:
        at = duty.next_care(moment)
        events.append({'at': at.isoformat(timespec='seconds'), 'label': '早晚托管',
                       'note': '08:00 / 20:00 固定时段'})
    except Exception:  # pragma: no cover - defensive only
        pass
    shift = _read(Path(data) / 'shift243' / 'schedule.json')
    if (isinstance(shift, dict) and shift.get('enabled')
            and not (Path(data) / 'shift243' / 'PAUSE').exists() and not _shift_job_disabled(data)):
        try:
            item = duty.shift_next(shift, moment.timestamp())
        except Exception:  # pragma: no cover - defensive only
            item = None
        if item:
            kind, stamp = item
            at = _quarter(dt.datetime.fromtimestamp(stamp, duty.CST))
            if at >= moment:
                events.append({'at': at.isoformat(timespec='seconds'),
                               'label': '基建换班' if kind == 'switch' else '整理宿舍',
                               'note': '243 双班自动排班'})
    mastery = _read(Path(data) / 'mastery' / 'state.json')
    if isinstance(mastery, dict) and not (Path(data) / 'mastery' / 'PAUSE').exists():
        at = _stamp(mastery.get('next_check_after'))
        if at and at >= moment:
            events.append({'at': at.isoformat(timespec='seconds'), 'label': '训练室检查',
                           'note': '到点核查并续训'})
    events.sort(key=lambda item: item['at'])
    return events[:8]


def collect(*, root=None, data=None, now=None):
    """Build one snapshot.  Pure read: no lock, no device, no task start."""
    root = Path(root) if root is not None else ROOT
    data = Path(data) if data is not None else root / 'runtime'
    moment = duty.local(now)
    tasks = [
        worker_task(data, moment),
        care_task(data, moment),
        shift_task(data, moment),
        mastery_task(data, moment),
        blackflow_task(data, moment),
        sami_task(data, moment),
        disk_task(data, moment),
    ]
    alerts = []
    for task in tasks:
        alerts.extend(task.pop('alerts', []))
    alerts.sort(key=lambda item: (-SEVERITY_ORDER.get(item.get('level'), 0), item['task'], item['key']))
    top = max((SEVERITY_ORDER.get(task['severity'], 0) for task in tasks), default=0)
    if top >= 3:
        overall = 'error'
    elif any(task['severity'] == 'warn' for task in tasks):
        overall = 'warning'
    elif any(task['severity'] == 'running' for task in tasks):
        overall = 'running'
    else:
        overall = 'ok'
    links = [{'label': 'AutoStory 控制台', 'href': 'http://127.0.0.1:18741/'}]
    for task in tasks:
        if task.get('link'):
            links.append({'label': task['label'] + '详情', 'href': task['link']})
    return {
        'schema': 1,
        'application': 'MAA-AutoStory',
        'version': __version__,
        'generated_at': moment.isoformat(timespec='seconds'),
        'overall': overall,
        'overall_label': OVERALL_LABELS[overall],
        'alerts': alerts,
        'tasks': tasks,
        'next': _next_events(data, moment),
        'links': links,
    }


# --- optional webhook -------------------------------------------------------

def load_webhook(root):
    """Validated webhook settings from ops.json, or None when not enabled."""
    config = _read(Path(root) / 'ops.json', {})
    hook = config.get('webhook') if isinstance(config, dict) else None
    if not isinstance(hook, dict) or hook.get('enabled') is not True:
        return None
    url = hook.get('url')
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return None
    cooldown = hook.get('cooldown_minutes', 60)
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or cooldown < 0:
        cooldown = 60
    timeout = hook.get('timeout_seconds', 8)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 60:
        timeout = 8
    return {'url': url.strip(), 'cooldown': float(cooldown) * 60.0, 'timeout': float(timeout)}


def _post_json(url, payload, timeout=8.0):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request = urllib_request.Request(
        url, data=body, method='POST',
        headers={'Content-Type': 'application/json; charset=utf-8',
                 'User-Agent': 'AutoStory-Ops/1'})
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            response.read(512)
            return 200 <= response.status < 300
    except Exception:
        return False


def maybe_notify(root, data, snapshot, previous, moment):
    """Send new/still-active alerts to the configured webhook, with cooldown.

    Returns True only when a request was attempted and accepted.  Any error is
    swallowed: notification must never break the scheduler or the report.
    """
    hook = load_webhook(root)
    if not hook:
        return False
    state_path = Path(data) / 'ops' / 'notify-state.json'
    state = _read(state_path, {})
    sent = state.get('sent') if isinstance(state, dict) else {}
    if not isinstance(sent, dict):
        sent = {}
    prev = previous if isinstance(previous, dict) else {}
    previous_keys = {a.get('key') for a in prev.get('alerts', []) if isinstance(a, dict)}
    current_keys = {a['key'] for a in snapshot.get('alerts', [])}
    current_time = moment.timestamp()
    due = []
    for alert in snapshot.get('alerts', []):
        if alert.get('level') not in ('warn', 'error'):
            continue
        last = sent.get(alert['key'])
        unannounced = alert['key'] not in previous_keys
        stale = not isinstance(last, (int, float)) or current_time - last >= hook['cooldown']
        if unannounced or stale:
            due.append(alert)
    resolved = [a for a in prev.get('alerts', [])
                if isinstance(a, dict) and a.get('key') not in current_keys]
    if not due and not resolved:
        return False
    payload = {
        'source': 'AutoStory 值班台',
        'at': snapshot.get('generated_at'),
        'overall': snapshot.get('overall'),
        'alerts': [{'task': a['task'], 'label': a['label'], 'level': a['level'],
                    'message': a['message']} for a in due],
        'resolved': [{'task': a.get('task'), 'label': a.get('label'),
                      'message': a.get('message')} for a in resolved],
    }
    if not _post_json(hook['url'], payload, hook['timeout']):
        return False
    for alert in due:
        sent[alert['key']] = current_time
    for alert in resolved:
        sent.pop(alert.get('key'), None)
    write_json(state_path, {'sent': sent, 'last_at': moment.isoformat(timespec='seconds')})
    return True


# --- HTML page --------------------------------------------------------------

def render_html(snapshot, *, live=False):
    esc = html.escape
    opened = set(snapshot.get('opened') or [])
    cards = []
    # Put live progress in the first viewport. Alerts already have a separate summary.
    order = {'running': 0, 'error': 1, 'warn': 2, 'ok': 3, 'info': 4}
    for task in sorted(snapshot.get('tasks', []), key=lambda t: order.get(t.get('severity'), 4)):
        alerts = [a for a in snapshot.get('alerts', []) if a.get('task') == task.get('id')]
        alert_html = ''
        if alerts:
            items = ''.join(f'<li class="{esc(a.get("level", "warn"))}">{esc(a["message"])}</li>'
                            for a in alerts)
            alert_html = f'<ul class="task-alerts">{items}</ul>'
        detail = f'<p class="detail">{esc(task["detail"])}</p>' if task.get('detail') else ''
        link = ''
        if task.get('link'):
            link = f'<a class="task-link" href="{esc(task["link"])}">查看详情 →</a>'
        stamp = ''
        if task.get('updated'):
            at = _stamp(task['updated'])
            if at:
                stamp = f'<span class="stamp">更新于 {esc(at.strftime("%m-%d %H:%M"))}</span>'
        cards.append(
            f'<article class="card {esc(task.get("severity", "ok"))}">'
            f'<div class="card-head"><h2>{esc(task.get("label", ""))}</h2>'
            f'<span class="pill">{esc(task.get("state_label", ""))}</span></div>'
            f'<p class="message">{esc(task.get("message", ""))}</p>'
            f'{alert_html}{detail}'
            f'<div class="card-foot">{stamp}{link}</div>'
            f'</article>')
    alert_block = ''
    if snapshot.get('alerts'):
        rows = []
        for alert in snapshot['alerts']:
            flag = '<span class="new">新</span>' if alert.get('key') in opened else ''
            rows.append(f'<li class="{esc(alert.get("level", "warn"))}">{flag}'
                        f'<strong>{esc(alert.get("label", ""))}</strong> '
                        f'{esc(alert.get("message", ""))}</li>')
        alert_block = (f'<section class="alerts"><h2>需要处理 '
                       f'<span class="count">{len(snapshot["alerts"])}</span></h2>'
                       f'<ul>{"".join(rows)}</ul></section>')
    next_rows = []
    for item in snapshot.get('next', []):
        at = _stamp(item.get('at'))
        when = at.strftime('%m-%d %H:%M') if at else item.get('at', '')
        next_rows.append(f'<li><time>{esc(when)}</time><span class="next-label">{esc(item.get("label", ""))}'
                         f'</span><span class="next-note">{esc(item.get("note", ""))}</span></li>')
    next_block = '<section class="next"><h2>接下来</h2><ul>' + ''.join(next_rows) + '</ul></section>' \
        if next_rows else ''
    links = ' · '.join(f'<a href="{esc(item.get("href", ""))}">{esc(item.get("label", ""))}</a>'
                       for item in snapshot.get('links', []))
    updated = ''
    stamp = _stamp(snapshot.get('generated_at'))
    if stamp:
        updated = stamp.strftime('%Y-%m-%d %H:%M:%S')
    refresh = ('本机实时查看 · 每 10 秒读取一次' if live else
               '离线快照 · 页面每 30 秒自动刷新，数据以生成时间为准')
    script = ('<script src="/refresh.js"></script>' if live else
              '<script>setTimeout(function () { location.reload(); }, 30000);</script>')
    source = '直接读取本机任务记录' if live else '数据来自 runtime/ops/status.json'
    review_link = '<a class="task-link" href="/review">肉鸽复盘 →</a>' if live else ''
    return _PAGE.replace('__TITLE__', 'AutoStory 值班台').replace('__REVIEW__', review_link).replace(
        '__REFRESH__', refresh).replace('__SCRIPT__', script).replace('__SOURCE__', source).replace(
        '__STYLE__', _STYLE).replace('__GENERATED__', esc(updated)).replace(
        '__VERSION__', esc(str(snapshot.get('version', '')))).replace(
        '__OVERALL__', esc(snapshot.get('overall', 'ok'))).replace(
        '__OVERALL_LABEL__', esc(snapshot.get('overall_label', ''))).replace(
        '__ALERTS__', alert_block).replace('__CARDS__', ''.join(cards)).replace(
        '__NEXT__', next_block).replace('__LINKS__', links)


_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>__STYLE__</style>
</head>
<body>
<main>
<header>
  <div><h1>AutoStory 值班台</h1>__REVIEW__
  <p class="sub">生成于 __GENERATED__ · 版本 __VERSION__ · __REFRESH__</p></div>
  <span class="overall __OVERALL__">__OVERALL_LABEL__</span>
</header>
<p class="alerts" id="notice" role="status" hidden></p>
__ALERTS__
<section class="grid">__CARDS__</section>
__NEXT__
<footer>__LINKS__ · <span class="hint">只读汇总，不操作模拟器 · __SOURCE__</span></footer>
</main>
__SCRIPT__
</body>
</html>
"""

_STYLE = """
:root { color-scheme: dark; --bg: #0e1110; --panel: #171c19; --line: #2a332d;
  --text: #e7ece5; --muted: #93a096; --accent: #b6e84c; --warn: #f0c452; --err: #ff7b6b; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.55 "Segoe UI", "Microsoft YaHei", sans-serif; }
main { max-width: 1180px; margin: 0 auto; padding: 28px 22px 48px; }
header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px;
  border-bottom: 1px solid var(--line); padding-bottom: 18px; margin-bottom: 22px; }
h1 { margin: 0; font-size: 26px; letter-spacing: .04em; }
h2 { margin: 0; font-size: 16px; }
.sub { color: var(--muted); margin: 6px 0 0; font-size: 13px; }
.overall { padding: 7px 14px; border-radius: 999px; font-weight: 600; white-space: nowrap;
  border: 1px solid var(--line); }
.overall.ok { color: var(--accent); border-color: #3d5523; }
.overall.running { color: #8fd3ff; border-color: #29465a; }
.overall.warning { color: var(--warn); border-color: #5a4b22; }
.overall.error { color: var(--err); border-color: #5c2d28; }
.alerts { background: #221b12; border: 1px solid #5a4b22; border-radius: 12px;
  padding: 14px 18px; margin-bottom: 22px; }
.alerts h2 { color: var(--warn); margin-bottom: 8px; }
.alerts .count { background: var(--warn); color: #171c19; border-radius: 999px;
  padding: 1px 7px; font-size: 12px; }
.alerts ul { margin: 0; padding-left: 20px; }
.alerts li { margin: 4px 0; }
.alerts li.error { color: var(--err); }
.alert-icon { margin-right: 4px; }
.new { display: inline-block; background: var(--warn); color: #171c19; font-size: 11px;
  border-radius: 4px; padding: 0 5px; margin-right: 6px; font-weight: 700; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(320px, 100%), 1fr)); gap: 14px; }
.card { background: var(--panel); border: 1px solid var(--line); border-left: 4px solid var(--line);
  border-radius: 10px; padding: 14px 16px; }
.card.ok { border-left-color: var(--accent); }
.card.running { border-left-color: #6cb8e6; }
.card.warn { border-left-color: var(--warn); }
.card.error { border-left-color: var(--err); }
.card-head { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; }
.pill { font-size: 12px; color: var(--muted); border: 1px solid var(--line);
  border-radius: 999px; padding: 2px 9px; white-space: nowrap; }
.card.ok .pill { color: var(--accent); }
.card.warn .pill { color: var(--warn); }
.card.error .pill { color: var(--err); }
.message { margin: 10px 0 4px; }
.message, .alerts, .task-alerts { overflow-wrap: anywhere; }
.detail { color: var(--muted); font-size: 12.5px; margin: 4px 0; word-break: break-word; }
.task-alerts { margin: 6px 0; padding-left: 18px; color: var(--warn); font-size: 12.5px; }
.card-foot { display: flex; justify-content: space-between; gap: 10px; margin-top: 8px;
  font-size: 12px; color: var(--muted); }
.task-link { color: var(--accent); text-decoration: none; }
.next { margin-top: 26px; }
.next ul { list-style: none; margin: 10px 0 0; padding: 0; border-top: 1px solid var(--line); }
.next li { display: flex; gap: 14px; padding: 8px 0; border-bottom: 1px solid var(--line); }
.next time { color: var(--accent); font-variant-numeric: tabular-nums; min-width: 96px; }
.next-note { color: var(--muted); font-size: 12.5px; }
footer { margin-top: 30px; color: var(--muted); font-size: 12.5px; border-top: 1px solid var(--line);
  padding-top: 12px; }
footer a { color: var(--accent); text-decoration: none; }
.hint { margin-left: 6px; }
@media (max-width: 540px) {
  main { padding: 20px 14px; }
  header { gap: 8px; }
  h1 { font-size: 21px; }
  .overall { padding: 5px 8px; font-size: 13px; }
  .next li, .card-foot { flex-wrap: wrap; gap: 4px 10px; }
  .next-note, .hint { display: block; width: 100%; margin: 0; }
}
"""


# --- report writing ---------------------------------------------------------

def write_report(*, root=None, data=None, now=None, notify=True):
    """Collect, write runtime/ops/status.json + index.html, log alert changes."""
    root = Path(root) if root is not None else ROOT
    data = Path(data) if data is not None else root / 'runtime'
    moment = duty.local(now)
    snapshot = collect(root=root, data=data, now=moment)
    ops_dir = data / 'ops'
    ops_dir.mkdir(parents=True, exist_ok=True)
    previous = _read(ops_dir / 'status.json', {})
    if not isinstance(previous, dict):
        previous = {}
    previous_keys = {a.get('key') for a in previous.get('alerts', []) if isinstance(a, dict)}
    current_keys = {a['key'] for a in snapshot['alerts']}
    snapshot['opened'] = [a['key'] for a in snapshot['alerts'] if a['key'] not in previous_keys]
    snapshot['resolved'] = [a.get('key') for a in previous.get('alerts', [])
                            if isinstance(a, dict) and a.get('key') not in current_keys]
    if snapshot['opened'] or snapshot['resolved']:
        events = []
        for alert in snapshot['alerts']:
            if alert['key'] in snapshot['opened']:
                events.append({'at': snapshot['generated_at'], 'event': 'opened',
                               **{k: alert.get(k) for k in ('key', 'level', 'task', 'label', 'message')}})
        for alert in previous.get('alerts', []):
            if isinstance(alert, dict) and alert.get('key') in snapshot['resolved']:
                events.append({'at': snapshot['generated_at'], 'event': 'resolved',
                               **{k: alert.get(k) for k in ('key', 'level', 'task', 'label', 'message')}})
        with (ops_dir / 'alerts.log').open('a', encoding='utf-8') as stream:
            for event in events:
                stream.write(json.dumps(event, ensure_ascii=False) + '\n')
    write_json(ops_dir / 'status.json', snapshot)
    page = render_html(snapshot)
    tmp = ops_dir / 'index.html.tmp'
    tmp.write_text(page, encoding='utf-8')
    os.replace(tmp, ops_dir / 'index.html')
    if notify:
        try:
            maybe_notify(root, data, snapshot, previous, moment)
        except Exception:
            pass
    return snapshot


def format_text(snapshot):
    marks = {'ok': '✓', 'info': '·', 'running': '▶', 'warn': '!', 'error': '×'}
    lines = [f"AutoStory 值班台  {snapshot.get('generated_at', '')}  [{snapshot.get('overall_label', '')}]"]
    for task in snapshot.get('tasks', []):
        lines.append(f"  {marks.get(task.get('severity'), '·')} {task.get('label')}："
                     f"{task.get('state_label')} — {task.get('message')}")
    if snapshot.get('alerts'):
        lines.append('需要处理：')
        for alert in snapshot['alerts']:
            lines.append(f"  - {alert.get('label')}：{alert.get('message')}")
    if snapshot.get('next'):
        lines.append('接下来：')
        for event in snapshot['next']:
            at = _stamp(event.get('at'))
            when = at.strftime('%m-%d %H:%M') if at else event.get('at', '')
            lines.append(f"  - {when} {event.get('label', '')}  {event.get('note', '')}".rstrip())
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m autostory.ops',
                                     description='AutoStory 只读值班台')
    parser.add_argument('command', nargs='?', default='status',
                        choices=('status', 'page', 'check', 'watch'))
    parser.add_argument('--root', type=Path)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--interval', type=int, default=60, help='watch 刷新间隔（秒）')
    parser.add_argument('--cycles', type=int, default=0, help='watch 最多刷新次数；0 为不限')
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    data = root / 'runtime'
    if args.command == 'watch':
        cycles = 0
        while True:
            write_report(root=root, data=data)
            cycles += 1
            if args.cycles and cycles >= args.cycles:
                break
            if (data / 'ops' / 'STOP').exists():
                break
            time.sleep(max(5, args.interval))
        return 0
    snapshot = write_report(root=root, data=data)
    page = data / 'ops' / 'index.html'
    if args.command == 'page':
        print(f'值班台页面：{page}')
        return 0
    if args.command == 'check':
        if args.json:
            print(json.dumps(snapshot['alerts'], ensure_ascii=False, indent=2))
        else:
            print(format_text(snapshot))
        return 1 if snapshot['alerts'] else 0
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    else:
        print(format_text(snapshot))
        print(f'值班台页面：{page}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
