import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

from autostory.home_observation import navigation_regions, story_overview_regions
from autostory import common, nav_hints
from autostory.motion import frame_motion, settle, signature
from autostory.navigation import CHAPTERS, Navigator
from autostory.story_zones import same_zone, text_button


ROOT = Path(__file__).resolve().parents[1]
OBSERVATION = ROOT / 'runtime/screens/observation/1795057365446238100.json'
FRAMES = [ROOT / f'runtime/screens/TL-map-{index}.png' for index in (1, 2, 3)]


def image(path):
    value = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    if value is None:
        raise AssertionError(f'cannot decode {path}')
    return value


class StoryOverviewTests(unittest.TestCase):
    def setUp(self):
        observation = OBSERVATION if OBSERVATION.exists() else ROOT / 'runtime/live-tl-overview-0947.json'
        if not observation.exists():
            self.skipTest('retained TL overview evidence unavailable')
        self.payload = json.loads(observation.read_text(encoding='utf-8'))
        self.texts = self.payload['texts']

    def test_stylised_title_typo_still_identifies_tl_overview(self):
        title = next(t for t in self.texts if '向前' in t['text'])
        self.assertNotEqual(title['text'], '时间啊，向前！')
        page, regions = navigation_regions(self.texts)
        self.assertEqual(page, 'story_overview')
        self.assertEqual(len(regions), 2)
        centers = [(x + w / 2, y + h / 2) for x, y, w, h in regions]
        self.assertAlmostEqual(centers[0][0], 813.5, delta=1.0)
        self.assertAlmostEqual(centers[1][0], 1105.0, delta=1.0)
        self.assertAlmostEqual(centers[0][1], 546.5, delta=1.0)
        self.assertAlmostEqual(centers[1][1], 447.0, delta=1.0)

    def test_one_zone_label_is_not_enough(self):
        texts = [t for t in self.texts if t['text'] != '世纪之春']
        self.assertEqual(story_overview_regions(texts), ())

    def test_detail_action_label_blocks_overview_classification(self):
        self.assertEqual(navigation_regions(self.texts + [{'text': '开始行动', 'score': .99,
                                                          'x': 1100, 'y': 650,
                                                          'box': [1050, 630, 1180, 680]}]),
                         (None, ()))

    def test_zone_anchors_ignore_animated_full_frame(self):
        if not all(path.exists() for path in FRAMES):
            self.skipTest('original multi-frame capture unavailable')
        frames = [image(path) for path in FRAMES]
        _, regions = navigation_regions(self.texts)
        first = frame_motion(signature(frames[0]), signature(frames[1]))
        second = frame_motion(signature(frames[1]), signature(frames[2]))
        self.assertFalse(first['stable'])
        self.assertFalse(second['stable'])
        _, report = settle(Mock(side_effect=frames), Mock(), Mock(),
                           rois=regions, kind='anchors')
        self.assertTrue(report['confirmed'])
        self.assertEqual(report['kind'], 'anchors')
        self.assertEqual(report['roi_count'], 2)

    def test_collection_progress_tabs_are_a_stable_page_identity(self):
        texts = [
            {'text': '默认进度', 'score': .999, 'x': 738, 'y': 42, 'box': [697, 28, 779, 56]},
            {'text': '奖励进度', 'score': .999, 'x': 848.5, 'y': 41.5, 'box': [807, 28, 890, 55]},
            {'text': '完成进度', 'score': .999, 'x': 959.5, 'y': 41.5, 'box': [918, 28, 1001, 55]},
        ]
        page, regions = navigation_regions(texts)
        self.assertEqual(page, 'collection')
        self.assertEqual(len(regions), 3)

    def test_stories_reuses_an_open_collection_grid(self):
        texts = [
            {'text': '默认进度', 'score': .999, 'x': 738, 'y': 42, 'box': [697, 28, 779, 56]},
            {'text': '奖励进度', 'score': .999, 'x': 848.5, 'y': 41.5, 'box': [807, 28, 890, 55]},
            {'text': '完成进度', 'score': .999, 'x': 959.5, 'y': 41.5, 'box': [918, 28, 1001, 55]},
        ]
        nav = Navigator.__new__(Navigator)
        nav.d = Mock()
        nav.v = Mock()
        nav.v.texts.return_value = texts
        nav.terminal = Mock(side_effect=AssertionError('must not leave the collection list'))
        nav.stories()
        nav.terminal.assert_not_called()

    def test_tl_layers_have_distinct_preferred_entry_cards(self):
        self.assertEqual(CHAPTERS['TL']['zone_entry'], '残照终尽')
        self.assertEqual(CHAPTERS['TL-EX']['zone_entry'], '长冬初青')
        self.assertEqual(CHAPTERS['TL-TR']['zone_entry'], '世纪之春')
        self.assertFalse(same_zone('TL', {'TL-EX'}, CHAPTERS))
        self.assertFalse(same_zone('TL-EX', {'TL'}, CHAPTERS))
        self.assertTrue(same_zone('TL-EX', {'TL-EX'}, CHAPTERS))
        button = text_button(self.texts, 'TL-EX', CHAPTERS['TL-EX'])
        self.assertIsNotNone(button)
        self.assertEqual(button['text'], '长冬初青')

    def test_visible_base_map_supersedes_a_stale_missing_hint(self):
        live = ROOT / 'runtime/live-tl-map-0947.json'
        if not live.exists():
            self.skipTest('live TL map evidence unavailable')
        texts = json.loads(live.read_text(encoding='utf-8'))['texts']
        image = np.zeros((720, 1280, 3), np.uint8)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(common, 'DATA', Path(tmp.name)):
            nav_hints.mark_missing('TL')
            self.assertIsNotNone(nav_hints.missing('TL'))
            nav = Navigator.__new__(Navigator)
            nav.catalog = Mock()
            nav.catalog.stages.return_value = ['TL-1']
            nav.d = Mock()
            nav.v = Mock()
            nav.observe = Mock(return_value=(image, texts))
            nav.stories = Mock(side_effect=RuntimeError('after stale hint'))
            nav.enter('TL')
            nav.stories.assert_not_called()
            nav.d.tap.assert_not_called()
            self.assertIsNone(nav_hints.missing('TL'))

    def test_observe_selects_anchor_mode_for_overview(self):
        nav = Navigator.__new__(Navigator)
        nav.d = Mock()
        nav.v = Mock()
        nav.d._needs_settle = True
        nav.d._settle_rois = ()
        regions = ((760, 524, 107, 45), (1046, 425, 118, 44))
        nav.v.texts.side_effect = [self.texts, self.texts]
        with patch('autostory.home_observation.navigation_regions',
                   return_value=('story_overview', regions)) as classify:
            with patch('autostory.home_observation.blocked_overlay', return_value=None):
                nav.observe()
        nav.d.invalidate_frame.assert_called_once_with(regions, kind='anchors')
        nav.d.tap.assert_not_called()


if __name__ == '__main__':
    unittest.main()
