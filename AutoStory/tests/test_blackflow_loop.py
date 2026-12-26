import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autostory import blackflow_loop as loop


def result(win=False):
    return dict(state="done", started=1, aligned=True, entry_difficulty=5,
                settlement={"difficulty": 5, "game_pass": win})


class NativeLoopTests(unittest.TestCase):
    def test_shop_recovery_requires_both_fresh_confirmation_frames(self):
        from unittest.mock import MagicMock
        def frame(label):
            return [dict(text=w, x=x, y=y, score=.98) for w, x, y in
                    [("甜美的伤口",640,20), ("售卖",1030,135), ("购买",1175,137), (label,1200,548)]]
        v, d = MagicMock(), MagicMock()
        with (patch.object(loop, "read_json", return_value={"BlackFlow@Roguelike@NextLevel": {"text": ["a","甜美的伤口"]}}),
              patch.object(loop.bf.navigation, "reader", return_value=v),
              patch.object(loop.bf.navigation, "idle_map", return_value=False),
              patch.object(loop, "check"), patch.object(loop.care, "idle"),
              patch.object(loop, "TaskLock"), patch.object(loop, "DeviceLock"),
              patch.object(loop, "task_running", return_value=False),
              patch.object(loop.care, "LocalDevice", return_value=d)):
            v.texts.side_effect = [frame("离开"), frame("购买")]
            with self.assertRaises(RuntimeError):
                loop.leave_stalled_shop(2)
            d.tap.assert_not_called()
            v.texts.side_effect = [frame("离开")]*2 + [frame("确认离开")]*2
            loop.leave_stalled_shop(2)
            self.assertEqual(d.tap.call_count, 2)

    def test_wait_for_map_observes_without_input_and_honours_stop(self):
        from unittest.mock import MagicMock
        d = MagicMock(serial=loop.care.SERIAL)
        vision = MagicMock()
        with (patch.object(loop, "read_json", return_value={"BlackFlow@Roguelike@NextLevel": {"text": ["a","b"]}}),
              patch.object(loop.bf.navigation, "reader", return_value=vision),
              patch.object(loop, "delay") as sleep, patch.object(loop, "check"),
              patch.object(loop, "TaskLock"), patch.object(loop, "DeviceLock"),
              patch.object(loop, "task_running", return_value=False),
              patch.object(loop.shift, "busy", side_effect=[True,False,False,False,False]),
              patch.object(loop.care, "LocalDevice", return_value=d),
              patch.object(loop.care.startup, "foreground", side_effect=["other",loop.care.startup.GAME]),
              patch.object(loop.bf.navigation, "idle_map", return_value=True) as idle):
            loop.wait_for_map(Path("."), 2)
            idle.assert_called_once_with(vision, d.shot.return_value, "b")
            d.shot.assert_called_once()
            d.tap.assert_not_called()
            self.assertEqual(sleep.call_count, 3)
            sleep.side_effect = InterruptedError
            with self.assertRaises(InterruptedError):
                loop.wait_for_map(Path("."), 2)

    def test_mismatched_difficulty_requires_both_defeat_screens(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            row = result() | dict(core_seen=True, battles=[dict(outcome="loss", ended=True)])
            row["settlement"]["difficulty"] = 3
            def marker(task):
                match = dict(score=.96, template=f"BlackFlow@Roguelike@{task}.png")
                return dict(msg=20002, taskchain="Roguelike", details=dict(task=task, result=match))
            events = [marker("MissionFailedFlag"), dict(what="RoguelikeSettlement", details=row["settlement"]),
                      marker("MissionFailedFlag2")]
            path = folder / "events.ndjson"
            path.write_text("\n".join(map(json.dumps, events)), encoding="utf8")
            self.assertFalse(loop.settled(row))
            self.assertTrue(loop.mismatched_loss(folder, row))
            self.assertFalse(loop.mismatched_loss(folder, dict(row, conflicting_flags=True)))
            path.write_text("\n".join(map(json.dumps, events[1:])), encoding="utf8")
            self.assertFalse(loop.mismatched_loss(folder, row))

    def test_employ_timeout_recovers_once_only(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder = base / ("c" * 32)
            debug = folder / "maa/debug/asst.log"
            debug.parent.mkdir(parents=True)
            prefix = "BlackFlow@Roguelike@"
            details = dict(cur_retry=20, retry_times=20, to_be_recognized=[prefix + "EmployLeaveConfirm"])
            record = dict(cur_task=prefix + "EmployLeave", details=details)
            events = dict(what="BlackFlowRoutingDecision", details=dict(node_type="employ", floor=3))
            loop.write_json(base / "loop.json", dict(current=folder.name, accepted_ns=2, resume_from_ns=1))
            loop.write_json(folder / "state.json", dict(state="error", accepted_ns=1, started="now"))
            row = result() | dict(state="error", started_at="now", settlement=None, core_seen=True,
                                  battles=[dict(outcome="win")])
            loop.write_json(folder / "result.json", row)
            (folder / "events.ndjson").write_text(json.dumps(events))
            head = 'append_callback | ConnectionInfo ' + json.dumps(dict(details=dict(address=loop.care.SERIAL))) + '\n'
            debug.write_text(head + json.dumps(record, separators=(",", ":")))
            self.assertEqual(loop.paused_floor(folder, row, loop.care.SERIAL), 3)
            error = subprocess.CalledProcessError(1, ["child"])
            with patch.object(loop, "check"), patch.object(loop.subprocess, "run", side_effect=error) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    loop.single(folder, 2)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args.args[0][-2:], ["--resume-paused", folder.name])
            details["cur_retry"] = 19
            debug.write_text(head + json.dumps(record, separators=(",", ":")))
            self.assertIsNone(loop.paused_floor(folder, row, loop.care.SERIAL))

    def test_resume_same_map_then_repeat_with_preserved_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "loop.json"
            resume = "a" * 32
            loop.write_json(path, dict(state="blocked", current=resume, opening="机械师",
                                       accepted_ns=1, started="2026-12-22", completed=11, wins=0))
            with (patch.object(loop, "STATE", path), patch.object(loop, "BASE", path.parent),
                  patch.object(loop, "check"), patch.object(loop, "arm_stop_threshold"),
                  patch.object(loop, "delay"), patch.object(loop, "reservation", return_value=""),
                  patch.object(loop, "prepare") as prepare, patch.object(loop, "task_running", return_value=False),
                  patch.object(loop.shift, "busy", side_effect=[True, False, False]),
                  patch.object(loop, "single", side_effect=[result(True), InterruptedError("stop")]) as single):
                loop.supervise(2, None, None, None, resume)
            state = loop.read_json(path)
            self.assertEqual((state["completed"], state["wins"]), (12, 1))
            self.assertEqual(single.call_args_list[0].args[0].name, resume)
            self.assertTrue(single.call_args_list[0].kwargs["paused"])
            self.assertNotEqual(single.call_args_list[1].args[0].name, resume)
            prepare.assert_called_once_with(False)

    def test_pause_ticket_requires_same_device_and_unfinished_route(self):
        from autostory.blackflow_recovery import paused_floor
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ("b" * 32)
            debug = folder / "maa/debug/asst.log"
            debug.parent.mkdir(parents=True)
            debug.write_text('append_callback | ConnectionInfo {"details":{"address":"test"}}\n')
            loop.write_json(folder.parent / "loop.json", dict(current=folder.name, accepted_ns=9))
            loop.write_json(folder / "state.json", dict(state="stopped", accepted_ns=9, started="now",
                                                       message="肉鸽已让行，保留当前探索"))
            log = folder / "events.ndjson"
            log.write_text('{"what":"BlackFlowRoutingDecision","details":{"floor":3}}\n')
            row = result() | dict(state="stopped", settlement=None, started_at="now", core_seen=True,
                                  battles=[dict(outcome="win")])
            self.assertEqual(paused_floor(folder, row, "test"), 3)
            self.assertIsNone(paused_floor(folder, row, "other"))
            self.assertIsNone(paused_floor(folder, row | dict(confirmed_defeat=True), "test"))
            loop.write_json(folder / "state.json", dict(state="error", accepted_ns=9, started="now",
                                                       message="设备或游戏不在前台"))
            row["state"] = "error"
            self.assertEqual(paused_floor(folder, row, "test"), 3)
            self.assertIsNone(paused_floor(folder, row | dict(battles=[dict(outcome="unknown")]), "test"))
            log.write_text('{"what":"StageInfo"}\n')
            self.assertIsNone(paused_floor(folder, row, "test"))

    def test_failed_second_screen_requires_end_and_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            log = folder / "maa/debug/asst.log"
            log.parent.mkdir(parents=True)
            row = result() | dict(settlement=None, core_seen=True, battles=[
                dict(ended=True, evidence="MissionFailedFlag2", outcome="loss")])
            match = dict(template="BlackFlow@Roguelike@MissionFailedFlag2.png", score=.96)
            events = [dict(what="RoguelikeCombatEnd"), dict(msg=20002, taskchain="Roguelike",
                      details=dict(task="MissionFailedFlag2", result=match))]
            def dump():
                (folder / "events.ndjson").write_text("\n".join(map(json.dumps, events)), encoding="utf8")
            dump()
            log.touch()
            self.assertFalse(loop.missed_summary(folder, row))
            log.write_text("append_callback | SubTaskCompleted " + json.dumps(dict(
                pre_task="BlackFlow@Roguelike@MissionFailedFlag2",
                details=dict(task="ClickToStartPointAfterFailed"))), encoding="utf8")
            self.assertTrue(loop.missed_summary(folder, row))
            self.assertFalse(loop.missed_summary(folder, row | dict(conflicting_flags=True)))
            self.assertFalse(loop.settled(row))
            match["score"] = .3
            dump()
            self.assertFalse(loop.missed_summary(folder, row))

    def test_decisions(self):
        for win in [True, False]:
            self.assertTrue(loop.settled(result(win)))
        for change in [dict(state="stopped"), dict(aligned=False), dict(started=2),
                       dict(conflicting_flags=True), dict(entry_difficulty=4),
                       dict(settlement={}), dict(settlement={"difficulty": 5, "game_pass": 0})]:
            self.assertFalse(loop.settled(result() | change))
        self.assertTrue(loop.settled(result() | dict(settlement=None, confirmed_defeat=True)))

    def test_home_reservations(self):
        def when(hm):
            return dt.datetime.fromisoformat("2026-12-22T" + hm + ":00+08:00")
        training = dict(active=["塔露拉", 3, 3], next_check_after=when("23:05").isoformat())
        rotation = dict(enabled=True, rest_at=when("09:31").timestamp(), mid_done=False,
                        switch_at=when("14:31").timestamp())
        self.assertEqual(loop.handoff(when("09:12"), rotation, training, True), "")
        self.assertEqual(loop.handoff(when("09:40"), rotation, training, True), "基建换班")
        rotation["mid_done"] = True
        self.assertEqual(loop.handoff(when("09:49"), rotation, training, True), "")
        self.assertEqual(loop.handoff(when("19:45"), {}, training, True), "早晚托管")
        self.assertEqual(loop.handoff(when("20:08"), {}, training, False), "早晚托管")
        self.assertEqual(loop.handoff(when("20:23"), {}, training, True), "")
        self.assertEqual(loop.handoff(when("23:32"), {}, training, True), "训练室")

    def test_repeat_after_three_and_victory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "loop.json"
            with (patch.object(loop, "STATE", path), patch.object(loop, "check"),
                  patch.object(loop, "arm_stop_threshold"), patch.object(loop, "delay"),
                  patch.object(loop, "reservation", return_value=""), patch.object(loop, "prepare"),
                  patch.object(loop, "task_running", return_value=False),
                  patch.object(loop.shift, "busy", return_value=False),
                  patch.object(loop, "single", side_effect=[result(), result(True), result(),
                                                           result(), InterruptedError("stop")]) as mock):
                loop.supervise(1, None, None, None)
            state = loop.read_json(path)
            self.assertEqual((state["completed"], state["wins"], state["state"]), (4, 1, "stopped"))
            self.assertEqual(len({args.args[0] for args in mock.call_args_list}), 5)

    def test_scoped_stop_prevents_new_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            signal = Path(tmp) / "STOP"
            signal.touch()
            with (patch.object(loop, "STOP", signal), patch.object(loop, "check_stop"),
                  patch.object(loop.subprocess, "run") as run):
                with self.assertRaises(InterruptedError):
                    loop.single(Path(tmp), 1)
                run.assert_not_called()

    def test_same_run_recovery_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ("a" * 32)
            folder.mkdir()
            loop.write_json(folder / "retry_map.json", {"serial": loop.care.SERIAL})
            loop.write_json(folder / "retry.json", {"serial": "unrelated"})
            with patch.object(loop, "check"), patch.object(loop.subprocess, "run") as run:
                loop.single(folder, 1)
                self.assertEqual(run.call_count, 2)
                cmd = run.call_args.args[0]
                self.assertIn("--native", cmd)
                self.assertIn("--continuous", cmd)
                self.assertEqual(cmd[-2:], ["--resume-map", folder.name])
