"""Offline only. All locks, state and fake workers are confined to temporary roots."""
import tempfile
import unittest
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from autostory import rogue_host as host, rogue_supervisor as sup, sami_loop as s
from autostory import rogue_checkpoint as proof, rogue_loop as standard, blackflow_loop as black, mumu
from autostory import core, ops, sami_monitor
from autostory.common import DeviceUnavailableError, read_json, write_json
from autostory.runtime_state import TaskLock, task_lock_path


class HostTests(unittest.TestCase):
    def setUp(self):
        self.d = Mock(serial=s.care.SERIAL)
        self.d.raw.return_value = b"USER PID NAME\nroot 1 system_server\n"
        self.launcher = next(iter(host.startup.LAUNCHERS))
        self.game = host.startup.GAME
        timer = patch.object(host.time, "sleep")
        timer.start()
        self.addCleanup(timer.stop)

    def resource_header(self):
        return [dict(text=t, score=.99, x=x, y=y) for t, x, y in
                [("清除缓存", 84, 49), ("网络检测", 232, 48), ("Ver:2.8.01", 85, 78)]]

    def test_pulsing_start_needs_two_new_matches_after_dim_frame(self):
        vision = Mock()
        vision.texts.side_effect = [self.resource_header()] * 4 + [[dict(text="终端", score=.99, x=840, y=150)]]
        bright = dict(score=.998, x=640, y=681)
        vision.match.side_effect = [bright, None, bright, bright]
        self.d.tap.side_effect = lambda *args: self.assertEqual(vision.match.call_count, 4)
        host.wake_cached(self.d, vision, Mock(), launched=True)
        self.d.tap.assert_called_once_with(640, 681, .5)

    def test_unmatched_resource_page_is_bounded_and_never_clicks(self):
        vision = Mock()
        vision.texts.return_value = self.resource_header()
        vision.match.return_value = None
        with self.assertRaisesRegex(RuntimeError, "启动按钮"):
            host.wake_cached(self.d, vision, Mock(), launched=True)
        self.assertEqual(vision.match.call_count, 9)
        self.d.tap.assert_not_called()

    def test_fades_between_start_wake_and_home_send_no_extra_taps(self):
        vision = Mock()
        wake = [dict(text="ARKNIGHTS", score=.99, x=639, y=421),
                dict(text="开始唤醒", score=.99, x=642, y=512)]
        fade = [dict(text="12+", score=.99, x=1238, y=45)]
        home = [dict(text="终端", score=.99, x=840, y=150)]
        vision.texts.side_effect = [self.resource_header()] * 2 + [fade, wake, wake, fade, home]
        vision.match.return_value = dict(score=.998, x=640, y=681)
        self.d.shot.side_effect = range(7)
        self.assertEqual(host.wake_cached(self.d, vision, Mock(), launched=True), 6)
        self.assertEqual([c.args for c in self.d.tap.call_args_list],
                         [(640, 681, .5), (642, 512, .5)])

    def test_verification_stops_resource_retry(self):
        vision = Mock()
        rows = self.resource_header()
        vision.texts.side_effect = [rows, rows + [dict(text="请输入验证码", score=.99, x=640, y=330)]]
        vision.match.return_value = None
        with self.assertRaisesRegex(RuntimeError, "人工处理"):
            host.wake_cached(self.d, vision, Mock(), launched=True)
        self.d.tap.assert_not_called()

    def test_exit_or_unknown_cause_only_launch_missing_game_once(self):
        with patch.object(host.startup, "foreground", side_effect=[self.launcher]*2+[self.game]):
            self.assertTrue(host.ensure_foreground(self.d, Mock()))
        self.assertEqual(sum("monkey" in c.args for c in self.d.raw.call_args_list), 1)
        with patch.object(host.startup, "foreground", return_value=self.game):
            self.assertFalse(host.ensure_foreground(self.d, Mock()))
        self.assertEqual(self.d.raw.call_count, 3)

    def test_minimized_background_unrelated_or_unreadable_are_untouched(self):
        for front, extra in [(self.launcher, self.game), ("other.app", ""), (None, ""),
                             (self.launcher, None)]:
            self.d.raw.return_value = (b"" if extra is None else
                ("PID NAME\n1 system_server\n3 "+extra).encode())
            with patch.object(host.startup, "foreground", return_value=front):
                with self.assertRaises(host.WaitForHost):
                    host.ensure_foreground(self.d, Mock())
        self.assertFalse(any("monkey" in c.args for c in self.d.raw.call_args_list))

    def test_stop_before_launch(self):
        with patch.object(host.startup, "foreground", return_value=self.launcher):
            with self.assertRaises(InterruptedError):
                host.ensure_foreground(self.d, Mock(side_effect=[None, None, InterruptedError()]))
        self.assertFalse(any("monkey" in c.args for c in self.d.raw.call_args_list))

    def test_exact_config_and_guard_reach_mumu(self):
        cfg = dict(device=s.care.SERIAL, mumu=dict(index=0, name="明日方舟", auto_launch=True))
        guard = Mock()
        with patch.object(host, "settings", return_value=cfg), \
                patch.object(s.care, "LocalDevice", return_value=self.d) as local, \
                patch.object(host.startup, "foreground", return_value=self.game):
            host.connect(guard)
            cfg["mumu"]["index"] = 1
            with self.assertRaises(RuntimeError):
                host.connect(guard)
            local.assert_called_once_with(launch=True, launch_guard=guard)
        self.assertFalse(host.transient(DeviceUnavailableError("未授权")))
        self.assertFalse(host.transient(DeviceUnavailableError("MuMu 端口已变化")))
        self.assertTrue(host.transient(DeviceUnavailableError("目标 MuMu 实例尚未就绪")))

    def test_nx_installation_without_manager(self):
        cfg = dict(name="明日方舟", index=0, auto_launch=True)
        with tempfile.TemporaryDirectory() as tmp, patch.object(mumu, "check_stop"), \
                patch.object(mumu, "assert_gui_idle"), patch.object(mumu, "launch_nx") as launch, \
                patch.object(mumu, "nx_status") as state, patch.object(mumu, "run_command") as command:
            root = Path(tmp).resolve()
            adb = root/"nx_main/adb.exe"
            binary = root/"nx_device/12.0/shell/MuMuNxDevice.exe"
            binary.parent.mkdir(parents=True)
            binary.touch()
            path = root/"vms/MuMuPlayer-12.0-0/configs"
            write_json(path/"extra_config.json", dict(playerName=cfg["name"]))
            write_json(path/"vm_config.json", dict(vm=dict(nat=dict(port_forward=dict(adb=dict(host_port=16384))))))
            def resolve(serial=s.care.SERIAL, guard=None):
                return mumu.resolve(adb, cfg, launch=True, guard=guard or Mock(), expected_serial=serial)
            command.return_value = Mock(stdout=b"1", returncode=0)
            state.side_effect = ["absent", "absent", "starting", "ready", "ready"]
            self.assertEqual(resolve(), s.care.SERIAL)
            launch.assert_called_once_with(binary, 0)
            launch.reset_mock()
            state.side_effect = ["starting", "ready", "ready"]
            self.assertEqual(resolve(), s.care.SERIAL)
            with self.assertRaisesRegex(DeviceUnavailableError, "端口"):
                resolve("127.0.0.1:5555")
            state.side_effect = ["absent", "absent"]
            with self.assertRaises(InterruptedError):
                resolve(guard=Mock(side_effect=[None, None, None, InterruptedError()]))
            launch.assert_not_called()

    def test_nx_foreign_listener_and_unrelated_vm_block_launch(self):
        import psutil
        c = Mock(pid=42, laddr=Mock(port=16384, ip="127.0.0.1"), status="LISTEN")
        with patch.object(psutil, "net_connections", return_value=[c]), patch.object(psutil, "Process") as owner:
            owner.return_value.name.return_value = "MuMuVMMHeadless.exe"
            owner.return_value.cmdline.return_value = ["vm.exe", "--comment", "MuMuPlayer-12.0-1"]
            with self.assertRaisesRegex(DeviceUnavailableError, "归属"):
                mumu.nx_status("MuMuPlayer-12.0-0", 16384, 0)
            c.laddr.ip = "0.0.0.0"
            with self.assertRaisesRegex(DeviceUnavailableError, "归属"):
                mumu.nx_status("MuMuPlayer-12.0-0", 16384, 0)

    def test_manager_polls_without_duplicate_launch_and_rejects_drift(self):
        cfg = dict(name="明日方舟", index=0, auto_launch=True)
        pending = dict(name=cfg["name"], index=0, error_code=0, is_process_started=False)
        ready = dict(pending, is_android_started=True, adb_host_ip="127.0.0.1", adb_port=16384)
        def reply(data):
            return Mock(stdout=json.dumps(data).encode(), returncode=0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(mumu, "check_stop"), \
                patch.object(mumu, "assert_gui_idle"), patch.object(mumu, "log"), \
                patch.object(mumu, "run_command") as command:
            adb = Path(tmp)/"adb.exe"
            adb.with_name("MuMuManager.exe").touch()
            command.side_effect = [reply(pending), reply({}), reply(pending), reply(ready),
                                   reply({}), reply(1)]
            self.assertEqual(mumu.resolve(adb, cfg, launch=True, expected_serial=s.care.SERIAL,
                                          guard=Mock()), s.care.SERIAL)
            self.assertEqual(sum("launch" in c.args[0] for c in command.call_args_list), 1)
            command.reset_mock()
            command.side_effect = [reply(dict(ready, adb_port=5555))]
            with self.assertRaisesRegex(DeviceUnavailableError, "端口"):
                mumu.resolve(adb, cfg, launch=True, expected_serial=s.care.SERIAL)
            self.assertEqual(command.call_count, 1)
            command.reset_mock()
            command.side_effect = [reply(pending)]
            with self.assertRaises(InterruptedError):
                mumu.resolve(adb, cfg, launch=True, guard=Mock(side_effect=[None, InterruptedError()]))
            self.assertEqual(command.call_count, 1)


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.folder = self.base / ("a"*32)
        self.folder.mkdir()
        self.parent = sup.Supervisor(self.base, "Sami", 123, Mock())
        self.token = self.parent.environment()["AUTOSTORY_ROGUE_ATTEMPT"]
        self.state = dict(session_ns=123, action="roguelike", chapter="Sami", attempt=self.token,
                          state="running", run_id=self.folder.name, pid=0, pid_created=123,
                          checkpoint=dict(floor=s.overlay_rules({})[2][0], date="2026/12/26",
                                          difficulty=7, stage="", ended=False))
        self.save()

    def save(self, **kw):
        write_json(self.base / "state.json", dict(self.state, **kw))

    def test_ten_minutes_offline_care_takes_both_locks_then_restore_once(self):
        elapsed = 0
        admissions = []
        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            if elapsed == 480:
                with TaskLock(task_lock_path(self.base)), TaskLock(self.base/"device.lock"):
                    admissions.append(elapsed)
        with patch.object(host.time, "sleep", side_effect=sleep):
            while elapsed < 600:
                self.assertTrue(self.parent.retry(host.RETRY))
                self.assertEqual(self.parent.environment()["AUTOSTORY_ROGUE_RESTORE"], self.token)
            self.assertEqual(elapsed, 825)
        self.assertEqual(admissions, [480])
        self.assertFalse((self.base/"supervisor.json").exists())
        self.assertFalse(self.parent.retry(0))
        self.assertFalse(self.parent.environment()["AUTOSTORY_ROGUE_RESTORE"])

    def test_old_session_other_worker_live_or_settled_never_restore(self):
        for change in [dict(session_ns=122), dict(state="done"), dict(terminal=True),
                       dict(attempt="other"), dict(chapter="Mizuki"),
                       dict(run_id="../anything"), dict(pid_created=None)]:
            self.save(**change)
            self.assertFalse(self.parent.retry(3221225477))
        self.save()
        with patch.object(sup, "identity_alive", return_value=True):
            self.assertFalse(self.parent.retry(1))
        (self.folder/"events.ndjson").write_text('{"what":"RoguelikeSettlement"}\n')
        self.assertFalse(self.parent.retry(1))

    def test_callback_arriving_before_drain_suppresses_crash_retry(self):
        native = core.Core.__new__(core.Core)
        native.events = []
        native.rogue_terminal = self.folder/"terminal.json"
        with patch.object(core, "DATA", self.base):
            native.callback(20003, json.dumps(dict(taskchain="Roguelike", what="RoguelikeSettlement",
                                                   details=dict(game_pass=True))).encode(), None)
        self.assertEqual(read_json(native.rogue_terminal)["event"], "RoguelikeSettlement")
        self.assertFalse(self.parent.retry(1))

    def test_actual_child_abrupt_exit_releases_both_locks(self):
        script = """
import os,sys
from pathlib import Path
from autostory import rogue_supervisor as sup, runtime_state as runtime
from autostory.common import read_json,write_json
base=Path(sys.argv[1])
sup.check_parent()
with runtime.TaskLock(runtime.task_lock_path(base)), runtime.TaskLock(base/'device.lock'):
    path=base/'state.json'
    state=read_json(path)
    state.update(runtime.make_identity('roguelike','Sami',run_id=state['run_id']))
    write_json(path, state)
    runtime.write_claim(base,state)
    os._exit(76)
"""
        env = self.parent.environment()
        self.save(attempt=env["AUTOSTORY_ROGUE_ATTEMPT"])
        rc = subprocess.call([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.base)],
                             cwd=Path(__file__).resolve().parents[1], env=env, timeout=20)
        self.assertEqual(rc, 76)
        self.assertFalse(s.task_running(self.base))
        with patch.object(self.parent, "wait") as wait:
            self.assertTrue(self.parent.retry(rc))
            self.assertEqual(self.parent.restore, env["AUTOSTORY_ROGUE_ATTEMPT"])
            wait.assert_called_once()
        with TaskLock(task_lock_path(self.base)), TaskLock(self.base/"device.lock"):
            pass

    def test_wait_status_works_before_first_native_log(self):
        parent = sup.Supervisor(self.base/"sami", "Sami", 123, Mock())
        moment = dt.datetime.fromisoformat(s.now())
        with patch.object(sami_monitor, "BASE", parent.base), parent.announce("等待网络", 30, "断线"):
            self.assertEqual(sami_monitor.snapshot()["state"], "waiting")
            self.assertEqual(ops.sami_task(self.base, moment)["state_label"], "等待网络")
            (parent.base/"stop-current").touch()
            self.assertEqual(ops.sami_task(self.base, moment)["state_label"], "已停止")

    def test_repeated_crash_retains_token_and_controlled_exit_stops(self):
        with patch.object(self.parent, "wait") as wait:
            for rc in [3221225477, 1, 1, 1, 1, 1]:
                self.assertTrue(self.parent.retry(rc))
                self.assertEqual(self.parent.environment()["AUTOSTORY_ROGUE_RESTORE"], self.token)
            self.assertEqual([c.args[1] for c in wait.call_args_list], [15, 30, 60, 120, 300, 300])
            self.assertFalse(self.parent.retry(sup.STOPPED))
            self.assertFalse(self.parent.retry(sup.BLOCKED))

    def test_new_ownership_during_map_continuation(self):
        with patch.object(self.parent, "wait"):
            self.assertTrue(self.parent.retry(host.RETRY))
            new = self.parent.environment()["AUTOSTORY_ROGUE_ATTEMPT"]
            self.save(attempt=new)
            self.assertTrue(self.parent.retry(1))
            self.assertEqual(self.parent.restore, new)

    def test_stop_during_backoff(self):
        self.parent.check.side_effect = [None, None, None, InterruptedError()]
        with patch.object(host.time, "sleep") as sleep, self.assertRaises(InterruptedError):
            self.parent.retry(1)
        sleep.assert_called_once_with(1)
        self.assertFalse((self.base/"supervisor.json").exists())

    def test_recheck_after_crash_real_locks_with_mocked_device(self):
        d, watch = Mock(), MagicMock()
        watch.return_value.__enter__.return_value.active.is_set.return_value = False
        d.shot.return_value = np.zeros((720, 1280, 3), np.uint8)
        with patch.multiple(s, DATA=self.base, BASE=self.base, ACCEPTED_NS=123, RESTORE=self.token,
                            check=Mock(), reservation=Mock(return_value=None), InputWatch=watch,
                            settings=Mock(return_value={}), Core=Mock(), DeviceLock=Mock(
                                side_effect=lambda: TaskLock(self.base/"device.lock"))), \
                patch.object(s.care, "idle"), patch.object(s.loop.shift, "busy", return_value=False), \
                patch.object(s.nav, "reader"), patch.object(host, "connect", return_value=(d, False)), \
                patch.object(s.network, "classify", return_value="map"), patch.object(s.time, "sleep"):
            self.assertEqual(s.worker(False), 0)
            ticket = read_json(self.base/"resume.json")
            self.assertEqual(ticket["run_id"], self.folder.name)
            self.assertEqual(ticket["live"], "map")
            with self.assertRaisesRegex(RuntimeError, "已变化"):
                s.worker(False)
            s.Core.assert_not_called()
            d.tap.assert_not_called()
            self.assertFalse(s.task_running(self.base))
        with TaskLock(task_lock_path(self.base)), TaskLock(self.base/"device.lock"):
            pass


