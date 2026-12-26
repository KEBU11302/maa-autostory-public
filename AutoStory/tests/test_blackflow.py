"""Offline checks. No task is sent to MaaCore or the emulator."""
import json
import os
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

if os.name == "nt":
    # Keep the FILETIME type used by runtime_state's cached kernel32 declaration
    # alive when the fake device modules are removed from sys.modules.
    import ctypes.wintypes

from autostory import blackflow as runner
from autostory import blackflow_navigation as navigation
from autostory import blackflow_plans as plans
from autostory.blackflow_hp import assess
from autostory.blackflow_report import publish
from autostory.blackflow_stats import key, samples, select, summarize
from autostory.common import read_json, write_json

STAGE = "遗忘时间"
MANIFEST = {STAGE: {"variant": "guard", "revision": "r1"}}


def extra(what, **details):
    return {"what": what, "msg": 20003, "details": details, "taskchain": "Roguelike"}


def task(name, msg=20002):
    return {"msg": msg, "taskchain": "Roguelike", "details": {"task": "BlackFlow@Roguelike@" + name}}


def record(what, **details):
    return "Assistant::append_callback | SubTaskExtraInfo " + json.dumps(extra(what, **details))


def history(variant, outcomes):
    return [dict(name=STAGE, revision="r1", variant=variant, outcome=o) for o in outcomes]


def replay(flags, commands=None, manifest=MANIFEST, locations=None):
    events = [task("StartExplore"), extra("BlackFlowRoutingDecision", floor=1, node_type="battle_normal"),
              extra("StageInfo", name=STAGE), extra("RoguelikeCombatEnd"), *flags]
    if commands is None:
        commands = ["best deploy is 机械师 with rank 3 but now waiting for cost.",
                    "best deploy is 酒神 with rank 10\n"]
    lines = ["Choose oper: 酒神 ( elite 1 level 80 )", record("StageInfo", name=STAGE), *commands,
             record("RoguelikeCombatEnd"), "best deploy is 机械师 with rank 3"]
    return summarize(events, lines, manifest, locations)


def completed():
    r = replay([task("MissionCompletedFlag"), extra("RoguelikeSettlement", difficulty=5,
                                                    floor=1, game_pass=False, boss=0)])
    return dict(**r, started_at="2026-12-01", state="done", profile="p", core_seen=True,
                mode="adaptive", opener="酒神")


