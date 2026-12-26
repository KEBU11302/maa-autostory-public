"""Offline acceptance tests for opt-in mechanic loop deployments."""
import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from autostory import blackflow as bf, blackflow_loop as loop
from autostory import blackflow_plans as plans, blackflow_report as report, blackflow_stats as stats
from autostory.common import read_json, write_json


STAGE = "灌水贤者"


def battle(variant="native", outcome="loss", name=STAGE, revision="layout"):
    return dict(name=name, revision=revision, variant=variant, node="battle_normal",
                alternate=plans.alternate(name, variant, focused=True), verified=True, ended=True,
                outcome=outcome, evidence="MissionCompletedFlag" if outcome == "win" else "MissionFailedFlag")


def run_record(*battles):
    return dict(profile="profile", mode="native", entry_difficulty=5, state="done", started=1,
                aligned=True, core_seen=True, battles=battles, route="standard",
                settlement=dict(difficulty=5, game_pass=False))


class FocusDecisions(unittest.TestCase):
    def choose(self, history):
        return stats.focus_decision(history, STAGE, "layout")["variant"]

    def test_gate_is_per_stage_and_revision(self):
        losses = [battle()] * 3
        wins = [battle(outcome="win")] * 2
        self.assertEqual(self.choose(losses + [battle(name="生存习性"), battle(revision="old")]), "native")
        self.assertEqual(self.choose(losses[:2] + wins), "native")
        self.assertEqual(self.choose(losses + wins + wins), "native")
        self.assertEqual(self.choose(losses + wins), "ranged")
        self.assertEqual(self.choose(wins * 5), "native")

    def test_matching_settled_normal_battle_required(self):
        ok = run_record(battle())
        rows = [ok, ok | dict(mode="focused")]
        for field, value in (("entry_difficulty", 4), ("profile", "old"), ("core_seen", False),
                             ("mode", "adaptive"), ("route", "no_employ_bonus"), ("aligned", False),
                             ("settlement", dict(difficulty=4, game_pass=False)), ("conflicting_flags", True)):
            rows.append(ok | {field: value})
        for field, value in (("ended", False), ("node", "battle_emergency"), ("verified", False),
                             ("evidence", "MissionCompletedFlag"), ("voided", ["a"])):
            rows.append(run_record(battle() | {field: value}))
        previous = battle("ranged") | dict(alternate=plans.alternate(STAGE, "ranged"))
        rows.append(run_record(previous) | dict(mode="focused"))
        rows.append(ok | dict(settlement=None, confirmed_defeat=True))
        past = list(stats.samples(rows, "profile", 5, include_rejections=True, focused=True))
        self.assertEqual(past, [battle(), battle(), battle() | dict(rotate=True)])
        self.assertEqual(stats.focus_decision(past, STAGE, "layout")["native_total"], 2)

    def test_learn_from_success_and_retire_two_failed_trials(self):
        failed = [battle()] * 4
        self.assertEqual(self.choose(failed + [battle("ranged", "win")]), "ranged")
        self.assertEqual(self.choose(failed + [battle("ranged")]), "guard")
        both = [battle("ranged"), battle("guard")] * 2
        self.assertEqual(self.choose(failed + both), "native")
        blocked = battle("guard") | dict(verified=False, voided=["tile"])
        rows = [run_record(*failed), run_record(blocked, battle("ranged"), battle("ranged"))
                | dict(mode="focused")]
        past = list(stats.samples(rows, "profile", 5, include_rejections=True, focused=True))
        self.assertTrue(past[4]["blocked"])
        self.assertEqual(self.choose(past), "native")

    def test_preview_matches_generated_plans_and_leaves_native_maps_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            maa = Path(tmp)
            resource = maa / "resource"
            groups = set(plans.BLOCK + plans.RANGE + plans.SECOND + plans.HEAL)
            write_json(resource / "roguelike/BlackFlow/recruitment.json",
                       {"priority": [{"name": name} for name in sorted(groups)]})
            tiles = [[dict(buildableType=3, tileKey="tile_road")] * 10 for _ in range(7)]
            for i, name in enumerate((STAGE, "生存习性", "遗忘时间")):
                write_json(resource / f"Arknights-Tile-Pos/ro6_{i}.json", dict(name=name, tiles=tiles))
            params = bf.parameters("mechanic", continuous=True)
            self.assertFalse(params["stop_at_max_level"])
            self.assertTrue(bf.parameters("mechanic")["stop_at_max_level"])
            profile = bf.profile_id(params, "version")
            legacy = {name: (rev, variants) for name, rev, variants in plans.candidates(maa)}
            self.assertEqual(legacy[STAGE][1]["ranged"]["deploy_plan"][0]["direction"], "left")
            history = []
            for name, (rev, _) in legacy.items():
                outcome = "win" if name == "遗忘时间" else "loss"
                history.extend([run_record(battle(name=name, revision=rev, outcome=outcome))
                                | dict(profile=profile)] * 4)
            preview = bf.focus_plan(history, params, "version", maa)
            self.assertEqual(preview["遗忘时间"]["variant"], "native")
            self.assertFalse((maa / "overlay").exists())
            manifest = bf.focus_plan(history, params, "version", maa, maa / "overlay")
            self.assertEqual(preview, {k: v["decision"] for k, v in manifest.items()})
            root = maa / "overlay/resource"
            guards = read_json(root / "tasks/guard.json")
            self.assertEqual(len(guards), 3)
            self.assertTrue(all(g == dict(action="Stop", next=[]) for g in guards.values()))
            files = {p.stem: p for p in (root / "roguelike/BlackFlow/autopilot").glob("*.json")}
            self.assertEqual(set(files), {STAGE, "生存习性"})
            for name, pos in ((STAGE, [5, 3]), ("生存习性", [4, 4])):
                orders = read_json(files[name])["deploy_plan"]
                self.assertEqual(orders[0], dict(groups=plans.RANGE, location=pos, direction="right"))
                for order in orders[1:]:
                    if order["groups"] in (plans.BLOCK, plans.SECOND):
                        x, y = order["location"]
                        self.assertIn(x - pos[0], range(3))
                        self.assertLessEqual(abs(y - pos[1]), 1)
            self.assertFalse((resource / "roguelike/BlackFlow/autopilot").exists())