class ThemeTests(unittest.TestCase):
    def test_trader_cannot_be_accepted_by_another_theme_even_with_wrong_floor_ocr(self):
        import cv2
        from autostory.vision import Vision
        v = Vision(ocr=lambda *args: ([], None))
        for theme in ("Phantom", "Mizuki"):
            template = next((standard.MAA/"resource/template/Roguelike").rglob(
                theme+"@Roguelike@StageTrader.png"))
            ref = cv2.imdecode(np.fromfile(template, dtype=np.uint8), cv2.IMREAD_COLOR)
            frame = np.zeros((720, 1280, 3), np.uint8)
            h, w = ref.shape[:2]
            frame[300:300+h, 400:400+w] = ref
            for guess in ("Phantom", "Mizuki"):
                titles = proof.titles(standard.MAA, guess)
                v.texts = Mock(return_value=[dict(text=t, score=.99, x=600, y=100)
                                             for t in (titles[0], "编队")])
                self.assertEqual(proof.on_map(v, frame, guess, titles[0], titles), theme == guess)

    def test_floor_and_map_anchors_are_theme_specific(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        for theme in standard.STANDARD:
            with self.subTest(theme=theme):
                allowed = proof.titles(standard.MAA, theme)
                v = Mock()
                rows = [dict(text=t, score=.98, x=590, y=150) for t in [allowed[0], "编队"]]
                v.texts.return_value = rows
                v.match.side_effect = lambda im, name, *a: name == theme+"@Roguelike@StageCombatOps"
                self.assertTrue(proof.on_map(v, frame, theme, allowed[0], allowed))
                self.assertFalse(proof.on_map(v, frame, theme, allowed[1], allowed))
                self.assertFalse(proof.on_map(v, frame, "Sami", allowed[0], allowed))
                rows.append(dict(text="继续探索", score=.99, x=640, y=520))
                self.assertFalse(proof.on_map(v, frame, theme, allowed[0], allowed))
                rules = standard.guards(theme, resume=True)
                prefix = theme+"@Roguelike@"
                self.assertEqual(rules[prefix+"Begin"]["next"], [prefix+"Stages"])
                for task in (*standard.STOP_TASKS, "StartExplore"):
                    self.assertEqual(rules[prefix+task]["action"], "Stop")

    def test_settlement_cannot_cross_theme_task_or_opening(self):
        for theme in standard.STANDARD:
            allowed = proof.titles(standard.MAA, theme)
            def event(msg=20002, **kw):
                return dict(msg=msg, taskid=123, taskchain="Roguelike", **kw)
            begin = event(details=dict(task="Begin"), first=[theme+"@Roguelike@Begin"])
            level = event(details=dict(task="NextLevel", result=dict(text=allowed[0])))
            start = event(details=dict(task="StartExplore"))
            end = event(20003, what="RoguelikeSettlement", details=dict(game_pass=False, difficulty=4))
            events = [event(10001), begin, start, level]
            self.assertEqual(proof.floor_after(events, theme, allowed), allowed[0])
            self.assertIsNone(proof.floor_after(events+[end], theme, allowed))
            self.assertIsNone(proof.floor_after(events, "Sami", allowed))
            self.assertIsNotNone(standard.verified_settlement(events+[end], 4, theme=theme))
            self.assertIsNone(standard.verified_settlement(events+[dict(end, taskid=44)], 4, theme=theme))
            self.assertIsNone(standard.verified_settlement(events+[end], 4, theme=theme, resumed=True))
            events.remove(start)
            self.assertIsNotNone(standard.verified_settlement(events+[end], 4, theme=theme, resumed=True))
            self.assertIsNone(proof.floor_after(events, theme, allowed, allowed[0]))

    def test_blackflow_crash_rebuild_requires_identical_dead_worker(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(black, "check"), \
                patch.object(black.bf, "binary_version", return_value="test"), \
                patch.object(black.bf, "process_run", return_value={"state":"error"}) as record:
            folder = Path(tmp)/("a"*32)
            state = dict(state="running", folder=folder.name, accepted_ns=2, pid_created=11, pid=0,
                         chapter="BlackFlow", version="test", mode="focused", started="test")
            write_json(folder/"state.json", state)
            write_json(folder.parent/"loop.json", dict(state, current=folder.name))
            write_json(folder/"params.json", black.bf.parameters("mechanic", continuous=True))
            self.assertIsNone(black.crash_record(folder, 1))
            with patch.object(black, "identity_alive", return_value=True):
                self.assertIsNone(black.crash_record(folder, 2))
            self.assertEqual(black.crash_record(folder, 2), {"state":"error"})
            self.assertIsNone(black.crash_record(folder, 2))
            record.assert_called_once()
