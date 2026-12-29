"""Offline tests for current-map proxy fights and per-run evidence."""
import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch, Mock
from contextlib import ExitStack
from autostory import proxy_fight as pf, rerun_event as rerun


def event(what, **details):
    return dict(msg=20003,taskchain='Fight',taskid=4,what=what,details=details)


def counter(n):
    return event('FightTimes',times_finished=n,series=1)


def result(code='UR-7',stars=3):
    return event('StageDrops',stage={'stageCode':code},stars=stars,
                 drops=[dict(itemName='炽合金',quantity=1)])


class VerifyRuns(unittest.TestCase):
    def test_interrupted_batch_counts_only_real_starts_for_the_same_task(self):
        stream=[counter(0), result(), counter(1),result(),counter(2)]
        row=pf.verify_runs(stream,'UR-7',5,final=False)
        self.assertEqual((row['started'],row['verified'],row['requested']),(3,2,5))
        self.assertEqual(row['issues'],[])
        for events in ([dict(counter(0),uuid='a'),dict(result(),uuid='b')],
                       [dict(counter(0),taskid=True),dict(result(),taskid=1)],
                       [event('FightTimes',times_finished=0,series=True),result()]):
            row=pf.verify_runs(events,'UR-7',1)
            self.assertEqual(row['verified'],0)
            self.assertTrue(row['issues'])

    def test_complete(self):
        stream=[counter(0),result(),counter(1),result(),
                event('FightTimes',times_finished=2,finished=True)]
        actual=pf.verify_runs(stream,'UR-7',2)
        self.assertEqual(actual['issues'],[])
        self.assertEqual(actual['verified'],2)
        self.assertEqual(actual['drops'],{'炽合金':2})

    def test_partial_cases(self):
        for stream in ([counter(0),result()], [counter(0),result(),result()],
                       [counter(0),result(),counter(1),result('UR-6')],
                       [counter(0),result(),counter(1),result(stars=2)],
                       [counter(0),result(),counter(1),dict(result(),taskid=5)],
                       [counter(0),result(),counter(0),result()],
                       [counter(0),result(),counter(1),dict(result(),taskchain='Copilot')]):
            with self.subTest(stream=stream):
                summary=pf.verify_runs(stream,'UR-7',2)
                self.assertEqual(summary['verified'],1)
                self.assertEqual(summary['drops'],{'炽合金':1})
                self.assertTrue(summary['issues'])

    def test_only_completion_or_malformed(self):
        for events in ([],[dict(msg=10002,taskchain='Fight')],[result()],
                       [counter(0),dict(result(),details=None)],[counter(True),result()]):
            self.assertEqual(pf.verify_runs(events,'UR-7',1)['verified'],0)


