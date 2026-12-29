"""No live device or native library. The CLI separately exercises actual images."""
import unittest
from pathlib import Path
import tempfile

import numpy as np

from tactics.opening import interpret, single_life
from tactics.deployment import assess, collect_pairs


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.action = dict(battle="91", seq=1, stage="苔手", unit="维什戴尔", cause="deploy", fresh=True,
                           helper_ok=True, frame=5, x=2, y=2, cost_valid=True, kills_valid=True,
                           cost=25, kills=0, total=21)
        self.before = interpret([0, 21, 25, 1, 3, 15, 1, 0, 949, 4, 25, 1, 0, 1068], False)
        self.after = interpret([0, 21, 3, 1, 3, 15, 0, 0, 1068], False)
        self.first = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.second = self.first.copy()
        self.second[175:220, 365:404] = 200

    def test_consistency_needs_tile_change_card_and_cost(self):
        def check(second, after, point):
            return assess(self.action, "sniper", self.before, after, (self.first, second), point)
        center = [385, 235]
        ok = check(self.second, self.after, center)
        self.assertEqual(ok["status"], "consistent")
        self.assertFalse(ok["identity_verified"])
        for image, row, xy in [(self.first, self.after, center), (self.first+111, self.after, center),
                               (self.second, self.after, [301, 235]), (self.second, self.after, None),
                               (self.second, dict(self.after, dp=25), center),
                               (self.second, dict(self.after, cards=self.before["cards"]), center)]:
            self.assertEqual(check(image, row, xy)["status"], "insufficient")

    def test_distinguish_two_pioneers_only_when_price_and_remaining_hand_agree(self):
        action = dict(self.action, unit="芬", cost=14)
        before = interpret([0, 21, 14, 1, 1, 8, 1, 0, 700, 1, 9, 1, 0, 800, 3, 15, 0, 0, 900], False)
        after = interpret([0, 21, 10, 1, 1, 9, 1, 0, 800, 3, 15, 0, 0, 900], False)
        def inspect(first, second):
            return assess(action, "pioneer", first, second, (self.first, self.second), [385, 235])
        result = inspect(before, after)
        self.assertEqual((result["status"], result["card_cost"], result["same_role_cards"]),
                         ("consistent", 8, 2))
        self.assertFalse(result["identity_verified"])
        a, b, c = before["cards"]
        for start, end in (([dict(a, cost=9), b, c], [b, c]), ([a, b, c], [c, b]),
                           ([a, b, c], [dict(b, cooling=True), c]), ([a, b, c], [c]),
                           ([a, b, c], [dict(b, cost=10), c]), ([dict(a, ready=False), b, c], [b, c]),
                           ([a, b, dict(c, cost=-1)], [b, dict(c, cost=-1)])):
            with self.subTest(start=start, end=end):
                self.assertEqual(inspect(dict(before, cards=start), dict(after, cards=end))["status"],
                                 "insufficient")

    def test_foreign_or_incomplete_pairs_are_never_used(self):
        sample = {"battle": "91", "sample_seq": 1, "stage": "苔手", "before": True, "after": True,
                  "from": 5, "to": 6}
        report = dict(actions=[self.action], samples=[sample], aligned=True)
        chars = {"id": dict(name="维什戴尔", profession="SNIPER")}
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for side in ("before", "after"):
                (d/f"some_91-1-{side}.jpg").touch()
            self.assertEqual(len(collect_pairs(d, report, chars)), 1)
            for invalid in (dict(report, aligned=False), dict(report, samples=[sample, sample]),
                            dict(report, samples=[dict(sample, to=8)]),
                            dict(report, samples=[dict(sample, stage="其他")]),
                            dict(report, actions=[dict(self.action, helper_ok=False)])):
                self.assertFalse(collect_pairs(d, invalid, chars))
            (d/"other_91-1-before.jpg").touch()
            self.assertFalse(collect_pairs(d, report, chars))


class OpeningAdviceTests(unittest.TestCase):
    def setUp(self):
        self.raw = [0, 17, 21, 1, 3, 15, 1, 0, 593, 4, 24, 0, 0, 1068]

    def test_wait_for_sniper_when_defender_is_already_affordable(self):
        row = interpret(self.raw, True)
        self.assertEqual(row["advice"], "review_tank_first")
        self.assertEqual(row["missing_dp"], 3)
        self.assertEqual([c["role"] for c in row["cards"]], ["tank", "sniper"])
        self.assertNotIn("unit", row)

    def test_ambiguous_cooling_or_inconsistent_frames_cannot_trigger(self):
        self.assertNotEqual(interpret(self.raw, False)["advice"], "review_tank_first")
        for index, value in [(0, 1), (1, 0), (2, 14), (2, 24), (3, 0), (4, 1), (5, -1),
                             (6, 0), (7, 1), (9, 0), (10, 0), (11, 1), (12, 1), (13, 593)]:
            row = self.raw.copy()
            row[index] = value
            self.assertNotEqual(interpret(row, True)["advice"], "review_tank_first")
        for row in ([], self.raw[:-1], self.raw + [3, 9, 1, 0, 1186], self.raw + [4, 25, 0, 0, 1186]):
            self.assertNotEqual(interpret(row, True)["advice"], "review_tank_first")

    def test_life_needs_tower_and_exactly_one_narrow_digit(self):
        tower = np.random.default_rng(42).integers(0, 256, (34, 31, 3), dtype=np.uint8)
        frame = np.zeros((720, 1280, 3), np.uint8)
        frame[23:39, 760:762, 2] = 220
        for i in range(5):
            frame[24+i, 760-i, 2] = 220
        self.assertFalse(single_life(frame, tower))
        frame[13:47, 681:712] = tower
        self.assertTrue(single_life(frame, tower))
        frame[23:39, 771:773, 2] = 220
        self.assertFalse(single_life(frame, tower))
        self.assertFalse(single_life(frame[:600], tower))
