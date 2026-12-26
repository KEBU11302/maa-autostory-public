"""Offline checks for the private Sami engine and scheduler handoff."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from autostory import sami_loop as s, sami_native as n


class NativeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        # A single scratch directory stands in for a verified resource junction.
        for name in n.HOST:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
        (self.home / "manifest.json").write_text(
            json.dumps(n.inventory(self.home, self.home)), encoding="utf-8")
        (self.home / "enabled").touch()

    def resolve(self):
        return n.resolve_native(self.home, self.home)[0]

    def test_switch(self):
        self.assertEqual(self.resolve(), self.home)
        n.switch("disable", self.home, self.home)
        self.assertIsNone(self.resolve())
        n.switch("enable", self.home, self.home)
        self.assertEqual(self.resolve(), self.home)

    def test_private_changed(self):
        (self.home / "MaaCore.dll").write_bytes(b"changed")
        self.assertIsNone(self.resolve())
        with self.assertRaises(RuntimeError):
            n.switch("enable", self.home, self.home)

    def test_host_update(self):
        (self.home / "resource/tasks/Roguelike/Sami.json").write_bytes(b"changed")
        self.assertIsNone(self.resolve())

    def test_missing_dependency(self):
        (self.home / "onnxruntime_maa.dll").unlink()
        self.assertIsNone(self.resolve())

    def test_bad_manifest(self):
        (self.home / "manifest.json").write_bytes(b"{")
        self.assertIsNone(self.resolve())

    def test_reject_wrong_resources(self):
        other = self.home / "other"
        (other / "resource").mkdir(parents=True)
        result, reason = n.resolve_native(self.home, other)
        self.assertIsNone(result)
        self.assertIn("资源路径", reason)

    def test_loaded_module_mismatch(self):
        paths = {name: str(self.home / name) for name in n.PRIVATE}
        paths["MaaUtils.dll"] = str(self.home.parent / "MaaUtils.dll")
        with patch.object(n, "loaded_paths", return_value=paths):
            with self.assertRaises(RuntimeError):
                n.verify_loaded(None, type("Stub", (), {"get_version": lambda: n.VERSION}), self.home)

    def test_schedule_xml(self):
        f = self.home / "task"
        self.assertFalse(n.rotation_disabled(f))
        template = r"""<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
        <RegistrationInfo><URI>\AutoStory-BaseShift-243</URI></RegistrationInfo>
        <Triggers><Enabled>false</Enabled></Triggers><Settings><Enabled>false</Enabled></Settings></Task>"""
        for text, expected in ((template, True), (template.replace("243", "other"), False),
                               (template.replace("Settings><Enabled>false", "Settings><Enabled>true"), False),
                               ("<malformed", False)):
            f.write_text(text, encoding="utf-16")
            self.assertEqual(n.rotation_disabled(f), expected)


class NavigationTests(unittest.TestCase):
    @staticmethod
    def frame_text(label="作战"):
        return [dict(text=text, score=.99, x=x, y=y, box=[x-10, y-9, x+10, y+9])
                for text, x, y in [("目标生命值", 220, 24), ("12味明冻土", 660, 60),
                                   ("?密文板", 830, 667), ("编队", 1100, 690), (label, 640, 431)]]

    def test_busy_recovery_only_on_known_scenes(self):
        for label, kind in [("作战", "map"), ("已领取所有奖励", "collected")]:
            texts = self.frame_text(label)
            self.assertEqual(s.live_scene(texts, ["昧明冻土"]), ("昧明冻土", kind))
            self.assertIsNone(s.live_scene(texts, ["密静林地"]))
            self.assertIsNone(s.live_scene(texts + [dict(text="是否重试")], ["昧明冻土"]))
            self.assertIsNone(s.live_scene(texts[1:], ["昧明冻土"]))
            _, rules, _ = s.overlay_rules(dict(live=kind))
            self.assertEqual(rules["Sami@Roguelike@Begin"]["next"], ["Sami@Roguelike@Stages"])
            self.assertEqual(rules["Sami@Roguelike@StartExplore"]["action"], "Stop")
        self.assertIsNone(s.live_scene(self.frame_text("收下"), ["昧明冻土"]))

    def test_handoff_is_read_only_and_rejects_changed_frames(self):
        import numpy as np
        d, v = Mock(), Mock()
        im = np.zeros((720, 1280, 3), dtype=np.uint8)
        d.shot.return_value = im
        v.texts.return_value = self.frame_text()
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, "BASE", Path(tmp)), \
                patch.object(s.care.startup, "foreground", return_value=s.care.startup.GAME):
            folder = s.BASE / ("a"*32)
            folder.mkdir()
            ticket = s.live_ticket(d, v, folder, "2026/12/26", ["昧明冻土"])
            self.assertGreater(ticket["after"], s.time.time()+90)
            self.assertTrue(s.saved_interruption(v, im, ticket))
            self.assertFalse(s.saved_interruption(v, im+25, ticket))
            v.texts.return_value = self.frame_text("已领取所有奖励")
            self.assertFalse(s.saved_interruption(v, im, ticket))
            d.shot.side_effect = [im, im+25]
            self.assertIsNone(s.live_ticket(d, v, folder, "2026/12/26", ["昧明冻土"]))
            d.tap.assert_not_called()
            d.swipe.assert_not_called()

    def test_opening_recovery_never_starts_new_exploration(self):
        prefix = "Sami@Roguelike@"
        for marker, entry in [(True, "ChooseOperFlag"), ("ready", "EnterAfterRecruit"),
                              (False, "Stages")]:
            _, rules, _ = s.overlay_rules({"recruit": marker, "floor": "初始招募"})
            self.assertEqual(rules[prefix+"Begin"]["next"], [prefix+entry])
            self.assertEqual(rules[prefix+"StartExplore"]["action"], "Stop")
            chain = rules[prefix+"RecruitWithoutButton"]["next"]
            self.assertLess(chain.index(prefix+"EnterAfterRecruit"), chain.index(prefix+"DropsFlag"))

    def test_loot_recovery_avoids_abandon_and_restart(self):
        prefix = "Sami@Roguelike@"
        _, rules, _ = s.overlay_rules({"loot": True, "floor": "密静林地"})
        self.assertEqual(rules[prefix+"Begin"]["next"], [prefix+"DropsFlag"])
        self.assertEqual(rules[prefix+"DropsFlag"]["onErrorNext"], [])
        self.assertEqual(rules[prefix+"StartExplore"]["action"], "Stop")

    def test_sami_level_and_title_joined_by_ocr(self):
        vision = Mock()
        for title, x, y, score, expected in [
            ("101科考记录", 1126, 55, .99, True),
            ("99 科考记录", 1120, 53, .96, True),
            ("科考记录", 1120, 55, .99, True),
            ("101科考记录", 200, 410, .99, False),
            ("101科考记录", 1126, 55, .80, False),
            ("101科考记录奖励", 1126, 55, .99, False),
        ]:
            vision.texts.return_value = [dict(text=title, x=x, y=y, score=score)]
            self.assertEqual("科考记录" in s.portal_labels(vision, None), expected)

    def test_only_two_consecutive_matches_allow_navigation(self):
        hit = (2, 817, 674)
        device = Mock()
        with patch.object(s, "check"), patch.object(s.time, "sleep"), \
                patch.object(s.nav, "step", side_effect=[None, hit, None, hit, hit]):
            self.assertEqual(s.stable_entry_step(device, Mock(), 2), hit)
            self.assertEqual(device.guard.call_count, 5)
        with patch.object(s, "check"), patch.object(s.time, "sleep"), \
                patch.object(s.nav, "step", side_effect=[hit, None]*3):
            with self.assertRaises(RuntimeError):
                s.stable_entry_step(device, Mock(), 2)
        device.tap.assert_not_called()


class ReservationTests(unittest.TestCase):
    def test_manual_entry_scope(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, "BASE", Path(tmp)), \
                patch.object(s, "ACCEPTED_NS", None), patch.object(s, "arm_stop_threshold"), \
                patch.object(s, "check"), patch.object(s, "task_running", return_value=False), \
                patch.object(s.loop.shift, "busy", return_value=False), patch.object(s.time, "sleep"), \
                patch.object(s.subprocess, "call", side_effect=[0, 10]) as call:
            self.assertEqual(s.main(["--from-home"]), 0)
            first, second = (c.args[0] for c in call.call_args_list)
            self.assertEqual(first[-1], "--from-home")
            self.assertNotIn("--from-home", second)
            self.assertEqual(first[:-1], second)

    def test_stop_uses_parent_acceptance_time(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, "BASE", Path(tmp)), \
                patch.object(s.loop, "check"), patch.object(s, "ACCEPTED_NS", None):
            marker = Path(tmp) / "stop-current"
            marker.touch()
            s.ACCEPTED_NS = marker.stat().st_mtime_ns
            with self.assertRaises(InterruptedError):
                s.check()
            s.ACCEPTED_NS += 1
            s.check()
            (Path(tmp) / "STOP").touch()
            with self.assertRaises(InterruptedError):
                s.check()

    def test_stop_during_worker_is_terminal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, "BASE", Path(tmp)), \
                patch.object(s, "ACCEPTED_NS", None), patch.object(s, "arm_stop_threshold"), \
                patch.object(s, "worker", side_effect=InterruptedError("stop")) as worker:
            self.assertEqual(s.main(["100", "--from-home"]), 10)
            worker.assert_called_once_with(True)
            self.assertEqual(s.ACCEPTED_NS, 100)

    def test_enabled_or_unknown_still_defers(self):
        with patch.object(n, "rotation_disabled", return_value=False), \
                patch.object(s.loop, "reservation", return_value="基建换班") as check:
            self.assertEqual(s.reservation(), "基建换班")
            check.assert_called_once_with()

    def test_disabled_keeps_care_and_training(self):
        for expected in ["", "早晚托管", "训练室"]:
            with patch.object(n, "rotation_disabled", return_value=True), \
                    patch.object(s.loop, "reservation", side_effect=["基建换班", expected]) as check:
                self.assertEqual(s.reservation(), expected)
                check.assert_called_with(skip_rotation=True)

    def test_care_slot(self):
        clock = dt.datetime.fromisoformat("2026-12-26T19:50:00+08:00")
        self.assertEqual(s.loop.handoff(clock, {}, {}, False), "早晚托管")

    def test_overlay_resume(self):
        nodes, fresh, floors = s.overlay_rules({})
        _, resume, _ = s.overlay_rules({"floor": 1})
        self.assertTrue(nodes and floors)
        self.assertNotIn("Sami@Roguelike@StartExplore", fresh)
        self.assertEqual(resume["Sami@Roguelike@StartExplore"]["action"], "Stop")
        self.assertEqual(s.run_params({"floor": 1}, 7)["difficulty"], -1)


if __name__ == "__main__":
    unittest.main()
