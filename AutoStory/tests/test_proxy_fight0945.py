"""离线的代理作战（0.9.45）测试：请求校验、Fight 参数与 worker/server 参数。

不启动 ADB/MAA/游戏，也不写真实 runtime：执行用例把 ``proxy_fight.DATA``
指向临时目录，worker/server 只测可调用的纯函数与 argparse。
"""
from __future__ import annotations
import contextlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from autostory import proxy_fight


PROGRESS={'DV-1:normal':{'code':'DV-1','mode':'normal','state':'cleared'},
          'DV-2:normal':{'code':'DV-2','mode':'normal','state':'uncleared'},
          'DV-3:normal':{'code':'DV-3','mode':'normal','state':'unknown'}}
FILES={'progress.json':PROGRESS,
       'campaign-results.json':{'at':'2026-11-18T00:00:00+08:00','groups':[]},
       'attempts.json':{'at':'2026-11-18T00:00:00+08:00','attempts':[]}}


class MockCore:
    def __init__(self,events=None,error=None):
        self.calls=[];self.events=list(events or []);self.error=error
    def run(self,task,params,timeout=600,event_hook=None,poll_hook=None):
        self.calls.append({'task':task,'params':dict(params),'timeout':timeout})
        for event in self.events:
            if event_hook:event_hook(event)
        if self.error is not None:raise self.error
        return list(self.events)


class ValidationTests(unittest.TestCase):
    def test_cleared_normal_stage_is_accepted(self):
        self.assertIsNone(proxy_fight.validate_request('DV-1','normal',1,PROGRESS))
        self.assertIsNone(proxy_fight.validate_request('DV-1','normal',99,PROGRESS))

    def test_uncleared_unknown_missing_and_malformed_progress_are_rejected(self):
        cases=(
            ('uncleared','DV-2',PROGRESS,'尚未确认通关'),
            ('unknown','DV-3',PROGRESS,'尚未确认通关'),
            ('missing','DV-9',PROGRESS,'尚未确认通关'),
            ('not-dict','DV-1',[],'进度文件格式错误'),
        )
        for name,stage,progress,message in cases:
            with self.subTest(name=name),self.assertRaises(ValueError) as caught:
                proxy_fight.validate_request(stage,'normal',1,progress)
            self.assertIn(message,str(caught.exception))

    def test_every_non_normal_mode_is_rejected(self):
        for mode in ('raid','hard','normal ','NORMAL','Normal','',None):
            with self.subTest(mode=mode),self.assertRaises(ValueError) as caught:
                proxy_fight.validate_request('DV-1',mode,1,PROGRESS)
            self.assertIn('普通难度',str(caught.exception))

    def test_times_must_be_exact_int_between_1_and_99(self):
        for times in (0,100,-1,True,False,1.0,'3',None,[1]):
            with self.subTest(times=times),self.assertRaises(ValueError) as caught:
                proxy_fight.validate_request('DV-1','normal',times,PROGRESS)
            self.assertIn('1 到 99',str(caught.exception))
        for times in (1,2,99):
            self.assertIsNone(proxy_fight.validate_request('DV-1','normal',times,PROGRESS))

    def test_invalid_stage_codes_are_rejected(self):
        for stage in ('','dv-1','DV_1','-DV','DV-','DV-1; rm','A'*33,None,7,['DV-1'],
                      'DV-1 '):
            with self.subTest(stage=stage),self.assertRaises(ValueError) as caught:
                proxy_fight.validate_request(stage,'normal',1,PROGRESS)
            self.assertIn('关卡编号格式错误',str(caught.exception))

    def test_timeout_is_bounded_and_grows_with_times(self):
        self.assertEqual(proxy_fight.timeout_for(1),600)
        self.assertEqual(proxy_fight.timeout_for(3),1800)
        self.assertEqual(proxy_fight.timeout_for(50),21600)
        self.assertEqual(proxy_fight.timeout_for(99),21600)

    def test_fight_params_disable_medicine_stones_potion_trust_and_uploads(self):
        params=proxy_fight.build_params('DV-1',7)
        self.assertEqual(params['stage'],'DV-1')
        self.assertEqual(params['times'],7)
        self.assertEqual(params['series'],1)
        self.assertEqual(params['client_type'],'Official')
        self.assertIs(type(params['medicine']),int);self.assertEqual(params['medicine'],0)
        self.assertIs(type(params['stone']),int);self.assertEqual(params['stone'],0)
        self.assertIs(params['use_sanity_potion'],False)
        self.assertIs(params['add_trust'],False)
        self.assertIs(params['report_to_penguin'],False)
        self.assertEqual(params['drops'],{})
        with self.assertRaises(ValueError):proxy_fight.build_params('DV-1',1,'Unknown')


