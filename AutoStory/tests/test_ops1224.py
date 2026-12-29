"""Offline tests for the 0.9.68 duty arbitration, care retry and ops console.

No emulator or device is touched: state files live in temporary directories.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from autostory import duty, ops


def when(value):
    return dt.datetime.fromisoformat(value)


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def state_root(tmp):
    root = Path(tmp)
    data = root / 'runtime'
    data.mkdir(parents=True, exist_ok=True)
    return root, data


def shift_state(**extra):
    base = dict(enabled=True, active=1, pending_rest=False, mid_done=True,
                switched_at=when('2026-12-24T08:16:12+08:00').timestamp(),
                switch_at=when('2026-12-24T18:16:12+08:00').timestamp(),
                rest_at=when('2026-12-24T13:16:12+08:00').timestamp(),
                rested_at=when('2026-12-24T13:32:05+08:00').timestamp())
    base.update(extra)
    return base


class DutyTests(unittest.TestCase):
    def test_slot_boundaries_match_care(self):
        self.assertEqual(duty.care_slot(when('2026-12-24T07:59:59+08:00')), '20261223-20')
        self.assertEqual(duty.care_slot(when('2026-12-24T08:00:00+08:00')), '20261224-08')
        self.assertEqual(duty.care_slot(when('2026-12-24T19:59:59+08:00')), '20261224-08')
        self.assertEqual(duty.care_slot(when('2026-12-24T20:00:00+08:00')), '20261224-20')

    def test_window_boundaries_and_next_appointment(self):
        self.assertIsNone(duty.care_window(when('2026-12-24T07:39:59+08:00')))
        self.assertEqual(duty.care_window(when('2026-12-24T07:40:00+08:00'))['slot'],
                         '20261224-08')
        self.assertEqual(duty.care_window(when('2026-12-24T08:34:59+08:00'))['slot'],
                         '20261224-08')
        self.assertIsNone(duty.care_window(when('2026-12-24T08:35:00+08:00')))
        self.assertEqual(duty.care_window(when('2026-12-24T19:40:00+08:00'))['slot'],
                         '20261224-20')
        self.assertEqual(duty.care_window(when('2026-12-24T20:34:59+08:00'))['slot'],
                         '20261224-20')
        self.assertEqual(duty.next_care(when('2026-12-24T07:00:00+08:00')).hour, 8)
        self.assertEqual(duty.next_care(when('2026-12-24T09:00:00+08:00')).hour, 20)
        self.assertEqual(duty.next_care(when('2026-12-24T21:00:00+08:00')).day, 25)

    def test_shift_hold_prewindow_running_done_and_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            at = when('2026-12-24T07:45:00+08:00')
            self.assertEqual(duty.shift_hold(at, tmp)['reason'], '早晚托管预约时段')
            path = Path(tmp) / 'care' / '20261224-08' / 'result.json'
            put(path, {'state': 'running'})
            self.assertEqual(duty.shift_hold(at, tmp)['reason'], '早晚托管正在执行')
            put(path, {'state': 'done'})
            self.assertIsNone(duty.shift_hold(at, tmp))
            put(path, {'state': 'stopped', 'error': 'x'})
            self.assertIsNone(duty.shift_hold(at, tmp))
            put(path, {'state': 'error'})
            self.assertIsNone(duty.shift_hold(at, tmp))
            put(path, {'state': 'interrupted'})
            self.assertIsNone(duty.shift_hold(at, tmp))
            put(path, {'state': 'starting'})
            self.assertEqual(duty.shift_hold(at, tmp)['reason'], '早晚托管尚未确认结束')

    def test_shift_hold_grace_after_missing_appointment(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNotNone(duty.shift_hold(when('2026-12-24T08:09:59+08:00'), tmp))
            self.assertIsNone(duty.shift_hold(when('2026-12-24T08:10:00+08:00'), tmp))
            # A completed record is honoured immediately, even before the appointment.
            put(Path(tmp) / 'care' / '20261224-08' / 'result.json', {'state': 'done'})
            self.assertIsNone(duty.shift_hold(when('2026-12-24T07:41:00+08:00'), tmp))
            self.assertIsNone(duty.shift_hold(when('2026-12-24T13:00:00+08:00'), tmp))

    def test_shift_phase_and_next(self):
        state = dict(enabled=True, active=1, pending_rest=False, mid_done=False,
                     switch_at=1000.0, rest_at=500.0)
        self.assertEqual(duty.shift_phase(state, 499), 'wait')
        self.assertEqual(duty.shift_phase(state, 500), 'rest')
        self.assertEqual(duty.shift_phase(state, 1000), 'switch')
        self.assertEqual(duty.shift_next(state, 0), ('rest', 500.0))
        state['mid_done'] = True
        self.assertEqual(duty.shift_next(state, 0), ('switch', 1000.0))
        self.assertEqual(duty.shift_phase(dict(state, pending_rest=True), 0), 'rest')
        self.assertEqual(duty.shift_phase(dict(state, enabled=False), 0), 'disabled')
        self.assertIsNone(duty.shift_next(dict(state, enabled=False), 0))
        self.assertEqual(duty.shift_phase({}, 0), 'disabled')

    def test_care_appointment_round_trip(self):
        self.assertEqual(duty.care_appointment('20261224-08'),
                         when('2026-12-24T08:00:00+08:00'))
        self.assertEqual(duty.care_appointment('20261224-20').hour, 20)


class CareRetryTests(unittest.TestCase):
    def setUp(self):
        import care
        self.care = care

    def test_only_contention_is_retryable(self):
        from autostory.runtime_state import TaskBusy
        self.assertTrue(self.care.retryable(TaskBusy('x')))
        self.assertTrue(self.care.retryable(RuntimeError('模拟器正在使用，让行')))
        self.assertTrue(self.care.retryable(RuntimeError('其他任务占用模拟器，本轮让行')))
        self.assertFalse(self.care.retryable(RuntimeError('首页与关卡理智不符')))
        self.assertFalse(self.care.retryable(InterruptedError('已停止')))
        self.assertFalse(self.care.retryable(OSError('x')))

    def test_material_batch_shares_across_all_shortages_without_forecasting_real_drops(self):
        stages = {'4-2':'30023', '5-5':'30043', '3-8':'30033'}
        progress = {k+':normal':dict(state='cleared', stars=3) for k in stages}
        stocks = {m:10 for m in stages.values()}
        with patch.object(self.care, 'stage_info', return_value={'cost':18}):
            first = self.care.choose(108, stocks, progress, False)
            self.assertEqual(first, ('3-8', 2, '30033'))
            self.assertEqual(set(stocks.values()), {10})
            self.assertEqual(self.care.choose(108, stocks, progress, False, {'3-8'})[:2], ('4-2', 3))
            stocks['30043'] = 0
            self.assertEqual(self.care.choose(108, stocks, progress, False)[:2], ('5-5', 6))
            self.assertEqual(self.care.choose(35, stocks, progress, False)[:2], ('5-5', 1))
            self.assertIsNone(self.care.choose(17, stocks, progress, False))

    def test_prior_spent_only_allows_empty_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / '20261224-08'
            self.assertFalse(self.care.prior_spent(folder))
            folder.mkdir()
            self.assertFalse(self.care.prior_spent(folder))
            put(folder / 'result.json', {'fights': [], 'spent': 0})
            self.assertFalse(self.care.prior_spent(folder))
            put(folder / 'result.json', {'fights': [{'verified': 1}], 'spent': 0})
            self.assertTrue(self.care.prior_spent(folder))
            put(folder / 'result.json', {'fights': [], 'spent': 6})
            self.assertTrue(self.care.prior_spent(folder))
            (folder / 'result.json').write_text('[broken', encoding='utf-8')
            self.assertTrue(self.care.prior_spent(folder))

    def test_budget_accounts_for_confirmed_and_unsettled_fights(self):
        with patch.object(self.care, 'settings', return_value={'max_sanity_per_run': 200}):
            self.assertEqual(self.care.remaining_budget(), 200)
            self.assertEqual(self.care.remaining_budget(36 + 18), 146)
            self.assertEqual(self.care.remaining_budget(200), 0)
            for bad in (True, 0.5, -1, 201):
                with self.assertRaisesRegex(RuntimeError, '续跑预算无效'):
                    self.care.remaining_budget(bad)
        with patch.object(self.care, 'settings', return_value={'max_sanity_per_run': 0}):
            with self.assertRaisesRegex(RuntimeError, '刷关预算无效'):
                self.care.remaining_budget()

    def test_unsettled_batch_is_not_a_free_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for entry in ({'step': 'fight-01-5-5'}, {'current': {'verified': 2}},
                          {'step': 'settled-01-5-5'}, {'prior_budget': 54}):
                with self.subTest(entry=entry):
                    put(folder / 'result.json', dict(entry, fights=[], spent=0))
                    self.assertTrue(self.care.prior_spent(folder))
            put(folder / 'result.json', {'step': 'check-01-5-5'})
            put(folder / 'depot.json', [])
            self.assertFalse(self.care.prior_spent(folder))
            put(folder / '01-5-5.json', {'events': [{'what': 'FightTimes'}]})
            self.assertTrue(self.care.prior_spent(folder))

    def test_old_interrupted_archive_cannot_restart_on_full_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'care'
            put(root / '20261224-08.attempt-01' / 'result.json',
                dict(state='stopped', step='fight-01-5-5', current={'verified': 2},
                     spent=0, fights=[]))
            with (patch.object(self.care, 'ROOT', root),
                  patch.object(self.care, 'now', return_value='2026-12-24T08:02:00+08:00'),
                  patch.object(self.care, 'attempt_once') as attempt,
                  patch.object(self.care, 'arm_stop_threshold')):
                with self.assertRaisesRegex(RuntimeError, '历史尝试有作战记录'):
                    self.care.run()
            attempt.assert_not_called()
            self.assertFalse((root / '20261224-08').exists())

    def test_archive_attempt_keeps_the_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / '20261224-08'
            folder.mkdir()
            (folder / 'result.json').write_text('{}', encoding='utf-8')
            target = self.care.archive_attempt(
                folder, 1, RuntimeError('模拟器正在使用，让行'))
            self.assertFalse(folder.exists())
            self.assertEqual(target.name, '20261224-08.attempt-01')
            self.assertTrue((target / 'result.json').exists())
            record = json.loads((target / 'attempt.json').read_text(encoding='utf-8'))
            self.assertEqual(record['error'], '模拟器正在使用，让行')

    def test_run_retries_contention_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'care'
            root.mkdir()
            calls = []

            def attempt(folder):
                calls.append(1)
                if len(calls) == 1:
                    folder.mkdir(parents=True)
                    put(folder / 'result.json', {
                        'state': 'stopped', 'fights': [], 'spent': 0,
                        'error': '模拟器正在使用，让行', 'step': 'home'})
                    raise RuntimeError('模拟器正在使用，让行')

            with (patch.object(self.care, 'ROOT', root),
                  patch.object(self.care, 'now', return_value='2026-12-24T08:02:00+08:00'),
                  patch.object(self.care, 'attempt_once', side_effect=attempt),
                  patch.object(self.care, 'retry_wait') as wait,
                  patch.object(self.care, 'arm_stop_threshold')):
                self.care.run()
            self.assertEqual(len(calls), 2)
            self.assertEqual(wait.call_count, 1)
            self.assertTrue((root / '20261224-08.attempt-01' / 'attempt.json').is_file())
            self.assertFalse((root / '20261224-08').exists())
            stamp = json.loads((root / 'starts/20261224-08.json').read_text(encoding='utf-8'))
            self.assertEqual((stamp['state'], stamp['attempt']), ('finished', 2))

    def test_care_preflight_failure_visible_without_reserving_slot(self):
        from autostory import ops
        when = dt.datetime.fromisoformat('2026-12-24T08:02:00+08:00')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'care'
            def fail(folder):
                self.assertEqual(ops.care_task(tmp, when)['state_label'], '启动检查中')
                raise RuntimeError('缺少本机账号或理智模板')
            with (patch.object(self.care, 'ROOT', root),
                  patch.object(self.care, 'now', return_value=when.isoformat()),
                  patch.object(self.care, 'attempt_once', side_effect=fail),
                  patch.object(self.care, 'arm_stop_threshold')):
                with self.assertRaisesRegex(RuntimeError, '模板'):
                    self.care.run()
            self.assertFalse((root / '20261224-08').exists())
            task = ops.care_task(tmp, when)
            self.assertIn('模板', task['message'])
            self.assertEqual(task['alerts'][0]['key'], 'care:preflight:20261224-08')

    def test_existing_no_spend_result_cannot_be_archived_by_second_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'care'
            result = root / '20261224-08/result.json'
            put(result, {'state': 'done', 'fights': [], 'spent': 0})
            with (patch.object(self.care, 'ROOT', root),
                  patch.object(self.care, 'now', return_value='2026-12-24T08:02:00+08:00'),
                  patch.object(self.care, 'attempt_once') as attempt,
                  patch.object(self.care, 'arm_stop_threshold')):
                self.care.run()
            attempt.assert_not_called()
            self.assertTrue(result.exists())
            self.assertFalse((root / 'starts/20261224-08.json').exists())

    def test_run_does_not_retry_after_spending_any_sanity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'care'
            root.mkdir()
            calls = []

            def attempt(folder):
                calls.append(1)
                folder.mkdir(parents=True)
                put(folder / 'result.json', {'state': 'stopped', 'fights': [{'verified': 1}],
                                             'spent': 6, 'error': '模拟器正在使用，让行'})
                raise RuntimeError('模拟器正在使用，让行')

            with (patch.object(self.care, 'ROOT', root),
                  patch.object(self.care, 'now', return_value='2026-12-24T08:02:00+08:00'),
                  patch.object(self.care, 'attempt_once', side_effect=attempt),
                  patch.object(self.care, 'retry_wait') as wait,
                  patch.object(self.care, 'arm_stop_threshold')):
                with self.assertRaises(RuntimeError):
                    self.care.run()
            self.assertEqual(len(calls), 1)
            wait.assert_not_called()
            self.assertTrue((root / '20261224-08' / 'result.json').is_file())

    def test_run_does_not_retry_unrelated_failures_or_stops(self):
        for error in (RuntimeError('首页与关卡理智不符'), InterruptedError('已停止')):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / 'care'
                root.mkdir()
                with (patch.object(self.care, 'ROOT', root),
                      patch.object(self.care, 'now',
                                   return_value='2026-12-24T08:02:00+08:00'),
                      patch.object(self.care, 'attempt_once', side_effect=error),
                      patch.object(self.care, 'retry_wait') as wait,
                      patch.object(self.care, 'arm_stop_threshold')):
                    with self.assertRaises(type(error)):
                        self.care.run()
                wait.assert_not_called()

    def test_run_stops_after_max_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'care'
            root.mkdir()
            calls = []

            def attempt(folder):
                calls.append(1)
                folder.mkdir(parents=True)
                put(folder / 'result.json', {'state': 'stopped', 'fights': [], 'spent': 0,
                                             'error': '模拟器正在使用，让行'})
                raise RuntimeError('模拟器正在使用，让行')

            with (patch.object(self.care, 'ROOT', root),
                  patch.object(self.care, 'now', return_value='2026-12-24T08:02:00+08:00'),
                  patch.object(self.care, 'attempt_once', side_effect=attempt),
                  patch.object(self.care, 'retry_wait') as wait,
                  patch.object(self.care, 'arm_stop_threshold')):
                with self.assertRaises(RuntimeError):
                    self.care.run()
            self.assertEqual(len(calls), self.care.MAX_ATTEMPTS)
            self.assertEqual(wait.call_count, self.care.MAX_ATTEMPTS - 1)


class ShiftWiringTests(unittest.TestCase):
    def setUp(self):
        import shift243
        self.shift = shift243
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / 'schedule.json'
        self.state.write_text(json.dumps({'enabled': True}), encoding='utf-8')
        self.pause = root / 'PAUSE'
        for target, value in (('STATE', self.state), ('PAUSE', self.pause)):
            patcher = patch.object(shift243, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(shift243, 'due', return_value='switch')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tick_yields_to_care_without_touching_the_device(self):
        hold = {'slot': '20261224-08', 'reason': '早晚托管预约时段',
                'appointment': when('2026-12-24T08:00:00+08:00'),
                'until': when('2026-12-24T08:35:00+08:00')}
        with (patch.object(self.shift.duty, 'shift_hold', return_value=hold),
              patch.object(self.shift, 'log') as log,
              patch.object(self.shift, 'busy') as busy,
              patch.object(self.shift, 'setup') as setup):
            self.shift.run('tick')
        busy.assert_not_called()
        setup.assert_not_called()
        self.assertIn('早晚托管优先', log.call_args.args[0])

    def test_tick_proceeds_when_care_does_not_hold(self):
        with (patch.object(self.shift.duty, 'shift_hold', return_value=None),
              patch.object(self.shift, 'log'),
              patch.object(self.shift, 'busy', side_effect=RuntimeError('occupied')) as busy,
              patch.object(self.shift, 'setup') as setup):
            with self.assertRaises(RuntimeError):
                self.shift.run('tick')
        busy.assert_called_once()
        setup.assert_not_called()


class OpsTests(unittest.TestCase):
    NOW = when('2026-12-24T13:30:00+08:00')

    def test_collect_reports_real_failure_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'status.json', {'state': 'done', 'message': '上一轮结束',
                                       'run_id': 'r1', 'action': 'run-all', 'chapter': 'ALL'})
            put(data / 'care' / '20261224-08' / 'result.json',
                {'state': 'stopped', 'error': '模拟器正在使用，让行', 'fights': [],
                 'spent': 0, 'step': 'award', 'updated': '2026-12-24T08:03:16+08:00'})
            put(data / 'blackflow' / 'loop.json',
                {'state': 'blocked', 'message': '首页账号未确认', 'completed': 52,
                 'wins': 0, 'run_id': 'abc', 'updated': '2026-12-23T15:57:08+08:00'})
            put(data / 'shift243' / 'schedule.json', shift_state())
            put(data / 'mastery' / 'state.json',
                {'active': ['桃金娘', 1, 3], 'queue': [], 'pending': None,
                 'next_check_after': '2026-12-24T14:30:25+08:00',
                 'observed': '2026-12-23T20:49:21+08:00'})
            put(data / 'sami' / 'state.json',
                {'state': 'blocked', 'message': '已保存银凇探索，等待定时任务',
                 'run_id': 's1', 'updated': '2026-12-24T00:33:09+08:00'})
            put(data / 'sami' / 'resume.json',
                {'run_id': 's1', 'date': '2026/12/23', 'floor': '积冰岩骸'})
            put(data / 'sami' / 'difficulty.json', {'target': 4, 'highest_cleared': 3})
            snapshot = ops.collect(root=root, data=data, now=self.NOW)
            tasks = {task['id']: task for task in snapshot['tasks']}
            self.assertEqual(snapshot['overall'], 'warning')
            self.assertEqual(tasks['care']['severity'], 'warn')
            self.assertIn('模拟器正在使用', tasks['care']['message'])
            self.assertEqual(tasks['blackflow']['severity'], 'warn')
            self.assertEqual(tasks['sami']['severity'], 'info')
            self.assertEqual(tasks['sami']['state_label'], '已存盘待续')
            self.assertEqual(tasks['sami']['detail'],
                             '目标 挑战自然 4 · 已通关最高 3 · 存档 2026/12/23 · 积冰岩骸')
            self.assertEqual(tasks['shift243']['severity'], 'ok')
            keys = {alert['key'] for alert in snapshot['alerts']}
            self.assertEqual(keys, {'care:failed:20261224-08', 'blackflow:blocked'})
            labels = [event['label'] for event in snapshot['next']]
            self.assertEqual(labels[0], '训练室检查')
            self.assertIn('早晚托管', labels)
            self.assertIn('基建换班', labels)

    def test_collect_handles_empty_and_corrupt_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            (data / 'status.json').write_text('{broken', encoding='utf-8')
            (data / 'care').mkdir()
            (data / 'care' / '20261224-08').mkdir()
            (data / 'care' / '20261224-08' / 'result.json').write_text('[]', encoding='utf-8')
            snapshot = ops.collect(root=root, data=data, now=self.NOW)
            self.assertIn(snapshot['overall'], ('ok', 'warning'))
            self.assertEqual(len(snapshot['tasks']), 7)
            self.assertTrue(all(task['label'] for task in snapshot['tasks']))

    def test_missing_care_slot_alerts_only_after_grace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'shift243' / 'schedule.json',
                shift_state(switch_at=when('2026-12-24T18:00:00+08:00').timestamp()))
            early = ops.collect(root=root, data=data,
                                now=when('2026-12-24T08:10:00+08:00'))
            self.assertNotIn('care:missing:20261224-08',
                             {alert['key'] for alert in early['alerts']})
            late = ops.collect(root=root, data=data,
                               now=when('2026-12-24T08:25:00+08:00'))
            self.assertIn('care:missing:20261224-08',
                          {alert['key'] for alert in late['alerts']})
            put(data / 'care' / '20261224-08' / 'result.json',
                {'state': 'done', 'fights': [{'verified': 1}], 'spent': 6,
                 'remaining': 100, 'updated': '2026-12-24T08:20:00+08:00'})
            fixed = ops.collect(root=root, data=data,
                                now=when('2026-12-24T08:26:00+08:00'))
            self.assertNotIn('care:missing:20261224-08',
                             {alert['key'] for alert in fixed['alerts']})
            self.assertEqual({task['id']: task for task in fixed['tasks']}['care']['severity'], 'ok')

    def test_shift_traceback_is_warn_until_a_success_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'shift243' / 'schedule.json',
                shift_state(switch_at=when('2026-12-24T18:00:00+08:00').timestamp()))
            put(data / 'care' / '20261224-08' / 'result.json',
                {'state': 'done', 'fights': [], 'spent': 0, 'updated': '2026-12-24T08:20:00+08:00'})
            log = data / 'shift243' / 'rotation.log'
            log.write_text('2026-12-24T08:00:10 当前页面不适合换班，未操作\n'
                           '2026-12-24T08:03:54 Traceback (most recent call last):\n'
                           '  File "shift243.py", line 1, in <module>\n'
                           'RuntimeError: 1 预设2第1人已变动 0.25\n', encoding='utf-8')
            snapshot = ops.collect(root=root, data=data,
                                   now=when('2026-12-24T08:20:00+08:00'))
            shift = {task['id']: task for task in snapshot['tasks']}['shift243']
            self.assertEqual(shift['severity'], 'warn')
            self.assertTrue(any(alert['key'].startswith('shift:error:')
                                for alert in snapshot['alerts']))
            with log.open('a', encoding='utf-8') as stream:
                stream.write('2026-12-24T08:04:50 检查 控制中枢\n'
                             '2026-12-24T08:16:12 回收站 已回读队列 1\n')
            snapshot = ops.collect(root=root, data=data,
                                   now=when('2026-12-24T08:20:00+08:00'))
            shift = {task['id']: task for task in snapshot['tasks']}['shift243']
            self.assertNotEqual(shift['severity'], 'warn')
            self.assertFalse(any(alert['key'].startswith('shift:error:')
                                 for alert in snapshot['alerts']))

    def test_shift_overdue_and_mastery_overdue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'shift243' / 'schedule.json', shift_state(
                switch_at=when('2026-12-24T08:16:12+08:00').timestamp(),
                rest_at=when('2026-12-24T03:16:12+08:00').timestamp(),
                mid_done=True, switched_at=when('2026-12-23T22:16:12+08:00').timestamp()))
            put(data / 'mastery' / 'state.json',
                {'active': ['桃金娘', 1, 3], 'next_check_after': '2026-12-24T11:00:00+08:00',
                 'observed': '2026-12-24T08:00:00+08:00'})
            snapshot = ops.collect(root=root, data=data, now=self.NOW)
            keys = {alert['key'] for alert in snapshot['alerts']}
            self.assertIn('shift:overdue:switch', keys)
            self.assertTrue(any(key.startswith('mastery:overdue:') for key in keys))
            shift = {task['id']: task for task in snapshot['tasks']}['shift243']
            self.assertIn('已到换班时间', shift['message'])

    def test_stale_running_processes_are_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'blackflow' / 'loop.json',
                {'state': 'running', 'pid': 999999, 'pid_created': 1,
                 'run_id': 'abc', 'message': '探索中'})
            put(data / 'sami' / 'state.json',
                {'state': 'running', 'pid': 999999, 'pid_created': 1, 'run_id': 's1'})
            snapshot = ops.collect(root=root, data=data, now=self.NOW)
            tasks = {task['id']: task for task in snapshot['tasks']}
            self.assertEqual(tasks['blackflow']['state_label'], '进程已退出')
            self.assertEqual(tasks['sami']['state_label'], '进程已退出')
            keys = {alert['key'] for alert in snapshot['alerts']}
            self.assertIn('blackflow:stale:abc', keys)
            self.assertIn('sami:stale:s1', keys)

    def test_disk_low_is_reported(self):
        class Usage:
            free = 1024
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            with patch.object(ops.shutil, 'disk_usage', return_value=Usage()):
                snapshot = ops.collect(root=root, data=data, now=self.NOW)
            keys = {alert['key'] for alert in snapshot['alerts']}
            self.assertIn('disk:low', keys)

    def test_html_escapes_state_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'blackflow' / 'loop.json',
                {'state': 'blocked', 'message': '<script>alert(1)</script>', 'run_id': 'x'})
            snapshot = ops.collect(root=root, data=data, now=self.NOW)
            page = ops.render_html(snapshot)
            self.assertNotIn('<script>alert(1)</script>', page)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)
            self.assertIn('AutoStory 值班台', page)
            self.assertIn('每 30 秒自动刷新', page)

    def test_write_report_preserves_transition_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'care' / '20261224-08' / 'result.json',
                {'state': 'stopped', 'error': '模拟器正在使用，让行', 'fights': [],
                 'spent': 0, 'updated': '2026-12-24T08:03:16+08:00'})
            first = ops.write_report(root=root, data=data,
                                     now=when('2026-12-24T08:30:00+08:00'), notify=False)
            self.assertTrue((data / 'ops' / 'status.json').is_file())
            self.assertTrue((data / 'ops' / 'index.html').is_file())
            self.assertEqual(first['opened'], ['care:failed:20261224-08'])
            lines = (data / 'ops' / 'alerts.log').read_text(encoding='utf-8').splitlines()
            self.assertEqual([json.loads(line)['event'] for line in lines], ['opened'])
            second = ops.write_report(root=root, data=data,
                                      now=when('2026-12-24T08:31:00+08:00'), notify=False)
            self.assertEqual(second['opened'], [])
            self.assertEqual(second['resolved'], [])
            lines = (data / 'ops' / 'alerts.log').read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 1)
            put(data / 'care' / '20261224-08' / 'result.json',
                {'state': 'done', 'fights': [], 'spent': 0,
                 'updated': '2026-12-24T09:00:00+08:00'})
            third = ops.write_report(root=root, data=data,
                                     now=when('2026-12-24T09:01:00+08:00'), notify=False)
            self.assertEqual(third['resolved'], ['care:failed:20261224-08'])
            lines = (data / 'ops' / 'alerts.log').read_text(encoding='utf-8').splitlines()
            self.assertEqual([json.loads(line)['event'] for line in lines],
                             ['opened', 'resolved'])

    def test_cli_status_json_page_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(data / 'blackflow' / 'loop.json',
                {'state': 'blocked', 'message': '首页账号未确认', 'run_id': 'x'})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ops.main(['status', '--root', str(root), '--json']), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload['overall'], 'warning')
            self.assertTrue((data / 'ops' / 'index.html').is_file())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ops.main(['check', '--root', str(root)]), 1)
            self.assertIn('黑流树海连刷', out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ops.main(['page', '--root', str(root)]), 0)
            self.assertIn('index.html', out.getvalue())


class NotifyTests(unittest.TestCase):
    MOMENT = when('2026-12-24T08:30:00+08:00')

    def assert_error_count(self, status, data, now):
        return ops.write_report(root=status, data=data, now=now)

    def test_webhook_requires_explicit_enabled_and_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            self.assertIsNone(ops.load_webhook(root))
            put(root / 'ops.json', {'webhook': {'enabled': False, 'url': 'https://x'}})
            self.assertIsNone(ops.load_webhook(root))
            put(root / 'ops.json', {'webhook': {'enabled': True, 'url': 'ftp://x'}})
            self.assertIsNone(ops.load_webhook(root))
            put(root / 'ops.json', {'webhook': {'enabled': True, 'url': 'https://example.test/hook',
                                                'cooldown_minutes': 5}})
            hook = ops.load_webhook(root)
            self.assertEqual(hook['cooldown'], 300.0)
            self.assertEqual(hook['url'], 'https://example.test/hook')

    def test_webhook_sent_once_then_after_cooldown_and_on_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(root / 'ops.json', {'webhook': {'enabled': True,
                                                'url': 'https://example.test/hook',
                                                'cooldown_minutes': 10}})
            put(data / 'care' / '20261224-08' / 'result.json',
                {'state': 'done', 'fights': [], 'spent': 0,
                 'updated': '2026-12-24T08:20:00+08:00'})
            put(data / 'blackflow' / 'loop.json',
                {'state': 'blocked', 'message': '首页账号未确认', 'run_id': 'x'})
            calls = []

            def fake(url, payload, timeout=8.0):
                calls.append((url, payload, timeout))
                return True

            with patch.object(ops, '_post_json', side_effect=fake):
                ops.write_report(root=root, data=data, now=self.MOMENT)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], 'https://example.test/hook')
                self.assertEqual([a['task'] for a in calls[0][1]['alerts']], ['blackflow'])
                self.assertNotIn(str(root), json.dumps(calls[0][1], ensure_ascii=False))
                ops.write_report(root=root, data=data,
                                 now=self.MOMENT + dt.timedelta(minutes=1))
                self.assertEqual(len(calls), 1, 'unchanged alert must respect cooldown')
                ops.write_report(root=root, data=data,
                                 now=self.MOMENT + dt.timedelta(minutes=11))
                self.assertEqual(len(calls), 2, 'still-active alert is re-sent after cooldown')
                put(data / 'blackflow' / 'loop.json',
                    {'state': 'stopped', 'message': '本局已通关', 'run_id': 'x'})
                ops.write_report(root=root, data=data,
                                 now=self.MOMENT + dt.timedelta(minutes=12))
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[-1][1]['alerts'], [])
                self.assertEqual([a['task'] for a in calls[-1][1]['resolved']], ['blackflow'])

    def test_webhook_failure_is_swallowed_and_does_not_write_sent_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, data = state_root(tmp)
            put(root / 'ops.json', {'webhook': {'enabled': True,
                                                'url': 'https://example.test/hook'}})
            put(data / 'blackflow' / 'loop.json',
                {'state': 'blocked', 'message': 'x', 'run_id': 'x'})
            with patch.object(ops, '_post_json', return_value=False):
                snapshot = ops.write_report(root=root, data=data, now=self.MOMENT)
            self.assertTrue(snapshot['alerts'])
            self.assertFalse((data / 'ops' / 'notify-state.json').exists())

    def test_post_json_round_trip_to_loopback_server(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                received.append((self.path, self.headers.get('Content-Type'),
                                 json.loads(self.rfile.read(length).decode('utf-8'))))
                self.send_response(204)
                self.end_headers()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f'http://127.0.0.1:{server.server_address[1]}/hook'
            self.assertTrue(ops._post_json(url, {'source': 'x', 'alerts': []}, 3))
            self.assertEqual(received[0][0], '/hook')
            self.assertIn('application/json', received[0][1])
            self.assertEqual(received[0][2]['source'], 'x')
            self.assertFalse(ops._post_json('http://127.0.0.1:9/none', {'x': 1}, 1))
        finally:
            server.shutdown()
            worker.join()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