class CurrentStage(unittest.TestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        for name in ('log','require_open','enter_zone','check_stop'):
            stack.enter_context(patch.object(rerun,name))
        stack.enter_context(patch('autostory.common.assert_gui_idle'))
        stack.enter_context(patch.object(rerun,'foreground',return_value=rerun.GAME))
        stack.enter_context(patch.object(rerun.event,'pending_formals',return_value=[]))
        stack.enter_context(patch.object(rerun,'stage_info',return_value=dict(
            code='UR-7',zone_id='act47sre_zone1',active_only=True,cost=21)))
        self.nav=Mock()
        self.row=dict(code='UR-7',mode='normal',state='cleared',stars=3,cost=21,
                      displayed_cost=21,sanity=42,texts=['代理指挥'])
        self.nav.find.return_value=self.row

    def test_exact_sanity(self):
        info=rerun.prepare_proxy(self.nav,'UR-7',2)
        self.assertEqual(info['sanity'],42)
        self.nav.find.assert_called_once_with('UR-7',max_swipes=12,mode='normal')

    def test_mismatches_must_not_launch(self):
        for delta in (dict(stars=2),dict(mode='raid'),dict(sanity=41),dict(sanity=None),
                      dict(displayed_cost=20),dict(cost=15),dict(code='UR-8'),dict(texts=[])):
            with self.subTest(delta=delta),self.assertRaises(RuntimeError):
                self.nav.find.return_value=dict(self.row,**delta)
                rerun.prepare_proxy(self.nav,'UR-7',2)

    def test_reject_non_stage_or_ex(self):
        for code in ('UR-ST-1','UR-EX-7','UR-9','1-7'):
            with self.assertRaises(ValueError):
                rerun.prepare_proxy(self.nav,code,1)
        rerun.enter_zone.assert_not_called()

    def test_pending_formal_blocks_navigation(self):
        rerun.event.pending_formals.return_value=['UR-EX-7']
        with self.assertRaises(RuntimeError):
            rerun.prepare_proxy(self.nav,'UR-7',1)
        rerun.enter_zone.assert_not_called()


class BatchExecution(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.dest=Path(self.stack.enter_context(tempfile.TemporaryDirectory()))/'result.json'
        self.core=Mock()
        self.progress={'UR-7:normal':dict(state='cleared')}

    def run_batch(self,stream,nav=None):
        def play(task,params,timeout,event_hook):
            for item in stream:
                event_hook(item)
        self.core.run.side_effect=play
        return pf.run_proxy(self.core,'UR-7',2,progress=self.progress,
                            result_path=self.dest,event_nav=nav)

    def test_wrong_stage_halts_during_callback(self):
        first=result('UR-6')
        with self.assertRaisesRegex(RuntimeError,'结算关卡不匹配'):
            self.run_batch([counter(0),first,counter(1),result()])
        persisted=json.loads(self.dest.read_text(encoding='utf8'))
        self.assertEqual(persisted['events'],[counter(0),first])
        self.assertEqual(persisted['summary']['verified'],0)
        self.assertEqual(persisted['state'],'error')
        self.core.run.assert_called_once()

    def test_no_next_batch_on_missing_receipt(self):
        with self.assertRaisesRegex(RuntimeError,'上一场结算未核实'):
            self.run_batch([counter(0),counter(1),result()])
        self.core.run.assert_called_once()

    def test_early_completion_is_partial(self):
        o=self.run_batch([counter(0),result(),event('FightTimes',times_finished=1,finished=True)])
        self.assertEqual(o['state'],'partial')
        self.assertEqual(o['summary']['verified'],1)

    def test_current_stage_uses_same_device_and_preserves_requested_code(self):
        nav=Mock()
        with self.assertRaisesRegex(ValueError,'设备不一致'):
            self.run_batch([],nav)
        self.core.run.assert_not_called()
        nav.d=self.core.device
        with patch.object(rerun,'prepare_proxy',return_value={'code':'UR-7'}) as prepare:
            o=self.run_batch([counter(0),result(),counter(1),result()],nav)
        prepare.assert_called_once_with(nav,'UR-7',2)
        self.assertEqual(o['state'],'done')
        self.assertEqual(o['request']['stage'],'UR-7')
        self.assertEqual(o['summary']['verified'],2)
        self.assertEqual(o['message'],'代理作战完成：UR-7 ×2')
        self.assertEqual(self.core.run.call_args.args[1]['stage'],'')
        self.assertFalse(self.core.run.call_args.args[1]['report_to_yituliu'])

    def test_detail_failure_leaves_error_not_a_previous_success(self):
        nav=Mock(d=self.core.device)
        with patch.object(rerun,'prepare_proxy',side_effect=RuntimeError('余额不足')):
            with self.assertRaisesRegex(RuntimeError,'余额不足'):
                self.run_batch([],nav)
        self.core.run.assert_not_called()
        persisted=json.loads(self.dest.read_text(encoding='utf8'))
        self.assertEqual(persisted['state'],'error')
        self.assertEqual(persisted['summary']['verified'],0)


class ParkingApron(unittest.TestCase):
    def test_only_exact_ur7_title_is_excluded_from_maintenance_detection(self):
        from autostory.startup_screens import classify,GAME_PACKAGE
        def part(word,x,y,score=.99):
            return dict(text=word,x=x,y=y,score=score)
        title=part('停机坪',905,131)
        code=part('oPERATIONUR- 7',930,98,.833)
        proxy=part('代理指挥',1186,594)
        start=part('开始行动',1178,658)
        ts=[title,code,proxy,start]
        self.assertEqual(classify(ts,GAME_PACKAGE)['state'],'ready')
        for bad in (ts+[part('系统停机维护中',640,330)],
                    ts+[part('停机',900,125)],
                    [title,proxy,start],
                    [title,code,start],
                    [title,code,proxy],
                    [title,part('UR-7',550,326),proxy,start],
                    [part('停机坪',640,320),code,proxy,start],
                    [part('停机公告',905,131),code,proxy,start]):
            with self.subTest(labels=bad):
                self.assertEqual(classify(bad,GAME_PACKAGE)['state'],'attention')
