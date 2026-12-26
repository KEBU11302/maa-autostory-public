"""Offline acceptance tests for opt-in mechanic loop deployments."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from autostory import blackflow as bf, blackflow_loop as loop
from autostory import blackflow_plans as plans, blackflow_report as report, blackflow_stats as stats
from autostory.common import read_json, write_json
from autostory.blackflow_recovery import paused_floor
from autostory.blackflow_watch import MAP_STALL, ProgressWatch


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
            for row in history:
                row["opening_recruits"] = ["机械师", "卡达"]
            adapted = bf.focus_plan(history, params, "version", maa, maa / "adaptive")
            self.assertEqual(adapted["遗忘时间"]["variant"], "native")
            for name in (STAGE, "生存习性"):
                self.assertEqual(adapted[name]["variant"], "dynamic")
                path = maa / "adaptive/resource/roguelike/BlackFlow/autopilot" / (name + ".json")
                data = read_json(path)
                self.assertNotIn("deploy_plan", data)
                self.assertEqual(data["role_order"], ["caster", "sniper"])
                self.assertEqual(data["force_air_defense_when_deploy_blocking_num"],
                                 dict(melee_num=1, air_defense_num=1, ban_medic=True))

    def test_dynamic_fallback_and_uncertain_attempts(self):
        baseline = [battle() | dict(early_output=True)] * 4
        self.assertEqual(self.choose(baseline), "dynamic")
        win = battle("dynamic", "win") | dict(priority_pick="卡达")
        self.assertEqual(self.choose(baseline + [win]), "dynamic")
        self.assertEqual(self.choose(baseline + [battle("dynamic")]), "ranged")
        missed = run_record(battle("dynamic") | dict(verified=False)) | dict(mode="focused")
        rejected = list(stats.samples([missed] * 2, "profile", 5, focused=True, include_rejections=True))
        self.assertEqual(len(rejected), 2)
        self.assertFalse(any(stats.scored(b) for b in rejected))
        self.assertEqual(self.choose(baseline + rejected), "ranged")
        self.assertEqual(self.choose(baseline + rejected + [battle("guard"), battle("ranged")] * 2), "native")
        self.assertEqual(list(stats.samples([missed], "profile", 5, include_rejections=True)), [])
        other = win | dict(alternate="previous-version")
        self.assertEqual(list(stats.samples([run_record(other) | dict(mode="focused")],
                                             "profile", 5, focused=True)), [])

    def test_resources_isolate_trials_after_upgrade(self):
        legacy = run_record(battle())
        tagged = legacy | dict(policy="first")
        newer = legacy | dict(policy="second")
        def size(rows, tag):
            return len(list(stats.samples(rows, "profile", 5, focused=True, policy=tag)))
        self.assertEqual(size([legacy, tagged], "first"), 2)
        self.assertEqual(size([legacy, tagged], "second"), 0)
        self.assertEqual(size([legacy, tagged, newer], "second"), 1)
        self.assertEqual(size([legacy, tagged, newer], "first"), 1)
        self.assertEqual(size([legacy, tagged, newer], None), 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resource/roguelike/BlackFlow/recruitment.json"
            write_json(path, {"a": 1, "b": 2})
            old = plans.policy_id(tmp)
            write_json(path, {"b": 2, "a": 1})
            self.assertEqual(plans.policy_id(tmp), old)
            write_json(path, {"b": 3, "a": 1})
            self.assertNotEqual(plans.policy_id(tmp), old)


class DeploymentEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.params = bf.parameters("mechanic", continuous=True)
        self.stage = dict(taskchain="Roguelike", msg=20003, what="StageInfo", details=dict(name=STAGE))
        self.plan = self.folder / "overlay/resource/roguelike/BlackFlow/autopilot" / (STAGE + ".json")
        write_json(self.plan, plans.dynamic_plan(STAGE))
        write_json(self.folder / "manifest.json", {STAGE: dict(variant="dynamic", decision={"variant": "dynamic"},
                    revision="layout", alternate=plans.alternate(STAGE, "dynamic", focused=True))})
        (self.folder / "events.ndjson").write_text(json.dumps(self.stage), encoding="utf8")
        self.debug = self.folder / "maa/debug/asst.log"
        self.debug.parent.mkdir(parents=True)
        self.evidence = ["use_air_defense 1 , use_blocking 1 , use_medic 1",
                         "best oper is 卡达 with cost being 18", "asst::BattleHelper::deploy_oper | enter",
                         "FORCE RANGED OPER DEPLOY END"]

    def parse(self, commands):
        lines = ["Choose oper: 卡达 ( elite 1 level 60 )",
                 "Assistant::append_callback | SubTaskExtraInfo " + json.dumps(self.stage), *commands]
        self.debug.write_text("\n".join(lines), encoding="utf8")
        return bf.process_run(self.folder, self.params, "test", "done", "now", "focused")["battles"][0]

    def test_forced_decision_needs_full_chain_and_matching_overlay(self):
        row = self.parse(self.evidence)
        self.assertTrue(row["verified"])
        self.assertEqual(row["priority_pick"], "卡达")
        self.assertEqual(row["picks_before"], ["卡达"])
        self.assertEqual(row["generic_picks"], ["卡达"])
        for i in range(len(self.evidence)):
            self.assertFalse(self.parse(self.evidence[:i] + self.evidence[i+1:])["verified"])
        self.assertFalse(self.parse(self.evidence[:2] + ["No best oper"] + self.evidence[2:])["verified"])
        self.assertFalse(self.parse(self.evidence + ["remove deploy failed oper (Caster, 卡达) (5, 3)"])["verified"])
        write_json(self.plan, plans.dynamic_plan(STAGE) | dict(role_order=["sniper"]))
        self.assertFalse(self.parse(self.evidence)["verified"])

    def test_mixed_openers_require_distinct_tiles_before_handoff(self):
        write_json(self.plan, dict(stage_name=STAGE, deploy_plan=[
            dict(groups=["a", "b"], location=[1, 2]), dict(groups=["c"], location=[2, 3])]))
        write_json(self.folder / "manifest.json", {STAGE: dict(variant="guard", decision={"variant": "guard"},
                    revision="layout", alternate=None)})
        first, second = "best deploy is 机械师 with rank 1", "best deploy is 卡达 with rank 3"
        generic = "best oper is 克洛丝 with cost being 9"
        row = self.parse([first, second, generic])
        self.assertTrue(row["verified"])
        self.assertEqual(row["deployment_source"], "handoff")
        self.assertIn("通用接手", report.deployment_note(row, "定点"))
        self.assertFalse(self.parse([first, "best deploy is 机械师 with rank 2", generic])["verified"])
        row = self.parse([first, generic, second])
        self.assertFalse(row["verified"])
        self.assertEqual(row["deployment_source"], "interleaved")


class WatchTests(unittest.TestCase):
    def test_repeated_actions_need_a_sustained_cycle(self):
        w = ProgressWatch()
        for i in range(12):
            w.action(("RecruitMain", "RecruitOther")[i % 2], "ClickSelf", i * 3)
        self.assertIsNone(w.repeated(33))
        for i in range(12, 32):
            w.action(("RecruitMain", "RecruitOther")[i % 2], "ClickSelf", i * 3)
        self.assertEqual(w.repeated(93), "招募")
        self.assertIn("招募", w.check(93, lambda _: self.fail()))
        w.action("RecruitConfirm", "ClickRect", 94)
        self.assertIsNone(w.repeated(94))
        for i in range(12):
            w.action("ScrapTradeAction", "ClickRect", 100 + 8 * i)
        self.assertEqual(w.repeated(188), "商店")
        w.reset(None, 189)
        self.assertIsNone(w.repeated(189))
        for i in range(15):
            w.action("BattlePause", "ClickRect", 200 + i * 9)
        self.assertIsNone(w.repeated(326))

    def test_idle_requires_two_fresh_same_floor_checks(self):
        w = ProgressWatch()
        w.reset({"floor": 3}, 0)
        self.assertIsNone(w.check(149, lambda _: self.fail()))
        self.assertIsNone(w.check(150, lambda f: f == 3))
        self.assertIsNone(w.check(160, lambda _: False))
        self.assertIsNone(w.check(170, lambda _: True))
        self.assertIsNone(w.check(171, lambda _: True))
        self.assertEqual(w.check(180, lambda _: True), MAP_STALL)
        w.reset(None, 181)
        self.assertIsNone(w.check(600, lambda _: self.fail()))

    def test_route_escapes_unknown_node_and_preserves_zero_margin(self):
        note = report.route_note(dict(safety_margin=0, action_points_before=3, action_points_after=2,
                                 route_search_time_exhausted=True, runners_up=[dict(node_type="<a>")]))
        self.assertIn("安全余量 0", note)
        self.assertIn("&lt;a&gt;", note)
        self.assertIn("预算上限", note)
        self.assertNotIn("<a>", note)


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

    def test_idle_handoff_is_bound_to_exact_run_and_single_use(self):
        write_json(self.state, dict(current=self.folder.name, accepted_ns=9, mode="focused", state="running"))
        state = dict(state="error", accepted_ns=9, started="now", message=MAP_STALL)
        write_json(self.folder / "state.json", state)
        debug = self.folder / "maa/debug/asst.log"
        debug.parent.mkdir(parents=True)
        debug.write_text('append_callback | ConnectionInfo {"details":{"address":"test"}}\n')
        route = dict(floor=2, node_type="incident", decision_id="D1")
        event = dict(what="BlackFlowRoutingDecision", details=route, time="then")
        (self.folder / "events.ndjson").write_text(json.dumps(event) + "\n")
        result = run_record() | dict(state="error", mode="focused", started_at="now", settlement=None)
        self.assertIsNone(paused_floor(self.folder, result, "test"))
        proof = self.folder / "idle_map.json"
        write_json(proof, dict(accepted_ns=8, route=route))
        self.assertIsNone(paused_floor(self.folder, result, "test"))
        write_json(proof, dict(accepted_ns=9, route=route | dict(decision_id="D2")))
        self.assertIsNone(paused_floor(self.folder, result, "test"))
        write_json(proof, dict(accepted_ns=9, route=route))
        self.assertEqual(paused_floor(self.folder, result, "test"), 2)
        with patch("autostory.blackflow_recovery.recent", return_value=False):
            self.assertIsNone(paused_floor(self.folder, result, "test"))
        self.assertIsNone(paused_floor(self.folder, result | dict(mode="native"), "test"))
        self.assertIsNone(paused_floor(self.folder, result, "different"))
        write_json(self.folder / "map_resumed.json", result)
        write_json(self.folder / "last_resume_event.json", dict(time="earlier"))
        self.assertIsNone(paused_floor(self.folder, result, "test"))

    def test_legacy_progress_page_gets_placeholders(self):
        report.write_page(self.base, dict(decisions=[["开局", STAGE, "—", "—", "—", 0, "—", "原版", "rev"]]))
        text = (self.base / "实时进度.html").read_text(encoding="utf-8-sig")
        self.assertIn("<td>rev</td><td>—</td><td>—</td>", text)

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
