"""Offline recruitment/settlement replay. No device, live files or real worker."""
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from autostory import sami_loop as s
from autostory import sami_legacy as legacy


FLOOR = "密静林地"
FLOORS = [FLOOR, "积冰岩骸"]
FRAME = np.zeros((720, 1280, 3), dtype=np.uint8)


def event(msg, **fields):
    return dict(msg=msg, taskchain="Roguelike", taskid=1, **fields)


def step(name):
    return event(20002, first=[s.SAMI_BEGIN], details=dict(task=name, exec_times=13,
                                                         result=dict(text=FLOOR)))


def tail(count=6, *, limit=False, resumed=False):
    names = ["Begin"] + ([] if resumed else ["StartExplore", "NextLevel"])
    events = [event(10001), *map(step, names),
              event(20003, what="StageInfo", details=dict(name="低空机动")),
              event(20003, what="RoguelikeCombatEnd", details={})]
    events.extend(map(step, ["StartAction", "StartActionReCheck", "LoadingIcon",
                             "MissionCompletedFlag", "ClickToDrops", "DropsFlag", "GetDrop1",
                             "ChooseOperFlag", "ChooseOper"] + ["ChooseOperConfirm"] * count))
    if limit:
        events.extend([step("RecruitWithoutButton") for _ in range(10)])
        events.extend([event(20003, first=[s.SAMI_BEGIN], what="ExceededLimit",
                             details=dict(task="RecruitWithoutButton", exec_times=10, max_times=10)),
                       event(10002)])
    return events


def settlement():
    return event(20003, what="RoguelikeSettlement", details=dict(difficulty=11, game_pass=True))


def label(text, x, y):
    return dict(text=text, x=x, y=y, score=.96, box=[x-10, y-8, x+10, y+8])


def recruit():
    return [label("希望", 506, 32), label("技能", 89, 330), label("分支+", 265, 333),
            label("?密文板", 388, 670), label("确认招募", 1170, 680), label("招募", 650, 138)]


def vision(texts):
    v = Mock()
    v.texts.return_value = texts
    v.match.side_effect = lambda im, name, *args: (
        name.endswith("DropsFlag") or any(t["text"] == "确认招募" for t in texts))
    return v


class LegacyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.chain = [dict(e, uuid="device") for e in tail(limit=True)]
        self.sparse = [dict(e, time="t") for e in self.chain if s.key(e) in legacy.SAVED_KEYS]
        self.proof = dict(run_id="1"*32, date="2026/12/27", difficulty=11, floor=FLOOR,
                          recruit_retry=True, legacy_limit=True)

    def test_only_matching_unsettled_limit_is_eligible(self):
        self.assertEqual(legacy.match(self.chain, self.sparse, FLOORS, s.recruit_floor), FLOOR)
        for bad in (self.chain[:-1], self.chain[:-3]+self.chain[-2:],
                    self.chain[:3]+[dict(settlement(), uuid="device")]+self.chain[3:],
                    self.chain[:4]+[dict(step("Abandon"), uuid="device")]+self.chain[4:],
                    self.chain[:-1]+[dict(self.chain[-1], uuid="other")],
                    self.chain[:-1]+[dict(self.chain[-1], taskid=2)]):
            self.assertIsNone(legacy.match(bad, self.sparse, FLOORS, s.recruit_floor))
        self.assertIsNone(legacy.match(self.chain, self.sparse[1:], FLOORS, s.recruit_floor))

    def test_reject_alien_process_log(self):
        with self.assertRaises(ValueError):
            list(legacy.callbacks(['[Px41] Assistant::append_callback | TaskChainStart '
                                   '{"taskchain":"Roguelike","taskid":1}'], 42))

    def test_recruit_guard_requires_same_selection_and_no_settlement(self):
        events = [event(10001), *map(step, ["Begin", "ChooseOperFlag", "ChooseOper"]
                                        + ["ChooseOperConfirm"] * 6), event(10004)]
        token = dict(self.proof, live="recruit")
        self.assertTrue(legacy.delayed_recruit(events, token, 6))
        for bad in (events[:-2], events+[settlement()], events+[step("StartExplore")],
                    events+[step("NextLevel")], events+[step("Abandon")]):
            self.assertFalse(legacy.delayed_recruit(bad, token, 6))
        self.assertFalse(legacy.delayed_recruit(events, dict(token, live="map"), 6))

    def test_promotion_requires_both_names_and_class_no_dialog(self):
        labels = [label("辅助", 310, 154), label("SUPPORTER", 280, 90),
                  label("遥", 615, 100), label("HARUKA", 684, 245)]
        v = vision(labels)
        self.assertTrue(s.supporter_result(v, FRAME, ("遥", "HARUKA")))
        self.assertFalse(s.supporter_result(v, None, ("遥", "HARUKA")))
        self.assertFalse(s.supporter_result(v, FRAME, ("遥", "OTHER")))
        for word in ("确认招募", "正在提交反馈", "重试", "是否放弃"):
            self.assertFalse(s.supporter_result(vision(labels+[label(word, 10, 10)]), FRAME, ("遥", "HARUKA")))

    def test_loading_precedes_another_confirm(self):
        name = "Sami@Roguelike@ChooseOperConfirm"
        for ticket in ({}, self.proof):
            rule = s.overlay_rules(ticket)[1][name]
            self.assertEqual(rule["template"], "Roguelike@ChooseOperConfirm.png")
            self.assertEqual(rule["action"], "ClickSelf")
            self.assertEqual(rule["roi"], [1016, 602, 264, 118])
            self.assertEqual(rule["next"][0], name+"@NextAfterLoadingText")
            self.assertGreaterEqual(rule["postDelay"], 1000)

    def test_delayed_promotion_closes_only_matching_previous_win_once(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            base = Path(tmp)
            stack.enter_context(patch.multiple(s, BASE=base, check=Mock(), reservation=Mock(return_value=None)))
            t = dict(self.proof, live="recruit")
            parent, folder = base/t["run_id"], base/("b"*32)
            parent.mkdir()
            log = folder/"maa/debug/asst.log"
            log.parent.mkdir(parents=True)
            log.write_text("RoguelikeRecruitTaskPlugin::select_oper | Choose oper: 遥 ( elite 2 )", encoding="utf8")
            sparse = [e for e in self.sparse if s.key(e) != "StartExplore"]
            (parent/"events.ndjson").write_text("\n".join(map(s.json.dumps, sparse)), encoding="utf8")
            self.assertIsNone(s.prior_victory(dict(t, floor="积冰岩骸")))
            self.assertEqual(s.prior_victory(t).stage, "低空机动")
            labels = [label("辅助", 310, 154), label("SUPPORTER", 280, 90),
                      label("遥", 615, 100), label("HARUKA", 684, 245)]
            d, inputs = Mock(), Mock()
            d.shot.return_value = FRAME
            inputs.active.is_set.return_value = False
            events = [event(10001), *map(step, ["Begin", "ChooseOperFlag", "ChooseOper"]
                                          + ["ChooseOperConfirm"] * 6), event(10004)]
            stack.enter_context(patch.object(s.network, "victory", return_value=True))
            stack.enter_context(patch.object(s, "recover_recruit", return_value=dict(live="collected")))
            for _ in range(2):
                token = s.finish_delayed_recruit(d, vision(labels), folder, t, inputs, events)
                self.assertEqual(token, dict(live="collected", promoted="遥", difficulty=11))
            self.assertEqual([c.args[:2] for c in d.tap.call_args_list], [(1215, 42), (630, 630)])

    def test_save_requires_matching_level_and_label_positions(self):
        labels = [label("继续探索", 1136, 616), label("放弃本次探索", 1136, 336),
                  label("2026/12/27", 1160, 411), label(FLOOR, 1160, 443), label("科考记录", 1154, 51)]
        v = Mock()
        v.texts.side_effect = lambda im: labels if im.shape[:2] == (720,1280) else [labels[3]]
        with patch.object(s, "level_of", return_value=11):
            self.assertTrue(s.limit_portal(v, FRAME, self.proof))
            self.assertFalse(s.limit_portal(v, FRAME, dict(self.proof, difficulty=10)))
            self.assertFalse(s.limit_portal(v, FRAME, dict(self.proof, date="2026/12/26")))
            labels.append(label("开始探索", 1120, 601))
            self.assertFalse(s.limit_portal(v, FRAME, self.proof))
            labels.pop()
            labels[0] = label("继续探索", 1120, 345)
            self.assertFalse(s.limit_portal(v, FRAME, self.proof))

    def test_recovery_only_continues_and_keeps_source_immutable(self):
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            base = Path(root)
            d = Mock()
            d.shot.return_value = FRAME
            watch = MagicMock()
            active = watch.return_value.__enter__.return_value.active
            active.is_set.return_value = False
            prior = dict(state="done", run_id=self.proof["run_id"])
            s.write_json(base / "state.json", prior)
            stack.enter_context(patch.multiple(
                s, BASE=base, check=Mock(), reservation=Mock(return_value=""),
                task_running=Mock(return_value=False), InputWatch=watch))
            stack.enter_context(patch.object(s.care.startup, "foreground", return_value=s.care.startup.GAME))
            stack.enter_context(patch.object(s.time, "sleep"))
            v = vision(recruit())
            with patch.object(s, "limit_portal", return_value=False):
                with self.assertRaises(RuntimeError):
                    s.recover_legacy_portal(d, v, self.proof, prior)
                d.tap.assert_not_called()
            with patch.object(s, "limit_portal", return_value=True):
                active.is_set.return_value = True
                with self.assertRaises(RuntimeError):
                    s.recover_legacy_portal(d, v, self.proof, prior)
                d.tap.assert_not_called()
                active.is_set.return_value = False
                s.recover_legacy_portal(d, v, self.proof, prior)
                with self.assertRaises(RuntimeError):
                    s.recover_legacy_portal(d, v, self.proof, prior)
            d.tap.assert_called_once_with(1136, 616, 4)
            token = s.read_json(base / "resume.json")
            self.assertEqual(token["live"], "recruit")
            self.assertTrue(s.saved_interruption(v, FRAME, token))
            self.assertFalse((base / prior["run_id"]).exists())
            self.assertEqual(s.read_json(base / "state.json")["state"], "blocked")
            for name in ("Abandon", "StartExplore", "ExitThenAbandon"):
                self.assertEqual(s.overlay_rules(token)[1]["Sami@Roguelike@"+name]["action"], "Stop")


class RecoveryTests(unittest.TestCase):
    def test_early_stop_and_exhausted_native_task(self):
        for events in (tail(), tail(25, limit=True), tail(1, limit=True)):
            self.assertEqual(s.recruit_floor(events, {}, FLOORS), FLOOR)
        for events in (tail(5), tail() + [step("GetDropCompleted")],
                       tail() + [settlement()], tail() + [event(10000)],
                       tail() + [event(10001)], tail() + [dict(step("Begin"), taskid=2)],
                       tail()[:-1] + [dict(step("ChooseOperConfirm"), first=["Mizuki@Roguelike@Begin"])]):
            self.assertIsNone(s.recruit_floor(events, {}, FLOORS))
        self.assertIsNone(s.recruit_floor(tail(), {}, ["积冰岩骸"]))

    def test_no_retry_before_new_victory(self):
        ticket = dict(recruit_retry=True, floor=FLOOR, live="recruit")
        events = tail(resumed=True)
        self.assertEqual(s.recruit_floor(events, ticket, FLOORS), FLOOR)
        for missing in ("StageInfo", "RoguelikeCombatEnd", "MissionCompletedFlag", "DropsFlag"):
            self.assertIsNone(s.recruit_floor([e for e in events if s.key(e) != missing], ticket, FLOORS))
        self.assertIsNone(s.recruit_floor(tail(), ticket, FLOORS))

    def test_post_battle_does_not_accept_opening_or_modal(self):
        self.assertEqual(s.reward_scene(vision(recruit()), FRAME, FLOOR), "recruit")
        for word in ("选择助战", "初始招募", "是否确认", "重新登录", "放弃招募", "开始探索", "编队",
                     "正在提交反馈", "至神经"):
            self.assertIsNone(s.reward_scene(vision(recruit()+[label(word, 490, 203)]), FRAME, FLOOR))
        self.assertIsNone(s.reward_scene(vision(recruit()[:3]+recruit()[4:]), FRAME, FLOOR))
        self.assertIsNone(s.reward_scene(vision(recruit()), FRAME[:600], FLOOR))
        v = vision(recruit())
        v.match.side_effect = None
        v.match.return_value = False
        self.assertIsNone(s.reward_scene(v, FRAME, FLOOR))

    def test_loot_vs_map_requires_matching_floor(self):
        texts = [label("18"+FLOOR, 668, 60), label("目标生命值", 224, 25),
                 label("密文板", 840, 670), label("编队", 1090, 681), label("作战", 400, 400)]
        self.assertEqual(s.reward_scene(vision(texts), FRAME, FLOOR), "map")
        self.assertIsNone(s.reward_scene(vision(texts), FRAME, "积冰岩骸"))
        texts.append(label("不要了，走了", 736, 415))
        self.assertIsNone(s.reward_scene(vision(texts), FRAME, FLOOR))
        texts.append(label("收下", 158, 524))
        self.assertEqual(s.reward_scene(vision(texts), FRAME, FLOOR), "loot")
        self.assertIsNone(s.reward_scene(vision(texts), FRAME, "积冰岩骸"))

    def test_fog_needs_full_read_and_two_rows(self):
        texts = [label("3积冰岩", 662, 63), label("目标生命值", 224, 25),
                 label("密文板", 840, 670), label("编队", 1090, 681),
                 label("诡秘的预感", 440, 247), label("诡秘的预感", 440, 367)]
        for name, score, want in (("积冰岩骸", .92, "map"), ("积冰岩", .98, None),
                                  ("积冰岩骸", .84, None), (FLOOR, .98, None)):
            v = vision(texts)
            v.texts.side_effect = [texts, [dict(text=name, score=score)]]
            self.assertEqual(s.reward_scene(v, FRAME, "积冰岩骸"), want)
        self.assertIsNone(s.live_scene([label("积冰岩骸", 662, 63), *texts[1:-1]], FLOORS))

    def test_recovery_overlays_never_click_confirm_or_abandon_directly(self):
        prefix = "Sami@Roguelike@"
        for scene, first in [("recruit", "ChooseOperFlag"), ("loot", "DropsFlag"),
                             ("map", "Stages"), ("collected", "Stages")]:
            _, rules, _ = s.overlay_rules(dict(recruit_retry=True, live=scene))
            self.assertEqual(rules[prefix+"Begin"]["next"], [prefix+first])
            for task in ("StartExplore", "Abandon", "AbandonConfirm", "ExitThenAbandon"):
                self.assertEqual(rules[prefix+task]["action"], "Stop")


class WorkerReplayTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.device, self.inputs, self.core = Mock(), Mock(), Mock()
        self.elapsed = 0
        clock = Mock()
        clock.monotonic.side_effect = lambda: self.elapsed
        clock.sleep.side_effect = lambda delay: setattr(self, "elapsed", self.elapsed + delay)
        stack.enter_context(patch.object(s.network, "time", clock))
        self.device.shot.return_value = FRAME
        self.inputs.active.is_set.return_value = False
        watch = MagicMock()
        watch.return_value.__enter__.return_value = self.inputs
        self.workflow = Mock()
        self.v = vision(recruit())
        self.run_id = "a"*32
        self.folder = self.base/self.run_id
        self.ident = dict(run_id=self.run_id, started="2026-12-27T08:48:09+08:00")
        self.cfg = dict(device=s.care.SERIAL, mumu=dict(index=0, name="明日方舟"))
        stack.enter_context(patch.multiple(
            s, BASE=self.base, DIFFICULTY_STATE=self.base/"difficulty.json", workflow=self.workflow,
            check=Mock(), settings=Mock(return_value=self.cfg), task_running=Mock(return_value=False),
            reservation=Mock(return_value=None), portal=Mock(return_value=True),
            level_of=Mock(return_value=11), make_identity=Mock(return_value=self.ident),
            write_claim=Mock(), clear_claim=Mock(), InputWatch=watch, Core=Mock(return_value=self.core)))
        for obj, name, value in ((s.care, "LocalDevice", self.device), (s.nav, "reader", self.v),
                                 (s.sami_native, "resolve_native", (None, "offline")),
                                 (s.care.startup, "foreground", s.care.startup.GAME),
                                 (s.time, "sleep", None)):
            stack.enter_context(patch.object(obj, name, return_value=value))
        stack.enter_context(redirect_stdout(StringIO()))

    def replay(self, events, poll=True):
        def run(task, params, timeout, hook, observe):
            self.core.events = []
            for e in events:
                self.core.events.append(e)
                hook(e)
                if poll:
                    observe()
        self.core.run.side_effect = run
        return s.run()

    def tearDown(self):
        self.device.tap.assert_not_called()
        self.device.swipe.assert_not_called()

    def test_stops_before_fallback_and_rechecks_saved_scene(self):
        self.assertEqual(self.replay(tail(25, limit=True)), 0)
        self.assertEqual(len(self.core.events), len(tail(6)))
        ticket = s.read_json(self.base/"resume.json")
        self.assertEqual(ticket["live"], "recruit")
        self.assertEqual(ticket["difficulty"], 11)
        self.assertTrue(s.saved_interruption(self.v, FRAME, ticket))
        self.assertFalse(s.saved_interruption(self.v, FRAME+26, ticket))
        self.assertFalse(s.saved_interruption(vision([]), FRAME, ticket))
        self.assertEqual(s.read_json(self.base/"state.json")["state"], "blocked")
        self.assertEqual(self.workflow.end.call_args.args[0], "partial")
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_native_completion_without_settlement_uses_same_recovery(self):
        self.assertEqual(self.replay(tail(25, limit=True), poll=False), 0)
        self.assertEqual(s.read_json(self.base/"resume.json")["floor"], FLOOR)
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_loading_checks_do_not_reset_confirm_limit(self):
        sequence = tail(count=0)
        for _ in range(10):
            sequence.extend([step("ChooseOperConfirm"), step("NextAfterLoadingText")])
        self.assertEqual(self.replay(sequence), 0)
        self.assertEqual(sum(s.key(e) == "ChooseOperConfirm" for e in self.core.events), 6)
        self.assertEqual(s.read_json(self.base/"resume.json")["live"], "recruit")

    def test_boons_loop_yields_to_recovery_after_three_actual_clicks(self):
        name = "Sami@Roguelike@StageBoonsEnter"
        rule = s.overlay_rules({})[1][name]
        self.assertEqual(rule["template"], "Sami@Roguelike@StageTraderEnter.png")
        self.assertEqual(rule["next"][0], name+"@NextAfterLoadingText")
        self.assertGreaterEqual(rule["postDelay"], 1200)
        self.core.asst.running.return_value = False
        self.device.serial = s.care.SERIAL
        seq = [event(10001), *map(step, ["Begin", "StartExplore", "NextLevel", "StageBoons"])]
        seq.extend(map(step, ["StageBoonsEnter", "NextAfterLoadingText"] * 39))
        with patch.object(s.care, "idle"), patch.object(
                s, "restore_scene", return_value=dict(live="map", network_retry=True)) as restore:
            self.assertEqual(self.replay(seq), 0)
        self.assertEqual(restore.call_count, 1)
        self.assertEqual(restore.call_args.args[-1], "boons")
        self.assertEqual(sum(s.key(e) == "StageBoonsEnter" for e in self.core.events), 3)
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_independent_boons_do_not_share_streak(self):
        seq = [event(10001), *map(step, ["Begin", "StartExplore", "NextLevel"])]
        seq.extend(map(step, ["StageBoons", "StageBoonsEnter", "StageEncounterJudgeClick"] * 4))
        with patch.object(s, "restore_scene") as restore:
            self.assertEqual(self.replay(seq + [settlement(), event(10002)]), 0)
            restore.assert_not_called()

    def test_resume_reselects_then_settles_exactly_once(self):
        self.replay(tail())
        self.ident["run_id"] = "b"*32
        second = self.base/self.ident["run_id"]
        self.replay([event(10001), step("Begin"), step("ChooseOperFlag"), step("ChooseOper"),
                     step("ChooseOperConfirm"), step("GetDropCompleted"), settlement(), event(10002)])
        self.assertFalse((self.base/"resume.json").exists())
        self.assertEqual(s.read_json(second/"resumed.json")["run_id"], self.run_id)
        self.assertEqual(s.read_json(second/"params.json")["difficulty"], -1)
        rules = s.read_json(second/"overlay/resource/tasks/sami_resume.json")
        self.assertEqual(rules[s.SAMI_BEGIN]["next"], ["Sami@Roguelike@ChooseOperFlag"])
        self.assertEqual(len(s.difficulty_state()["history"]), 1)
        self.assertEqual(s.difficulty_state()["target"], 12)

    def test_second_stall_without_progress_stops_loop(self):
        self.replay(tail())
        self.ident["run_id"] = "b"*32
        second = [event(10001), step("Begin"), step("ChooseOperFlag"), step("ChooseOper")]
        with self.assertRaisesRegex(RuntimeError, "未取得整局结算"):
            self.replay(second + [step("ChooseOperConfirm") for _ in range(6)])
        self.assertFalse((self.base/"resume.json").exists())
        self.assertFalse(s.DIFFICULTY_STATE.exists())
        self.assertEqual(s.read_json(self.base/"state.json")["state"], "blocked")

    def test_late_settlement_preempts_resume(self):
        def late_event():
            if not any(s.key(e) == "RoguelikeSettlement" for e in self.core.events):
                self.core.events.append(settlement())
        self.core.close.side_effect = late_event
        self.replay(tail())
        self.assertFalse((self.base/"resume.json").exists())
        self.assertEqual(len(s.difficulty_state()["history"]), 1)

    def test_network_pause_after_combat_writes_only_one_bound_ticket(self):
        self.core.asst.running.return_value = False
        self.device.serial = s.care.SERIAL
        self.v.texts.return_value = recruit()
        def run(task, params, timeout, hook, poll):
            self.core.events = tail(1)[:6]
            for e in self.core.events:
                hook(e)
            raise s.network.NetworkPause("offline")
        self.core.run.side_effect = run
        with patch.object(s.care, "idle"), patch.object(s.network, "classify", return_value="recruit"):
            self.assertEqual(s.run(), 0)
        ticket = s.read_json(self.base/"resume.json")
        self.assertEqual(ticket["run_id"], self.run_id)
        self.assertTrue(ticket["network_retry"])
        self.assertTrue(s.saved_interruption(self.v, FRAME, ticket))
        self.assertFalse(s.saved_interruption(self.v, FRAME+25, ticket))
        self.assertFalse(s.DIFFICULTY_STATE.exists())
        self.assertEqual(s.read_json(self.base/"state.json")["state"], "blocked")
        rules = s.overlay_rules(ticket)[1]
        self.assertEqual(rules[s.SAMI_BEGIN]["next"], ["Sami@Roguelike@ChooseOperFlag"])
        self.assertEqual(rules["Sami@Roguelike@AbandonConfirm"]["action"], "Stop")

    def test_no_network_input_while_core_active(self):
        self.device.serial = s.care.SERIAL
        self.core.asst.running.return_value = True
        with patch.object(s.care, "idle"), patch.object(s.network, "probe", return_value="sync"):
            with self.assertRaisesRegex(RuntimeError, "取消重连"):
                self.replay(tail(1)+[event(10002)])
        self.assertFalse((self.base/"resume.json").exists())

    def delayed_worker(self, extra):
        self.device.serial = s.care.SERIAL
        def run(task, params, timeout, hook, poll):
            self.core.events = tail(1)[:6]
            for e in self.core.events:
                hook(e)
            raise s.network.NetworkPause("sync")
        def running():
            if self.elapsed >= 4.874 and len(self.core.events) == 6:
                self.core.events.extend(extra)
            return self.elapsed < 4.874
        self.core.run.side_effect = run
        self.core.asst.running.side_effect = running

    def test_delayed_native_stop_hands_off_after_drain_instead_of_aborting(self):
        self.delayed_worker([step("MissionCompletedFlag"), event(10004)])
        def observe(*args):
            self.assertGreaterEqual(self.elapsed, 5.474)
            return "recruit"
        with patch.object(s.care, "idle"), patch.object(s.network, "classify", side_effect=observe):
            self.assertEqual(s.run(), 0)
        ticket = s.read_json(self.base/"resume.json")
        self.assertEqual((ticket["floor"], ticket["difficulty"], ticket["run_id"]), (FLOOR, 11, self.run_id))
        self.assertEqual((self.folder/"events.ndjson").read_text(encoding="utf8").count("MissionCompletedFlag"), 1)
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_late_settlement_wins_over_network_recovery(self):
        self.delayed_worker([settlement(), event(10004)])
        with patch.object(s, "restore_scene") as restore:
            self.assertEqual(s.run(), 0)
        restore.assert_not_called()
        self.assertEqual(len(s.difficulty_state()["history"]), 1)
        self.assertEqual(s.difficulty_state()["target"], 12)
        self.assertFalse((self.base/"resume.json").exists())

    def test_late_terminal_or_drift_cannot_issue_a_ticket(self):
        self.delayed_worker([step("MissionFailedFlag2"), event(10004)])
        with patch.object(s, "restore_scene") as restore, self.assertRaisesRegex(RuntimeError, "原局证据不足"):
            s.run()
        restore.assert_not_called()
        self.assertFalse((self.base/"resume.json").exists())

    def test_callback_after_handoff_cancels_before_first_tap(self):
        self.delayed_worker([event(10004)])
        def changed(*args):
            self.core.events.append(step("MissionFailedFlag"))
            return "sync"
        with patch.object(s.care, "idle"), patch.object(s.network, "classify", side_effect=changed):
            with self.assertRaisesRegex(RuntimeError, "交接后又收到"):
                s.run()
        self.assertFalse((self.base/"resume.json").exists())

    def test_moving_picture_blocks_and_does_not_reopen(self):
        self.device.shot.side_effect = [FRAME, FRAME, FRAME, FRAME+40]
        with self.assertRaisesRegex(RuntimeError, "未确认稳定"):
            self.replay(tail())
        self.assertEqual(s.read_json(self.base/"state.json")["state"], "blocked")
        self.assertFalse((self.base/"resume.json").exists())
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_user_took_over_while_verifying(self):
        self.inputs.active.is_set.side_effect = [False, False, True]
        with self.assertRaisesRegex(RuntimeError, "复核被打断"):
            self.replay(tail(25, limit=True), poll=False)
        self.assertFalse((self.base/"resume.json").exists())

    def test_only_verified_result_advances(self):
        self.replay(tail(1)+[settlement(), event(10002)])
        self.assertEqual(s.difficulty_state()["target"], 12)
        self.assertEqual(s.read_json(self.base/"state.json")["state"], "done")
        self.assertEqual(self.workflow.end.call_args.args[0], "finished")

    def test_out_of_scope_settlement_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "结算无效"):
            self.replay(tail(1)+[dict(settlement(), taskid=2), event(10002)])
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_unconfirmed_end_needs_real_return_path(self):
        self.replay(tail(1)+[step("ClickToStartPointAfterFailed"), event(10002)])
        self.assertEqual(s.read_json(self.base/"state.json")["state"], "unverified")
        self.assertFalse(s.DIFFICULTY_STATE.exists())

    def test_unknown_limit_blocks_even_if_portal_detector_would_match(self):
        with self.assertRaisesRegex(RuntimeError, "未取得整局结算"):
            self.replay(tail(1)+[step("StartActionReCheck"), event(10002)])
        self.assertFalse((self.base/"resume.json").exists())
