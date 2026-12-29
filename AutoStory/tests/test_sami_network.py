"""Network handoff tests using a virtual clock and a disconnected fake device."""
import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, call, patch

import numpy as np

from autostory import sami_network as net
from autostory import sami_monitor as monitor
from autostory.common import write_json


FRAME = np.zeros((720, 1280, 3), dtype=np.uint8)
CTX = net.Context("密静林地", "违和", True, "2026/12/26", 7)
SERIAL = "127.0.0.1:16384"
PROFILE = dict(index=0, name="明日方舟")


def label(text, x, y, score=.99):
    return dict(text=text, x=x, y=y, score=score, box=[x-10, y-6, x+10, y+6])


def event(msg, task="", **fields):
    return dict(taskchain="Roguelike", taskid=1, msg=msg, first=["Sami@Roguelike@Begin"],
                details=dict(task=task, result=dict(text=CTX.floor), name=CTX.stage), **fields)


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.v = Mock()
        self.v.match.return_value = dict(x=634, y=491.5, score=.984)
        self.offline = [label("与神经网络连接丢失，请重新连接", 641, 309),
                        label("（错误号：0）", 641, 357, .89)]
        self.sync = [label("数据已更新，即将进行同步", 639, 333)]

    def dialog(self, rows):
        self.v.texts.return_value = rows
        return net.dialog(self.v, FRAME)

    def test_only_evidenced_messages_with_the_correct_tick(self):
        self.assertEqual(self.dialog(self.offline), "offline")
        self.assertEqual(self.dialog(self.sync), "sync")
        for bad in [self.offline[:1], self.sync + [label("验证", 600, 585)],
                    [*self.offline[:1], label("（错误号：1）", 640, 357)],
                    [dict(self.sync[0], score=.6)], [dict(self.sync[0], x=805)],
                    [label("服务器维护", 640, 333)], [label("是否花费源石", 640, 333)]]:
            self.assertIsNone(self.dialog(bad))
        for bad in [None, dict(x=632, y=532, score=.985), dict(x=634, y=491, score=.85)]:
            self.v.match.return_value = bad
            self.assertIsNone(self.dialog(self.sync))

    def test_modal_and_wrong_save_preempt_clickable_background(self):
        self.v.match.return_value = None
        for word in ("异地登录", "请重新登录", "验证码", "开始探索", "服务器维护", "继续探索",
                     "连接超时", "请重新同步", "即将进行同步"):
            self.v.texts.return_value = [label(word, 640, 333)]
            with self.assertRaises(RuntimeError):
                net.classify(self.v, FRAME, CTX, lambda _: False, lambda _: "map", lambda _: True)

    def test_signal_timeout_requires_exact_line_and_native_tick(self):
        row = label("当前信号不稳定，连接超时，请重新同步", 641, 333.5, .997)
        self.assertEqual(self.dialog([row]), "sync")
        for bad in ([dict(row, y=290)], [dict(row, score=.61)], [dict(row, text="请重新同步")],
                    [row, label("是否放弃探索", 640, 400)]):
            self.assertIsNone(self.dialog(bad))
        self.v.match.return_value = None
        self.assertIsNone(self.dialog([row]))

    def test_victory_must_match_the_finished_battle(self):
        rows = [label("作战", 112, 432), label("成功通过", 170, 553),
                label("目标生命值", 706, 247), label("指挥等级", 695, 372),
                label("违和", 110, 468)]
        self.assertTrue(net.victory(self.v, FRAME, rows, CTX))
        self.assertFalse(net.victory(self.v, FRAME, rows[:-1]+[label("其他", 110, 468)], CTX))
        self.assertFalse(net.victory(self.v, FRAME, rows, net.Context(CTX.floor, "违和", False, CTX.date, 7)))
        self.v.match.return_value = None
        self.assertFalse(net.victory(self.v, FRAME, rows, CTX))

    def test_only_same_device_battle_entry_arms_missing_end_recovery(self):
        begin = [event(10001), event(20002, "Begin")]
        entry = event(20002, "StageEnterBattleAgain", uuid="A")
        stage = event(20003, what="StageInfo", uuid="A", subtask="RoguelikeBattleTask",
                      **{"class": "asst::RoguelikeBattleTaskPlugin"})

        def read(*rows):
            return net.context(begin + list(rows), dict(floor=CTX.floor), [CTX.floor], CTX.date, 7)

        ctx = read(entry, stage)
        self.assertTrue(net.Context(**vars(ctx)).battle_started)
        self.assertFalse(ctx.ended)
        for sample in ((stage,), (entry, dict(stage, uuid="B")), (dict(entry, uuid=""), stage),
                       (entry, dict(stage, subtask="wrong")), (entry, stage, event(20002, "NextLevel")),
                       (dict(entry, first=["Mizuki@Roguelike@Begin"]), stage),
                       (entry, stage, event(20002, "GetDropCompleted")),
                       (entry, stage, event(20003, what="RoguelikeCombatEnd"))):
            self.assertFalse(read(*sample).battle_started)
        self.assertIsNone(read(entry, stage, event(20002, "MissionFailedFlag")))

    def test_missing_end_requires_full_screen_and_independent_exact_title(self):
        ctx = net.Context(CTX.floor, CTX.stage, False, CTX.date, 7, battle_started=True)
        rows = [label("作战", 112, 432), label("成功通过", 170, 553),
                label("目标生命值", 706, 247), label("指挥等级", 695, 372), label("违和", 110, 468)]
        crop = label("违和", 70, 40)
        self.v.texts.return_value = [crop]
        self.assertTrue(net.victory(self.v, FRAME, rows, ctx))
        self.assertEqual(self.v.texts.call_args.args[0].shape[:2], (92, 524))
        for bad in ([], [crop, crop], [dict(crop, score=.9)], [dict(crop, text="其他")]):
            self.v.texts.return_value = bad
            self.assertFalse(net.victory(self.v, FRAME, rows, ctx))
        self.v.texts.return_value = [crop]
        for bad in (rows[:-1], rows[:-1] + [dict(rows[-1], score=.91)], rows[1:], rows + [rows[-1]]):
            self.assertFalse(net.victory(self.v, FRAME, bad, ctx))
        self.v.match.return_value = None
        self.v.texts.return_value = rows + [label("请输入验证码", 640, 350)]
        with self.assertRaisesRegex(RuntimeError, "验证"):
            net.classify(self.v, FRAME, ctx, Mock(), Mock(), Mock())

    def test_review_requires_matching_floor_or_score_screen_difficulty(self):
        title = label("^查看数据回溯", 145, 42, .89)
        history = [title, label("TRAPPEDIN", 545, 141), label("驻足在" + CTX.floor, 355, 228)]
        score = [title, label("通过层数", 291, 190), label("领袖战斗次数", 886, 258),
                 label("获得物品数", 874, 190), label("挑战自然7", 810, 388)]
        for rows in (history, score):
            self.assertTrue(net.review_page(rows, CTX))
            self.assertFalse(net.review_page(rows[1:], CTX))
            self.assertFalse(net.review_page(rows[:-1], CTX))
            self.assertFalse(net.review_page(rows, net.Context("其他", "", False, CTX.date, 11)))

    def test_post_sync_floor_change_requires_two_matching_readings(self):
        begin = [event(10001), event(20002, "Begin")]
        ticket = dict(network_retry=True, floor=CTX.floor)
        other = "昧明冻土"
        def read(name, score=.99):
            return dict(event(20002), details=dict(task="NextLevel", result=dict(text=name, score=score)))
        def state(*levels):
            return net.context(begin+list(levels), ticket, [CTX.floor, other], CTX.date, 11)
        self.assertEqual(state(read(other), read(other)), net.Context(other, "", False, CTX.date, 11))
        for pair in ((read(other),), (read(CTX.floor), read(CTX.floor)), (read(other), read(CTX.floor)),
                     (read(other, .4), read(other)), (read(other), read(other, .45)),
                     (read(other), dict(read(other), first=["Mizuki@Roguelike@Begin"]))):
            self.assertIsNone(state(*pair))

    def test_no_foreign_task_or_repeat_without_progress(self):
        begin = [event(10001), event(20002, "Begin")]
        play = [event(20003, what="StageInfo"), event(20003, what="RoguelikeCombatEnd")]
        ticket = dict(network_retry=True, floor=CTX.floor)
        def state(events, save=ticket):
            return net.context(events, save, [CTX.floor], CTX.date, 7)
        self.assertEqual(state(begin + play), CTX)
        self.assertEqual(state(begin + [event(20002, "StartExplore"), event(20002, "NextLevel")] + play, {}), CTX)
        self.assertIsNone(state(begin))
        self.assertIsNone(state(begin + play, {}))
        for wrong in [event(10001), event(20003, what="RoguelikeSettlement"),
                      dict(event(20002), taskid=2), event(20002, "MissionFailedFlag"), event(1)]:
            self.assertIsNone(state(begin+play+[wrong]))


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.d = Mock(serial=SERIAL)
        self.d.shot.return_value = FRAME
        self.clock = Mock()
        self.t = 0
        self.clock.monotonic.side_effect = lambda: self.t
        self.clock.sleep.side_effect = self.advance
        p = patch.object(net, "time", self.clock)
        p.start()
        self.addCleanup(p.stop)

    def advance(self, seconds):
        self.t += seconds

    def test_native_stop_waits_for_the_last_callback_and_does_not_touch_the_device(self):
        core = Mock(events=[event(10001, uuid="same")])
        def running():
            if self.t >= 5.2 and len(core.events) == 1:
                core.events.append(event(10004, uuid="same"))
            return self.t < 4.874
        core.asst.running.side_effect = running
        snapshot = net.stopped_events(core, 1, Mock())
        self.assertGreaterEqual(self.t, 5.8)
        self.assertLess(self.t, 6.2)
        self.assertEqual(snapshot[-1]["msg"], 10004)
        core.events.append(event(20002))
        self.assertEqual(len(snapshot), 2)
        self.assertFalse(self.d.mock_calls)

    def test_stop_rejects_callback_from_another_owner_or_a_replaced_queue(self):
        for change in (dict(taskid=2), dict(uuid="different"), dict(taskchain="Fight"),
                       dict(msg=10001), dict(msg=1)):
            core = Mock(events=[event(10001, uuid="same"), dict(event(10004, uuid="same"), **change)])
            core.asst.running.return_value = False
            with self.assertRaisesRegex(RuntimeError, "其他任务或设备"):
                net.stopped_events(core, 1, Mock())
        core = Mock(events=[event(10001)])
        core.asst.running.return_value = False
        with self.assertRaisesRegex(RuntimeError, "记录已更换"):
            net.stopped_events(core, 1, lambda: setattr(core, "events", core.events.copy()))

    def test_stop_timeout_yields_to_supervisor_and_user_stop_has_priority(self):
        core = Mock(events=[event(10001)])
        core.asst.running.return_value = True
        with self.assertRaisesRegex(net.WaitForHost, "内核未停止"):
            net.stopped_events(core, 1, Mock(), timeout=1)
        with self.assertRaises(InterruptedError):
            net.stopped_events(core, 1, Mock(side_effect=[None, InterruptedError()]))
        self.assertFalse(self.d.mock_calls)

    def recover(self, observations, guard=lambda: None, timeout=180):
        observe = Mock(side_effect=observations)
        return net.recover(self.d, guard, observe, Mock(), lambda kind, _: kind, Mock(), timeout=timeout)

    def test_reconnect_saved_portal_victory_then_loot(self):
        path = ["offline"]*2 + [None, None] + ["saved"]*2 + ["victory"]*2 + ["loot"]*2
        self.assertEqual(self.recover(path), "loot")
        self.assertEqual(self.d.tap.call_args_list, [
            call(640, 491, .5), call(1136, 616, .5), call(630, 630, .5)])

    def test_resource_then_title_are_independent_one_shot_controls(self):
        start = ("login", "资源页开始", 640, 681)
        wake = ("login", "开始唤醒", 642, 512)
        self.assertEqual(self.recover([start, None, start, start, wake, wake, "map", "map"]), "map")
        self.assertEqual(self.d.tap.call_args_list, [call(640, 681, .5), call(642, 512, .5)])
        self.d.tap.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "重复"):
            self.recover([wake, wake] + [("login", "开始唤醒", 641, 512)] * 12)
        self.d.tap.assert_called_once_with(642, 512, .5)

    def test_review_page_never_gets_a_tap_or_becomes_a_ticket(self):
        with self.assertRaisesRegex(RuntimeError, "整局回顾"):
            self.recover(["review", "review"])
        self.d.tap.assert_not_called()
        self.assertEqual(self.recover(["review", "map", "map"]), "map")
        self.d.tap.assert_not_called()

    def test_single_frame_never_taps(self):
        self.assertEqual(self.recover(["offline", None, "sync", "map", "map"]), "map")
        self.d.tap.assert_not_called()

    def test_no_infinite_clicking_or_waiting(self):
        for kind, bound in [("offline", 3), ("sync", 1), ("saved", 1), ("victory", 2)]:
            self.d.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "重复"):
                self.recover([kind]*400)
            self.assertEqual(self.d.tap.call_count, bound)
        self.d.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "超时"):
            self.recover([None]*10, timeout=5)
        self.d.tap.assert_not_called()

    def test_stop_just_before_tap(self):
        guard = Mock(side_effect=[None, None, None, InterruptedError()])
        with self.assertRaises(InterruptedError):
            self.recover(["sync"]*2, guard)
        self.d.tap.assert_not_called()

    def test_adb_reconnect_only_same_running_mumu(self):
        self.d.raw.side_effect = [f"{SERIAL}\toffline\n".encode(), b"connected"]
        self.d.ready.return_value = True
        with patch.object(net.mumu, "resolve", return_value=SERIAL) as resolve:
            net.reconnect(self.d, PROFILE, SERIAL, Mock())
        resolve.assert_called_once_with(self.d.adb, PROFILE, launch=False)
        self.assertEqual(self.d.raw.call_args_list, [call("devices", timeout=4), call("connect", SERIAL, timeout=5)])
        self.d.tap.assert_not_called()

    def test_adb_port_change_and_unauthorized_never_connect(self):
        with patch.object(net.mumu, "resolve", return_value="127.0.0.1:7555"):
            with self.assertRaisesRegex(RuntimeError, "端口"):
                net.reconnect(self.d, PROFILE, SERIAL, Mock())
        self.d.raw.assert_not_called()
        self.d.raw.return_value = f"{SERIAL}\tunauthorized\n".encode()
        with patch.object(net.mumu, "resolve", return_value=SERIAL):
            with self.assertRaisesRegex(RuntimeError, "授权"):
                net.reconnect(self.d, PROFILE, SERIAL, Mock())
        self.d.raw.assert_called_once_with("devices", timeout=4)

    def test_loss_mid_recovery_discards_previous_frame(self):
        lost = net.DeviceUnavailableError("closed")
        lost.adb_stderr = f"error: device '{SERIAL}' not found"
        self.d.shot.side_effect = [FRAME, lost, FRAME, FRAME, FRAME]
        restore = Mock()
        observe = Mock(side_effect=["sync", "sync", "map", "map"])
        self.assertEqual(net.recover(self.d, Mock(), observe, Mock(), lambda k, _: k, Mock(),
                                     reconnect_once=restore), "map")
        restore.assert_called_once_with()
        self.d.tap.assert_not_called()

    def test_never_replay_uncertain_tap(self):
        restore = Mock()
        self.d.tap.side_effect = net.DeviceUnavailableError("device offline")
        with self.assertRaises(net.DeviceUnavailableError):
            net.recover(self.d, Mock(), lambda _: "sync", Mock(), Mock(), Mock(), reconnect_once=restore)
        restore.assert_not_called()
        self.d.tap.assert_called_once_with(640, 491, .5)


