"""Offline checks. No task is sent to MaaCore or the emulator."""
import json
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from autostory import blackflow as runner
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


def replay(flags, commands=None, manifest=MANIFEST):
    events = [task("StartExplore"), extra("BlackFlowRoutingDecision", floor=1, node_type="battle_normal"),
              extra("StageInfo", name=STAGE), extra("RoguelikeCombatEnd"), *flags]
    if commands is None:
        commands = ["best deploy is 机械师 with rank 3 but now waiting for cost.",
                    "best deploy is 酒神 with rank 10\n"]
    lines = ["Choose oper: 酒神 ( elite 1 level 80 )", record("StageInfo", name=STAGE), *commands,
             record("RoguelikeCombatEnd"), "best deploy is 机械师 with rank 3"]
    return summarize(events, lines, manifest)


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
            args = SimpleNamespace(accepted=1, serial=None, native=False, opening="wine")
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

    def test_no_investment_one_start(self):
        for opening in runner.OPENINGS:
            p = runner.parameters(opening)
            self.assertFalse(p["investment_enabled"])
            self.assertEqual(1, p["starts_count"])
            self.assertEqual(-1, p["difficulty"])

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
