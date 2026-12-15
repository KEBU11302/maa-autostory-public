import unittest
import tempfile
from pathlib import Path
from unittest.mock import Mock,patch
import numpy as np
from autostory.resilient_ocr import OCRBackendChanged,ResilientOCR
from autostory.vision import Vision
from autostory.navigation import Navigator
from autostory.controller import Runner
from autostory.recovery import PracticeFailure, FormalFailure
from onnxruntime.capi.onnxruntime_pybind11_state import Fail


class RecoveryIntegration(unittest.TestCase):
    def _invite(self):
        import cv2
        im=np.zeros((720,1280,3),np.uint8)
        im[280:330,1080:]=(12,12,100)
        for x in (978,1182):cv2.circle(im,(x,304),12,(255,255,255),-1)
        cv2.line(im,(974,300),(982,308),0,3)
        cv2.line(im,(974,308),(982,300),0,3)
        cv2.polylines(im,[np.int32([[1175,304],[1179,308],[1188,299]])],False,0,3)
        texts=[dict(text='行动结束',x=205,y=219),dict(text='16-12',x=197,y=92),
               dict(text='是否添加测试#1234为好友？',x=1075,y=264,score=.99)]
        return im,texts

    def test_exit_invite_requires_two_fresh_observations_and_only_dismisses(self):
        from autostory.startup import GAME
        nav=Mock();nav.observe.side_effect=[self._invite(),self._invite(),(None,[{'text':'开始行动'}])]
        nav.visible_stages.return_value=[]
        runner=Runner(Mock(),nav);runner.current_prefix='16';runner.current_code='16-12'
        with patch('autostory.controller.check_stop'),patch('autostory.controller.time.sleep'),patch('autostory.startup.foreground',return_value=GAME):
            runner.exit_result()
        self.assertEqual(nav.observe.call_count,3)
        nav.d.tap.assert_called_once_with(978,304,1.2)

    def test_invite_does_not_dismiss_unknown_dialog_or_wrong_stage(self):
        from autostory.recovery import support_invite_cancel
        im,t=self._invite()
        self.assertIsNone(support_invite_cancel(im,t,'16-11'))
        self.assertIsNone(support_invite_cancel(im,t[1:],'16-12'))
        self.assertIsNone(support_invite_cancel(im,t[:-1],'16-12'))
        im[284:324,958:998]=im[284:324,1162:1202]
        self.assertIsNone(support_invite_cancel(im,t,'16-12'))

    def _sync(self):
        import cv2
        im=np.zeros((720,1280,3),np.uint8)
        im[460:530,640:]=(22,22,121)
        cv2.circle(im,(443,495),19,(255,255,255),-1)
        cv2.circle(im,(843,495),19,(255,255,255),-1)
        cv2.line(im,(437,488),(450,501),0,6)
        cv2.line(im,(437,501),(450,488),0,6)
        cv2.polylines(im,[np.int32([[833,496],[839,502],[853,489]])],False,0,5)
        return im,[dict(text=text,x=640,y=y,score=.99) for text,y in zip(
            ('战斗记录未能成功同步到神经网络','是否重试？','（错误号：0)'),(283,323,364))]

    def test_sync_retry_needs_both_icons_and_exact_error(self):
        from autostory.recovery import result_sync_retry
        im,t=self._sync()
        self.assertEqual(result_sync_retry(im,t),(843,495))
        self.assertIsNone(result_sync_retry(im,t[:2]+[dict(t[2],text='（错误号：9)')]))
        self.assertIsNone(result_sync_retry(im,t+[dict(t[0],text='确认消耗')]))
        im[:,:600]=0
        self.assertIsNone(result_sync_retry(im,t))

    def test_sync_retry_never_initiates_second_battle_or_taps_twice(self):
        from autostory.startup import GAME
        im,t=self._sync()
        runner=Runner.__new__(Runner);runner.d=Mock();runner.v=Mock()
        runner.d.shot.return_value=im
        runner.v.texts.return_value=t;runner.v.match.return_value=None
        with patch('autostory.controller.check_stop'),patch('autostory.controller.write_json'),patch('autostory.controller.log'),patch('autostory.controller.time.sleep'),patch('autostory.startup.foreground',return_value=GAME):
            with self.assertRaisesRegex(RuntimeError,'不再重试'):runner.result('16-12',False)
        runner.d.tap.assert_called_once_with(843,495,2.6)
        self.assertEqual(runner.d.shot.call_count,3)

    def _guard(self,start='BattleStartExercise',limit_tid=7):
        from autostory.practice_abort import StalledExercise
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        g=StalledExercise(Mock(),Mock(),'16-12')
        g.evidence=Path(tmp)
        g.device.shot.return_value=np.zeros((20,20,3),np.uint8)
        g.vision.match.side_effect=lambda im,name,*a: {'score':.98} if name.endswith('-2') else None
        g.vision.texts.return_value=[{'text':'16-12','x':115,'y':90},{'text':'行动结束','x':120,'y':237}]
        g.event(dict(msg=20002,taskchain='Copilot',taskid=7,details=dict(task=start)))
        g.event(dict(msg=20003,taskchain='Copilot',taskid=limit_tid,what='ExceededLimit',
                     details=dict(task='BattlePauseCancel',exec_times=3,max_times=3)))
        return g

    def test_stalled_exercise_only_delegates_recovery_after_two_frames(self):
        g=self._guard()
        g.poll();g.device.shot.assert_not_called()
        g.next_check=0;g.poll()
        g.next_check=0
        with self.assertRaises(PracticeFailure):g.poll()
        self.assertTrue((g.evidence/'result.json').exists())
        g.device.tap.assert_not_called()

    def test_stalled_guard_ignores_foreign_limit_paid_start_and_completed_task(self):
        ended=self._guard()
        ended.event(dict(msg=10002,taskchain='Copilot',taskid=7))
        with patch('autostory.practice_abort.time.monotonic',return_value=1e12):
            for g in (ended,self._guard('BattleStartNormal'),self._guard(limit_tid=8)):
                g.poll();g.device.shot.assert_not_called()

    def test_stalled_guard_resets_on_different_stage_or_three_stars(self):
        g=self._guard()
        g.next_check=0;g.poll()
        self.assertIsNotNone(g.first)
        g.vision.texts.return_value[0]['text']='16-11'
        g.next_check=0;g.poll();self.assertIsNone(g.first)
        g.vision.texts.return_value[0]['text']='16-12'
        g.vision.match.side_effect=None;g.vision.match.return_value={'score':.98}
        g.next_check=0;g.poll();self.assertIsNone(g.first)
        g.device.tap.assert_not_called()

    def changed(self):return OCRBackendChanged({'active':'cpu'},'directml','injected')

    def test_backend_change_discards_cached_ocr(self):
        first=np.zeros((30,40,3),np.uint8);second=first+1
        engine=Mock(side_effect=[([],None),Fail('injected native failure')])
        wrapper=ResilientOCR(engine,{'active':'directml'},factory=lambda *_:(Mock(return_value=([],None)),{'active':'cpu'}))
        vision=Vision(ocr=wrapper)
        vision.texts(first);self.assertEqual(vision.stats()['ocr_cache_size'],1)
        with self.assertRaises(OCRBackendChanged):vision.texts(second)
        self.assertEqual(vision.stats()['ocr_cache_size'],0)
        vision.texts(first);self.assertEqual(vision.stats()['texts_cache_hits'],0)

    def test_navigation_recaptures_after_switch_without_input(self):
        old=np.zeros((20,20,3),np.uint8);new=old+1
        nav=Navigator.__new__(Navigator);nav.d=Mock();nav.v=Mock()
        nav.d.stable_shot.side_effect=[old,new]
        fresh=[{'text':'fresh','x':10,'y':10,'score':.99,'box':[1,1,19,19]}]
        nav.v.texts.side_effect=[self.changed(),fresh]
        with patch('autostory.navigation.log'):
            image,texts=nav.observe()
        self.assertIs(image,new);self.assertEqual(texts,fresh)
        nav.d.invalidate_frame.assert_called_once();nav.d.tap.assert_not_called()
        self.assertIs(nav.v.texts.call_args_list[1].args[0],new)

    def _settlement(self,scores,trial=True,stage='16-12'):
        runner=Runner.__new__(Runner);runner.d=Mock();runner.v=Mock()
        runner.v.texts.return_value=[{'text':stage,'x':115,'y':90},{'text':'行动结束','x':120,'y':237}]
        runner.v.match.side_effect=scores
        with patch('autostory.controller.check_stop'),patch('autostory.controller.time.sleep'),patch('autostory.controller.write_json'):
            try:return runner.result('16-12',trial)
            finally:runner.d.tap.assert_not_called()

    def test_normal_two_star_practice_needs_two_stable_frames(self):
        with self.assertRaisesRegex(PracticeFailure,'仅二星'):
            self._settlement([None,None,None,{'score':.98},None,{'score':.98}])

    def test_normal_two_star_formal_stops_instead_of_replaying(self):
        with self.assertRaisesRegex(FormalFailure,'仅二星'):
            self._settlement([None,{'score':.98},None,{'score':.98}],trial=False)

    def test_wrong_stage_two_star_preserves_screen(self):
        with self.assertRaisesRegex(RuntimeError,'编号未确认'):
            self._settlement([None,{'score':.98}],stage='16-13')

    def test_medal_animation_can_still_reach_three_stars(self):
        self.assertTrue(self._settlement([None,{'score':.94},{'score':.99}]))

    def test_settlement_does_not_accept_match_on_failed_ocr_frame(self):
        runner=Runner.__new__(Runner);runner.d=Mock();runner.v=Mock()
        old=np.zeros((20,20,3),np.uint8);new=old+1
        runner.d.shot.side_effect=[old,new];runner.v.match.return_value={'score':.99}
        runner.v.texts.side_effect=[self.changed(),[{'text':'DV-1','x':500,'y':300}]]
        with patch('autostory.controller.check_stop'),patch('autostory.controller.write_json'):
            self.assertTrue(runner.result('DV-1',True))
        self.assertEqual(runner.d.shot.call_count,2);runner.d.tap.assert_not_called()

if __name__=='__main__':unittest.main()