class MonitorProofTests(unittest.TestCase):
    def test_visual_victory_needs_corresponding_segment_stage_and_time(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitor, "BASE", Path(tmp)):
            folder = monitor.BASE / ("a" * 32)
            folder.mkdir()
            write_json(monitor.BASE / "state.json", dict(run_id=folder.name, state="blocked"))
            stamp = "2026-12-27T16:16:48+08:00"
            stage = dict(what="StageInfo", details=dict(name="苔手"), time=stamp)
            (folder / "events.ndjson").write_text(json.dumps(stage)+"\n", encoding="utf8")
            proof = dict(success=True, stage="苔手", at="2026-12-27T16:18:40+08:00",
                         evidence=str(Path(folder.name) / "after-sync.png"))
            def status(**change):
                write_json(folder / "sync_recovery.json", dict(proof, **change))
                return monitor.snapshot()["fights"][-1][2]
            self.assertEqual(status(), "待核实")
            (folder / "after-sync.png").touch()
            self.assertEqual(status(), "胜利（画面复核）")
            self.assertEqual(status(stage="其他"), "待核实")
            self.assertEqual(status(at="2026-12-27T15:00:00+08:00"), "待核实")
            (monitor.BASE / "foreign.png").touch()
            self.assertEqual(status(evidence="foreign.png"), "待核实")
