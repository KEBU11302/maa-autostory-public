"""No device, game files or running workers needed."""
import json
from pathlib import Path
import tempfile
import unittest

from autostory import sami_learning as learning
from autostory.common import write_json


PREFIX = "[2026-12-27 23:59:59.000][INF][Px1][Tx23] "


def callback(label, what=None, **details):
    data = dict(taskchain="Roguelike", taskid=1, uuid="device", details=details,
                first=["Sami@Roguelike@Begin"])
    if what:
        data["what"] = what
    return PREFIX + learning.CALLBACK + label + " " + json.dumps(data)


def task(name):
    return callback("SubTaskCompleted", task=name)


def stage(name):
    return callback("SubTaskExtraInfo", "StageInfo", name=name)


END = callback("SubTaskExtraInfo", "RoguelikeCombatEnd")


class ClosedLogs(unittest.TestCase):
    def setUp(self):
        self.log = [callback("TaskChainStart"), task("Begin"), PREFIX + "Detected difficulty text: 12",
                    task("StartExplore"), stage("甲"), END, task("MissionCompletedFlag"), stage("乙"), END,
                    task("MissionFailedFlag2"), task("ClickToStartPointAfterFailed"), callback("TaskChainCompleted")]
        self.battles = [dict(name="甲", result="win"), dict(name="乙", result="unknown")]

    def test_conclusion_does_not_imply_lost_battle(self):
        self.assertTrue(learning._closed_log(self.log, 12, self.battles))
        self.battles[-1]["result"] = "loss"
        self.assertFalse(learning._closed_log(self.log, 12, self.battles))
        self.log.insert(9, task("MissionFailedFlag"))
        self.assertTrue(learning._closed_log(self.log, 12, self.battles))

    def test_strict_worker_identity_difficulty_and_close(self):
        self.assertFalse(learning._closed_log(self.log, 11, self.battles))
        for index, extra in [(2, PREFIX + "Detected difficulty text: 11"), (6, END),
                             (10, END), (12, task("MissionFailedFlag"))]:
            lines = self.log[:index] + [extra] + self.log[index:]
            self.assertFalse(learning._closed_log(lines, 12, self.battles))
        for index in range(len(self.log)):
            with self.subTest(index=index):
                self.assertFalse(learning._closed_log(self.log[:index]+self.log[index+1:], 12, self.battles))
        for extra in [task("Abandon"), task("GamePass"), callback("TaskChainStopped"),
                      callback("SubTaskExtraInfo", "RoguelikeSettlement"), task("StartExplore"),
                      task("Stage").replace("Tx23", "Tx43"), task("Stage").replace("device", "other")]:
            self.assertFalse(learning._closed_log(self.log[:5] + [extra] + self.log[5:], 12, self.battles))

    def test_archived_log_must_have_matching_plan_dll_and_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            plan = dict(theme="Sami", profile="p", difficulty=12, selected=[], revision="r", engine="dll")
            row = dict(parent="", settled=False, game_pass=None, run="x", selected=[], battles=self.battles)
            write_json(folder/"rogue_plan.json", dict(plan, run="x"))
            write_json(folder/"maa/native.json", dict(sha256="dll"))
            path = folder/"maa/debug/asst.log"
            path.parent.mkdir()
            path.write_text("\n".join(self.log), encoding="utf8")
            def accepted():
                return learning._finished_without_settlement(folder, plan, row)
            self.assertFalse(accepted())
            write_json(folder/"terminal.json", dict(event="MissionFailedFlag2"))
            self.assertTrue(accepted())
            write_json(folder/"maa/native.json", dict(sha256="different"))
            self.assertFalse(accepted())
            write_json(folder/"maa/native.json", dict(sha256="dll"))
            (folder/"manual_result.json").touch()
            self.assertFalse(accepted())