class FocusLoop(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.folder = self.base / ("a" * 32)
        self.state = self.base / "loop.json"
        self.enterContext(patch.object(loop, "STATE", self.state))
        self.enterContext(patch.object(loop, "BASE", self.base))
        self.enterContext(patch.object(loop, "arm_stop_threshold"))
        self.enterContext(patch.object(loop, "check"))

    def test_preview_never_acquires_lock_or_launches(self):
        with (patch.object(loop, "TaskLock") as lock, patch.object(loop, "supervise") as start,
              patch.object(bf, "binary_version", return_value="test"),
              patch.object(bf, "focus_plan", return_value={}) as preview,
              contextlib.redirect_stdout(io.StringIO())):
            loop.main(["--preview"])
        lock.assert_not_called()
        start.assert_not_called()
        self.assertFalse(preview.call_args.args[1]["stop_at_max_level"])
        self.assertFalse(list(self.base.iterdir()))

    def test_automatic_same_run_retry_keeps_mode(self):
        write_json(self.folder / "result.json", dict(state="error"))
        (self.folder / "events.ndjson").touch()
        with (patch.object(loop, "paused_floor", return_value=2), patch.object(loop, "shop_timeout", return_value=False),
              patch.object(loop.subprocess, "run", side_effect=[subprocess.CalledProcessError(1, "test"), None]) as child):
            loop.single(self.folder, 42, adaptive=True)
        self.assertEqual(child.call_count, 2)
        for call in child.call_args_list:
            self.assertIn("--adaptive", call.args[0])
            self.assertNotIn("--native", call.args[0])
        self.assertEqual(child.call_args.args[0][-2:], ["--resume-paused", self.folder.name])

    def test_legacy_resume_rejects_switch_and_focused_resume_inherits_mode(self):
        prior = dict(state="blocked", current=self.folder.name, opening="机械师", completed=3,
                     wins=1, started="2026-12-22", accepted_ns=1)
        write_json(self.state, prior)
        with self.assertRaisesRegex(RuntimeError, "续接不能切换"):
            loop.supervise(2, None, None, None, self.folder.name, adaptive=True)
        self.assertEqual(read_json(self.state), prior)
        write_json(self.state, prior | dict(mode="focused"))
        with (patch.object(loop, "task_running", return_value=False), patch.object(loop.shift, "busy", return_value=False),
              patch.object(loop, "single", side_effect=InterruptedError("stop")) as child):
            loop.supervise(2, None, None, None, self.folder.name)
        child.assert_called_once_with(self.folder, 2, adaptive=True, paused=True)
        self.assertEqual(read_json(self.state)["mode"], "focused")

    def test_manifest_table_uses_current_run_and_escapes_labels(self):
        decision = stats.focus_decision([battle()] * 4, STAGE, "layout")
        write_json(self.folder / "manifest.json", {"<example>": dict(variant="ranged", decision=decision)})
        active = dict(current=self.folder.name, mode="focused")
        html = report._focus_table(self.base, active)
        self.assertIn("&lt;example&gt;", html)
        self.assertIn("4 / 4", html)
        self.assertIn("高台先手", html)
        self.assertFalse(report._focus_table(self.base, active | dict(mode="native")))
        self.assertFalse(report._focus_table(self.base, active | dict(current="..")))
