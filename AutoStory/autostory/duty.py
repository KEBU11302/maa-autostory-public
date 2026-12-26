"""Shared duty windows for the independent AutoStory loops.

Standard library only and side-effect free.  This module answers one
question for the scheduled loops: does a higher-priority appointment own the
emulator right now?  It never touches the device, the task locks or any
runner state.

The first shared rule is the morning / evening care appointment (08:00 and
20:00).  ``care.py`` itself takes the ordinary task lock, so the only thing
another *scheduled* loop needs is a way to know that care has priority for a
short window around its appointment.  ``shift243`` used to start its switch
at 08:00 as well; on 2026-12-24 both loops fought over the same emulator and
the care run stopped before spending sanity, with no retry until 20:00.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

CST = dt.timezone(dt.timedelta(hours=8))
CARE_HOURS = (8, 20)
# shift243 yields to the care appointment from 20 minutes before until 35
# minutes after it.  Before the appointment it yields to reserve the home
# screen; after the appointment it yields only while a care record exists
# (running) or for the short grace period while the 08:00 automation starts.
CARE_BEFORE = dt.timedelta(minutes=20)
CARE_AFTER = dt.timedelta(minutes=35)
CARE_GRACE = dt.timedelta(minutes=10)


def local(clock=None):
    """Return an aware +08:00 datetime; a naive value is read as +08:00."""
    if clock is None:
        return dt.datetime.now(CST)
    if clock.tzinfo is None:
        return clock.replace(tzinfo=CST)
    return clock.astimezone(CST)


def care_slot(clock):
    """The slot directory name for ``clock``, matching ``care.slot``.

    Before 08:00 the previous day's 20:00 slot is current; from 20:00 the
    evening slot is current.  Slots are identified by appointment time.
    """
    clock = local(clock)
    if clock.hour < 8:
        day = clock - dt.timedelta(days=1)
        return day.strftime('%Y%m%d') + '-20'
    return clock.strftime('%Y%m%d') + ('-08' if clock.hour < 20 else '-20')


def care_appointment(slot):
    """The appointment datetime for a slot id such as ``20261224-08``."""
    day, hour = slot.rsplit('-', 1)
    return dt.datetime.strptime(day, '%Y%m%d').replace(
        hour=int(hour), minute=0, second=0, microsecond=0, tzinfo=CST)


def care_window(clock):
    """The care appointment whose [-20, +35) minute window contains clock."""
    clock = local(clock)
    for hour in CARE_HOURS:
        appointment = clock.replace(hour=hour, minute=0, second=0, microsecond=0)
        start = appointment - CARE_BEFORE
        end = appointment + CARE_AFTER
        if start <= clock < end:
            return {
                'slot': f'{appointment:%Y%m%d}-{hour:02d}',
                'hour': hour,
                'appointment': appointment,
                'start': start,
                'end': end,
            }
    return None


def next_care(clock):
    """The next 08:00 or 20:00 appointment strictly after clock."""
    clock = local(clock)
    candidates = []
    for day in (0, 1):
        base = clock + dt.timedelta(days=day)
        for hour in CARE_HOURS:
            at = base.replace(hour=hour, minute=0, second=0, microsecond=0)
            if at > clock:
                candidates.append(at)
    return min(candidates)


def read_care(runtime, slot):
    """Read ``runtime/care/<slot>/result.json``; None when absent/unreadable."""
    path = Path(runtime) / 'care' / slot / 'result.json'
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def shift_hold(clock, runtime):
    """Return a hold description while the care appointment has priority.

    ``None`` means shift243 may proceed.  A record whose state is ``done``,
    ``stopped`` or ``error`` releases the hold: care has finished (or
    failed) and must not block the 243 rotation for the rest of the window.
    A missing record keeps the hold only until ten minutes after the
    appointment, so a day without the Codex automation still gets its shifts.
    """
    clock = local(clock)
    window = care_window(clock)
    if window is None:
        return None
    record = read_care(runtime, window['slot'])
    state = record.get('state') if isinstance(record, dict) else None

    def held(reason):
        return {
            'slot': window['slot'],
            'reason': reason,
            'appointment': window['appointment'],
            'until': window['end'],
        }

    if state == 'done':
        return None
    if state in ('stopped', 'error', 'interrupted'):
        return None
    if state == 'running':
        return held('早晚托管正在执行')
    if state:
        # An unfamiliar non-empty state is not evidence that care finished.
        return held('早晚托管尚未确认结束')
    if clock < window['appointment']:
        return held('早晚托管预约时段')
    if clock < window['appointment'] + CARE_GRACE:
        return held('等待早晚托管启动')
    return None


def shift_phase(state, timestamp):
    """Mirror ``shift243.due`` without importing the GUI driver."""
    if not isinstance(state, dict) or not state.get('enabled'):
        return 'disabled'
    if state.get('pending_rest'):
        return 'rest'
    try:
        if timestamp >= state['switch_at']:
            return 'switch'
        if timestamp >= state['rest_at'] and not state.get('mid_done'):
            return 'rest'
    except (KeyError, TypeError):
        return 'disabled'
    return 'wait'


def shift_next(state, timestamp):
    """Return ``(kind, timestamp)`` for the next scheduled shift event."""
    if not isinstance(state, dict) or not state.get('enabled'):
        return None
    if state.get('pending_rest'):
        return ('rest', timestamp)
    events = []
    try:
        events.append(('switch', float(state['switch_at'])))
        if not state.get('mid_done'):
            events.append(('rest', float(state['rest_at'])))
    except (KeyError, TypeError, ValueError):
        return None
    return min(events, key=lambda item: item[1])


__all__ = ['CST', 'CARE_HOURS', 'CARE_BEFORE', 'CARE_AFTER', 'CARE_GRACE',
           'local', 'care_slot', 'care_appointment', 'care_window', 'next_care', 'read_care',
           'shift_hold', 'shift_phase', 'shift_next']
