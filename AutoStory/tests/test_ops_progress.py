"""Offline regressions for cross-run status and unattended reports."""
import datetime as dt
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import quote

from autostory import ops, ops_view, runtime_state


class ProgressTests(unittest.TestCase):
    now = dt.datetime.fromisoformat('2026-12-26T21:00:00+08:00')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.claim = runtime_state.make_identity(
            'roguelike', 'Sami', started=(self.now - dt.timedelta(minutes=10)).isoformat())

    def put(self, path, **obj):
        target = self.data / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(obj), encoding='utf-8')

    def test_new_worker_must_not_inherit_another_runs_result(self):
        self.put('worker.json', **self.claim)
        old = dict(run_id='old', message='上一局未通关', updated='2026-12-23T15:56:33+08:00',
                   finished='2026-12-23T15:56:33+08:00', error='old', state='done', spent=72)
        self.put('status.json', **old)
        status, running = runtime_state.reconcile_status(old, self.data)
        self.assertTrue(running)
        self.assertEqual(status, dict(self.claim, state='running'))
        worker = ops.worker_task(self.data, self.now)
        self.assertNotIn('未通关', worker['message'])
        self.assertEqual(worker['updated'], self.claim['started'])

    def test_claim_before_first_status_is_visible(self):
        self.put('worker.json', **self.claim)
        worker = ops.worker_task(self.data, self.now)
        self.assertEqual(worker['severity'], 'running')
        self.assertIn('银凇', worker['message'])

    def test_same_run_final_state_preserved(self):
        self.put('worker.json', **self.claim)
        self.put('status.json', **self.claim, state='done', message='已完成')
        self.assertEqual(ops.worker_task(self.data, self.now)['message'], '已完成')

    def test_care_counts_verified_fights_and_reads_only_one_result(self):
        for day in range(1, 26):
            self.put(f'care/202612{day:02}-20/result.json', state='done')
        self.put('care/20261226-20/result.json', state='done', spent=72, remaining=1,
                 fights=[dict(verified=3, requested=3), dict(verified=1, requested=1)])
        with patch.object(ops, '_read', wraps=ops._read) as read:
            task = ops.care_task(self.data, self.now)
        self.assertIn('4 场', task['message'])
        self.assertIn('72 理智', task['message'])
        self.assertEqual(read.call_count, 1)

    def test_care_does_not_invent_results_when_batches_incomplete(self):
        self.put('care/20261226-20/result.json', state='stopped', spent=18,
                 fights=[dict(verified=1, requested=3), {}, None, dict(verified=True)])
        task = ops.care_task(self.data, self.now)
        self.assertIn('已核实 1 场', task['message'])
        self.assertIn('待核实', task['message'])
        self.assertEqual(task['severity'], 'warn')

    def test_chained_error_not_replaced_by_subsequent_yield(self):
        log = ('2026-12-25T14:00:02 Traceback (most recent call last):\n'
               'ValueError: old\n\nTraceback (most recent call last):\n'
               'DeviceUnavailableError: 实例未就绪\n\n'
               '2026-12-25T15:45:15 当前页面不适合换班，未操作\n')
        error = ops._shift_error(log)
        self.assertEqual(error['message'], 'DeviceUnavailableError: 实例未就绪')
        self.assertEqual(error['at'].isoformat(), '2026-12-25T14:00:02+08:00')
        self.assertIsNone(ops._shift_error(log + '2026-12-25T16:00:00 宿舍已确认\n'))

    def test_overdue_switch_never_lists_past_rest_as_next(self):
        self.put('shift243/schedule.json', enabled=True, active=1, mid_done=False,
                 rest_at=self.now.timestamp()-25000, switch_at=self.now.timestamp()-7200)
        task = ops.shift_task(self.data, self.now)
        self.assertEqual(task['state_label'], '待换班')
        self.assertNotIn('下一安排', task['detail'])

    def monitor(self, **extra):
        self.put('sami/state.json', **self.claim, state='running', message='StageInfo 测试关',
                 updated=(self.now - dt.timedelta(minutes=1)).isoformat())
        fields = dict(at=self.now.isoformat(), run=self.claim['run_id'], state='running',
                      watching=True, health='运行中', floor='初霜湖泽', kills='6 / 20',
                      fights=[['20:50', '甲', '胜利'], ['20:52', '乙', '胜利（手动接管）'],
                              ['20:54', '丙', '失败'], ['20:59', '测试关', '作战中']])
        self.put('sami/monitor.json', **{**fields, **extra})
        (self.data / 'sami/银凇实时进度.html').touch()
        return ops.sami_task(self.data, self.now)

    def test_sami_only_counts_settled_battles(self):
        task = self.monitor()
        self.assertIn('初霜湖泽', task['detail'])
        self.assertIn('2 胜 1 负', task['detail'])
        self.assertIn('手动 1', task['detail'])
        self.assertIn('6 / 20', task['message'])
        self.assertIn('银凇实时进度', task['link'])
        self.assertEqual(task['severity'], 'running')

    def test_other_run_monitor_and_resume_are_ignored(self):
        self.put('sami/resume.json', run_id='old', floor='旧存档')
        task = self.monitor(run='old', health='长时间没有进展，需核实')
        self.assertNotIn('旧存档', task['detail'])
        self.assertNotIn('初霜湖泽', task['detail'])
        self.assertIsNone(task['link'])
        self.assertFalse(task['alerts'])

    def test_stale_monitor_distinct_from_stalled_game(self):
        task = self.monitor(at=self.claim['started'])
        self.assertEqual(task['state_label'], '监控过期')
        self.assertNotIn('6 / 20', task['message'])
        self.assertIsNone(task['link'])
        frozen = self.monitor(health='长时间没有进展，需核实')
        self.assertEqual(frozen['state_label'], '进展待核实')
        self.assertNotEqual(task['alerts'][0]['key'], frozen['alerts'][0]['key'])
        self.assertFalse(self.monitor()['alerts'])

    def test_older_monitor_sample_cannot_overwrite_newer_stage(self):
        task = self.monitor(at=(self.now - dt.timedelta(seconds=62)).isoformat())
        self.assertNotIn('6 / 20', task['message'])
        self.assertFalse(task['alerts'])

    def test_malformed_monitor_does_not_break_report(self):
        self.monitor(fights=[None, ['one'], [1, {}, []]], floor={}, kills={})
        self.assertIn('银凇止境', ops.render_html(ops.collect(data=self.data, now=self.now)))

    def test_saved_game_requires_matching_resume_ticket(self):
        self.put('sami/state.json', **self.claim, state='blocked', message='已保存银凇探索，等待定时任务')
        self.put('sami/resume.json', run_id='other', floor='旧存档')
        task = ops.sami_task(self.data, self.now)
        self.assertEqual(task['severity'], 'warn')
        self.assertNotIn('旧存档', task['detail'])

    def test_missing_care_cannot_be_hidden_by_future_directory(self):
        self.put('care/20261227-08/result.json', state='done', spent=18)
        self.assertEqual(ops.care_task(self.data, self.now)['state_label'], '未执行')

    def test_only_acknowledged_current_stop_suppresses_failure(self):
        self.put('sami/state.json', state='blocked', message='已停止当前银凇连刷')
        stopped = ops.sami_task(self.data, self.now)
        self.assertEqual(stopped['state_label'], '已停止')
        self.assertFalse(stopped['alerts'])
        (self.data / 'sami/stop-current').touch()
        self.put('sami/state.json', state='blocked', message='无法进入地图')
        self.assertEqual(ops.sami_task(self.data, self.now)['severity'], 'warn')
        self.monitor()
        self.assertEqual(ops.sami_task(self.data, self.now)['severity'], 'running')

    def test_unverified_batch_warns_even_in_done_record(self):
        self.put('care/20261226-20/result.json', state='done', fights=[dict(requested=3, verified=0)])
        task = ops.care_task(self.data, self.now)
        self.assertEqual(task['severity'], 'warn')
        self.assertIn('已核实 0 场', task['message'])

    def test_new_start_without_monitor_can_detect_missing_progress(self):
        self.put('sami/state.json', **self.claim, state='running', updated=self.claim['started'])
        self.assertFalse(ops.sami_task(self.data, self.now)['alerts'])
        later = self.now + dt.timedelta(minutes=4)
        self.assertEqual(ops.sami_task(self.data, later)['state_label'], '进展待核实')

    def test_exit_has_priority_over_old_monitor(self):
        self.monitor()
        state = dict(self.claim, pid_created=-1, state='running')
        self.put('sami/state.json', **state)
        task = ops.sami_task(self.data, self.now)
        self.assertEqual(task['state_label'], '进程已退出')
        self.assertIsNone(task['link'])

    def test_idle_viewer_shuts_down(self):
        with ops_view.Viewer(self.data) as server:
            server.timeout = 0.02
            thread = Thread(target=server.run, args=(0.04,), daemon=True)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_loopback_viewer_refreshes_without_writes_or_notifications(self):
        self.put('status.json', state='done', message='上一轮')
        with ops_view.Viewer(self.data) as server, patch.object(ops, 'write_report') as writer:
            self.assertEqual(server.server_address[0], '127.0.0.1')
            worker = Thread(target=server.serve_forever, args=(0.03,), daemon=True)
            worker.start()

            def get(path, expected=200, **headers):
                conn = HTTPConnection(*server.server_address, timeout=3)
                try:
                    conn.request('GET', path, headers=headers)
                    response = conn.getresponse()
                    self.assertEqual(response.status, expected)
                    if expected == 200:
                        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                    return response.read().decode()
                finally:
                    conn.close()

            try:
                self.assertIn('上一轮', get('/'))
                self.put('status.json', state='done', message='新结果<script>')
                fresh = get('/')
                self.assertIn('新结果&lt;script&gt;', fresh)
                self.assertIn('/refresh.js', fresh)
                self.assertIn('href="/review"', fresh)
                self.assertIn('肉鸽复盘', get('/review'))
                get('/review', 403, Host='example.test')
                get('/review?path=worker.json', 404)
                self.assertIn('fetch(', get('/refresh.js'))
                get('/', 403, Host='example.test')
                get('/', 403, **{'Sec-Fetch-Site': 'cross-site'})
                get('/status.json', 404)
                get('/sami/%2e%2e/status.json', 404)
                get('/ops.json', 404)
                for path in ops_view.REPORTS:
                    report = self.data / path[1:]
                    report.parent.mkdir(exist_ok=True)
                    report.write_text('详情', encoding='utf-8')
                    self.assertEqual(get(quote(path)), '详情')
                writer.assert_not_called()
                self.assertFalse((self.data / 'ops').exists())
            finally:
                server.shutdown()
                worker.join(2)
