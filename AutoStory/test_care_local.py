"""Read-only checks on this installation's saved captures and callbacks."""
import datetime
import json
import unittest
from unittest.mock import patch

import cv2

import care


@unittest.skipUnless((care.DATA/'act-1220/depot-DepotInfo.json').is_file(), 'local account fixtures unavailable')
class DailyTests(unittest.TestCase):
    def setUp(self):
        self.data = care.DATA / 'act-1220'
        self.stocks = json.loads(care.read_json(self.data / 'depot-DepotInfo.json')['data'])
        self.progress = care.proxy.load_progress()

    def test_home_and_foreign_account(self):
        for name, value in [('ra1399',83), ('Award-home',125), ('Mid-home',79),
                            ('End-home',1), ('pairhome',16), ('parahome',4)]:
            im = cv2.imread(str(self.data / (name + '.png')))
            self.assertEqual(care.balance(im), value)
            im[409:449,65:169] = 0
            with self.assertRaises(RuntimeError):
                care.balance(im)
        with self.assertRaises(RuntimeError):
            care.balance(cv2.imread(str(self.data / 'ra1394.png')))

    def test_morning_and_evening(self):
        for h, expected in [(7,'20261219-20'), (8,'20261220-08'), (19,'20261220-08'), (20,'20261220-20')]:
            self.assertEqual(care.slot(datetime.datetime(2026,12,20,h)), expected)

    def test_new_base_production(self):
        saved = care.ROOT / '20261220-20'
        self.assertFalse(care.base_notice(cv2.imread(str(saved / 'after-harvest.png'))))
        self.assertTrue(care.base_notice(cv2.imread(str(saved / 'after-post.png'))))

    def test_depot_and_expiry(self):
        self.assertEqual(care.choose(84, self.stocks, self.progress, True)[0], 'UR-6')
        self.stocks['30033'] = 120
        self.assertEqual(care.choose(84, self.stocks, self.progress, True)[0], 'UR-7')
        self.assertEqual(care.choose(84, self.stocks, self.progress, False)[0], '4-2')
        self.assertIsNone(care.choose(99, self.stocks, {}, True))
        self.assertIsNone(care.choose(99, {}, self.progress, True))

    def test_safe_batches(self):
        for live in [True, False]:
            for ap in range(207):
                result = care.choose(ap, self.stocks, self.progress, live)
                if ap < 6:
                    self.assertIsNone(result)
                    continue
                stage, count, item = result
                self.assertFalse(stage.endswith('-1'))
                self.assertTrue(live or not stage.startswith('UR-'))
                self.assertIn(item, self.stocks)
                self.assertTrue(1 <= count <= 6)
                self.assertLessEqual(care.stage_info(stage,'normal')['cost'] * count, ap)
                params = care.proxy.build_params('', count)
                self.assertFalse(params['medicine'] or params['stone'] or params['use_sanity_potion'])

    def test_event_before_cheaper_permanent_maps(self):
        self.stocks['30061'] = 200
        self.assertEqual(care.choose(12, self.stocks, self.progress, True)[0], 'UR-2')
        self.assertFalse(care.choose(12, self.stocks, self.progress, False)[0].startswith('UR-'))

    def test_terminal_shop_is_not_a_live_stage(self):
        end = care.rerun_event.CLOSE
        def label(text, x, y):
            return dict(text=text, x=x, y=y, score=.99, box=(x-10,y-6,x+10,y+6))
        page = [label('终端',89,671), label('前往上一次作战',1038,542),
                label('SIDESTORY',580,170), label('3天',582,244)]
        empty = label('stay tuned',340,304)
        closed = label('作战已结束',752,186)
        self.assertEqual(care.event_status(page + [empty, closed], end), 'off')
        self.assertEqual(care.event_status(page + [empty], end), 'review')
        self.assertEqual(care.event_status(page + [closed], end), 'review')
        self.assertEqual(care.event_status(page + [closed], end - datetime.timedelta(minutes=30)), 'UR')
        with self.assertRaises(RuntimeError):
            care.event_status([empty], end)

    def test_settlements(self):
        events = care.read_json(self.data / 'farm-poly.json')['events']
        self.assertEqual(care.proxy.verify_runs(events, 'UR-6', 2)['verified'], 2)
        self.assertEqual(care.proxy.verify_runs(events, 'UR-7', 2)['verified'], 0)
        self.assertTrue(care.proxy.verify_runs(events, 'UR-6', 3)['issues'])

    def test_user_blocks_start(self):
        with patch.object(care.shift,'busy',return_value=True), patch.object(care,'LocalDevice') as device:
            self.assertRaisesRegex(RuntimeError, '让行', care.run)
            device.assert_not_called()

    def test_same_slot_is_skipped(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp, patch.object(care, 'ROOT', Path(tmp)), \
             patch.object(care, 'idle'), patch.object(care, 'acquire_slot'), \
             patch.object(care, 'DeviceLock'), patch.object(care, 'task_running', return_value=False), \
             patch.object(care, 'LocalDevice') as device:
            (Path(tmp) / care.slot(datetime.datetime.fromisoformat(care.now()))).mkdir()
            care.run()
            device.assert_not_called()