class Observations(unittest.TestCase):
    def test_cooling_requires_two_complete_updates_before_redeployment(self):
        def event(ms, text):
            return PREFIX.replace(".000", f".{ms:03d}") + text
        def update(ms):
            return [event(ms, "asst::BattleHelper::update_deployment | enter"),
                    event(ms, "start matching cooling 2"), event(ms, "start matching cooling 2"),
                    event(ms, "The best match is { name: 维什戴尔, matched: [ 0, 0, 60, 60 ] } 维什戴尔"),
                    event(ms, "stop matching cooling 2"),
                    event(ms, "asst::BattleHelper::update_deployment | leave, 7 ms")]
        deploy = event(0, "best deploy is 维什戴尔 with rank 4")
        def trace(*lines):
            records = []
            list(learning.observe([stage("甲"), deploy, *lines, END], records))
            return records[0]["opening_trace"]
        good = trace(*update(220), *update(440))
        self.assertEqual((good["cooling_ms"], good["confirmed_ms"]), (220, 440))
        self.assertTrue(good["first_order"])
        for source, target in [("stop matching cooling 2", "stop matching cooling 1"),
                               ("} 维什戴尔", "} 芬"), ("Tx23", "Tx789"), ("leave", "interrupted")]:
            bad = [s.replace(source, target) for s in update(220)]
            self.assertNotIn("cooling_ms", trace(*bad, *update(440)))
        self.assertNotIn("cooling_ms", trace(*update(220), *update(220)))
        for gap in ([deploy], [END], update(330)[:1],
                    [event(240, "remove deploy failed oper (狙击, 维什戴尔) (4, 4)")],
                    [event(240, "best oper is 维什戴尔 with cost being 24")]):
            self.assertNotIn("cooling_ms", trace(*update(220), *gap, *update(440)))
        self.assertNotIn("cooling_ms", trace(*update(220), *update(330)[:1], *update(330)[-1:], *update(440)))
        manual = trace(event(50, "asst::BattleHelper::retreat_oper | enter"), *update(220), *update(440))
        self.assertEqual(manual["retreat_calls"], 1)

    def test_waits_match_slot_and_first_order_does_not_ignore_generic(self):
        deploy = PREFIX + "best deploy is 维什戴尔 with rank 4"
        wait = deploy + " but now waiting for cost."
        records = []
        list(learning.observe([stage("甲"), wait, wait, wait.replace("rank 4", "rank 7"), deploy, END,
                               stage("乙"), PREFIX + "best oper is 芬 with cost being 9", deploy, END,
                               stage("丙"), PREFIX + "best deploy is 芬 with rank 2", deploy, END], records))
        first, second, third = [row["opening_trace"] for row in records]
        self.assertEqual(first["waits"], 2)
        self.assertTrue(first["first_order"])
        self.assertEqual(second["waits"], 0)
        self.assertFalse(second["first_order"])
        self.assertEqual(third["prior_rank"], 2)
        self.assertFalse(third["first_order"])

    def test_archived_telemetry_is_read_only_and_requires_complete_stage_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / "run/maa/debug/asst.log"
            path.parent.mkdir(parents=True)
            segment = dict(run="run", battles=[dict(name="甲")])
            lines = [stage("甲"), PREFIX+"Kills: 2 / 19", PREFIX+"Kills: 3 / 19", END]
            path.write_text("\n".join(lines), encoding="utf8")
            replay = learning._battles(base, segment)
            self.assertEqual(replay[0]["observations"]["enemy_total"], 19)
            self.assertEqual(segment["battles"], [dict(name="甲")])
            path.write_text("\n".join(lines+[stage("乙")]), encoding="utf8")
            self.assertEqual(learning._battles(base, segment), segment["battles"])
            self.assertEqual(learning._battles(base, dict(segment, battles=replay)), replay)

    def test_calls_not_waits_and_no_cross_stage_or_thread_carryover(self):
        records = []
        skill = PREFIX + "asst::BattleHelper::use_skill | enter"
        deploy = PREFIX + "best deploy is 维什戴尔 with rank 4"
        lines = [stage("甲"), deploy, deploy+" but now waiting for cost.", deploy,
                 PREFIX + "Skill 维什戴尔 is ready", skill.replace("Tx23", "Tx99"), skill, skill,
                 PREFIX + "Kills: 4 / 33", PREFIX + "Kills: 5 / 33", PREFIX + "Kills: 60 / 33",
                 PREFIX + "Skill 芬 is ready", PREFIX + "unrelated action", skill,
                 PREFIX + "Skill 芬 is ready", END, skill, stage("乙"), skill,
                 PREFIX + "Kills: 6 / 33", PREFIX + "Kills: 7 / 34",
                 PREFIX + "asst::BattleHelper::retreat_oper | enter", END]
        self.assertEqual(list(learning.observe(lines, records)), lines)
        a, b = records
        self.assertEqual(a["ranked"], {"维什戴尔": 2})
        self.assertEqual(a["skills"], {"维什戴尔": 1})
        self.assertEqual(a["last_kills"], [5, 33])
        self.assertEqual(a["enemy_total"], 33)
        self.assertIsNone(b["enemy_total"])
        self.assertFalse(b["skills"])
        self.assertEqual((a["retreats"], b["retreats"]), (0, 1))

    def test_mixed_normal_variants_never_drive_early_trial(self):
        plan = dict(difficulty=12, opener="EW", selected=[], records={})
        def episode(total):
            battle = dict(name="甲", variant="official", eligible=True, source="fixed", node="normal",
                          result="loss", outcome="loss", observations=dict(name="甲", enemy_total=total,
                          ranked={"EW": 2}, skills={"EW": 1}))
            row = dict(aligned=True, battles=[battle], profile="same", selected=[], opener="EW",
                       actual_difficulty=12, game_pass=False)
            return row, [row], row
        review = learning.review(None, [episode(33), episode(34)], plan, ["甲"], "lower")
        self.assertIsNone(review["trial"])
        self.assertEqual(review["mixed_totals"], ["甲"])
        self.assertEqual(review["stages"]["甲"]["opener_repeat_battles"], 2)
        self.assertEqual(review["variants"]["甲"], {"normal/33": {"loss": 1}, "normal/34": {"loss": 1}})
