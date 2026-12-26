import unittest
from unittest.mock import Mock, patch
import numpy as np

from autostory.controller import Runner
from autostory.recovery import PracticeFailure, empty_exercise_medals


def screen():
    image=np.zeros((720,1280,3),np.uint8)
    for x in (100,173,246):
        image[301:341,x-10:x+10]=86
    return image


def words():
    return [dict(text=t,x=150,y=112) for t in ['UR-EX-6','行动结束','MISSION RESULTS']]


class EmptyExerciseTests(unittest.TestCase):
    def test_requires_exact_header_and_three_dim_correlated_icons(self):
        im=screen()
        self.assertTrue(empty_exercise_medals(im,words(),'UR-EX-6'))
        self.assertFalse(empty_exercise_medals(im,words(),'UR-EX-5'))
        self.assertFalse(empty_exercise_medals(im,words()[:2],'UR-EX-6'))
        self.assertFalse(empty_exercise_medals(im[:600],words(),'UR-EX-6'))
        im[309,240]=255
        self.assertFalse(empty_exercise_medals(im,words(),'UR-EX-6'))
        im[292:349,217:275]=0
        self.assertFalse(empty_exercise_medals(im,words(),'UR-EX-6'))
        im[311:331,225:265]=86
        self.assertFalse(empty_exercise_medals(im,words(),'UR-EX-6'))

    def run_result(self,nav,trial=True,mode='normal'):
        with patch('autostory.controller.time.sleep'),patch('autostory.controller.check_stop'),patch('autostory.controller.write_json'):
            return Runner(Mock(),nav).result('UR-EX-6',trial,mode)

    def fake_nav(self):
        nav=Mock()
        nav.d.shot.return_value=screen()
        nav.v.match.return_value=None
        nav.v.texts.return_value=words()
        return nav

    def test_three_confirmations_before_switch_and_no_early_click(self):
        nav=self.fake_nav()
        with self.assertRaisesRegex(PracticeFailure,'零星'):
            self.run_result(nav)
        self.assertEqual(nav.d.shot.call_count,3)
        nav.d.tap.assert_not_called()

    def test_interrupted_sequence_restarts(self):
        nav=self.fake_nav()
        nav.v.texts.side_effect=[words(),words(),[],words(),words(),words()]
        with self.assertRaises(PracticeFailure):
            self.run_result(nav)
        self.assertEqual(nav.d.shot.call_count,6)
        nav.d.tap.assert_not_called()

    def test_medals_can_light_up(self):
        nav=self.fake_nav()
        nav.v.match.side_effect=[None,None,None,None,{'score':.99}]
        self.assertTrue(self.run_result(nav))
        nav.d.tap.assert_not_called()

    def test_raid_exercise_loss_holds_page_until_confirmed(self):
        nav=self.fake_nav()
        with self.assertRaisesRegex(PracticeFailure,'零星'):
            self.run_result(nav,mode='raid')
        self.assertEqual(nav.d.shot.call_count,3)
        nav.d.tap.assert_not_called()

    def test_raid_medals_can_light_up(self):
        nav=self.fake_nav()
        nav.v.match.side_effect=[None,None,{'score':.99}]
        self.assertTrue(self.run_result(nav,mode='raid'))
        nav.d.tap.assert_not_called()

    def test_raid_foreign_header_is_not_a_loss(self):
        nav=self.fake_nav()
        nav.v.texts.return_value[0]['text']='UR-EX-7'
        with self.assertRaisesRegex(RuntimeError,'未取得三星'):
            self.run_result(nav,mode='raid')

    def test_never_turn_unknown_paid_result_into_retry(self):
        for trial,mode in [(False,'normal'),(False,'raid')]:
            nav=self.fake_nav()
            with self.subTest(trial=trial,mode=mode),patch('autostory.controller.empty_exercise_medals') as detect:
                with self.assertRaisesRegex(RuntimeError,'未取得三星'):
                    self.run_result(nav,trial,mode)
                detect.assert_not_called()
