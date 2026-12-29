"""No network, ADB, live run folders or production native DLLs."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autostory import tactics_native as native, tactics_report as review
from autostory.common import read_json, write_json


class PilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.first, self.next = self.root / ("1" * 32), self.root / ("2" * 32)
        self.first.mkdir()
        self.next.mkdir()
        files = native.sami_native.HOST + ("resource/tasks/Roguelike/BlackFlow.json", "resource/tasks/tasks.json")
        for name in files + native.HUD + native.RELIEF_FILES + (native.OPENING_FILE,):
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(name.encode())
        manifest = native.inventory(self.root, self.root)
        write_json(self.root / "manifest.json", manifest)
        for theme in native.THEMES:
            record = dict(theme=theme, version=native.VERSION, sha256=manifest["private"]["MaaCore.dll"])
            write_json(self.root / f"probe-{theme}.json", record)
            write_json(self.root / f"observe-{theme}.json", record)

    def pick(self, folder, parent=None, theme="Sami", **kwargs):
        return native.select(theme, folder, parent, home=self.root, host=self.root, **kwargs)

    def test_preview_then_one_trial_per_theme(self):
        self.assertEqual(self.pick(None, preview=True), self.root)
        self.assertEqual(self.pick(self.first), self.root)
        self.assertIsNone(self.pick(self.next))
        self.assertEqual(self.pick(self.next, theme="BlackFlow"), self.root)
        self.assertEqual(self.pick(self.next, self.next, "BlackFlow"), self.root)

    def test_existing_save_never_migrates(self):
        self.assertIsNone(self.pick(self.next, self.first))
        self.assertTrue((self.root / "observe-Sami.json").exists())
        self.assertFalse((self.next / native.PIN).exists())

    def test_resume_pinned_even_after_arm_consumed(self):
        self.pick(self.first)
        self.assertEqual(self.pick(self.next, self.first), self.root)
        self.assertEqual(read_json(self.next / native.PIN)["run"], self.next.name)
        with self.assertRaises(RuntimeError):
            self.pick(self.next, self.first, "BlackFlow")

    def test_unverified_probe_cannot_arm(self):
        write_json(self.root / "probe-Sami.json", {})
        self.assertIsNone(self.pick(self.first))
        self.assertTrue((self.root / "observe-Sami.json").is_file())

    def test_existing_v1_request_and_resume_keep_their_own_engine(self):
        with patch.object(native, "LEGACY_HOME", self.root), patch.object(native, "HOME", self.root/"v2"), \
                patch.object(native, "MAA", self.root), patch.object(native, "DATA", self.root):
            manifest = native.inventory(self.root, self.root)
            self.assertEqual(manifest["version"], native.LEGACY_VERSION)
            write_json(self.root/"manifest.json", manifest)
            record = dict(theme="Sami", version=native.LEGACY_VERSION, sha256=manifest["private"]["MaaCore.dll"])
            for prefix in ("observe", "probe"):
                write_json(self.root/f"{prefix}-Sami.json", record)
            self.assertEqual(native.select("Sami", None, preview=True), self.root)
            with self.assertRaises(RuntimeError):
                native.arm("Sami")
            first = self.root/"sami"/self.first.name
            later = self.root/"sami"/self.next.name
            first.mkdir(parents=True)
            later.mkdir()
            self.assertEqual(native.select("Sami", first), self.root)
            self.assertEqual(read_json(first/native.PIN)["version"], native.LEGACY_VERSION)
            self.assertEqual(native.select("Sami", later, first), self.root)
            with self.assertRaises(RuntimeError):
                native.select("Sami", later, first, home=self.root/"v2", host=self.root)

    def test_guard2_save_and_unspent_request_remain_pinned(self):
        with patch.object(native, "GUARD_HOME", self.root), patch.object(native, "HOME", self.root/"v3"), \
                patch.object(native, "LEGACY_HOME", self.root/"v1"), patch.object(native, "MAA", self.root), \
                patch.object(native, "DATA", self.root):
            manifest = native.inventory(self.root, self.root)
            self.assertEqual(manifest["version"], native.GUARD_VERSION)
            self.assertIn(native.HUD[0], manifest["host"])
            self.assertNotIn(native.RELIEF_FILES[0], manifest["host"])
            write_json(self.root/"manifest.json", manifest)
            record = dict(theme="Sami", version=native.GUARD_VERSION, sha256=manifest["private"]["MaaCore.dll"])
            for prefix in ("observe", "probe"):
                write_json(self.root/f"{prefix}-Sami.json", record)
            with self.assertRaises(RuntimeError):
                native.arm("Sami")
            first = self.root/"sami"/self.first.name
            later = self.root/"sami"/self.next.name
            first.mkdir(parents=True)
            later.mkdir()
            self.assertEqual(native.select("Sami", first), self.root)
            self.assertEqual(native.select("Sami", later, first), self.root)
            self.assertEqual(read_json(later/native.PIN)["version"], native.GUARD_VERSION)

    def test_relief3_live_run_keeps_its_engine_when_pace4_is_available(self):
        with patch.object(native, "RELIEF_HOME", self.root), patch.object(native, "HOME", self.root/"v4"), \
                patch.object(native, "MAA", self.root), patch.object(native, "DATA", self.root):
            manifest = native.inventory(self.root, self.root)
            self.assertEqual(manifest["version"], native.RELIEF_VERSION)
            self.assertIn(native.RELIEF_FILES[0], manifest["host"])
            write_json(self.root/"manifest.json", manifest)
            record = dict(theme="Sami", version=native.RELIEF_VERSION, sha256=manifest["private"]["MaaCore.dll"])
            for prefix in ("observe", "probe"):
                write_json(self.root/f"{prefix}-Sami.json", record)
            first, later = (self.root/"sami"/f.name for f in (self.first, self.next))
            first.mkdir(parents=True)
            later.mkdir()
            self.assertEqual(native.select("Sami", first), self.root)
            self.assertEqual(native.select("Sami", later, first), self.root)
            self.assertEqual(read_json(later/native.PIN)["version"], native.RELIEF_VERSION)

    def test_pace4_remains_loadable_without_opening5_script(self):
        with patch.object(native, "PACE_HOME", self.root), patch.object(native, "HOME", self.root/"v5"), \
                patch.object(native, "MAA", self.root), patch.object(native, "DATA", self.root):
            (self.root/native.OPENING_FILE).unlink()
            inventory = native.inventory(self.root, self.root)
            self.assertEqual(inventory["version"], native.PACE_VERSION)
            write_json(self.root/"manifest.json", inventory)
            item = dict(theme="Sami", version=native.PACE_VERSION, sha256=inventory["private"]["MaaCore.dll"])
            for prefix in ("observe", "probe"):
                write_json(self.root/f"{prefix}-Sami.json", item)
            first, later = (self.root/"sami"/f.name for f in (self.first, self.next))
            first.mkdir(parents=True)
            later.mkdir()
            self.assertEqual(native.select("Sami", first), self.root)
            self.assertEqual(native.select("Sami", later, first), self.root)
            self.assertEqual(read_json(later/native.PIN)["version"], native.PACE_VERSION)

    def test_changed_opening_script_cannot_drive_a_new_or_saved_pilot(self):
        self.pick(self.first)
        (self.root/native.OPENING_FILE).write_text("changed")
        self.assertIsNone(self.pick(self.next, theme="BlackFlow"))
        with self.assertRaises(RuntimeError):
            self.pick(self.next, self.first)

    def test_changed_relief_script_cannot_drive_a_new_or_saved_pilot(self):
        self.pick(self.first)
        (self.root/native.RELIEF_FILES[0]).write_text("changed")
        self.assertIsNone(self.pick(self.next, theme="BlackFlow"))
        with self.assertRaises(RuntimeError):
            self.pick(self.next, self.first)

    def test_double_queued_trials_fail_before_consuming_a_request(self):
        other = self.root/"old"
        write_json(other/"observe-Sami.json", {})
        with patch.object(native, "HOME", self.root), patch.object(native, "LEGACY_HOME", other):
            with self.assertRaises(RuntimeError):
                native.select("Sami", None, preview=True)
        self.assertTrue((other/"observe-Sami.json").exists())
        self.assertTrue((self.root/"observe-Sami.json").exists())

    def test_wrong_resource_falls_back_only_before_new_trial(self):
        self.pick(self.first)
        (self.root / "resource/tasks/Roguelike/BlackFlow.json").write_text("changed")
        self.assertIsNone(self.pick(self.next, theme="BlackFlow"))
        with self.assertRaises(RuntimeError):
            self.pick(self.next, self.first)

    def test_guard_rejects_an_unreviewed_hud_change(self):
        self.pick(self.first)
        (self.root / native.HUD[0]).write_bytes(b"replacement")
        self.assertIsNone(self.pick(self.next, theme="BlackFlow"))
        self.assertTrue((self.root/"observe-BlackFlow.json").is_file())
        with self.assertRaises(RuntimeError):
            self.pick(self.next, self.first)

    def test_missing_pin_blocks_resume(self):
        self.pick(self.first)
        (self.first / native.PIN).unlink()
        with self.assertRaises(RuntimeError):
            self.pick(self.next, self.first)

    def test_unrelated_test_worker_does_not_consume_real_trial(self):
        with patch.object(native, "verified", side_effect=AssertionError):
            self.assertIsNone(native.select("Sami", self.first))

    def test_unknown_theme_rejected(self):
        with self.assertRaises(ValueError):
            self.pick(self.next, theme="Mizuki")


def line(event="proposal", **overrides):
    record = dict(theme="Sami", stage="乐理之灾", battle="937", frame=12, schema=1, seq=1, event=event)
    if event == "proposal":
        record.update(cause="script_retreat", unit="维什戴尔", reason="core_damage", fresh=True,
                      advice="review_retreat", mode="observe")
    else:
        record.update(ok=False, dispatch_us=1500, helper_ms=800)
    return "[INF] AS_TACTIC " + json.dumps(record | overrides)


class ReviewTests(unittest.TestCase):
    def test_opening_feedback_does_not_mix_battles_or_infer_an_effect(self):
        call = dict(battle="7", seq=1, deployment_verified=False)
        battle = dict(id="7", name="还之彼身", outcome="win")
        deploy = dict(battle="7", seq=2, cause="deploy", unit="维什戴尔", helper_ok=True, x=4, y=4)
        skill = dict(deploy, seq=3, cause="skill")
        evidence = dict(name="还之彼身", opening_trace={"cooling_ms": 3100})
        def feedback(*actions):
            return review.opening_feedback([call], [battle], actions, [evidence])[0]
        self.assertEqual(feedback(deploy, skill)["result"], "win")
        self.assertTrue(feedback(deploy, skill)["core_skill_called"])
        self.assertFalse(feedback(deploy, skill)["causal_claim"])
        self.assertFalse(feedback(deploy, dict(skill, battle="8"))["core_skill_called"])
        self.assertFalse(feedback(dict(deploy, helper_ok=False), skill)["core_skill_called"])
        self.assertIsNone(feedback(dict(deploy, x=5), skill)["core_deploy_seq"])
        self.assertFalse(review.opening_feedback([call], [battle], [deploy, skill], []))

    def test_opening_requires_fifth_version_first_call_and_two_frames(self):
        action = dict(battle="1", seq=1, cause="deploy", stage="还之彼身", opening_guard=True,
                      unit="斑点", x=3, y=5, fresh=True, checked_frame=10, frame=11,
                      cost_valid=True, kills_valid=True, cost=15, kills=0, total=18, available=1, helper_ok=True)
        call, = review.opening_actions([action], "Sami", native.VERSION)
        self.assertFalse(call["deployment_verified"])
        for changes in (dict(kills=1), dict(total=19), dict(checked_frame=9), dict(fresh=False),
                        dict(seq=2), dict(cost=14), dict(x=4), dict(available=0), dict(relief=True),
                        dict(stage="禁区"), dict(unit="米格鲁"), dict(opening_guard="true")):
            with self.assertRaises(ValueError):
                review.opening_actions([action | changes], "Sami", native.VERSION)
        for group, theme, version in (([action], "Sami", native.PACE_VERSION),
                                      ([action], "BlackFlow", native.VERSION),
                                      ([action, action], "Sami", native.VERSION)):
            with self.assertRaises(ValueError):
                review.opening_actions(group, theme, version)

    def test_worker_keeps_its_report_when_module_is_replaced_mid_run(self):
        save = native.bind_report()
        self.assertIs(save, review.save)
        with patch.dict("sys.modules", {"autostory.tactics_report": None}), patch("builtins.print"):
            self.assertIsNone(native.bind_report())
            self.assertIs(save, review.save)

    def test_relief_requires_the_confirmed_opening_and_checked_frame(self):
        first = dict(battle="42", stage="饥渴祭坛", cause="deploy", unit="芬", x=9, y=4, helper_ok=True)
        core = dict(first, unit="维什戴尔", x=7, y=1)
        tank = dict(first, seq=3, frame=52, checked_frame=51, unit="斑点", x=8, relief=True,
                    fresh=True, cost_valid=True, kills_valid=True, total=34, kills=1, cost=15, available=3)
        def check(rows, theme="Sami", version=native.VERSION):
            return review.relief_actions(rows, theme, version)
        reported, = check([first, core, tank])
        self.assertFalse(reported["deployment_verified"])
        self.assertTrue(reported["helper_ok"])
        self.assertEqual(check([first, core]), [])
        for bad in (dict(checked_frame=50), dict(cost=14), dict(kills=4), dict(x=9), dict(relief=1),
                    dict(available=1), dict(fresh=False), dict(total=35), dict(cost_valid=False)):
            with self.subTest(change=bad), self.assertRaises(ValueError):
                check([first, core, tank | bad])
        for rows in ([first, tank], [dict(first, helper_ok=False), core, tank], [first, core, tank, tank]):
            with self.assertRaises(ValueError):
                check(rows)
        for theme, version in (("BlackFlow", native.VERSION), ("Sami", native.GUARD_VERSION)):
            with self.assertRaises(ValueError):
                check([first, core, tank], theme, version)

    def test_skill_recovery_is_bound_to_exact_action_and_thread(self):
        prefix = "[Px51][Tx48] "
        first = prefix + line(cause="skill")
        event = prefix + line("skill_resume", clicks=1, status="resumed", reads=3)
        end = prefix + line("returned", ok=True)
        good = review.parse([first, event, end], "Sami")
        self.assertFalse(good["errors"])
        self.assertEqual(good["resume_results"], {"resumed": 1})
        for rows in ([first, end, event], [first, event, event, end],
                     [first, event.replace("Tx48", "Tx12"), end],
                     [first, event, end.replace("Tx48", "Tx12")],
                     [first, event.removeprefix(prefix), end],
                     [first, event, end.removeprefix(prefix)],
                     [first, prefix + line("skill_resume", clicks=1, status="input_uncertain", reads=6), end],
                     [first, event.replace('"clicks": 1', '"clicks": 2'), end],
                     [first, event.replace('"reads": 3', '"reads": 2'), end],
                     [first, event.replace("resumed", "already_running"), end],
                     [prefix+line(cause="deploy"), event, end]):
            stats = review.parse(rows, "Sami")
            self.assertTrue(stats["errors"])
            self.assertEqual(stats["resume_results"], {})

    def test_guard_checks_actual_frame_numbers_per_battle(self):
        skill = dict(cause="skill", frame=7, fresh=True, battle="100", helper_ok=False)
        deploy = dict(skill, cause="deploy")
        self.assertFalse(review.guard_errors([skill, dict(deploy, frame=8), dict(deploy, battle="200")], []))
        for action in (deploy, skill, dict(deploy, frame=6)):
            self.assertEqual(review.guard_errors([skill, action], []), {"action_after_skill_on_old_frame": 1})
        self.assertFalse(review.guard_errors([skill], [deploy]))
        self.assertEqual(review.guard_errors([skill], [skill]), {"skill_cancel_exhausted": 1})

    def test_pacing_leaves_a_frame_for_board_refresh_even_if_skill_failed(self):
        a = dict(cause="skill", battle="100", frame=9, helper_ok=False)
        b = dict(a, frame=10)
        self.assertFalse(review.guard_errors([a, b], []))  # v2/v3 recordings
        self.assertEqual(review.guard_errors([a, b], [], skill_pacing=True),
                         {"skill_without_board_refresh": 1})
        self.assertFalse(review.guard_errors([a, dict(b, cause="deploy"), dict(b, frame=11),
                                              dict(b, battle="101", frame=12)], [], skill_pacing=True))

    def test_resume_pairs_require_first_confirmed_match_and_both_views(self):
        a = dict(battle="101", seq=2, resume={"status": "resumed"})
        summary = dict(aligned=True, skill_guard=True, actions=[
            dict(a, seq=1, resume={"status": "already_running"}), a, dict(a, seq=3)])
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            paused, running = [directory / f"ts_101-2-{phase}.jpg" for phase in ("paused", "running")]
            paused.touch()
            with self.assertRaises(ValueError):
                review.resume_pairs(directory, summary)
            running.touch()
            self.assertEqual(review.resume_pairs(directory, summary), [(a, paused, running)])
            for change in (dict(aligned=False), dict(skill_guard=False), dict(errors={"invalid": 1}),
                           dict(actions=[]), dict(actions=[a, dict(a, battle="102")])):
                with self.assertRaises(ValueError):
                    review.resume_pairs(directory, summary | change)
            for extra in ("other_101-2-paused.jpg", "ts_101-3-running.jpg", "ts_201-2-running.jpg", "bad.jpg"):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    (directory / extra).touch()
                    review.resume_pairs(directory, summary)
                (directory / extra).unlink()

    def test_pause_limit_needs_one_complete_sequence_inside_the_same_action(self):
        prefix = "[Px51][Tx48] "
        def event(n, exhausted=False, uid="device"):
            data = dict(taskchain="Roguelike", taskid=1, uuid=uid, first=["BattlePauseCancel"],
                        details=dict(task="BattlePauseCancel", action="ClickRect", exec_times=n, max_times=3))
            if exhausted:
                data["what"] = "ExceededLimit"
            return prefix + review.CALLBACK + ("SubTaskExtraInfo " if exhausted else "SubTaskCompleted ") + json.dumps(data)
        clicks = [event(1), event(2), event(3), event(3, True)]
        start, end = prefix + line(cause="skill"), prefix + line("returned", helper_ms=9698)
        def limits(rows):
            return review.parse(rows, "Sami")["pause_limits"]
        alert, = limits([start, *clicks, end])
        self.assertEqual((alert["clicks"], alert["helper_ms"], alert["helper_ok"]), (3, 9698, False))
        for bad in (clicks[1:], clicks[:-1], clicks[:1]+clicks[2:],
                    [*clicks[:3], event(3, True, "foreign")], [e.replace("Tx48", "Tx49") for e in clicks]):
            self.assertEqual(limits([start, *bad, end]), [])
        self.assertEqual(limits([start, end, *clicks]), [])
        self.assertEqual(limits([start, *clicks]), [])

    def test_cooling_match_requires_same_thread_slot_name_and_deployment_interval(self):
        prefix = "[2026-12-27 11:54:16.387][TRC][Px51][Tx48] "
        first = "[2026-12-27 11:54:12.962][INF][Px51][Tx48] " + line("returned", ok=True).split(" ", 1)[1]
        last = prefix + line(cause="deploy", seq=9).split(" ", 1)[1]
        start = prefix + "start matching cooling 4"
        match = prefix + "The best match is { name: 维什戴尔, matched: [ 0, 0, 60, 60 ] } 维什戴尔"
        stop = prefix + "stop matching cooling 4"
        def read(rows):
            entry = dict(unit="维什戴尔", battle="937", first_seq=1, next_seq=9, departure_verified=False)
            review.attach_cooling(rows, [entry])
            self.assertFalse(entry["departure_verified"])
            return entry.get("cooling_match")
        triplet = [start, match, stop]
        found = read([*triplet, first, start, *triplet, *triplet, last, *triplet])
        self.assertEqual(found, dict(count=2, first_line=7, first_after_return_ms=3425))
        for bad in (triplet[:2], triplet[1:], [start, match.replace("Tx48", "Tx12"), stop],
                    [start, match, stop.replace("cooling 4", "cooling 5")],
                    [start, match.replace("维什戴尔", "斑点"), stop], [start, match, match, stop],
                    [*triplet, prefix + "AS_TACTIC {"], [*triplet, last.replace("937", "938")]):
            self.assertIsNone(read([first, *bad, last]))
        self.assertIsNone(read([first, *triplet, last.replace("Px51", "Px99")]))

    def test_ew_redeployment_is_not_a_retreat_or_death_label(self):
        first = dict(battle="1", stage="还之彼身", seq=1, cause="deploy", unit="维什戴尔",
                     helper_ok=True, x=2, y=4)
        again = dict(first, seq=3)
        retreat = dict(first, seq=2, cause="script_retreat", identity_matches=True)
        for middle, expected in [([], "no_retreat_recorded"), ([retreat], "matching_retreat_call"),
                                 ([dict(retreat, unit="斑点")], "no_retreat_recorded"),
                                 ([dict(retreat, x=3)], "unverified_retreat"),
                                 ([dict(retreat, identity_matches=False)], "unverified_retreat"),
                                 ([dict(retreat, helper_ok=False)], "unverified_retreat")]:
            result, = review.redeployments([first, *middle, again])
            self.assertEqual(result["status"], expected)
            self.assertFalse(result["departure_verified"])
        for second in (dict(again, battle="2"), dict(again, helper_ok=False)):
            self.assertFalse(review.redeployments([first, retreat, second]))

    def test_return_is_not_visual_proof(self):
        result = review.parse([line(), line("returned")], "Sami")
        self.assertEqual(result["errors"], {})
        self.assertEqual(result["capture_to_helper_ms"]["p95"], 1.5)
        self.assertFalse(result["actions"][0]["helper_ok"])
        self.assertNotIn("outcome", result["actions"][0])

    def test_wrong_frame_theme_or_sequence_rejected(self):
        for mismatch in (dict(theme="BlackFlow"), dict(battle="938"), dict(frame=14), dict(seq=2)):
            with self.subTest(mismatch=mismatch):
                self.assertTrue(review.parse([line(), line("returned", **mismatch)], "Sami")["errors"])

    def test_duplicate_or_missing_return(self):
        self.assertEqual(review.parse([line()], "Sami")["errors"], {"missing_return": 1})
        self.assertTrue(review.parse([line(), line(), line("returned")], "Sami")["errors"])
        self.assertTrue(review.parse([line(), line("returned"), line("returned")], "Sami")["errors"])

    def test_bad_input_never_yields_good_timing(self):
        rows = ["AS_TACTIC {", line(fresh=False), line("returned", dispatch_us=-1)]
        result = review.parse(rows, "Sami")
        self.assertEqual(result["reused_frames"], 1)
        self.assertEqual(result["errors"]["invalid"], 2)
        self.assertIsNone(result["capture_to_helper_ms"]["p50"])

    def test_only_aligned_settlement_can_be_shown_and_never_trains(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            write_json(folder / native.PIN, dict(theme="Sami", run=folder.name, version=native.VERSION, sha256="a"))
            write_json(folder / "maa/native.json", dict(version=native.VERSION, sha256="a"))
            write_json(folder / "params.json", {"difficulty": 10})
            path = folder / "maa/debug/asst.log"
            path.parent.mkdir()
            stage = dict(msg=20003, taskchain="Roguelike", what="StageInfo", details=dict(name="乐理之灾"))
            settlement = dict(stage, what="RoguelikeSettlement", details=dict(difficulty=10, game_pass=True))
            path.write_text("Assistant::append_callback | SubTaskExtraInfo " + json.dumps(stage) + "\n"
                            + line() + "\n" + line("returned"), encoding="utf8")
            events = folder / "events.ndjson"
            data = "\n".join(map(json.dumps, [stage, dict(stage, what="RoguelikeCombatEnd"),
                dict(stage, msg=20002, details={"task": "MissionCompletedFlag"}), settlement]))
            events.write_text(data)
            saved = review.report(folder, "Sami")
            self.assertTrue(saved["game_pass"])
            self.assertFalse(saved["training_eligible"])
            self.assertEqual(saved["battles"][0]["outcome"], "win")
            original = path.read_text(encoding="utf8")
            path.write_text(original.replace('"seq": 1', '"seq": 2'), encoding="utf8")
            incomplete = review.report(folder, "Sami")
            self.assertFalse(incomplete["aligned"])
            self.assertEqual(incomplete["errors"]["sequence_gap"], 1)
            path.write_text(original, encoding="utf8")
            events.write_text(data + "\n" + json.dumps(settlement))
            self.assertIsNone(review.report(folder, "Sami")["game_pass"])
            events.write_text(data)
            write_json(folder / "params.json", {"difficulty": 11})
            self.assertIsNone(review.report(folder, "Sami")["game_pass"])
            with self.assertRaises(ValueError):
                review.report(folder, "BlackFlow")


if __name__ == "__main__":
    unittest.main()