class TempRuntimeMixin:
    """把 proxy_fight.DATA 指向带进度/活动的临时 runtime。"""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data=Path(self.tmp.name)
        for name,value in FILES.items():
            (self.data/name).write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
        self.patch=patch.object(proxy_fight,'DATA',self.data)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.result=self.data/proxy_fight.RESULT_NAME

    def snapshot(self):
        return {name:((self.data/name).read_bytes(),(self.data/name).stat().st_mtime_ns)
                for name in FILES}


class ExecutionTests(TempRuntimeMixin,unittest.TestCase):
    def test_fight_task_receives_safe_params_and_writes_done(self):
        events=[{'time':'t1','msg':20001,'taskchain':'Fight'},
                {'time':'t2','msg':10002,'taskchain':'Fight'}]
        core=MockCore(events=events)
        before=self.snapshot()
        record=proxy_fight.run_proxy(core,'DV-1',3)

        self.assertEqual(len(core.calls),1)
        call=core.calls[0]
        self.assertEqual(call['task'],'Fight')
        self.assertEqual(call['timeout'],1800)
        self.assertEqual(call['params'],{
            'stage':'DV-1','medicine':0,'stone':0,'times':3,'series':1,
            'use_sanity_potion':False,'add_trust':False,'client_type':'Official',
            'report_to_penguin':False,'report_to_yituliu':False,'drops':{}})

        saved=json.loads(self.result.read_text(encoding='utf-8'))
        self.assertEqual(saved['status'],'done')
        self.assertEqual(saved['request'],{'stage':'DV-1','mode':'normal','times':3,
                                           'client_type':'Official'})
        self.assertTrue(saved['at'])
        self.assertEqual(saved['events'],events)
        self.assertEqual(record['status'],'done')
        self.assertEqual(record['state'],'partial')
        self.assertEqual(record['summary']['verified'],0)

        # 进度、活动与尝试记录在成功路径上逐字节、逐 mtime 不变；只新增结果文件。
        self.assertEqual(self.snapshot(),before)
        self.assertEqual({path.name for path in self.data.iterdir()},
                         set(FILES)|{proxy_fight.RESULT_NAME})

    def test_core_error_is_recorded_and_re_raised(self):
        before=self.snapshot()
        with self.assertRaisesRegex(RuntimeError,'模拟器断开'):
            proxy_fight.run_proxy(MockCore(error=RuntimeError('模拟器断开')),'DV-1',1)

        saved=json.loads(self.result.read_text(encoding='utf-8'))
        self.assertEqual(saved['status'],'error')
        self.assertIn('RuntimeError',saved['error'])
        self.assertIn('模拟器断开',saved['error'])
        self.assertTrue(saved['at'])
        self.assertEqual(saved['request']['times'],1)
        self.assertEqual(self.snapshot(),before)

    def test_injected_progress_is_used_without_reading_the_file(self):
        (self.data/'progress.json').unlink()
        record=proxy_fight.run_proxy(MockCore(),'DV-1',2,progress=PROGRESS)
        self.assertEqual(record['status'],'done')
        self.assertFalse((self.data/'progress.json').exists(),
                         'run_proxy rewrote progress')

    def test_client_type_is_passed_through(self):
        core=MockCore()
        record=proxy_fight.run_proxy(core,'DV-1',1,client_type='Bilibili')
        self.assertEqual(core.calls[0]['params']['client_type'],'Bilibili')
        self.assertEqual(record['request']['client_type'],'Bilibili')

    def test_run_proxy_rejects_requests_before_calling_core(self):
        core=MockCore()
        # run_proxy 固定 normal；突袭等模式由 validate_request/worker 拒绝。
        for stage,times in (('DV-2',1),('DV-9',1),('DV-1',0),('DV-1',100)):
            with self.subTest(stage=stage,times=times),self.assertRaises(ValueError):
                proxy_fight.run_proxy(core,stage,times,progress=PROGRESS)
        self.assertEqual(core.calls,[])

    def test_load_progress_is_read_only_and_tolerates_missing_file(self):
        self.assertEqual(proxy_fight.load_progress(self.data/'progress.json'),PROGRESS)
        self.assertEqual(proxy_fight.load_progress(self.data/'absent.json'),{})
        self.assertEqual(json.loads((self.data/'progress.json').read_text(encoding='utf-8')),
                         PROGRESS)


class WorkerServerArgTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 只导入纯函数；不启动 Handler、worker 进程或设备。
        import server,worker
        cls.server=server;cls.worker=worker

    def test_fight_action_is_accepted_with_mode_and_times(self):
        action,chapter,extra=self.server.parse_action_request(
            {'action':'fight','chapter':'DV-1','mode':'normal','times':5})
        self.assertEqual(action,'fight')
        self.assertEqual(chapter,'DV-1')
        self.assertEqual(extra,['--mode','normal','--times','5'])

    def test_fight_defaults_are_normal_and_one(self):
        self.assertEqual(self.server.worker_extra_args('fight',{}),['--mode','normal','--times','1'])
        self.assertEqual(self.server.parse_action_request(
            {'action':'fight','chapter':'1-7'}),('fight','1-7',['--mode','normal','--times','1']))

    def test_fight_rejects_invalid_times(self):
        for times in (0,100,-1,True,False,1.0,'3',None):
            with self.subTest(times=times),self.assertRaises(ValueError) as caught:
                self.server.worker_extra_args('fight',{'times':times})
            self.assertIn('1 到 99',str(caught.exception))

    def test_fight_rejects_non_normal_modes(self):
        for mode in ('raid','hard','NORMAL','',None):
            with self.subTest(mode=mode),self.assertRaises(ValueError) as caught:
                self.server.worker_extra_args('fight',{'mode':mode})
            self.assertIn('普通难度',str(caught.exception))

    def test_fight_requires_a_valid_chapter_code(self):
        with self.assertRaises(ValueError) as caught:
            self.server.parse_action_request({'action':'fight'})
        self.assertIn('关卡编号',str(caught.exception))
        for chapter in ('bad prefix!','dv-1',7,'' ,'DV_1','A'*33):
            with self.subTest(chapter=chapter),self.assertRaises(ValueError) as caught:
                self.server.parse_action_request({'action':'fight','chapter':chapter})
            self.assertIn('关卡前缀格式错误',str(caught.exception))

    def test_other_actions_never_append_mode_or_times(self):
        for action in sorted(self.server.ACTIONS-{'fight'}):
            with self.subTest(action=action):
                self.assertEqual(self.server.worker_extra_args(
                    action,{'mode':'raid','times':99}),[])
                self.assertEqual(self.server.parse_action_request(
                    {'action':action,'chapter':'DV','mode':'raid','times':99}),
                    (action,{'run-event':'UR','run-backlog':'ALL'}.get(action,'DV'),[]))

    def test_unknown_actions_are_still_rejected(self):
        for action in ('nope','',None,7,['fight']):
            with self.subTest(action=action),self.assertRaises(ValueError) as caught:
                self.server.parse_action_request({'action':action,'chapter':'DV'})
            self.assertIn('不支持的操作',str(caught.exception))

    def test_worker_cli_accepts_fight_and_override_options(self):
        parser=self.worker.build_parser()
        args=parser.parse_args(['fight','--chapter','DV-1'])
        self.assertEqual((args.action,args.chapter,args.mode,args.times),('fight','DV-1','normal',1))
        action,chapter,extra=self.server.parse_action_request(
            {'action':'fight','chapter':'CW-EX-8','mode':'normal','times':42})
        args=parser.parse_args([action,'--chapter',chapter,*extra,'--accepted-ns','123'])
        self.assertEqual((args.mode,args.times,args.accepted_ns),('normal',42,123))
        self.assertEqual((args.action,args.chapter),('fight','CW-EX-8'))

    def test_worker_cli_rejects_non_integer_times(self):
        parser=self.worker.build_parser()
        stderr=io.StringIO()
        with contextlib.redirect_stderr(stderr),self.assertRaises(SystemExit) as caught:
            parser.parse_args(['fight','--chapter','DV-1','--times','many'])
        self.assertNotEqual(caught.exception.code,0)
        self.assertIn('--times',stderr.getvalue())


