"""Offline tests for the native MAA auto-job chain (no ADB/MAA input)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from autostory import auto_jobs


class MockCore:
    def __init__(self, fail_at=None, interrupted_at=None):
        self.calls = []
        self.fail_at = fail_at
        self.interrupted_at = interrupted_at

    def run(self, task, params, timeout=600, **kwargs):
        self.calls.append({'task': task, 'params': dict(params), 'timeout': timeout})
        if task == self.interrupted_at:
            raise InterruptedError('stopped')
        if task == self.fail_at:
            raise RuntimeError('simulated failure')
        return [{'msg': 10002, 'taskchain': task}]


class ConfigTests(unittest.TestCase):
    def test_defaults_have_fixed_safe_order_and_recruit_disabled(self):
        config = auto_jobs.canonical_config()
        self.assertEqual([item['type'] for item in config['jobs']], list(auto_jobs.JOB_ORDER))
        self.assertEqual({item['type']: item['enabled'] for item in config['jobs']},
                         {'Award': True, 'Infrast': True, 'Mall': True, 'Recruit': False})
        self.assertEqual(config['push'], 'none')

    def test_input_order_is_canonicalized(self):
        config = auto_jobs.canonical_config({
            'jobs': [
                {'type': 'Recruit', 'enabled': True, 'times': 2},
                {'type': 'Award', 'enabled': False},
                {'type': 'Mall', 'enabled': True},
            ],
            'push': 'smart',
        })
        self.assertEqual([item['type'] for item in config['jobs']], list(auto_jobs.JOB_ORDER))
        self.assertEqual(next(x for x in config['jobs'] if x['type'] == 'Recruit')['times'], 2)

    def test_invalid_configuration_is_rejected(self):
        cases = (
            ({'jobs': 'bad'}, '数组'),
            ({'jobs': [{'type': 'Unknown', 'enabled': True}]}, '不支持'),
            ({'jobs': [{'type': 'Award', 'enabled': True}, {'type': 'Award', 'enabled': False}]}, '重复'),
            ({'jobs': [{'type': 'Recruit', 'enabled': True, 'times': True}]}, '1 到 99'),
            ({'jobs': [{'type': 'Award', 'enabled': 1}]}, '布尔'),
            ({'jobs': [{'type': item, 'enabled': False} for item in auto_jobs.JOB_ORDER], 'push': 'none'}, '至少启用'),
            ({'jobs': [{'type': 'Award', 'enabled': True}], 'push': 'later'}, '推图衔接'),
        )
        for value, message in cases:
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                auto_jobs.canonical_config(value)
            self.assertIn(message, str(caught.exception))

    def test_push_only_allows_an_empty_job_list(self):
        config = auto_jobs.canonical_config({
            'jobs': [{'type': item, 'enabled': False} for item in auto_jobs.JOB_ORDER],
            'push': 'smart',
        })
        self.assertEqual(config['push'], 'smart')
        self.assertFalse(any(item['enabled'] for item in config['jobs']))

    def test_save_and_load_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'auto.json'
            saved = auto_jobs.save_config({'jobs': [{'type': 'Award', 'enabled': True}], 'push': 'none'}, path)
            loaded = auto_jobs.load_config(path)
            self.assertEqual(saved, loaded)
            self.assertIn('updated', json.loads(path.read_text('utf-8')))

    def test_public_config_adds_labels_without_changing_order(self):
        value = auto_jobs.public_config()
        self.assertEqual([item['type'] for item in value['jobs']], list(auto_jobs.JOB_ORDER))
        self.assertTrue(all(item['label'] and item['description'] for item in value['jobs']))
        self.assertEqual(value['push_label'], auto_jobs.PUSH_LABELS['none'])


class TaskRequestTests(unittest.TestCase):
    def test_native_task_parameters_are_bounded(self):
        config = auto_jobs.canonical_config({
            'jobs': [
                {'type': 'Award', 'enabled': True},
                {'type': 'Infrast', 'enabled': True},
                {'type': 'Mall', 'enabled': True},
                {'type': 'Recruit', 'enabled': True, 'times': 3},
            ],
            'push': 'none',
        })
        award = auto_jobs.task_request('Award', config)
        infrast = auto_jobs.task_request('Infrast', config)
        mall = auto_jobs.task_request('Mall', config)
        recruit = auto_jobs.task_request('Recruit', config)
        self.assertEqual(award, ('Award', {}, 900))
        self.assertEqual(infrast[0], 'Infrast')
        self.assertEqual(infrast[1]['drones'], 'Money')
        self.assertEqual(set(infrast[1]['facility']), {'Mfg', 'Trade', 'Control', 'Power', 'Reception', 'Office', 'Dorm'})
        self.assertEqual(mall[0], 'Mall')
        self.assertTrue(mall[1]['shopping'])
        self.assertTrue(mall[1]['visit_friends'])
        self.assertEqual(recruit[0], 'Recruit')
        self.assertEqual(recruit[1]['times'], 3)
        self.assertEqual(recruit[1]['select'], [4])
        self.assertEqual(recruit[1]['confirm'], [3, 4])


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'result.json'
        self.workflow = patch('autostory.auto_jobs.workflow.update').start()
        self.log = patch('autostory.auto_jobs.log').start()
        self.stop = patch('autostory.auto_jobs.check_stop').start()
        self.addCleanup(patch.stopall)

    def config(self, *enabled, push='none', times=4):
        return auto_jobs.canonical_config({
            'jobs': [{'type': item, 'enabled': item in enabled,
                      **({'times': times} if item == 'Recruit' else {})}
                     for item in auto_jobs.JOB_ORDER],
            'push': push,
        })

    def test_executor_runs_fixed_order_and_persists_each_result(self):
        core = MockCore()
        result = auto_jobs.run_jobs(core, self.config('Recruit', 'Mall', 'Award'), result_path=self.path, run_id='run-1')
        self.assertEqual([call['task'] for call in core.calls], ['Award', 'Mall', 'Recruit'])
        self.assertEqual(result['completed'], ['Award', 'Mall', 'Recruit'])
        self.assertEqual(result['state'], 'done')
        saved = json.loads(self.path.read_text('utf-8'))
        self.assertEqual(saved['run_id'], 'run-1')
        self.assertEqual(saved['state'], 'done')
        self.assertEqual([item['state'] for item in saved['jobs']], ['done', 'done', 'done'])
        self.assertEqual(self.workflow.call_count, 3)
        self.assertTrue(all(call.args[0] == 'auto_jobs' for call in self.workflow.call_args_list))

    def test_failure_stops_immediately_and_names_the_job(self):
        core = MockCore(fail_at='Mall')
        with self.assertRaises(auto_jobs.AutoJobError) as caught:
            auto_jobs.run_jobs(core, self.config('Award', 'Mall', 'Recruit'), result_path=self.path)
        self.assertEqual(caught.exception.job, 'Mall')
        self.assertIn('信用商店失败', str(caught.exception))
        self.assertEqual([call['task'] for call in core.calls], ['Award', 'Mall'])
        saved = json.loads(self.path.read_text('utf-8'))
        self.assertEqual(saved['state'], 'error')
        self.assertEqual([item['state'] for item in saved['jobs']], ['done', 'error', 'pending'])

    def test_interrupt_is_preserved_for_worker_stopped_status(self):
        core = MockCore(interrupted_at='Infrast')
        with self.assertRaises(InterruptedError):
            auto_jobs.run_jobs(core, self.config('Award', 'Infrast', 'Mall'), result_path=self.path)
        saved = json.loads(self.path.read_text('utf-8'))
        self.assertEqual(saved['state'], 'stopped')
        self.assertEqual([item['state'] for item in saved['jobs']], ['done', 'stopped', 'pending'])

    def test_empty_job_chain_with_push_does_not_call_core(self):
        core = MockCore()
        result = auto_jobs.run_jobs(core, self.config(push='smart'), result_path=self.path)
        self.assertEqual(core.calls, [])
        self.assertEqual(result['completed'], [])
        self.assertEqual(result['push'], 'smart')


class ServiceUpgradeTests(unittest.TestCase):
    def test_service_version_accepts_legacy_and_current_health(self):
        import desktop
        from autostory import __version__
        self.assertTrue(desktop._service_version_matches({'version': __version__}))
        self.assertFalse(desktop._service_version_matches({'version': '0.9.46'}))
        self.assertTrue(desktop._service_version_matches({'pid': 1}))
        self.assertFalse(desktop._service_version_matches({'version': '0.9.45'}))

    def test_stale_helper_with_running_task_is_never_terminated(self):
        import desktop

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps({'running': True, 'status': {'state': 'running'}}).encode()

        current = {'pid': 1234, 'executable': 'D:/app/MAA自动推图助手.exe'}
        with patch.object(desktop, 'local_urlopen', return_value=Response()):
            with self.assertRaisesRegex(RuntimeError, '仍有任务在运行'):
                desktop.replace_idle_stale_service(Path('D:/app'), 'http://127.0.0.1:1', current)


if __name__ == '__main__':
    unittest.main()


# appended contract tests for server and worker wiring
from types import SimpleNamespace
import worker


class ServerContractTests(unittest.TestCase):
    def test_action_parser_accepts_auto_jobs_and_defaults_to_all(self):
        import server
        action, chapter, extra = server.parse_action_request({'action': 'auto-jobs'})
        self.assertEqual((action, chapter, extra), ('auto-jobs', 'ALL', []))


class WorkerWiringTests(unittest.TestCase):
    def setUp(self):
        self.config = auto_jobs.canonical_config()

    def run_worker(self, result, config=None, push_info=None):
        created = []
        ready = []
        job_calls = []

        class FakeCore:
            def __init__(self, device):
                self.device = device
                created.append(self)
                self.closed = False
            def close(self):
                self.closed = True

        class FakeNavigator:
            def __init__(self, device, vision):
                self.device = device
                self.vision = vision
                self.core = None
            def home(self):
                self.returned_home = True

        def run_jobs(core, value, **kwargs):
            job_calls.append((core, value, kwargs))
            return result

        patches = [
            patch('worker.DeviceLock'), patch('autostory.device.Device', return_value=object()),
            patch('autostory.device.Vision', return_value=object()),
            patch('autostory.navigation.Navigator', FakeNavigator),
            patch('autostory.common.assert_gui_idle'), patch('autostory.common.MAA', object()),
            patch('autostory.resource_preflight.ensure_resources', return_value={'status': 'healthy', 'net_writes': 0}),
            patch('autostory.startup.ensure_ready', side_effect=lambda *a, **kw: ready.append(kw)),
            patch('autostory.auto_jobs.load_config', return_value=config or self.config),
            patch('autostory.auto_jobs.run_jobs', side_effect=run_jobs),
            patch('autostory.core.Core', FakeCore), patch('worker.log'),
        ]
        if push_info is not None:
            patches.append(patch('autostory.dashboard.resume_info', return_value=push_info))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        value = worker.execute(SimpleNamespace(action='auto-jobs', chapter='ALL', mode='normal', times=1))
        return value, created, ready, job_calls

    def test_auto_jobs_without_push_closes_core_and_returns_summary(self):
        result = {'schema': 1, 'state': 'done', 'completed': ['Award'], 'jobs': 1,
                  'push': 'none', 'message': '自动作业完成：1 项'}
        value, created, ready, calls = self.run_worker(result)
        self.assertEqual(value['state'], 'done')
        self.assertEqual(value['summary']['auto_jobs'], result)
        self.assertEqual(len(calls), 1)
        self.assertTrue(created[0].closed)
        self.assertEqual(ready[0]['allow_settlement'], False)

    def test_event_after_award_respects_live_budget_and_preserves_summary(self):
        config = auto_jobs.canonical_config({'push':'event','jobs':[
            {'type':k,'enabled':k=='Award'} for k in auto_jobs.JOB_ORDER]})
        jobs = dict(state='done',completed=['Award'],message='完成领奖')
        with patch('autostory.rerun_event.require_open'), patch('autostory.active_event.pending_formals',return_value=[]), \
                patch('autostory.controller.Runner'), patch('autostory.rerun_event.run_event',
                return_value=dict(state='budget_exhausted',message='理智不足')) as event:
            value,created,ready,calls=self.run_worker(jobs,config)
        self.assertEqual(len(calls),1)
        self.assertTrue(event.call_args.args[0].returned_home)
        self.assertFalse(ready[0]['allow_settlement'])
        self.assertEqual(value['state'],'budget_exhausted')
        self.assertEqual(value['summary']['auto_jobs'],jobs)
        self.assertTrue(created[0].closed)

    def test_event_recovery_must_precede_any_reward_inputs(self):
        with patch('autostory.rerun_event.require_open'), patch('autostory.active_event.pending_formals',return_value=[1]), \
                patch('autostory.auto_jobs.load_config',return_value={'push':'event'}), patch('worker.DeviceLock') as lock:
            with self.assertRaisesRegex(RuntimeError,'未核实'):
                worker.execute(SimpleNamespace(action='auto-jobs'))
            lock.assert_not_called()

    def test_auto_jobs_smart_push_reuses_resumable_campaign(self):
        config = auto_jobs.canonical_config({'jobs': [{'type': 'Award', 'enabled': True}], 'push': 'smart'})
        jobs = {'schema': 1, 'state': 'done', 'completed': ['Award'], 'jobs': 1,
                'push': 'smart', 'message': '自动作业完成：1 项'}
        class FakeRunner:
            def __init__(self, core, nav):
                self.core, self.nav = core, nav
                self.last_completion = {'state': 'done', 'message': '推图完成'}
            def run_all(self, resume=False):
                self.resume = resume
        with patch('autostory.controller.Runner', FakeRunner):
            # Execute inside the helper while the patched Runner is active.
            created = []
            ready = []
            calls = []
            class FakeCore:
                def __init__(self, device): created.append(self); self.closed = False
                def close(self): self.closed = True
            class FakeNavigator:
                def __init__(self, device, vision): self.core = None
            with patch('worker.DeviceLock'), patch('autostory.device.Device', return_value=object()), \
                 patch('autostory.device.Vision', return_value=object()), patch('autostory.navigation.Navigator', FakeNavigator), \
                 patch('autostory.common.assert_gui_idle'), patch('autostory.common.MAA', object()), \
                 patch('autostory.resource_preflight.ensure_resources', return_value={'status': 'healthy', 'net_writes': 0}), \
                 patch('autostory.startup.ensure_ready', side_effect=lambda *a, **kw: ready.append(kw)), \
                 patch('autostory.auto_jobs.load_config', return_value=config), \
                 patch('autostory.auto_jobs.run_jobs', side_effect=lambda core, value, **kw: (calls.append(value), jobs)[1]), \
                 patch('autostory.core.Core', FakeCore), patch('worker.log'), \
                 patch('autostory.dashboard.resume_info', return_value={'available': True, 'reason': 'resume'}):
                value = worker.execute(SimpleNamespace(action='auto-jobs', chapter='ALL', mode='normal', times=1))
        self.assertEqual(value['state'], 'done')
        self.assertEqual(value['auto_jobs'], jobs)
        self.assertTrue(value['push_resumed'])
        self.assertIn('自动作业完成：1 项；推图完成', value['message'])
        self.assertEqual(ready[0]['allow_settlement'], True)
        self.assertTrue(created[0].closed)

    def test_auto_jobs_explicit_resume_fails_instead_of_starting_new_run(self):
        config = auto_jobs.canonical_config({'jobs': [{'type': 'Award', 'enabled': True}], 'push': 'resume'})
        jobs = {'schema': 1, 'state': 'done', 'completed': ['Award'], 'jobs': 1,
                'push': 'resume', 'message': '自动作业完成：1 项'}
        class FakeCore:
            def __init__(self, device): self.closed = False
            def close(self): self.closed = True
        class FakeNavigator:
            def __init__(self, device, vision): self.core = None
        with patch('worker.DeviceLock'), patch('autostory.device.Device', return_value=object()), \
             patch('autostory.device.Vision', return_value=object()), patch('autostory.navigation.Navigator', FakeNavigator), \
             patch('autostory.common.assert_gui_idle'), patch('autostory.common.MAA', object()), \
             patch('autostory.resource_preflight.ensure_resources', return_value={'status': 'healthy', 'net_writes': 0}), \
             patch('autostory.startup.ensure_ready'), patch('autostory.auto_jobs.load_config', return_value=config), \
             patch('autostory.auto_jobs.run_jobs', return_value=jobs), patch('autostory.core.Core', FakeCore), \
             patch('worker.log'), patch('autostory.dashboard.resume_info', return_value={'available': False, 'reason': '预算已用完'}):
            with self.assertRaisesRegex(RuntimeError, '无法继续上轮全目录'):
                worker.execute(SimpleNamespace(action='auto-jobs', chapter='ALL', mode='normal', times=1))


if __name__ == '__main__':
    unittest.main()
