"""Offline checks for the private Sami engine and scheduler handoff."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from autostory import sami_loop as s, sami_native as n
from autostory.sami_input import Gesture, InputWatch


class ActiveProbeTests(unittest.TestCase):
    def setUp(self):
        self.d = Mock(serial=s.care.SERIAL)
        self.d.guard = lambda: s.care.LocalDevice.guard(self.d)
        self.d.ready.return_value = True
        self.inputs = Mock(reason="游戏画面内拖动")
        self.inputs.active.is_set.return_value = False
        self.v = Mock()

    def test_foreground_activity_alone_does_not_interrupt_running_probe(self):
        with patch.object(s, "check"), patch.object(s.care, "check_stop"), \
                patch.object(s.care, "ROOT") as root, patch.object(s.care.shift, "busy", return_value=True), \
                patch.object(s.care, "assert_gui_idle") as gui, \
                patch.object(s.care.startup, "foreground", return_value=s.care.startup.GAME), \
                patch.object(s.network, "dialog", return_value="sync") as dialog:
            root.__truediv__.return_value.exists.return_value = False
            self.assertEqual(s.active_probe(self.d, self.v, self.inputs), "sync")
            gui.assert_called_once()
            dialog.assert_called_once_with(self.v, self.d.shot.return_value)
            with self.assertRaisesRegex(RuntimeError, "模拟器正在使用"):
                s.network.probe(self.d, self.v)
            self.d.shot.assert_called_once()

    def test_gesture_or_stop_prevents_capture(self):
        with patch.object(s, "check") as check:
            self.inputs.active.is_set.return_value = True
            with self.assertRaisesRegex(s.UserActive, "拖动"):
                s.active_probe(self.d, self.v, self.inputs)
            self.inputs.active.is_set.return_value = False
            check.side_effect = InterruptedError("STOP")
            with self.assertRaisesRegex(InterruptedError, "STOP"):
                s.active_probe(self.d, self.v, self.inputs)
        self.d.shot.assert_not_called()

    def test_foreground_change_or_gui_control_prevents_capture(self):
        with patch.object(s, "check"), patch.object(s.care, "assert_gui_idle") as gui, \
                patch.object(s.care.startup, "foreground", return_value="other"):
            with self.assertRaisesRegex(RuntimeError, "前台有变化"):
                s.active_probe(self.d, self.v, self.inputs)
            gui.side_effect = RuntimeError("GUI busy")
            with self.assertRaisesRegex(RuntimeError, "GUI busy"):
                s.active_probe(self.d, self.v, self.inputs)
        self.d.shot.assert_not_called()


class MonitorTests(unittest.TestCase):
    def test_interrupted_fight_does_not_keep_live_kills_or_invent_a_result(self):
        from autostory import sami_monitor as monitor
        run = "a" * 32
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitor, "BASE", Path(tmp)), \
                patch.object(monitor, "identity_alive") as alive:
            folder = Path(tmp) / run
            log = folder / "maa/debug/asst.log"
            log.parent.mkdir(parents=True)
            log.write_text("[2026-12-27 18:41:00.123] Kills: 1 / 31", encoding="utf8")
            (folder / "events.ndjson").write_text(json.dumps(dict(
                time="2026-12-27T18:40:45+08:00", what="StageInfo", details=dict(name="度假村冤魂"))),
                encoding="utf8")
            for state, live, expected in [("running", True, "作战中"), ("blocked", True, "待核实"),
                                           ("running", False, "待核实")]:
                alive.return_value = live
                monitor.write_json(Path(tmp) / "state.json",
                                   dict(run_id=run, state=state, message="StageInfo 度假村冤魂"))
                data = monitor.snapshot()
                self.assertEqual(data["fights"][-1][2], expected)
                self.assertEqual(data["kills"], "1 / 31" if expected == "作战中" else "")
                if expected == "待核实":
                    page = monitor.page(dict(data, watching=False, health="已停止"))
                    self.assertNotIn("作战中", page)
                    self.assertIn("0 胜　0 负", page)


class InputTests(unittest.TestCase):
    def test_waiting_for_cost_is_not_a_deployment(self):
        from autostory.sami_monitor import deployment_note
        stage = '"what":"StageInfo"\n'
        drag = "BattleHelper::deploy_oper | enter\n" + "Swipe with scaled coordinates\n"*2
        log = stage + drag + "best deploy is 芬 with rank 2\n"
        log += "best deploy is 维什戴尔 with rank 5 but now waiting for cost.\n"*20
        self.assertEqual(deployment_note(log), "已发送部署拖动　芬　等待费用　维什戴尔")
        log += drag + "best deploy is 维什戴尔 with rank 5\n"
        self.assertEqual(deployment_note(log), "已发送部署拖动　芬、维什戴尔")
        self.assertNotIn("维什戴尔", deployment_note(log + stage))

    down = (10, (140, 230), True)
    up = (10, (140, 230), False)

    def test_only_left_button_in_foreground_game_image_counts(self):
        from autostory import sami_input as si
        user = Mock()
        user.GetForegroundWindow.return_value = 10
        user.IsIconic.return_value = False
        user.GetWindowTextW.side_effect = lambda h, b, n: setattr(b, "value", "明日方舟")
        user.GetAsyncKeyState.return_value = 0x8000
        rect = si.wt.RECT(100, 150, 1380, 870)
        with patch.object(si.ctypes, "windll", create=True) as api, \
                patch.object(si, "game_rect", return_value=rect):
            api.user32 = user
            for x, y in [(140, 120), (1381, 200), (99, 232), (101, 870), (140, 230)]:
                def cursor(ptr):
                    ptr._obj.x, ptr._obj.y = x, y
                    return 1
                user.GetCursorPos.side_effect = cursor
                self.assertEqual(si.observe(), self.down if (x, y) == (140, 230) else None)
            user.GetAsyncKeyState.assert_called_once_with(1)
            user.IsIconic.return_value = True
            self.assertIsNone(si.observe())
            user.IsIconic.return_value = False
            user.GetForegroundWindow.side_effect = [10, 20]
            self.assertIsNone(si.observe())

    def test_focus_hover_click_and_jitter_are_not_takeover(self):
        gesture = Gesture()
        self.assertIsNone(gesture.feed(None, 0))
        for i in range(100):
            self.assertIsNone(gesture.feed((10, (i, 230), False), i*.025))
        for i in range(24):
            self.assertIsNone(gesture.feed((10, (140+i, 230), True), 3+i*.025))
        self.assertIsNone(gesture.feed(self.up, 3.61))
        self.assertIsNone(gesture.feed(self.down, 4.21))

    def test_double_requires_release_and_same_game(self):
        for boundary, triggered in [(self.up, True), (None, False), ((20,(1,2),False), False)]:
            gesture = Gesture()
            gesture.feed(self.down, 0)
            gesture.feed(self.up, .1)
            gesture.feed(boundary, .2)
            self.assertEqual(bool(gesture.feed(self.down, .4)), triggered)

    def test_hold_or_intentional_drag(self):
        for at, distance, expected in [(.69,0,False), (.7,0,True), (.05,80,False),
                                       (.1,23,False), (.1,24,True)]:
            gesture = Gesture()
            gesture.feed(self.down, 0)
            self.assertEqual(bool(gesture.feed((10,(140+distance,230),True), at)), expected)

    def test_click_latches_but_transient_failure_recovers(self):
        sequence = [OSError(), self.down, self.up, self.down]
        with patch("autostory.sami_input.observe", side_effect=sequence):
            with InputWatch() as watch:
                self.assertTrue(watch.active.wait(1))
                self.assertIn("连续点击", watch.reason)
            self.assertFalse(watch.thread.is_alive())
        with patch("autostory.sami_input.observe", side_effect=OSError()):
            with InputWatch() as watch:
                self.assertTrue(watch.active.wait(1))
                self.assertIn("连续异常", watch.reason)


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
    def transition_error(*previous, before="Sami@Roguelike@NextLevel", task_id=1):
        def event(msg, **fields):
            return dict(msg=msg, taskchain="Roguelike", taskid=task_id, **fields)
        return s.CoreTaskError("Roguelike", 1, [
            *(event(20002, details=dict(task=name)) for name in previous),
            event(20002, details=dict(task="NextLevel", result=dict(text="昧明冻土"))),
            event(20000, pre_task=before), event(10000)])

    def test_transition_error_limited_to_one_retry_per_node(self):
        error = self.transition_error()
        self.assertEqual(s.stalled_floor(error, {}), "昧明冻土")
        retry = dict(level_retry=True)
        self.assertIsNone(s.stalled_floor(error, retry))
        self.assertIsNone(s.stalled_floor(self.transition_error("Stages"), retry))
        self.assertEqual(s.stalled_floor(self.transition_error("CloseEvent"), retry), "昧明冻土")
        self.assertIsNone(s.stalled_floor(self.transition_error(task_id=7), {}))
        self.assertIsNone(s.stalled_floor(self.transition_error(before="StartAction"), {}))
        error.events.append(dict(msg=1))
        self.assertIsNone(s.stalled_floor(error, {}))

    def test_transition_needs_matching_stable_idle_map(self):
        d, v = Mock(), Mock()
        args = (d, v, Path("run"), "2026/12/27", ["昧明冻土"], self.transition_error(), {})
        with patch.object(s, "check"), patch.object(s, "live_ticket") as capture, \
                patch.object(s, "saved_interruption") as verify:
            capture.return_value = None
            self.assertIsNone(s.recover_map(*args))
            self.assertEqual(capture.call_args.args[-1], ["昧明冻土"])
            capture.return_value = dict(live="collected")
            self.assertIsNone(s.recover_map(*args))
            capture.return_value = dict(live="map", floor="昧明冻土")
            verify.return_value = False
            self.assertIsNone(s.recover_map(*args))
            verify.return_value = True
            self.assertTrue(s.recover_map(*args)["level_retry"])
        d.tap.assert_not_called()
        d.swipe.assert_not_called()

    def test_formation_resume_preserves_native_template_and_skill_chain(self):
        prefix = "Sami@Roguelike@"
        for phase in ("formation", "editor", "empty"):
            _, rules, _ = s.overlay_rules({"live": phase, "floor": "深埋迷境"})
            self.assertEqual(rules[prefix+"Begin"]["next"], [prefix+"QuickFormation"])
            self.assertNotIn(prefix+"QuickFormation", rules)
            self.assertEqual(rules[prefix+"StartExplore"]["action"], "Stop")
        def event(name):
            return dict(taskchain="Roguelike", msg=20002, details=dict(task=name))
        level = event("NextLevel")
        level["details"]["result"] = dict(text="深埋迷境")
        events = [level, event("QuickFormation")]
        self.assertIsNone(s.formation_floor(events[:1], "昧明冻土"))
        self.assertEqual(s.formation_floor(events, "昧明冻土"), "深埋迷境")
        for step in ("FormationConfirm", "ReturnToMap", "StageEnterBattleAgain"):
            events.append(event(step))
            self.assertEqual(s.formation_floor(events, "昧明冻土"), "深埋迷境")
        self.assertIsNone(s.formation_floor(events+[event("WaitForStartButtonClicked")], None))

    def test_empty_rebuild_checks_count_and_fixed_bars(self):
        import numpy as np
        v = Mock()
        texts = [dict(text=text, score=.99, x=x, y=y, box=[x-10, y-9, x+10, y+9])
                 for text, x, y in [("快捷编队", 1007, 40), ("开始行动", 1068, 671),
                                    ("编队上限", 75, 685)]]
        v.match.return_value = True
        im = np.zeros((720, 1280, 3), dtype=np.uint8)
        for count, ok in [("0/8 ", True), ("0/12", True), ("1/8", False), ("0/0", False)]:
            v.texts.side_effect = [texts, [dict(text=count, score=.999)]]
            self.assertEqual(s.ready_formation(v, im, empty=True), ok)
        pulse = im.copy()
        pulse[90:605] = 23
        self.assertTrue(s.same_interruption(im, pulse, "empty"))
        self.assertFalse(s.same_interruption(im, pulse, "formation"))
        pulse[:75] = 23
        self.assertFalse(s.same_interruption(im, pulse, "empty"))

    def test_formation_requires_core_both_templates_and_no_popup(self):
        v = Mock()
        texts = [dict(text=text, score=.99, x=x, y=y, box=[x-10, y-9, x+10, y+9])
                 for text, x, y in [("快捷编队", 1007, 40), ("开始行动", 1068, 671),
                                    ("编队上限", 75, 685), ("维什戴尔", 294, 218)]]
        v.match.return_value = True
        for frame, ok in [(texts, True), (texts[:-1], False), (texts+[dict(text="是否重试")], False)]:
            v.texts.return_value = frame
            self.assertEqual(s.ready_formation(v, None), ok)
        v.texts.return_value = texts
        v.match.side_effect = [True, False]
        self.assertFalse(s.ready_formation(v, None))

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

    def test_loot_accepts_misread_floor_only_in_header(self):
        import numpy as np
        im = np.zeros((720, 1280, 3), dtype=np.uint8)
        ticket = dict(run_id="a"*32, floor="昧明冻土", loot=True)
        v = Mock()
        v.match.return_value = True
        texts = self.frame_text("不要了，走了")
        texts.append(dict(text="收下", x=158, y=523, score=.99))
        v.texts.return_value = texts
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, "BASE", Path(tmp)):
            folder = s.BASE / ticket["run_id"]
            folder.mkdir()
            self.assertTrue(s.cv2.imwrite(str(folder / "loot_pause.png"), im))
            self.assertTrue(s.saved_interruption(v, im, ticket))
            self.assertFalse(s.saved_interruption(v, im, dict(ticket, floor="密静林地")))
            texts[1]["x"] = 400
            self.assertFalse(s.saved_interruption(v, im, ticket))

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
    def test_late_care_holds_task_lock_past_reservation(self):
        with patch.object(s, "TaskLock") as factory, patch.object(s, "DeviceLock") as device, \
                patch.object(s, "check"), patch.object(s, "reservation", return_value=""), \
                patch.object(s, "task_running", return_value=False), \
                patch.object(s.loop.shift, "busy", return_value=False), \
                patch.object(s, "now", return_value="2026-12-27T08:35:01+08:00"), \
                patch.object(s, "read_json", return_value={"state": "running"}) as record, \
                patch.object(s.time, "sleep") as sleep, patch.object(s, "run", return_value=0) as run:
            lock = factory.return_value
            lock.acquire.side_effect = [False, True, False]
            self.assertEqual(s.worker(False), 0)
            record.assert_called_once_with(s.care.ROOT / "20261227-08" / "result.json", {})
            sleep.assert_called_once_with(10)
            lock.release.assert_called_once()
            record.return_value = {"state": "done"}
            with self.assertRaises(s.TaskBusy):
                s.worker(False)
            device.assert_called_once()
            run.assert_called_once_with(from_home=False)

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