class WorkerExecuteTests(TempRuntimeMixin,unittest.TestCase):
    """在真实 worker.execute 里换掉设备/核心，验证 fight 只发一个 Fight 任务。"""
    def _execute(self,args,calls,created,updates,order=None,ready=None):
        import worker
        import autostory.common as common
        import autostory.core as core_module
        import autostory.device as device_module
        import autostory.resource_preflight as preflight
        import autostory.startup as startup
        class FakeCore:
            def __init__(self,device):
                created.append(self);self.device=device;self.closed=False
                if order is not None:order.append('core')
            def run(self,task,params,timeout=600,event_hook=None,poll_hook=None):
                calls.append({'task':task,'params':dict(params),'timeout':timeout})
                if event_hook:event_hook({'time':'t','msg':10002,'taskchain':task})
                return []
            def close(self):self.closed=True
        class FakeDevice:pass
        class FakeVision:pass
        class FakeLock:
            def __enter__(self):return self
            def __exit__(self,*exc):return False
        def fake_update(*a,**k):
            updates.append((a,k))
            if order is not None:order.append('update')
        def fake_ready(*a,**k):
            ready.append((a,k))
            if order is not None:order.append('ensure_ready')
        patches=(patch.object(worker,'DeviceLock',FakeLock),patch.object(worker,'log'),
                 patch.object(worker,'check_stop'),
                 patch.object(worker.workflow,'update',fake_update),
                 patch.object(device_module,'Device',FakeDevice),
                 patch.object(device_module,'Vision',FakeVision),
                 patch.object(core_module,'Core',FakeCore),
                 patch.object(preflight,'ensure_resources',
                              lambda *a,**k:{'status':'healthy','net_writes':0}),
                 patch.object(startup,'ensure_ready',fake_ready),
                 patch.object(common,'assert_gui_idle'))
        with contextlib.ExitStack() as stack:
            for item in patches:stack.enter_context(item)
            return worker.execute(args)

    def test_worker_fight_dispatches_only_the_official_fight_task(self):
        calls=[];created=[];updates=[];order=[];ready=[]
        result=self._execute(types.SimpleNamespace(
            action='fight',chapter='DV-1',mode='normal',times=2),calls,created,updates,order,ready)
        self.assertEqual([call['task'] for call in calls],['Fight'])
        params=calls[0]['params']
        self.assertEqual(params['stage'],'DV-1')
        self.assertEqual(params['times'],2)
        self.assertEqual(params['medicine'],0)
        self.assertEqual(params['stone'],0)
        self.assertEqual(params['series'],1)
        self.assertIs(params['use_sanity_potion'],False)
        self.assertIs(params['add_trust'],False)
        self.assertEqual(params['client_type'],'Official')
        self.assertEqual(calls[0]['timeout'],1200)
        self.assertEqual(result['status'],'done')
        # Only the task-end callback is supplied. It does not prove two clears.
        self.assertEqual(result['state'],'partial')
        self.assertIn('已确认三星 0/2',result['message'])
        self.assertEqual(updates,[(('proxy',),{'chapter':'DV-1','code':'DV-1',
                                                'mode':'normal','message':'代理作战 DV-1 ×2'})])
        self.assertEqual(len(ready),1,'a valid fight must call ensure_ready exactly once')
        self.assertEqual(order,['ensure_ready','update','core'],
                         'ensure_ready must run before workflow.update and Core creation')
        self.assertEqual(len(created),1)
        self.assertTrue(created[0].closed)

    def test_worker_fight_rejects_uncleared_stage_before_ensure_ready(self):
        calls=[];created=[];updates=[];ready=[]
        with self.assertRaises(ValueError) as caught:
            self._execute(types.SimpleNamespace(
                action='fight',chapter='DV-2',mode='normal',times=1),calls,created,updates,
                ready=ready)
        self.assertIn('尚未确认通关',str(caught.exception))
        self.assertEqual((calls,created,updates,ready),([],[],[],[]))
        self.assertFalse(self.result.exists())

    def test_worker_fight_rejects_raid_mode_before_ensure_ready(self):
        calls=[];created=[];updates=[];ready=[]
        with self.assertRaises(ValueError) as caught:
            self._execute(types.SimpleNamespace(
                action='fight',chapter='DV-1',mode='raid',times=1),calls,created,updates,
                ready=ready)
        self.assertIn('普通难度',str(caught.exception))
        self.assertEqual((calls,created,updates,ready),([],[],[],[]))


if __name__=='__main__':unittest.main()