class Attribution(unittest.TestCase):
    def test_only_complete_events(self):
        self.assertEqual("", key(task("StartExplore", 20001)))
        self.assertEqual("", key({**task("StartExplore"), "taskchain": "Copilot"}))
        self.assertEqual("", key(dict(task("StartExplore", 20003), what="")))

    def test_battle_not_exploration(self):
        r = completed()
        b = r["battles"][0]
        self.assertEqual("win", b["outcome"])
        self.assertFalse(r["settlement"]["game_pass"])
        self.assertEqual([["酒神", 10]], b["commands"])
        self.assertEqual(1, b["waits"])
        self.assertEqual([b], list(samples([r], "p", 5)))

    def test_settlement_is_not_combat(self):
        for flags in ([], [extra("RoguelikeSettlement", game_pass=False)],
                      [task("DropsFlag")], [task("MissionCompletedFlag", 20001)],
                      [extra("BlackFlowRoutingDecision"), task("MissionFailedFlag")]):
            self.assertEqual("unknown", replay(flags)["battles"][0]["outcome"])

    def test_delayed_failure(self):
        flags = [extra("RoguelikeSettlement", game_pass=False), task("MissionFailedFlag2")]
        self.assertEqual("loss", replay(flags)["battles"][0]["outcome"])

    def test_contradictory_flags_are_not_a_defeat_or_training_signal(self):
        for names in (["MissionFailedFlag", "MissionCompletedFlag", "MissionFailedFlag2"],
                      ["MissionFailedFlag", "MissionFailedFlag2", "MissionCompletedFlag"]):
            r = replay([task(name) for name in names])
            self.assertTrue(r["conflicting_flags"])
            self.assertFalse(r["confirmed_defeat"])
            self.assertEqual("unknown", r["battles"][0]["outcome"])
            row = dict(completed(), conflicting_flags=True, entry_difficulty=5)
            self.assertFalse(runner.can_repeat(row, returned=True))
            self.assertEqual([], list(samples([row], "p", 5)))

    def test_later_recruit_does_not_count_as_opener(self):
        r = summarize([], ["Choose oper: 电弧 ( elite 1 level 80 )",
                           record("BlackFlowRoutingDecision", floor=1),
                           "Choose oper: 酒神 ( elite 1 level 80 )"], {})
        self.assertEqual(["电弧"], r["opening_recruits"])
        self.assertEqual(["电弧", "酒神"], r["recruits"])

    def test_voided_rank_bound_to_old_location(self):
        remove = "remove deploy failed oper (近卫, 月见夜) (2, 4)"
        commands = ["best deploy is 月见夜 with rank 4", "best deploy is 月见夜 with rank 18",
                    remove, remove, "best deploy is 月见夜 with rank 4"]
        locations = {STAGE: [[2, 4]] * 8 + [[3, 3]] * 6 + [[1, 1]] * 6}
        r = replay([task("MissionFailedFlag"), task("MissionFailedFlag2")],
                   commands, locations=locations)
        b = r["battles"][0]
        self.assertEqual([0], b["voided"])
        self.assertFalse(b["verified"])
        self.assertTrue(r["confirmed_defeat"])
        for invalid in [remove.replace("月见夜", "砾"), remove.replace("2, 4", "3, 2")]:
            b = replay([], commands[:2] + [invalid], locations=locations)["battles"][0]
            self.assertEqual([], b["voided"])
            self.assertTrue(b["verified"])

    def test_missing_settlement_does_not_train_or_restart_without_proof(self):
        row = dict(completed(), settlement=None, entry_difficulty=5, confirmed_defeat=True)
        b = row["battles"][0]
        b.update(variant="ranged", outcome="loss", voided=[0], verified=False)
        self.assertFalse(runner.can_repeat(row))
        self.assertTrue(runner.can_repeat(row, returned=True))
        self.assertEqual([], list(samples([row], "p", 5)))
        def decisions(r):
            return list(samples([r], "p", 5, include_rejections=True))
        blocked = decisions(row)
        self.assertTrue(blocked[0]["blocked"])
        costly = dict(b, variant="guard", voided=[], outcome="win", costly=True, verified=True)
        self.assertEqual("native", select([costly] + blocked, STAGE, "r1"))
        self.assertEqual("guard", select(blocked, STAGE, "r2"))
        for change in (dict(confirmed_defeat=False), dict(entry_difficulty=None),
                       dict(entry_difficulty=4), dict(started=2), dict(state="error"),
                       dict(core_seen=False), dict(aligned=False),
                       dict(settlement={"difficulty": 2, "game_pass": False})):
            other = dict(row, **change)
            self.assertFalse(runner.can_repeat(other, returned=True))
            self.assertEqual([], decisions(other))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            publish(path, [row], "失败")
            data = read_json(path / "progress.json")
            self.assertEqual([], data["overview"])
            self.assertEqual(1, data["incomplete"])
            self.assertEqual(["—", "—", "—"], data["decisions"][0][2:5])
            self.assertIn("已撤销", data["recent"][0][-1])

    def test_unscored_final_defeat_rotates_only_eligible_plans(self):
        result = replay([task("MissionFailedFlag"), task("MissionFailedFlag2")])
        row = dict(completed(), **result, entry_difficulty=5)
        b = row["battles"][-1]
        b.update(costly=True)

        def probes():
            return list(samples([row], "p", 5, include_rejections=True))

        self.assertEqual([], list(samples([row], "p", 5)))
        self.assertTrue(probes()[0]["rotate"])
        self.assertEqual("ranged", select(probes(), STAGE, "r1"))
        self.assertEqual("guard", select(probes(), STAGE, "other"))
        with tempfile.TemporaryDirectory() as tmp:
            publish(Path(tmp), [row], "结束")
            report = read_json(Path(tmp) / "progress.json")
            self.assertEqual([], report["overview"])
            self.assertEqual(["—", "—", "—", 0, "—"], report["decisions"][0][2:7])
            self.assertIn("高台先手", report["decisions"][0][7])
        for key, invalid in (("verified", False), ("outcome", "win"), ("node", "hide_battle"),
                             ("ended", False), ("evidence", "MissionFailedFlag2")):
            row["battles"] = [dict(b, **{key: invalid})]
            self.assertEqual([], probes())
        row["battles"] = [b, dict(b, outcome="unknown")]
        self.assertEqual([], probes())
        blocks = [dict(b, variant=v, blocked=True, voided=[0]) for v in ("guard", "ranged")]
        row["battles"] = [dict(b, variant="ranged")]
        self.assertEqual("native", select(probes(), STAGE, "r1"))
        row["battles"] = [dict(b, variant="native")]
        self.assertEqual("guard", select(probes(), STAGE, "r1"))
        self.assertEqual("ranged", select(blocks[:1] + probes(), STAGE, "r1"))
        self.assertEqual("native", select(blocks + probes(), STAGE, "r1"))
        prior = history("guard", ["loss"] * 2) + history("ranged", ["loss"] * 2)
        self.assertEqual("native", select(prior + probes(), STAGE, "r1"))

    def test_incomplete_loss_requires_two_ordered_flags(self):
        for flags in ([], [task("MissionFailedFlag")], [task("MissionFailedFlag2")],
                      [task("MissionFailedFlag2"), task("MissionFailedFlag")],
                      [task("MissionFailedFlag"), extra("StageInfoError"), task("MissionFailedFlag2")],
                      [task("MissionFailedFlag"), extra("BlackFlowRoutingDecision"), task("MissionFailedFlag2")],
                      [task("MissionFailedFlag"), task("MissionFailedFlag2"),
                       extra("RoguelikeSettlement", game_pass=False)]):
            self.assertFalse(replay(flags)["confirmed_defeat"])


