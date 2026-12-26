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
from . import duty
from .common import DATA, ROOT, read_json, write_json
from .runtime_state import identity_alive, reconcile_status

SEVERITY_ORDER = {'ok': 0, 'info': 0, 'running': 1, 'warn': 2, 'error': 3}
OVERALL_LABELS = {'ok': '正常', 'running': '运行中', 'warning': '需要留意', 'error': '需要处理'}
CARE_SLOT = re.compile(r'^\d{8}-(?:08|20)$')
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
    if not isinstance(raw, dict) or not raw:
        return _task('worker', '推图任务', 'ok', '空闲', '没有后台推图任务记录')
    effective, _running = reconcile_status(raw, data)
    state = effective.get('state') or 'idle'
    run_id = effective.get('run_id') or ''
    updated = _stamp(effective.get('updated') or effective.get('finished')
                     or effective.get('started'))
    action = effective.get('action') or ''
    chapter = effective.get('chapter') or ''
    target = ' '.join(part for part in (action, chapter) if part)
    if state == 'running':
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


def care_task(data, moment):
    base = Path(data) / 'care'
    runs = []
    if base.is_dir():
        for folder in base.iterdir():
            if folder.is_dir() and CARE_SLOT.fullmatch(folder.name):
                record = _read(folder / 'result.json')
                runs.append((folder.name, record if isinstance(record, dict) else None))
    runs.sort(key=lambda item: item[0])
    expected = duty.care_slot(moment)
    appointment = duty.care_appointment(expected)
    latest_slot, latest = runs[-1] if runs else (None, None)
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
        fights = (record or {}).get('fights') or []
        spent = (record or {}).get('spent') or 0
        title = _slot_short(slot)
        if state == 'done':
            remaining = (record or {}).get('remaining')
            message = f'{title} 已完成：正式 {len(fights)} 场，消耗 {spent} 理智'
            if isinstance(remaining, int):
                message += f'，剩 {remaining}'
            return _task('care', '早晚托管', 'ok', '已完成', message, updated=updated,
                         detail=next_text)
        if state == 'running':
            return _task('care', '早晚托管', 'running', '运行中',
                         f"{title} 进行中：{(record or {}).get('step') or '准备'}", updated=updated,
                         detail=next_text)
        if state in ('stopped', 'error', 'interrupted'):
            reason = (record or {}).get('error') or (record or {}).get('step') or '未知原因'
            message = f'{title} 已停止：{reason}'
            return _task('care', '早晚托管', 'warn', '已停止', message, updated=updated,
                         detail=next_text,
                         alerts=[_alert(f'care:failed:{slot}', 'warn', message)])
        return _task('care', '早晚托管', 'warn', '结果不明', f'{title} 没有可用的结果记录',
                     updated=updated, detail=next_text,
                     alerts=[_alert(f'care:result:{slot}', 'warn', f'{title} 结果不明')])

    if latest_slot is not None and latest_slot >= expected:
        return evaluated(latest_slot, latest)

    # No record for the slot that should have run by now.
    overdue = moment >= appointment + CARE_MISSING_AFTER
    if overdue:
        title = _slot_short(expected)
        return _task('care', '早晚托管', 'warn', '未执行', f'{title} 时段没有执行记录',
                     detail=next_text,
                     alerts=[_alert(f'care:missing:{expected}', 'warn',
                                    f'{title} 时段没有执行记录')])
    if latest_slot is not None and latest is not None:
        # The previous slot is still the newest record; show its outcome.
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
    """Return the last unrecovered traceback from shift243's rotation log."""
    index = text.rfind('Traceback (most recent call last)')
    if index < 0:
        return None
    begin = text.rfind('\n', 0, index) + 1
    at = _stamp(text[begin:begin + 19])
    rest = text[index:]
    if any(marker in rest for marker in ('已回读队列', '宿舍已确认', '已确认队列')):
        return None
    lines = [line.strip() for line in rest.splitlines() if line.strip()]
    return {'at': at, 'message': (lines[-1] if lines else 'Traceback')[:200]}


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
    timestamp = moment.timestamp()
    phase = duty.shift_phase(state, timestamp)
    label = {1: 'A', 2: 'B'}.get(state.get('active'), '?')
    next_event = duty.shift_next(state, timestamp)
    kind_cn = {'switch': '换班', 'rest': '整理宿舍'}
    if phase in ('switch', 'rest'):
        due = _stamp(state.get('switch_at' if phase == 'switch' else 'rest_at'))
        overdue = (moment - due).total_seconds() if due else 0
        message = (f"当前 {label} 班，已到{kind_cn[phase]}时间"
                   + (f"（原定 {_hm(due, moment)}）" if due else ''))
        severity = 'warn' if overdue > SHIFT_OVERDUE.total_seconds() else 'ok'
        alerts = []
        if overdue > SHIFT_OVERDUE.total_seconds():
            alerts.append(_alert(f'shift:overdue:{phase}', 'warn',
                                 f'已超过 90 分钟未完成：{message}'))
        state_label = '待换班' if phase == 'switch' else '待整理宿舍'
        if next_event:
            at = _quarter(dt.datetime.fromtimestamp(next_event[1], duty.CST))
            detail = f'下一安排 {kind_cn[next_event[0]]} {_hm(at, moment)}'
        else:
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
        message += f"；上次操作出错（{_hm(error['at'], moment)}）"
        detail = (detail + '；' if detail else '') + error['message']
        stamp = error['at'].isoformat() if error['at'] else str(error['message'])
        alerts.append(_alert(f'shift:error:{stamp}', 'warn',
                             f"上次操作出错：{error['message']}"))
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
    link = '../blackflow/实时进度.html'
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


