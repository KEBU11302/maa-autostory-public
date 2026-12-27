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
        self.assertTrue(row["eligible"])
        self.assertEqual(row["outcome"], "win")
        self.assertFalse(replay("StageEmergencyOpsEnter", 2)["battles"][0]["eligible"])
        self.assertEqual(replay("StageCombatOpsEnter", 3)["battles"][0]["outcome"], "unknown")
        path.write_text("\n".join(map(json.dumps, events + [events[-1]])), encoding="utf8")
        self.assertFalse(replay("StageCombatOpsEnter", 2)["valid"])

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
