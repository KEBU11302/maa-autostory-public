"""Offline tests for Sami difficulty progression (0.9.69)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from autostory import sami_loop as s


class FakeVision:
    def __init__(self, level=3):
        self.level = level

    def match(self, *args):
        return True

    def texts(self, im):
        if im.shape[1] in (780, 760):  # level crops, resized x4
            if self.level is None:
                return [{"text": "挑战自然", "score": .99}]
            return [{"text": str(self.level), "score": .99},
                    {"text": "挑战自然", "score": .98}]
        if im.shape[1] == 640:  # floor crop [420:465, 1080:1240] resized x4
            return [{"text": "积冰岩骸", "score": .99}]
        return [{"text": t, "score": .99} for t in
                ("科考记录", "常规行动", "开始探索", "继续探索", "放弃本次探索", "2026/12/23")]


IMAGE = np.zeros((720, 1280, 3), dtype=np.uint8)


class SavedMapTests(unittest.TestCase):
    def test_map_labels_tolerate_an_ocr_glyph_prefix(self):
        class V:
            def __init__(self, labels):
                self.labels = labels

            def texts(self, _):
                return [{"text": t} for t in self.labels]

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "r").mkdir()
            self.assertTrue(cv2.imwrite(str(base / "r" / "map.png"), IMAGE))
            ticket = {"run_id": "r"}
            with patch.object(s, "BASE", base):
                self.assertTrue(s.saved_map(V(["目标生命值", "?密文板", "编队"]),
                                           IMAGE, ticket))
                self.assertFalse(s.saved_map(V(["目标生命值", "编队"]),
                                            IMAGE, ticket))
                self.assertFalse(s.saved_map(V(["目标生命值", "?密文板", "编队"]),
                                            IMAGE, {"run_id": "missing"}))


class LevelTests(unittest.TestCase):
    def test_level_is_read_dynamically(self):
        for value in (0, 3, 4, 10, 15):
            self.assertEqual(s.level_of(FakeVision(value), IMAGE), value)
        self.assertIsNone(s.level_of(FakeVision(16), IMAGE))
        self.assertIsNone(s.level_of(FakeVision(None), IMAGE))

    def test_portal_accepts_any_valid_level_and_rejects_unclear(self):
        self.assertTrue(s.portal(FakeVision(3), IMAGE))
        self.assertTrue(s.portal(FakeVision(4), IMAGE))
        self.assertTrue(s.portal(FakeVision(15), IMAGE))
        self.assertFalse(s.portal(FakeVision(16), IMAGE))
        self.assertFalse(s.portal(FakeVision(None), IMAGE))

    def test_real_d7_portal_badge_is_read_by_ocr(self):
        from autostory.vision import Vision
        path = Path(__file__).parent / "fixtures" / "sami-portal-d7.png"
        if not path.is_file():
            self.skipTest("local D7 portal screenshot unavailable")
        im = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(im)
        self.assertEqual(s.level_of(Vision(backend="cpu"), im), 7)

    def test_saved_portal_accepts_higher_level(self):
        ticket = {"date": "2026/12/23", "floor": "积冰岩骸"}
        self.assertTrue(s.saved_portal(FakeVision(4), IMAGE, ticket))
        self.assertTrue(s.saved_portal(FakeVision(3), IMAGE, ticket))
        self.assertFalse(s.saved_portal(FakeVision(None), IMAGE, ticket))

    def test_run_params_only_sets_difficulty_for_a_fresh_run(self):
        self.assertEqual(s.run_params({}, 4)["difficulty"], 4)
        self.assertEqual(s.run_params(None, 4)["difficulty"], 4)
        self.assertEqual(s.run_params({"run_id": "x"}, 4)["difficulty"], -1)
        self.assertEqual(s.PARAMS["difficulty"], -1)
        self.assertEqual(s.run_params({}, 4)["theme"], "Sami")

    def test_settlement_message_flags_a_target_that_did_not_apply(self):
        settlement = {"difficulty": 3, "game_pass": True}
        self.assertEqual(s.settlement_message({}, 4, settlement),
                         "本轮结束 · 挑战自然 3 通关（目标 4 未生效）")
        self.assertEqual(s.settlement_message({}, 4, {"difficulty": 4, "game_pass": True}),
                         "本轮结束 · 挑战自然 4 通关")
        self.assertEqual(s.settlement_message({}, 4, {"difficulty": 4, "game_pass": False}),
                         "本轮结束 · 挑战自然 4 未通关")
        self.assertEqual(s.settlement_message({"run_id": "x"}, 4, settlement),
                         "本轮结束 · 挑战自然 3 通关")
        self.assertEqual(s.settlement_message({}, 4, None), "本轮结束，复核入口")
        self.assertEqual(s.settlement_message({}, 4, {"game_pass": True}), "本轮结束，复核入口")


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "difficulty.json"
        patcher = patch.object(s, "DIFFICULTY_STATE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed(self, target=4, cleared=3):
        self.path.write_text(json.dumps({
            "target": target, "highest_cleared": cleared, "history": [],
            "last": None, "updated": "2026-12-24T15:09:50+08:00"}), encoding="utf-8")

    def settle(self, difficulty, passed, run_id="r"):
        return s.record_settlement(
            {"details": {"difficulty": difficulty, "game_pass": passed}}, run_id)

    def test_clear_at_target_raises_the_target(self):
        self.seed()
        result = self.settle(4, True, "new")
        self.assertEqual(result["target"], 5)
        self.assertEqual(result["highest_cleared"], 4)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["target"], 5)
        self.assertEqual(state["highest_cleared"], 4)
        self.assertEqual(state["last"], {"at": state["last"]["at"], "run_id": "new",
                                         "difficulty": 4, "game_pass": True})
        self.assertEqual(state["history"][-1]["run_id"], "new")

    def test_clear_at_lower_actual_difficulty_keeps_target(self):
        self.seed(target=4, cleared=3)
        self.assertEqual(self.settle(3, True)["target"], 4)

    def test_failure_never_raises_the_target_or_the_cleared_mark(self):
        self.seed(target=5, cleared=4)
        result = self.settle(4, False)
        self.assertEqual(result["target"], 5)
        self.assertEqual(result["highest_cleared"], 4)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["last"]["game_pass"], False)
        self.assertEqual(state["history"][0]["run_id"], "r")

    def test_clear_at_max_stays_at_max(self):
        self.seed(target=15, cleared=14)
        result = self.settle(15, True)
        self.assertEqual(result["target"], 15)
        self.assertEqual(result["highest_cleared"], 15)

    def test_target_never_falls_below_the_cleared_mark(self):
        self.seed(target=2, cleared=5)
        result = self.settle(5, True)
        self.assertEqual(result["target"], 6)
        self.assertEqual(result["highest_cleared"], 5)

    def test_duplicate_settlement_for_the_same_run_is_ignored(self):
        self.seed()
        first = self.settle(4, True, "same-run")
        self.assertEqual(first["target"], 5)
        before = self.path.read_text(encoding="utf-8")
        self.assertIsNone(self.settle(4, True, "same-run"))
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        # A different outcome for the same run id is still accepted (not a duplicate).
        other = self.settle(4, False, "same-run")
        self.assertEqual(other["target"], 5)
        self.assertEqual(other["highest_cleared"], 4)

    def test_invalid_settlement_is_ignored(self):
        self.seed()
        before = self.path.read_text(encoding="utf-8")
        self.assertIsNone(self.settle(16, True))
        self.assertIsNone(self.settle(-1, True))
        self.assertIsNone(self.settle(4, 1))
        self.assertIsNone(self.settle(4, "true"))
        self.assertIsNone(s.record_settlement({"details": None}))
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_missing_state_starts_from_the_actual_difficulty(self):
        result = self.settle(3, True)
        self.assertEqual(result["target"], 4)
        self.assertEqual(result["highest_cleared"], 3)

    def test_corrupt_state_is_tolerated(self):
        self.path.write_text("{broken", encoding="utf-8")
        state = s.difficulty_state()
        self.assertIsNone(state["target"])
        self.assertEqual(state["highest_cleared"], 0)
        self.assertEqual(state["history"], [])
        self.assertEqual(self.settle(3, True)["target"], 4)


if __name__ == "__main__":
    unittest.main()