def sami_task(data, moment):
    base = Path(data) / 'sami'
    state = _read(base / 'state.json')
    resume = _read(base / 'resume.json')
    if not isinstance(state, dict) or not state:
        return _task('sami', '银凇止境托管', 'info', '未启用', '没有银凇止境记录')
    updated = _stamp(state.get('updated'))
    message = state.get('message') or ''
    detail = ''
    if isinstance(resume, dict) and resume.get('floor'):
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
    kind = state.get('state')
    parked = kind == 'blocked' and ('已保存' in message or '等待定时任务' in message)
    if parked:
        severity, label = 'info', '已存盘待续'
    elif kind == 'running':
        severity, label = 'running', '运行中'
        if identity_alive(state) is False:
            severity, label = 'warn', '进程已退出'
            alerts.append(_alert(f'sami:stale:{state.get("run_id") or "unknown"}', 'warn',
                                 '状态为 running，但记录的工作进程已退出'))
    elif kind == 'blocked':
        severity, label = 'warn', '已阻塞'
        alerts.append(_alert('sami:blocked', 'warn',
                             f'已停止：{message or "状态阻塞"}'))
    elif kind == 'error':
        severity, label = 'warn', '出错'
        alerts.append(_alert('sami:error', 'warn', f'出错：{message or "未知原因"}'))
    elif kind == 'done':
        severity, label = 'ok', '本轮结束'
    if (base / 'STOP').exists():
        return _task('sami', '银凇止境托管', 'info', '已停止', '已收到停止信号', updated=updated,
                     detail=detail)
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
    if isinstance(shift, dict) and shift.get('enabled') and not (Path(data) / 'shift243' / 'PAUSE').exists():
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
        'links': [
            {'label': 'AutoStory 控制台', 'href': 'http://127.0.0.1:18741/'},
            {'label': '黑流树海实时进度', 'href': '../blackflow/实时进度.html'},
        ],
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

def render_html(snapshot):
    esc = html.escape
    opened = set(snapshot.get('opened') or [])
    cards = []
    for task in snapshot.get('tasks', []):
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
    return _PAGE.replace('__TITLE__', 'AutoStory 值班台').replace(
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
  <div><h1>AutoStory 值班台</h1>
  <p class="sub">生成于 __GENERATED__ · 版本 __VERSION__ · 每 30 秒自动刷新</p></div>
  <span class="overall __OVERALL__">__OVERALL_LABEL__</span>
</header>
__ALERTS__
<section class="grid">__CARDS__</section>
__NEXT__
<footer>__LINKS__ · <span class="hint">只读汇总，不操作模拟器 · 数据来自 runtime/ops/status.json</span></footer>
</main>
<script>setTimeout(function () { location.reload(); }, 30000);</script>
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
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; }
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
