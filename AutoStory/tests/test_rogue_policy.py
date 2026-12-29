"""Synthetic offline tests, with no emulator or account fixtures."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from autostory import rogue_loop as runner, rogue_policy as policy, sami_loop
from autostory.common import write_json


def event(kind, **details):
    return dict(taskchain="Roguelike", msg=20003, what=kind, details=details)


def task(name):
    return dict(taskchain="Roguelike", msg=20002, details=dict(task=name))


class Policies(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.maa = Path(tmp.name)
        self.base = self.maa / "runtime"
        self.params = sami_loop.run_params({}, 10)
        self.orig = dict(stage_name="观察站", replacement_home=[dict(location=[3, 4])],
                         deploy_plan=[dict(location=[2, 4], groups=["先锋"], direction="left"),
                                      dict(location=[1, 2], groups=["奶", "狙击"],
                                           direction="down", condition=[1, 20])],
                         retreat_plan=[dict(location=[2, 4], condition=[10, 20])])
        for theme in policy.THEMES:
            root = self.maa / "resource/roguelike" / theme
            write_json(root / "recruitment.json", {"priority": [
                {"name": group, "opers": [{"name": n} for n in names]}
                for group, names in [("先锋", ["芬"]), ("狙击", ["克洛丝", "维什戴尔"]),
                                     ("益达", ["维什戴尔"]), ("奶", ["安赛尔"])]]})
            write_json(root / "autopilot/map.json", self.orig)
            write_json(self.maa / "resource/tasks/Roguelike" / (theme + ".json"), {})
        self.book = policy.catalog(self.maa, "Sami", "维什戴尔")
        self.profile = policy.decide(self.base, self.book, self.params, "a")["profile"]

    def folder(self, num):
        return self.base / f"{num:032x}"

    def add(self, num, parent="", settled=True, selected=False):
        f = self.folder(num)
        row = dict(run=f.name, parent=parent, valid=True, started=int(not parent),
                   opener="维什戴尔", profile=self.profile, settled=settled, core_seen=not parent,
                   selected=["观察站"] if selected else [], battles=[
                       dict(name="观察站", variant="priority" if selected else "official",
                            outcome="loss", eligible=settled)])
        write_json(f / policy.REPORT, row)

    def test_observer_uses_original_decision_without_merging_results(self):
        for sample in range(4):
            self.add(sample)
        normal, _ = policy.prepare(self.folder(10), self.maa, self.params, "a")
        observed, _ = policy.prepare(self.folder(11), self.maa, self.params, "trial", reference_engine="a")
        self.assertEqual(normal["selected"], ["观察站"])
        self.assertEqual(observed["selected"], normal["selected"])
        self.assertNotEqual(observed["profile"], normal["profile"])
        self.assertEqual(observed["engine"], "trial")
        self.assertEqual(observed["reference_engine"], "a")
        resumed, _ = policy.prepare(self.folder(12), self.maa, self.params, "trial",
                                     dict(run_id=self.folder(11).name))
        self.assertEqual(resumed["selected"], normal["selected"])
        self.assertEqual(resumed["profile"], observed["profile"])

    def test_only_reorder_existing_slot(self):
        for theme in policy.THEMES:
            book = policy.catalog(self.maa, theme, "维什戴尔")
            self.assertEqual(book["original"]["观察站"], self.orig)
            if theme == "BlackFlow":
                self.assertFalse(book["priority"])
                continue
            edited = book["priority"]["观察站"]
            self.assertEqual(book["ranks"]["观察站"], 2)
            self.assertEqual(edited["deploy_plan"][1]["groups"].pop(0), "益达")
            self.assertEqual(edited, self.orig)
            self.assertFalse(policy.catalog(self.maa, theme, "未收录")["priority"])

    def test_gate_and_isolation(self):
        def picks(params=self.params, engine="a", book=self.book):
            return policy.decide(self.base, book, params, engine)["selected"]
        for i in range(3):
            self.add(i)
        self.assertFalse(picks())
        self.add(3)
        self.assertEqual(picks(), ["观察站"])
        self.assertFalse(picks(engine="changed"))
        self.assertFalse(picks(self.params | dict(difficulty=9)))
        self.assertFalse(picks(self.params | dict(squad="其他分队")))
        self.assertFalse(picks(book=self.book | dict(revision="new")))
        self.add(4, selected=True)
        self.add(5, selected=True)
        self.assertFalse(picks())

    def sample(self, num, *, difficulty=10, outcome="loss", chosen=False, **fields):
        folder = self.folder(num)
        profile = policy.stamp([dict(self.params, difficulty=difficulty), "a", self.book["revision"]])
        battle = dict(name="观察站", variant="priority" if chosen else "official",
                      outcome=outcome, result=outcome, eligible=True, source="fixed", node="normal")
        battle.update(fields)
        write_json(folder / policy.REPORT, dict(run=folder.name, parent="", profile=profile,
                   valid=True, started=1, aligned=True, core_seen=True, opener="维什戴尔",
                   selected=["观察站"] if chosen else [], actual_difficulty=difficulty,
                   game_pass=False, settled=True, battles=[battle]))

    def observation(self, total, **extra):
        return dict(name="观察站", enemy_total=total, opening_trace=dict(
            dict(unit="维什戴尔", first_order=True, cooling_ms=2677, confirmed_ms=2868, retreat_calls=0), **extra))

    def decision(self):
        return policy.decide(self.base, self.book, self.params, "a")

    def test_same_name_different_totals_block_regular_and_one_off_overlay(self):
        for i in range(4):
            self.sample(i, observations=self.observation(22 + i % 2, first_order=False))
            if i >= 1:
                self.assertFalse(self.decision()["selected"])
        plan, _ = policy.prepare(self.folder(9), self.maa, self.params, "a")
        self.assertEqual(plan["records"]["观察站"]["native"], 4)
        self.assertIn("总数不同", plan["records"]["观察站"]["reason"])
        self.assertFalse((self.folder(9) / "overlay").exists())

    def test_lower_layout_neither_enables_nor_vetoes_independent_local_trial(self):
        self.sample(1, observations=self.observation(23, first_order=False))
        self.sample(2, difficulty=9, observations=self.observation(22, first_order=False))
        plan = self.decision()
        self.assertEqual(plan["learning"]["incompatible_reference"], ["观察站"])
        self.assertFalse(plan["selected"])
        self.sample(3, observations=self.observation(23, first_order=False))
        self.assertEqual(self.decision()["selected"], ["观察站"])
        self.sample(4, observations=self.observation(23, first_order=False))
        self.sample(5, observations=self.observation(23, first_order=False))
        self.assertEqual(self.decision()["selected"], ["观察站"])

    def test_repeated_first_cooling_blocks_promotion_but_not_verified_priority_success(self):
        for i in range(4):
            self.sample(i, observations=self.observation(18))
        plan = self.decision()
        self.assertFalse(plan["selected"])
        self.assertEqual(plan["learning"]["stages"]["观察站"]["first_cooling_loss"], 4)
        self.assertIn("首发", plan["records"]["观察站"]["reason"])
        self.sample(5, outcome="win", chosen=True, observations=self.observation(18, first_order=False))
        self.assertEqual(self.decision()["selected"], ["观察站"])

    def test_cooling_must_be_independent_confirmed_and_without_retreat(self):
        self.sample(1, observations=self.observation(18))
        self.sample(2, observations=self.observation(18))
        self.assertFalse(self.decision()["selected"])
        for change in (dict(first_order=False), dict(confirmed_ms=3700), dict(retreat_calls=1),
                       dict(unit="芬"), dict(removed=True), dict(retreat_calls=False),
                       dict(cooling_ms=10001, confirmed_ms=10100)):
            self.sample(2, observations=self.observation(18, **change))
            self.assertEqual(self.decision()["selected"], ["观察站"], change)
        self.sample(2, difficulty=9, observations=self.observation(18))
        self.assertFalse(self.decision()["selected"])

    def test_adjacent_loss_only_corroborates_local_evidence(self):
        def decide(**changes):
            return policy.decide(self.base, self.book, self.params | changes, "a")
        self.sample(1, difficulty=9)
        self.sample(2, difficulty=9)
        self.assertEqual(decide()["selected"], [])
        self.sample(3)
        plan = decide()
        self.assertEqual(plan["selected"], ["观察站"])
        self.assertEqual(plan["records"]["观察站"]["native"], 1)
        self.assertEqual(plan["learning"]["reference"], 2)
        self.assertEqual(plan["learning"]["local"], 1)
        self.assertFalse(decide(squad="另一分队")["selected"])
        self.assertFalse(decide(difficulty=11)["selected"])
        self.assertFalse(policy.decide(self.base, self.book, self.params, "other")["selected"])
        self.sample(3, outcome="win")
        self.assertFalse(decide()["selected"])

    def test_early_trial_is_a_real_overlay_and_does_not_repeat_or_migrate(self):
        self.sample(1)
        self.sample(2)
        first = self.folder(3)
        plan, book = policy.prepare(first, self.maa, self.params, "a")
        self.assertEqual(plan["learning"]["trial"], "观察站")
        path = first / "overlay/resource/roguelike/Sami/autopilot" / (policy.stamp("观察站")+".json")
        self.assertEqual(policy.read_json(path), book["priority"]["观察站"])
        self.assertEqual(policy.read_json(self.maa/"resource/roguelike/Sami/autopilot/map.json"), self.orig)
        self.sample(3, chosen=True, outcome="unknown")
        after, _ = policy.prepare(self.folder(4), self.maa, self.params, "a")
        self.assertFalse(after["selected"])
        resumed, _ = policy.prepare(self.folder(5), self.maa, self.params, "a", dict(run_id=first.name))
        self.assertEqual(resumed["selected"], plan["selected"])
        self.assertEqual(resumed["learning"], plan["learning"])

    def test_lower_priority_success_must_repeat_and_never_counts_as_local_win(self):
        self.sample(1)
        self.sample(2, difficulty=9, outcome="win", chosen=True)
        self.assertFalse(policy.decide(self.base, self.book, self.params, "a")["selected"])
        self.sample(3, difficulty=9, outcome="win", chosen=True)
        plan = policy.decide(self.base, self.book, self.params, "a")
        self.assertEqual(plan["selected"], ["观察站"])
        self.assertEqual(plan["records"]["观察站"]["wins"], 0)
        self.sample(4, difficulty=9, chosen=True)
        self.assertFalse(policy.decide(self.base, self.book, self.params, "a")["selected"])

    def test_no_shortcut_for_emergency_unknown_conflicting_or_repeated_map(self):
        self.sample(1)
        for override in (dict(node="emergency"), dict(node="boss"), dict(source="interleaved"),
                         dict(outcome="unknown"), dict(result="win"), dict(eligible=False)):
            self.sample(2, **override)
            self.assertFalse(policy.decide(self.base, self.book, self.params, "a")["selected"])
        self.sample(2, outcome="win")
        path = self.folder(1)/policy.REPORT
        row = policy.read_json(path)
        row["battles"] *= 3
        write_json(path, row)
        plan = policy.decide(self.base, self.book, self.params, "a")
        self.assertEqual(plan["learning"]["stages"]["观察站"]["verified_loss"], 1)
        self.assertFalse(plan["selected"])

    def test_orphans_forks_and_double_settlements(self):
        self.add(1, settled=False)
        self.add(2, self.folder(1).name)
        self.assertEqual(len(list(policy.results(self.base, self.profile))), 1)
        self.add(3, self.folder(1).name)
        self.add(4)
        self.add(5, self.folder(4).name)
        self.add(6, self.folder(42).name)
        self.assertFalse(list(policy.results(self.base, self.profile)))

    def test_resume_inherits_profile_even_if_scores_change(self):
        for i in range(4):
            self.add(i)
        folder = self.folder(10)
        first, _ = policy.prepare(folder, self.maa, self.params, "a")
        self.add(4, selected=True)
        self.add(5, selected=True)
        ticket = dict(run_id=folder.name)
        params = sami_loop.run_params(ticket, 11)
        resumed, _ = policy.prepare(self.folder(11), self.maa, params, "a", ticket)
        self.assertEqual(resumed["selected"], ["观察站"])
        self.assertEqual(resumed["difficulty"], 10)
        self.assertEqual(resumed["profile"], first["profile"])
        for engine, t in (("b", ticket), ("a", dict(run_id=".."))):
            with self.assertRaises(RuntimeError):
                policy.prepare(self.folder(12), self.maa, params, engine, t)
        self.assertIsNone(policy.prepare(self.folder(12), self.maa, params, "a", dict(run_id=self.folder(0).name)))
        self.assertFalse(self.folder(12).exists())

    def test_evidence_requires_normal_node_and_target_rank(self):
        for i in range(4):
            self.add(i)
        folder = self.folder(8)
        prepared = policy.prepare(folder, self.maa, self.params, "a")
        stage = event("StageInfo", name="观察站")
        events = [task("StartExplore"), stage, event("RoguelikeCombatEnd"), task("MissionCompletedFlag"),
                  event("RoguelikeSettlement", difficulty=10, game_pass=True)]
        path = folder / "events.ndjson"
        path.write_text("\n".join(map(json.dumps, events)), encoding="utf8")
        log = folder / "maa/debug/asst.log"
        log.parent.mkdir(parents=True)
        def replay(node, rank):
            log.write_text("\n".join(["Choose oper: 维什戴尔 ( elite 1 level 80 )",
                "Assistant::append_callback | SubTaskCompleted " + json.dumps(task(node)),
                "Assistant::append_callback | SubTaskExtraInfo " + json.dumps(stage),
                f"best deploy is 维什戴尔 with rank {rank}"]), encoding="utf8")
            return policy.record(folder, prepared)
        row = replay("StageCombatOpsEnter", 2)["battles"][0]
        self.assertIs(replay("StageCombatOpsEnter", 2)["game_pass"], True)
        self.assertTrue(row["eligible"])
        self.assertEqual(row["outcome"], "win")
        self.assertFalse(replay("StageEmergencyOpsEnter", 2)["battles"][0]["eligible"])
        self.assertEqual(replay("StageCombatOpsEnter", 3)["battles"][0]["outcome"], "unknown")
        path.write_text("\n".join(map(json.dumps, events + [events[-1]])), encoding="utf8")
        self.assertFalse(replay("StageCombatOpsEnter", 2)["valid"])
        self.assertIsNone(replay("StageCombatOpsEnter", 2)["game_pass"])

    def test_guarded_entrance(self):
        image = Mock(shape=(720, 1280, 3))
        v = Mock()
        v.texts.return_value = []
        keys = {"StartExplore"}
        v.match.side_effect = lambda _, name, *args: name.split("@")[-1] in keys
        def ok():
            return runner.portal(v, image, "JieGarden", self.maa)
        self.assertFalse(ok())
        keys.add("ChooseDifficulty")
        self.assertTrue(ok())
        for blocker in ("Continue", "Abandon", "Abandon2"):
            keys.add(blocker)
            self.assertFalse(ok())
            keys.remove(blocker)
        v.texts.return_value = [dict(text="继续探索", score=.99)]
        self.assertFalse(ok())
        with patch.object(runner, "portal", side_effect=[True, False]), patch.object(runner.time, "sleep"):
            with self.assertRaises(RuntimeError):
                runner.verify_portal(Mock(), Mock(), "Phantom", Mock())

    def test_require_one_matching_settlement(self):
        start = task("StartExplore")
        end = event("RoguelikeSettlement", difficulty=5, game_pass=False)
        self.assertEqual(runner.verified_settlement([start, end], 5), end["details"])
        self.assertIsNone(runner.verified_settlement([start, end], 6))
        for events in ([start], [end], [start, start, end], [start, end, end], [end, start]):
            self.assertIsNone(runner.verified_settlement(events, 5))

    def test_stop_does_not_block_later_session(self):
        with patch.object(runner, "DATA", self.maa):
            runner.check_session(1)
            stop = self.maa / "rogue_standard.stop"
            stop.touch()
            now = stop.stat().st_mtime_ns
            with self.assertRaises(InterruptedError):
                runner.check_session(now)
            runner.check_session(now + 1)

    def test_preview_and_sami_opt_in(self):
        with patch.object(runner, "MAA", self.maa), patch.object(runner.subprocess, "call") as child:
            self.assertEqual(runner.main([]), 0)
            child.assert_not_called()
        with patch.object(sami_loop, "BASE", self.base), patch.object(sami_loop, "worker", return_value=0) as worker, \
                patch.object(sami_loop, "arm_stop_threshold"), patch.object(sami_loop, "ACCEPTED_NS"):
            self.assertEqual(sami_loop.main(["1", "--adaptive"]), 0)
            worker.assert_called_once_with(False, adaptive=True)
        for theme in runner.STANDARD:
            self.assertTrue(all(row == dict(action="Stop", next=[]) for row in runner.guards(theme).values()))
            self.assertFalse(runner.parameters(theme)["investment_enabled"])
            self.assertEqual(runner.parameters(theme)["starts_count"], 1)
