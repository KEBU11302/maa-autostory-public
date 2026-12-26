import os
import time
import unittest
import tempfile
from pathlib import Path
from unittest import mock

import shift243 as r

class ScheduleTests(unittest.TestCase):
    def test_next_check_includes_midpoint_and_rounds_up(self):
        st=r.after_switch(dict(enabled=True),2,102)
        st['pending_rest']=False
        for mid,when,action in [(False,18900,'整理宿舍'),(True,36900,'换班')]:
            st['mid_done']=mid
            self.assertIn(r.dt.datetime.fromtimestamp(when).strftime('%H:%M')+' '+action,r.describe(st,120))

    def test_once_and_midpoint(self):
        st=r.after_switch(dict(enabled=True),2,0)
        self.assertEqual(r.due(st,0),'rest')
        st['pending_rest']=False
        self.assertEqual(r.due(st,0),'wait')
        self.assertEqual(r.due(st,r.MID),'rest')
        st['mid_done']=True
        self.assertEqual(r.due(st,r.DUTY-1),'wait')
        self.assertEqual(r.due(st,r.DUTY),'switch')
        self.assertEqual(r.due(st,r.DUTY*9),'switch')
        self.assertEqual(r.due(dict(st,enabled=False),r.DUTY),'disabled')

    def test_locks_and_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(r,'PAUSE',Path(tmp)/'PAUSE'),mock.patch.object(r,'setup') as setup, mock.patch.object(r,'log'):
                r.PAUSE.touch()
                r.run('tick')
                setup.assert_not_called()

@unittest.skipUnless((r.BASE/'teams.json').is_file() and (r.BASE/'room01.png').is_file(), 'local account fixtures unavailable')
class Roster(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r.setup()
        r.b.v=r.b.Vision()
        r.b.checkteams()

    def test_rooms(self):
        for i in range(1,14):
            im=r.pic(f'room{i:02}.png')
            self.assertEqual(r.inspect(im,i)[0],1)
            self.assertEqual(r.ready(im,i,1),1)

    def test_wrong_person(self):
        im=r.pic('room04.png')
        im[514:596,463:561]=im[514:596,574:672]
        self.assertRaisesRegex(RuntimeError,'预设',r.inspect,im,4)

    def test_empty_office(self):
        im=r.pic('office-empty.png')
        self.assertEqual(r.ready(im,12,1),0)
        im[464:467,484:560]=0
        self.assertRaisesRegex(RuntimeError,'心情不足',r.ready,im,12,1)

    def test_partial_reception_after_dorm(self):
        im=r.pic('room02.png')
        im[173:280,458:564]=r.pic('office-empty.png')[173:280,458:564]
        im[365:380,1026:1050]=im[515:530,1026:1050]
        self.assertEqual(r.inspect(im,2)[0],0)
        im[179:234,582:663]=0
        self.assertRaisesRegex(RuntimeError,'在岗队伍',r.inspect,im,2)

    def test_office_unknown_or_modified_not_vacant(self):
        im=r.pic('office-empty.png')
        im[173:280,458:564]=r.pic('room12.png')[173:280,458:564]
        self.assertRaisesRegex(RuntimeError,'空位',r.inspect,im,12)
        im=r.pic('office-empty.png')
        im[371:426,471:552]=0
        self.assertRaisesRegex(RuntimeError,'预设',r.inspect,im,12)

    def test_low_morale(self):
        im=r.pic('room04.png')
        self.assertRaisesRegex(RuntimeError,'心情不足',r.ready,im,4,2)

    def test_no_queue_change_on_unknown_screen(self):
        self.assertEqual(r.scene(r.b.cv2.imread(str(r.b.folder/'sugarresult17.png'))),'other')

    def test_daily_popups(self):
        home=r.b.cv2.imread(str(r.b.folder/'shhome6.png'))
        with mock.patch.object(r,'click',side_effect=[r.pic('signed.png'),r.pic('news.png'),home]) as click:
            self.assertEqual(r.settle(r.pic('reward.png')),'home')
            self.assertEqual(click.call_count,3)

    def test_panned_base(self):
        self.assertEqual(r.scene(r.b.cv2.imread(str(r.b.folder/'shdormerr.png'))),'base')

    def test_quick_menu_needs_both_labels_and_icon(self):
        menu=r.b.cv2.imread(str(r.b.folder/'shiftquick.png'))
        self.assertEqual(r.scene(menu),'quick')
        menu[211:273,33:513]=0
        self.assertEqual(r.scene(menu),'other')

    def test_resumed_handoff_preserves_already_switched_room(self):
        with mock.patch.object(r.b,'loadroom',return_value=(r.pic('test10b.png'),2)),mock.patch.object(r,'click') as tap:
            self.assertEqual(r.change(10,2)[0],2)
            tap.assert_not_called()

    def test_swapped_rooms(self):
        for i in (10,12):
            self.assertEqual(r.inspect(r.pic(f'test{i}b.png'),i)[0],2)
            self.assertEqual(r.inspect(r.pic(f'test{i}a.png'),i)[0],1)

    def test_skip_when_morale_low(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(r,'STATE',Path(tmp)/'state.json'), mock.patch.object(r,'enter',return_value=1), mock.patch.object(r,'scan',return_value={i:[1,[44],[21 if i==8 else 65]] for i in range(1,14)}), mock.patch.object(r,'change') as change,mock.patch.object(r,'dorm') as dorm,mock.patch.object(r,'log'):
            r.work(dict(active=1,enabled=True),'switch')
            change.assert_not_called()
            dorm.assert_called_once()
            saved=r.b.read_json(r.STATE)
            self.assertEqual(saved['active'],1)
            self.assertGreater(saved['switch_at'],time.time()+3500)

    def test_resume_after_dorm_failure(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(r,'STATE',Path(tmp)/'state.json'), mock.patch.object(r,'enter',return_value=1), mock.patch.object(r,'scan',return_value={i:[1,[44],[62]] for i in range(1,14)}), mock.patch.object(r,'change') as change,mock.patch.object(r,'dorm',side_effect=RuntimeError),mock.patch.object(r,'log'):
            change.return_value=(2,[45],[62])
            with mock.patch.object(r,'BASE',Path(tmp)):
                self.assertRaises(RuntimeError,r.work,dict(active=1,enabled=True),'switch')
            proof=r.b.read_json(Path(tmp)/'handoff.json')
            self.assertEqual(len(proof['rooms']),13)
            self.assertEqual(proof['active'],2)
            self.assertEqual(change.call_count,13)
            saved=r.b.read_json(r.STATE)
            self.assertEqual(saved['active'],2)
            self.assertEqual(r.due(saved,time.time()),'rest')

if __name__=='__main__':
    unittest.main()