class Navigation(unittest.TestCase):
    def test_inhibitor_close_requires_cross_and_description(self):
        import numpy as np
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        vision = Mock()
        texts = [dict(text=name, x=x, y=y, score=.99, box=[x-50, y-10, x+50, y+10])
                 for name, x, y in (("选择招募组合", 673, 35), ("特殊抑制器", 624, 273),
                                    ("目标生命上限+2，回复2目标生命", 698, 320))]
        vision.texts.return_value = texts
        self.assertIsNone(navigation.opening_action(vision, image, "稳扎稳打"))
        for i in range(36):
            image[532+i, [628+i, 663-i]] = 180
        self.assertEqual((646, 550), navigation.opening_action(vision, image, "稳扎稳打"))
        vision.texts.return_value = texts[:-1]
        self.assertIsNone(navigation.opening_action(vision, image, "稳扎稳打"))

    def test_initial_tickets_require_all_three_buttons_and_names(self):
        image = Mock(shape=(720, 1280))
        vision = Mock()
        texts = [dict(text=name, x=x, y=y, score=.99, box=[x-55, y-12, x+55, y+12])
                 for name, x, y in (("初始招募", 673, 35), ("重装招募券", 351, 331),
                                    ("术师招募券", 640, 331), ("狙击招募券", 929, 331))]
        vision.texts.return_value = texts
        self.assertTrue(navigation.initial_tickets(vision, image))
        vision.match.side_effect = [True, True, None]
        self.assertFalse(navigation.initial_tickets(vision, image))
        vision.texts.return_value = texts[:-1]
        self.assertFalse(navigation.initial_tickets(vision, image))

    def test_unselected_opening_card_requires_unique_role(self):
        image = Mock(shape=(720, 1280))
        vision = Mock()
        title = dict(text="选择招募组合", score=.99, x=674, y=35, box=[605, 22, 740, 48])
        card = dict(text="稳扎稳打", score=.99, x=456, y=469)
        for texts in ([card], [title, card, card], [title, dict(card, y=415)],
                      [title, card, dict(card, text="你确定要这么做？")]):
            vision.texts.return_value = texts
            self.assertIsNone(navigation.opening_action(vision, image, "稳扎稳打"))
        vision.texts.return_value = [title, card]
        self.assertEqual((456, 365), navigation.opening_action(vision, image, "稳扎稳打"))

    def test_stale_opening_requires_same_explicit_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "current"
            path = folder / "maa/debug/asst.log"
            path.parent.mkdir(parents=True)
            path.write_text('append_callback | ConnectionInfo {"details":{"address":"local"}}\n'
                            'append_callback | SubTaskError {"taskchain":"Roguelike",'
                            '"pre_task":"BlackFlow@Roguelike@LastRewardConfirm"}\n', encoding="utf8")
            (folder / "events.ndjson").write_text(json.dumps(task("StartExplore")), encoding="utf8")
            row = dict(state="error", started=1, started_at="start", entry_difficulty=5, recruits=[], battles=[])
            write_json(folder / "state.json", dict(state="error", started="start", accepted_ns=123))
            with patch("autostory.blackflow_recovery.recent", return_value=False):
                self.assertFalse(runner.retryable_opening(folder, row, "local"))
                for token in (124, 123):
                    write_json(folder.parent / "loop.json", dict(current="current", state="running", resume_from_ns=token))
                    self.assertEqual(token == 123, runner.retryable_opening(folder, row, "local", paused=True))

    def test_selected_role_requires_its_own_confirmation(self):
        image = Mock(shape=(720, 1280))
        vision = Mock()
        title = dict(text="选择招募组合", score=.99, x=674, y=35, box=[605, 22, 740, 48])
        card = dict(text="取长补短", score=.99, x=741, y=415)
        prompt = dict(text="你确定要这么做？", score=.99, x=736, y=548)
        vision.match.return_value = dict(x=738, y=571)
        for texts in ([title, card], [card, prompt], [title, card, dict(prompt, x=432)],
                      [title, card, card, prompt], [title, dict(card, text="稳扎稳打"), prompt]):
            vision.texts.return_value = texts
            self.assertIsNone(navigation.selected_roles(vision, image, "取长补短"))
        vision.texts.return_value = [title, card, prompt]
        self.assertEqual([615, 492, 252, 171], navigation.selected_roles(vision, image, "取长补短"))
        vision.match.return_value = None
        self.assertIsNone(navigation.selected_roles(vision, image, "取长补短"))

    def test_recovery_requires_matching_worker_and_no_prior_recruitment(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events = folder / "events.ndjson"
            events.write_text(json.dumps(task("StartExplore")), encoding="utf8")
            path = folder / "maa/debug/asst.log"
            path.parent.mkdir(parents=True)
            path.write_text('append_callback | ConnectionInfo {"details":{"address":"local"}}\n'
                            'append_callback | SubTaskError {"taskchain":"Roguelike",'
                            '"pre_task":"BlackFlow@Roguelike@SquadConfirmRewardPopup"}\n', encoding="utf8")
            row = dict(state="error", started=1, entry_difficulty=5, recruits=[], battles=[])
            self.assertTrue(runner.retryable_opening(folder, row, "local"))
            self.assertFalse(runner.retryable_opening(folder, row, "other"))
            for change in (dict(state="stopped"), dict(started=2), dict(battles=[{}]),
                           dict(entry_difficulty=2), dict(recruits=["酒神"]), dict(settlement={})):
                self.assertFalse(runner.retryable_opening(folder, dict(row, **change), "local"))
            with patch.object(runner.time, "time", return_value=events.stat().st_mtime + 1201):
                self.assertFalse(runner.retryable_opening(folder, row, "local"))
            write_json(folder / "resumed.json", row)
            self.assertFalse(runner.retryable_opening(folder, row, "local"))

    def test_resumed_core_cannot_tap_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            roi = [615, 492, 252, 171]
            runner.opening_overlay(folder, roi)
            rules = read_json(folder / "overlay/resource/tasks/roles_retry.json")
            prefix = "BlackFlow@Roguelike@"
            start = rules[prefix + "StartExplore"]
            self.assertEqual("DoNothing", start["action"])
            self.assertEqual([prefix + "RolesConfirm", prefix + "RecruitMain"], start["next"])
            self.assertEqual(roi, rules[prefix + "RolesConfirm"]["roi"])
            self.assertEqual(1, rules[prefix + "RolesConfirm"]["maxTimes"])

    def test_map_resume_replaces_the_opening_route_and_preserves_stop_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            runner.opening_overlay(folder, [615, 492, 252, 171])
            runner.map_overlay(folder)
            rules = read_json(folder / "overlay/resource/tasks/roles_retry.json")
            prefix = "BlackFlow@Roguelike@"
            self.assertEqual([prefix + "NextLevel"], rules[prefix + "Begin"]["next"])
            self.assertEqual("Stop", rules[prefix + "StartExplore"]["action"])
            self.assertNotIn(prefix + "RolesConfirm", rules)

    def test_map_resume_requires_fresh_planning_failure_and_protected_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "maa/debug/asst.log"
            path.parent.mkdir(parents=True)
            log = ['ConnectionInfo {"details":{"address":"emulator"}}',
                   'SubTaskExtraInfo {"what":"BlackFlowRoutingDecision","details":{"floor":2}}',
                   'SubTaskExtraInfo {"what":"BlackFlowStrategyResult","details":{"outcome":"planning_failed",'
                   '"termination_reason":"no eligible safe candidate"}}',
                   'SubTaskStart {"details":{"task":"ExitThenAbandon","action":"Stop"}}']
            def write(lines):
                path.write_text("".join("Assistant::append_callback | " + line + "\n" for line in lines),
                                encoding="utf8")
            row = dict(completed(), entry_difficulty=5, settlement=None)
            for i in range(len(log)):
                write(log[:i] + log[i+1:])
                self.assertIsNone(runner.retryable_map(root, row, "emulator"))
            write(log)
            self.assertEqual(2, runner.retryable_map(root, row, "emulator"))
            self.assertIsNone(runner.retryable_map(root, row, "other"))
            for field in (dict(battles=[{"outcome":"loss"}]), dict(started=2), dict(settlement={"floor":3}),
                          dict(state="stopped"), dict(state="running"), dict(entry_difficulty=2)):
                self.assertIsNone(runner.retryable_map(root, dict(row, **field), "emulator"))
            write_json(root / "map_resumed.json", row)
            self.assertIsNone(runner.retryable_map(root, row, "emulator"))

    def test_rewards_require_badge_and_receipt(self):
        for sequence, count, result in (
                (["portal"], 0, False),
                (["unrelated"], 0, False),
                (["badge", "badge", "unrelated"], 1, None),
                (["badge", "badge", "claim", "claim", "unrelated"], 2, None),
                (["badge", "badge", "claim", "claim", "received", "track", "portal"], 4, True)):
            device = Mock()
            device.shot.side_effect = sequence
            with patch.multiple(navigation, check_stop=Mock(), log=Mock(),
                                reward_badge=lambda x: x == "badge", reward_page=lambda v, x: x):
                def action():
                    return navigation.collect(device, None, lambda x: x in ("portal", "badge"), lambda: True)
                if result is None:
                    with self.assertRaises(RuntimeError):
                        action()
                else:
                    self.assertEqual(result, action())
            self.assertEqual(count, device.tap.call_count)

    def test_difficulty_requires_two_matching_numbers_and_label(self):
        def item(text, x, score=.99):
            return dict(text=text, x=x, y=150, box=[x-20, 125, x+20, 184], score=score)
        pair = [item("5", 155), item("保密等级", 475)]
        for primary, single, expected in (
                (pair, [item("5", 60)], 5),
                (pair, [item("6", 60)], None),
                (pair, [item("5", 60, .75)], None),
                (pair[:1], [item("5", 60)], None),
                (pair, [], None)):
            vision = Mock()
            vision.texts.side_effect = [primary, single]
            with patch.dict("sys.modules", {"cv2": Mock()}):
                frame = Mock(shape=(720, 1280))
                frame.__getitem__ = Mock()
                self.assertEqual(expected, navigation.difficulty(vision, frame))

    def test_theme_name_must_be_on_the_left(self):
        def label(text, x, y):
            return dict(text=text, x=x, y=y, box=[x-20, y-15, x+20, y+15], score=.98)
        anchors = [label("集成战略", 220, 500), label("查看全部主题", 530, 500),
                   label("长期探索", 820, 670)]
        image = Mock(shape=(720, 1280))
        vision = Mock()
        with patch.object(navigation, "navigation_regions", return_value=(None, ())):
            for title, x in (("其他主题", 205), ("沉沦者的黑流树海", 811)):
                vision.texts.return_value = anchors + [label(title, x, 242)]
                self.assertIsNone(navigation.step(vision, image))
            vision.texts.return_value = anchors + [label("沉沦者的黑流树海", 205, 242)]
            self.assertEqual((3, 205, 242), navigation.step(vision, image))

    def test_three_stable_pages(self):
        device = Mock()
        device.shot.side_effect = [1, 1, 2, 2, 3, 3, 4]
        with patch.multiple(navigation, check_stop=Mock(), log=Mock(),
                            step=Mock(side_effect=lambda v, page: (page, page*10, 1))):
            self.assertEqual(4, navigation.enter(device, None, lambda x: x == 4, lambda: True))
        self.assertEqual([(10, 1), (20, 1), (30, 1)], [c.args[:2] for c in device.tap.call_args_list])

    def test_do_not_tap_unknown_or_changed_page(self):
        for sequence, navigate, foreground in (([None], True, True),
                                               ([(1, 1, 2), (2, 3, 4)], True, True),
                                               ([], False, True), ([], True, False)):
            device = Mock()
            with patch.multiple(navigation, check_stop=Mock(), step=Mock(side_effect=sequence)):
                with self.assertRaises(RuntimeError):
                    navigation.enter(device, None, lambda im: False, lambda: foreground,
                                     navigate=navigate)
            device.tap.assert_not_called()

    def test_waits_and_generic_do_not_prove_rank(self):
        for commands in ([], ["best oper is 酒神 with cost being 16"],
                         ["best deploy is 机械师 with rank 3 but now waiting for cost."]):
            self.assertFalse(replay([], commands)["battles"][0]["verified"])
        native = {STAGE: dict(variant="native", revision="r1")}
        self.assertTrue(replay([], ["best oper is 酒神"], native)["battles"][0]["verified"])
        self.assertFalse(replay([], manifest=native)["battles"][0]["verified"])
        self.assertFalse(replay([], manifest={})["battles"][0]["verified"])

    def test_desync_drops_all_attribution(self):
        r = replay([], [record("StageInfo", name="other"), "best deploy is 酒神 with rank 10"])
        self.assertFalse(r["aligned"])
        self.assertFalse(r["battles"][0]["verified"])

    def test_exclude_noncomparable(self):
        r = completed()
        for fields in (dict(mode="reference"), dict(started=0), dict(started=2), dict(profile="x"),
                       dict(core_seen=False), dict(state="running"), dict(settlement=None),
                       dict(settlement={"difficulty": 5}), dict(settlement={"difficulty": 4, "game_pass": False})):
            self.assertEqual([], list(samples([{**r, **fields}], "p", 5)))
        for fields in (dict(outcome="unknown"), dict(verified=False), dict(node="battle_elite")):
            row = dict(r, battles=[dict(r["battles"][0], **fields)])
            self.assertEqual([], list(samples([row], "p", 5)))


class Decisions(unittest.TestCase):
    def test_resumed_worker_preserves_original_start_and_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / ("f" * 32)
            params = runner.parameters("wine")
            write_json(folder / "params.json", params)
            write_json(folder / "entry.json", {"difficulty": 5, "route": "no_employ_bonus"})
            write_json(folder / "manifest.json", MANIFEST)
            (folder / "events.ndjson").write_text(json.dumps(task("StartExplore")) + "\n", encoding="utf8")
            path = folder / "maa/debug/asst.log"
            path.parent.mkdir(parents=True)
            path.write_text('append_callback | ConnectionInfo {"details":{"address":"local"}}\n'
                            'append_callback | SubTaskError {"taskchain":"Roguelike",'
                            '"pre_task":"BlackFlow@Roguelike@SquadConfirmRewardPopup"}\n', encoding="utf8")
            runner.process_run(folder, params, "test", "error", "2026-12-17T00:00:00")
            d = Mock(serial="local")
            core = Mock()
            args = SimpleNamespace(serial="local", opening="wine", native=False, resume_opening=folder.name,
                                   accepted=1, collect=False)
            def play(name, params, timeout, event_hook, poll_hook):
                event = task("StartExplore")
                event["details"]["action"] = "DoNothing"
                event_hook(event)
                with path.open("a", encoding="utf8") as f:
                    f.write("Choose oper: 酒神 ( elite 1 level 80 )\n")
                event_hook(extra("RoguelikeSettlement", difficulty=5, floor=1, boss=0, game_pass=False))
            core.run.side_effect = play
            modules = {"autostory.device": SimpleNamespace(Device=lambda: d),
                       "autostory.startup": SimpleNamespace(GAME="game", foreground=lambda d: "game")}
            with patch.dict("sys.modules", modules), patch.multiple(
                    navigation, reader=Mock(), selected_roles=Mock(return_value=[615, 492, 252, 171])), patch.multiple(
                    runner, BASE=root, DATA=root, MAA=root, workflow=Mock(), check_stop=Mock(),
                    assert_gui_idle=Mock(), require_deployment_task=Mock(), log=Mock(),
                    Core=Mock(return_value=core), binary_version=Mock(return_value="test")):
                runner.run_one(folder, args)
                self.assertEqual(2, navigation.selected_roles.call_count)
            row, = runner.results(root)
            self.assertTrue(row["core_seen"] and row["resumed"])
            self.assertEqual("no_employ_bonus", row["route"])
            self.assertEqual(1, row["started"])
            self.assertEqual("2026-12-17T00:00:00", row["started_at"])
            self.assertTrue(read_json(folder / "next.json")["continue"])
            self.assertEqual("error", read_json(folder / "resumed.json")["state"])

    def test_batch_retries_same_opening_once_then_stops(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "BASE", Path(tmp)), \
             patch("sys.argv", ["cmd", "--run", "--runs", "2", "--collect"]), \
             patch.object(runner, "check_stop"), patch.object(runner, "arm_stop_threshold"), \
             patch.object(runner.subprocess, "run") as call:
            commands = []
            def interrupt(cmd, **kwargs):
                commands.append(cmd.copy())
                token = cmd[cmd.index("--child") + 1]
                write_json(Path(tmp) / token / "retry.json", {"serial": "local"})
            call.side_effect = interrupt
            runner.main()
            self.assertEqual(2, len(commands))
            initial, retry = commands
            token = initial[initial.index("--child") + 1]
            self.assertNotIn("--resume-opening", initial)
            self.assertEqual(token, retry[retry.index("--resume-opening") + 1])
            self.assertEqual(token, retry[retry.index("--child") + 1])
            self.assertEqual("local", retry[retry.index("--serial") + 1])
            self.assertIn("--collect", retry)

    def test_replay_one_worker_and_inspect_next_overlay(self):
        """Use real file I/O and callback handling; substitute both device entry points."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "trial"
            theme = root / "resource/roguelike/BlackFlow"
            groups = set(plans.BLOCK + plans.RANGE + plans.SECOND + plans.HEAL)
            write_json(theme / "recruitment.json", {"priority": [{"name": g} for g in groups]})
            tiles = [[{"buildableType": 3, "tileKey": "tile_road"}] * 4 for _ in range(4)]
            write_json(root / "resource/Arknights-Tile-Pos/ro6_n_a.json", dict(name=STAGE, tiles=tiles))
            args = SimpleNamespace(accepted=1, serial=None, native=False, opening="wine", collect=False)
            fake = Mock(serial="emulator")
            core = Mock()
            def play(task_name, params, timeout, event_hook, poll_hook):
                self.assertEqual("Roguelike", task_name)
                self.assertEqual(1, params["starts_count"])
                poll_hook()
                debug = folder / "maa/debug/asst.log"
                debug.parent.mkdir(parents=True)
                debug.write_text("\n".join(["Choose oper: 酒神 ( elite 1 level 80 )",
                    record("StageInfo", name=STAGE), "best deploy is 酒神 with rank 10",
                    record("RoguelikeCombatEnd")]), encoding="utf8")
                for e in [task("StartExplore"),
                          extra("BlackFlowRoutingDecision", floor=1, node_type="battle_normal"),
                          extra("StageInfo", name=STAGE), extra("RoguelikeCombatEnd"),
                          task("MissionFailedFlag"),
                          extra("RoguelikeSettlement", difficulty=5, floor=0, boss=0, game_pass=False)]:
                    event_hook(e)
            core.run.side_effect = play
            modules = {"autostory.device": SimpleNamespace(Device=lambda: fake),
                       "autostory.startup": SimpleNamespace(GAME="game", foreground=lambda d: "game")}
            with patch.dict("sys.modules", modules), patch.multiple(
                    navigation, reader=Mock(), difficulty=Mock(return_value=5), check_stop=Mock()), patch.multiple(
                    runner, BASE=root, DATA=root, MAA=root, workflow=Mock(), check_stop=Mock(),
                    assert_gui_idle=Mock(), require_deployment_task=Mock(), log=Mock(),
                    Core=Mock(return_value=core), portal=Mock(return_value=True),
                    binary_version=Mock(return_value="test")):
                runner.run_one(folder, args)
            self.assertFalse((root / "worker.json").exists())
            self.assertTrue(read_json(folder / "next.json")["continue"])
            self.assertEqual("guard", read_json(folder / "manifest.json")[STAGE]["variant"])
            profile = runner.profile_id(runner.parameters("wine"), "test")
            past = list(samples(runner.results(root), profile, 5))
            self.assertEqual(1, len(past))
            plans.build_overlay(root, root / "next", lambda n, v: select(past, n, v))
            path = root / "next/resource/roguelike/BlackFlow/autopilot" / (STAGE + ".json")
            self.assertEqual(plans.RANGE, read_json(path)["deploy_plan"][0]["groups"])
            self.assertFalse((theme / "autopilot").exists())
            core.close.assert_called_once()

    def test_costly_win_triggers_an_alternative_without_changing_outcome(self):
        evidence = assess([None, 11, 11, 10, 4])
        self.assertEqual(7, evidence["hp_drop"])
        h = history("guard", ["win"])
        h[0].update(evidence)
        self.assertEqual("ranged", select(h, STAGE, "r1"))
        self.assertEqual("win", h[0]["outcome"])
        self.assertFalse(assess([12, 12, 10])["costly"])
        for ambiguous in ([], [1], [8, 1], [1, 5, 2], [6, 6, 7, 1]):
            self.assertEqual({}, assess(ambiguous))

    def test_batch_honors_stop_after_first_run(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "BASE", Path(tmp)), \
             patch("sys.argv", ["cmd", "--run", "--runs", "3"]), \
             patch.object(runner, "check_stop", side_effect=[None, InterruptedError]), \
             patch.object(runner, "arm_stop_threshold"), patch.object(runner.subprocess, "run") as call:
            def complete(cmd, **kwargs):
                token = cmd[cmd.index("--child") + 1]
                write_json(Path(tmp) / token / "next.json", {"continue": True, "serial": "same"})
            call.side_effect = complete
            with self.assertRaises(InterruptedError):
                runner.main()
            self.assertEqual(1, call.call_count)

    def test_adaptation_and_fallback(self):
        h = history("guard", ["loss"])
        self.assertEqual("ranged", select(h, STAGE, "r1"))
        self.assertEqual("guard", select(h, STAGE, "r2"))
        self.assertEqual("guard", select(h, "different", "r1"))
        self.assertEqual("ranged", select(h + history("ranged", ["win"]), STAGE, "r1"))
        h += history("ranged", ["loss"])
        self.assertEqual("native", select(h, STAGE, "r1"))
        self.assertEqual("native", select(h * 2, STAGE, "r1"))

    def test_changed_alternate_keeps_original_evidence_only(self):
        row = completed()
        b = row["battles"][0]
        b.update(name="灌水贤者", costly=True)
        old = dict(b, variant="ranged")
        new = dict(old, alternate=plans.alternate(b["name"], "ranged"))
        row["battles"] = [b, old, new]
        self.assertEqual([b, new], list(samples([row], "p", 5)))
        tiles = [[{"buildableType": 3, "tileKey": "tile_road"}] * 9 for _ in range(6)]
        groups = set(plans.BLOCK + plans.RANGE + plans.SECOND + plans.HEAL)
        alt = plans.plan(b["name"], "ranged", tiles, groups, new["alternate"])
        self.assertEqual([[5, 3], [6, 4]], [c["location"] for c in alt["deploy_plan"][:2]])

    def test_multi_lane_carry_and_medic_reach_the_blockers(self):
        tiles = [[dict(buildableType=3, tileKey="tile_road") for _ in range(11)] for _ in range(7)]
        for y in (3, 5):
            tiles[y][0]["tileKey"] = "tile_end"
        groups = set(plans.BLOCK + plans.RANGE + plans.SECOND + plans.HEAL)
        # Elite 1 ranges of 酒神 and 清流 in the local battle data.
        wine = {(x, y) for x in range(-1, 3) for y in range(-1, 2)}
        stream = {(x, y) for x in range(4) for y in range(-2, 3) if x != 3 or abs(y) < 2}

        def reach(step, offsets):
            a, b = step["location"]
            dx, dy = {"up": (0, -1), "right": (1, 0), "left": (-1, 0), "down": (0, 1)}[step["direction"]]
            return {(a + dx*x - dy*y, b + dy*x + dx*y) for x, y in offsets}

        lanes = {"生存习性": {3, 5}, "趁火打劫": {1, 4}, "虫虫游戏厅": {3, 4}}
        for name, variant in (("生存习性", "guard"), ("生存习性", "ranged"),
                              ("趁火打劫", "ranged"), ("虫虫游戏厅", "ranged")):
            order = plans.plan(name, variant, tiles, groups, plans.alternate(name, variant))["deploy_plan"]
            carry = next(s for s in order if s["groups"] == plans.RANGE)
            heal = next(s for s in order if s["groups"] == plans.HEAL)
            guards = {tuple(s["location"]) for s in order if s["groups"] in (plans.BLOCK, plans.SECOND)}
            self.assertTrue(guards <= reach(carry, wine))
            self.assertTrue(guards | {tuple(carry["location"])} <= reach(heal, stream))
            self.assertEqual(lanes[name], {y for x, y in guards})

    def test_one_cancel_requires_high_loss_for_a_retest_after_winning(self):
        row = completed()
        b = row["battles"][0]
        b.update(name="虫虫游戏厅", verified=False, voided=[0])
        self.assertEqual([], list(samples([row], "p", 5, include_rejections=True)))
        b.update(assess([11, 11, 8, 5]))
        self.assertEqual([], list(samples([row], "p", 5)))
        history = list(samples([row], "p", 5, include_rejections=True))
        self.assertTrue(history[0]["retest"])
        self.assertEqual("ranged", select(history, b["name"], "r1"))

    def test_rescued_win_schedules_a_different_formation_without_adding_a_win(self):
        row = completed()
        original = row["battles"][0]
        original["name"] = "猎犬病原"
        rescued = dict(original, verified=False, commands=[["机械师", 3], ["酒神", 10]], voided=[0, 1])
        row["battles"] = [original, rescued]
        self.assertEqual([original], list(samples([row], "p", 5)))
        history = list(samples([row], "p", 5, include_rejections=True))
        self.assertTrue(history[-1]["retest"])
        name = original["name"]
        self.assertEqual("ranged", select(history, name, "r1"))
        alt = plans.alternate(name, "ranged")
        self.assertEqual("43R 14R 54R 12R", alt)
        failed_alt = dict(rescued, outcome="loss", variant="ranged", alternate=alt)
        row["battles"] = [original, failed_alt, rescued]
        history = list(samples([row], "p", 5, include_rejections=True))
        self.assertEqual("guard", select(history, name, "r1"))
        # The periodic comparison still runs, but cannot choose the blocked formation.
        self.assertEqual("native", select(history * 8, name, "r1"))
        self.assertEqual("guard", select(history, name, "r2"))

    def test_no_investment_one_start(self):
        for opening in runner.OPENINGS:
            p = runner.parameters(opening)
            self.assertFalse(p["investment_enabled"])
            self.assertEqual(1, p["starts_count"])
            self.assertEqual(-1, p["difficulty"])

    def test_only_first_post_defeat_fallback_waits_for_the_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "overlay"
            tasks = root / "resource/tasks/Roguelike"
            flag = "BlackFlow@Roguelike@MissionFailedFlag"
            click = "Roguelike@ClickToStartPoint"
            check = "Roguelike@MissionFailedFlag2"
            origin = {flag: {"template": flag + ".png"}}
            step = dict(algorithm="JustReturn", action="ClickRect", specificRect=[261, 640, 31, 32],
                        postDelay=1500, next=[check, "Roguelike@StartExplore", click])
            original = {click: step, "Roguelike@MissionFailedFlag": {
                "next": ["Roguelike@Stages#next", check, click]}}
            write_json(tasks / "base.json", original)
            for theme in ({}, dict(origin, **{"BlackFlow@" + click: step}), {flag: {"next": []}}):
                write_json(tasks / "BlackFlow.json", theme)
                self.assertFalse(plans.pace_defeat(root, dest))
            write_json(tasks / "BlackFlow.json", origin)
            for change in (dict(postDelay=2000), dict(specificRect=[0, 0, 1, 1]), dict(next=[click])):
                write_json(tasks / "base.json", {**original, click: dict(step, **change)})
                self.assertFalse(plans.pace_defeat(root, dest))
            self.assertFalse(dest.exists())
            write_json(tasks / "base.json", original)
            self.assertTrue(plans.pace_defeat(root, dest))
            rules = read_json(dest / "resource/tasks/defeat_wait.json")
            first, second, once = rules[flag]["next"]
            self.assertEqual(["BlackFlow@Roguelike@Stages#next", "BlackFlow@" + check], [first, second])
            self.assertEqual({flag, once}, set(rules))
            self.assertEqual({"baseTask": "BlackFlow@" + click, "postDelay": 8200}, rules[once])
            self.assertEqual(original, read_json(tasks / "base.json"))
            self.assertEqual(origin, read_json(tasks / "BlackFlow.json"))

    def test_skip_only_immediate_exit_route_bonuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            resource = root / "resource"
            path = resource / "roguelike/BlackFlow/strategy.json"
            tasks = resource / "tasks/Roguelike/BlackFlow.json"
            page = "BlackFlow@Roguelike@Page-Employ"
            leave = "BlackFlow@Roguelike@EmployLeave"
            write_json(path.parent / "node_execution.json",
                       {"routes": [dict(task=page, node_types=["employ"])]})
            keep = dict(id="combat", kind="preferred", selector=dict(node_types=["battle_normal"]))
            bonuses = [dict(id="ending1_" + x, kind="preferred", selector=dict(node_types=["employ"]))
                       for x in ("floor2_employ", "late_employ")]
            source = dict(schema_version=15, profiles=[dict(id="ending1")],
                          modules=[dict(id="ending_development", milestones=[keep, *bonuses])])
            write_json(path, source)
            dest = root / "overlay"
            for flow in ([leave, "hire"], ["hire"]):
                write_json(tasks, {page: dict(algorithm="JustReturn", next=flow)})
                self.assertFalse(plans.adjust_routing(root, dest))
            write_json(tasks, {page: dict(algorithm="JustReturn", next=[leave])})
            self.assertTrue(plans.adjust_routing(root, dest))
            self.assertEqual(source, read_json(path))
            expected = dict(source, modules=[dict(id="ending_development", milestones=[keep])])
            self.assertEqual(expected, read_json(dest / path.relative_to(root)))
            for change in (dict(schema_version=16), dict(modules=[])):
                write_json(path, dict(source, **change))
                self.assertFalse(plans.adjust_routing(root, root / "other"))
            self.assertFalse((root / "other").exists())

    def test_route_results_are_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            publish(path, [completed(), dict(completed(), route="no_employ_bonus")], "结束")
            groups = read_json(path / "progress.json")["overview"]
            self.assertEqual([1, 1], [g[2] for g in groups])
            self.assertIn("应急助力不加分", groups[1][0])

    def test_map_guard_and_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tiles = [[{"buildableType": 1, "tileKey": "tile_road"} for _ in range(4)] for _ in range(4)]
            groups = set(plans.BLOCK + plans.RANGE + plans.SECOND + plans.HEAL)
            with self.assertRaises(ValueError):
                plans.plan(STAGE, "guard", tiles, groups)
            for y in (2, 3):
                tiles[y][2]["buildableType"] = 2
            with self.assertRaises(ValueError):
                plans.plan(STAGE, "guard", tiles, set())
            theme = root / "resource/roguelike/BlackFlow"
            write_json(theme / "recruitment.json", {"priority": [{"name": g} for g in groups]})
            path = root / "resource/Arknights-Tile-Pos/ro6_n_a.json"
            write_json(path, dict(name=STAGE, tiles=tiles))
            for v in plans.VARIANTS:
                dest = root / v
                m = plans.build_overlay(root, dest, lambda n, r: v)
                self.assertEqual(v, m[STAGE]["variant"])
                guards = read_json(dest / "resource/tasks/guard.json")
                self.assertTrue(all(x["action"] == "Stop" for x in guards.values()))
                plan = read_json(dest / "resource/roguelike/BlackFlow/autopilot" / (STAGE + ".json"))
                if v == "native":
                    self.assertIsNone(plan)
                else:
                    self.assertEqual([1 if v == "guard" else 2, 2], plan["deploy_plan"][0]["location"])
                with self.assertRaises(FileExistsError):
                    plans.build_overlay(root, dest, lambda n, r: v)
            write_json(theme / "autopilot/other.json", {"stage_name": STAGE})
            self.assertEqual([], list(plans.candidates(root)))

    def test_offline_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            publish(p, [completed()], "<b>test</b>")
            data = read_json(p / "progress.json")
            self.assertEqual([1, "1 / 1", "1.00", 0, 0], data["overview"][0][2:])
            self.assertIn("&lt;b&gt;test", (p / "实时进度.html").read_text(encoding="utf8"))

    def test_batch_stops_without_proven_next(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "BASE", Path(tmp)), \
             patch("sys.argv", ["cmd", "--run", "--runs", "3"]), \
             patch.object(runner, "check_stop"), patch.object(runner, "arm_stop_threshold"), \
             patch.object(runner.subprocess, "run") as call:
            runner.main()
            self.assertEqual(1, call.call_count)
