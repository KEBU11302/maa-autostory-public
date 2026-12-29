"""Read-only interpretation of native observation records. Never label a click as a verified outcome."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import math
import re

from .common import read_json, write_json
from .rogue_evidence import key, summarize
from .tactics_native import GUARD_VERSION, LEGACY_VERSION, RELIEF_VERSION, PACE_VERSION, PIN, VERSION

MARKER = "AS_TACTIC "
THREAD = re.compile(r"\[Px\d+\]\[Tx\d+\]")
NATIVE_LINE = re.compile(r"^\[([\d .:-]+)\]\[(?:INF|TRC)\](\[Px\d+\]\[Tx\d+\]) (.*)$")
CALLBACK = "Assistant::append_callback | "
# (clicks, minimum reads, maximum reads). A tap always leaves one read for verification.
RESUME_STATES = {"already_running": (0, 1, 6), "resumed": (1, 3, 6), "input_uncertain": (1, 2, 5),
                 "resume_unverified": (1, 6, 6), "scene_unverified": (0, 6, 6)}


def pause_trace(line, traces):
    """Accept a consecutive cancel sequence and its matching limit on one native thread."""
    head, _, payload = line.partition(CALLBACK)
    origin = THREAD.search(head)
    if not origin or origin[0] not in traces:
        return
    kind, _, raw = payload.partition(" ")
    if kind not in ("SubTaskCompleted", "SubTaskExtraInfo"):
        return
    trace = traces[origin[0]]
    try:
        event = json.loads(raw)
        info = event["details"]
        n, limit = info["exec_times"], info["max_times"]
        if (event["taskchain"] != "Roguelike" or event["first"] != ["BattlePauseCancel"]
                or info["task"] != "BattlePauseCancel" or type(n) is not int or type(limit) is not int
                or not 1 <= n <= limit or not event["uuid"] or type(event["taskid"]) is not int):
            return
        identity = event["uuid"], event["taskid"], limit
        if kind == "SubTaskCompleted" and info.get("action") == "ClickRect":
            if n == 1:
                trace["identity"], trace["count"] = identity, 0
            if identity == trace.get("identity") and n == trace.get("count", 0) + 1:
                trace["count"] = n
            else:
                trace.pop("identity", None)
        elif (kind == "SubTaskExtraInfo" and event.get("what") == "ExceededLimit"
              and identity == trace.get("identity") and n == limit == trace.get("count")):
            trace["exhausted"] = n
    except (TypeError, KeyError, ValueError, RecursionError):
        return


def redeployments(actions, unit="维什戴尔"):
    """Correlate EW calls within one battle. Absence of a call cannot prove a death."""
    histories, result = {}, []
    for action in actions:
        if action.get("unit") != unit:
            continue
        bid, cause = action["battle"], action["cause"]
        previous, retreats = histories.get(bid, (None, []))
        if cause in ("script_retreat", "timed_retreat", "timeout_retreat") and previous:
            retreats.append(action)
        elif cause in ("deploy", "fallback_deploy") and action.get("helper_ok") is True:
            if previous:
                status = "no_retreat_recorded"
                if retreats:
                    status = "unverified_retreat"
                    if len(retreats) == 1:
                        r = retreats[0]
                        if (r.get("helper_ok") is True and r.get("identity_matches") is True
                                and all(type(r.get(k)) is int and 0 <= r[k] == previous.get(k)
                                        for k in ("x", "y"))):
                            status = "matching_retreat_call"
                result.append(dict(battle=bid, stage=action["stage"], unit=unit,
                                   first_seq=previous["seq"], next_seq=action["seq"], status=status,
                                   retreat_seqs=[r["seq"] for r in retreats],
                                   departure_verified=False))
            histories[bid] = action, []
    return result


def attach_cooling(lines, repeats):
    """Native recognition only. Do not infer death, retreat or actual time of departure."""
    starts = {(item["battle"], item["first_seq"]): item for item in repeats}
    active = {}
    for number, line in enumerate(lines, 1):
        if not active and MARKER not in line:
            continue
        match = NATIVE_LINE.match(line)
        if not match:
            continue
        stamp, owner, message = match.groups()
        trace = active.get(owner)
        if message.startswith(MARKER):
            # The file can still be growing during offline inspection of a live run.
            try:
                event = json.loads(message[len(MARKER):])
                if not isinstance(event, dict) or type(event.get("seq")) is not int or not isinstance(
                        event.get("battle"), str):
                    return
            except (ValueError, RecursionError):
                return
            key = event["battle"], event["seq"]
            if event.get("event") == "returned" and key in starts and event.get("ok") is True:
                active[owner] = dict(item=starts[key], start=stamp, count=0)
            elif trace:
                item = trace["item"]
                trace.pop("slot", None)
                if event["battle"] != item["battle"]:
                    active.pop(owner)
                elif event.get("event") == "proposal" and event["seq"] == item["next_seq"]:
                    active.pop(owner)
                    if trace["count"]:
                        item["cooling_match"] = dict(count=trace["count"], first_line=trace["line"],
                                                     first_after_return_ms=trace["delay"])
            continue
        if not trace:
            continue
        # MAA may retry the same card against its full avatar cache. Accept only
        # the final start/name/stop triplet for the same slot and native thread.
        if start := re.fullmatch(r"start matching cooling (\d+)", message):
            trace["slot"] = start[1]
            trace.pop("name", None)
        elif "slot" in trace:
            unit = trace["item"]["unit"]
            if ("name" not in trace and message.startswith("The best match is { name: " + unit + ", matched: ")
                    and message.endswith(" } " + unit)):
                trace["name"] = number, stamp
                continue
            if message == "stop matching cooling " + trace["slot"] and "name" in trace:
                if not trace["count"]:
                    line_no, when = trace["name"]
                    try:
                        delay = datetime.fromisoformat(when) - datetime.fromisoformat(trace["start"])
                    except (ValueError, TypeError):
                        active.pop(owner)
                        continue
                    if delay.total_seconds() < 0:
                        active.pop(owner)
                        continue
                    trace.update(line=line_no, delay=round(delay.total_seconds() * 1000))
                trace["count"] += 1
            trace.pop("slot")


def parse(lines, theme):
    pending, actions, samples = {}, [], []
    traces, limits = {}, []
    owners = {}
    errors = Counter()
    seen = set()
    for line in lines:
        if MARKER not in line:
            if traces and "BattlePauseCancel" in line and CALLBACK in line:
                pause_trace(line, traces)
            continue
        try:
            head, _, payload = line.partition(MARKER)
            origin = THREAD.search(head)
            entry = json.loads(payload)
            if (not isinstance(entry, dict) or entry.get("theme") != theme or entry.get("schema") != 1
                    or not isinstance(entry.get("stage"), str) or not entry["stage"]
                    or not isinstance(entry.get("battle"), str) or not re.fullmatch(r"\d{1,24}", entry["battle"])
                    or type(entry.get("seq")) is not int or entry["seq"] <= 0
                    or type(entry.get("frame")) is not int or entry["frame"] <= 0):
                raise ValueError
            token = entry["battle"], entry["seq"]
            if entry.get("event") == "proposal":
                if token in seen:
                    errors["duplicate"] += 1
                    pending.pop(token, None)
                    continue
                seen.add(token)
                if (entry.get("mode") != "observe" or type(entry.get("fresh")) is not bool
                        or not all(isinstance(entry.get(k), str) for k in ("cause", "reason", "advice", "unit"))):
                    raise ValueError
                pending[token] = entry
                owners[token] = origin[0] if origin else None
                if origin:
                    traces[origin[0]] = {"token": token}
                actions.append(entry)
            elif entry.get("event") == "returned":
                row = pending.pop(token, None)
                if (not row or entry["stage"] != row["stage"] or entry["frame"] != row["frame"]
                        or owners.pop(token) != (origin[0] if origin else None)
                        or type(entry.get("ok")) is not bool
                        or any(type(entry.get(k)) is not int or entry[k] < 0 for k in ("dispatch_us", "helper_ms"))):
                    raise ValueError
                row.update(helper_ok=entry["ok"], dispatch_us=entry["dispatch_us"], helper_ms=entry["helper_ms"])
                trace = traces.pop(origin[0], {}) if origin else {}
                if trace.get("token") == token and trace.get("exhausted"):
                    limits.append(dict(battle=row["battle"], seq=row["seq"], stage=row["stage"],
                                       unit=row["unit"], cause=row["cause"], clicks=trace["exhausted"],
                                       helper_ms=row["helper_ms"], helper_ok=row["helper_ok"]))
            elif entry.get("event") == "skill_resume":
                row = pending.get(token)
                status, clicks, reads = entry["status"], entry["clicks"], entry["reads"]
                if (not row or row["cause"] != "skill" or "resume" in row
                        or row["stage"] != entry["stage"] or row["frame"] != entry["frame"]
                        or not origin or owners[token] != origin[0]
                        or type(reads) is not int or not 0 <= reads <= 6
                        or type(clicks) is not int or clicks not in (0, 1)
                        or traces.get(origin[0], {}).get("token") != token):
                    raise ValueError
                if status == "stopped":
                    if clicks and reads < 2:
                        raise ValueError
                else:
                    count, low, high = RESUME_STATES[status]
                    if clicks != count or not low <= reads <= high:
                        raise ValueError
                row["resume"] = dict(status=status, reads=reads, clicks=clicks)
            elif entry.get("event") == "sample":
                if (entry["battle"], entry["sample_seq"]) not in seen:
                    raise ValueError
                samples.append(entry)
            else:
                raise ValueError
        except (TypeError, KeyError, ValueError, RecursionError):
            errors["invalid"] += 1
    if pending:
        errors["missing_return"] = len(pending)
    times = sorted(a["dispatch_us"] for a in actions if "dispatch_us" in a)

    def percentile(p):
        return round(times[math.ceil(p * len(times)) - 1] / 1000, 3) if times else None

    return dict(actions=actions, samples=samples, errors=dict(errors), pause_limits=limits if not errors else [],
                resume_results=dict(Counter(a["resume"]["status"] for a in actions
                                            if "resume" in a and "helper_ok" in a)) if not errors else {},
                reasons=dict(Counter(a["reason"] for a in actions)),
                reused_frames=sum(not a["fresh"] for a in actions),
                capture_to_helper_ms={"p50": percentile(.5), "p95": percentile(.95), "count": len(times)})


def guard_errors(actions, pause_limits, *, skill_pacing=False):
    """Check the frame sequence independently of the native 'fresh' flag."""
    faults = Counter()
    last_skill = {}
    for row in actions:
        battle = row["battle"]
        if row["frame"] <= last_skill.get(battle, 0):
            faults["action_after_skill_on_old_frame"] += 1
        if row["cause"] == "skill":
            if skill_pacing and last_skill.get(battle) == row["frame"] - 1:
                faults["skill_without_board_refresh"] += 1
            last_skill[battle] = row["frame"]
    if any(r["cause"] == "skill" for r in pause_limits):
        faults["skill_cancel_exhausted"] += 1
    return dict(faults)


def resume_pairs(directory, summary):
    """Only the first confirmed skill resume per battle is retained by the core."""
    if not summary.get("aligned") or not summary.get("skill_guard") or summary.get("errors"):
        raise ValueError("缺少可对齐的新版战斗记录")
    expected = {}
    for row in summary["actions"]:
        if row.get("resume", {}).get("status") == "resumed":
            expected.setdefault(row["battle"], row)
    if not expected:
        raise ValueError("本局没有已确认的技能恢复样本")
    images = {}
    for file in directory.glob("*.jpg"):
        match = re.fullmatch(r".+_(\d{1,24})-([1-9]\d*)-(paused|running)\.jpg", file.name)
        if not match or not file.is_file() or file.is_symlink():
            raise ValueError(f"恢复画面文件无效 {file.name}")
        battle, seq, phase = match.groups()
        if str(expected.get(battle, {}).get("seq")) != seq or (battle, phase) in images:
            raise ValueError(f"恢复画面与操作不匹配或重复 {file.name}")
        images[battle, phase] = file
    if len(images) != 2 * len(expected):
        raise ValueError("缺少成对的暂停与运行画面")
    return [(row, images[battle, "paused"], images[battle, "running"])
            for battle, row in expected.items()]


def relief_actions(actions, theme, version):
    """Check actual calls against the scope of the native deployment override."""
    deployments, overrides = {}, []
    for a in actions:
        prior = deployments.setdefault(a["battle"], [])
        if type(a.get("relief", False)) is not bool:
            raise ValueError("补位标志无效")
        if a.get("relief"):
            if (version not in (RELIEF_VERSION, PACE_VERSION, VERSION) or theme != "Sami" or a["stage"] != "饥渴祭坛"
                    or a["cause"] != "deploy" or (a["unit"], a.get("x"), a.get("y")) != ("斑点", 8, 4)
                    or prior != [("芬", 9, 4, True), ("维什戴尔", 7, 1, True)]
                    or not all(a.get(k) is True for k in ("fresh", "cost_valid", "kills_valid"))
                    or not all(type(a.get(k)) is int for k in ("checked_frame", "kills", "cost", "available"))
                    or not 0 < a["checked_frame"] == a["frame"] - 1 or a.get("total") != 34
                    or not 0 <= a["kills"] <= 3 or not 15 <= a["cost"] <= 99 or a["available"] < 2):
                raise ValueError("补位记录与策略不符")
            overrides.append(dict(battle=a["battle"], seq=a["seq"], checked_frame=a["checked_frame"],
                                  frame=a["frame"], unit=a["unit"], original="香草", helper_ok=a.get("helper_ok"),
                                  deployment_verified=False))
        if a["cause"] != "skill":
            prior.append((a["unit"], a.get("x"), a.get("y"), a["cause"] == "deploy" and a.get("helper_ok") is True))
    return overrides


def opening_actions(actions, theme, version):
    overrides = []
    seen = set()
    for a in actions:
        if type(a.get("opening_guard", False)) is not bool:
            raise ValueError("首部署标志无效")
        if a.get("opening_guard"):
            if (version != VERSION or theme != "Sami" or a["stage"] != "还之彼身"
                    or a["battle"] in seen or a["seq"] != 1 or a.get("relief") or a["cause"] != "deploy"
                    or (a["unit"], a.get("x"), a.get("y")) != ("斑点", 3, 5)
                    or not all(a.get(k) is True for k in ("fresh", "cost_valid", "kills_valid"))
                    or not all(type(a.get(k)) is int for k in ("checked_frame", "kills", "cost", "available"))
                    or not 0 < a["checked_frame"] == a["frame"] - 1 or a.get("total") != 18
                    or a["kills"] != 0 or not 15 <= a["cost"] <= 99 or a["available"] < 1):
                raise ValueError("开场挡人条件与策略不符")
            overrides.append(dict(battle=a["battle"], seq=a["seq"], checked_frame=a["checked_frame"],
                                  frame=a["frame"], unit=a["unit"], original="等待维什戴尔费用",
                                  helper_ok=a.get("helper_ok"), deployment_verified=False))
        seen.add(a["battle"])
    return overrides


def opening_feedback(calls, battles, actions, telemetry):
    """Describe subsequent EW activity, never grant credit for a win to the intervention."""
    if [b["name"] for b in battles] != [o["name"] for o in telemetry]:
        return []
    info = {b["id"]: (b, t["opening_trace"]) for b, t in zip(battles, telemetry)}
    results = []
    for call in calls:
        battle, trace = info[call["battle"]]
        later = [a for a in actions if a["battle"] == call["battle"] and a["seq"] > call["seq"]
                 and a["unit"] == "维什戴尔"]
        deploy = next((a for a in later if a["cause"] == "deploy" and a.get("helper_ok") is True
                       and (a.get("x"), a.get("y")) == (4, 4)), None)
        skill = bool(deploy and any(a["seq"] > deploy["seq"] and a["cause"] == "skill"
                                    and (a.get("x"), a.get("y")) == (4, 4) for a in later))
        results.append(dict(call, result=battle["outcome"], core_deploy_seq=deploy["seq"] if deploy else None,
                            core_skill_called=skill, core_trace=trace, causal_claim=False))
    return results


def report(folder, theme):
    pin = read_json(folder / PIN)
    loaded = read_json(folder / "maa/native.json")
    if (pin["run"] != folder.name or pin["theme"] != theme
            or pin["version"] not in (LEGACY_VERSION, GUARD_VERSION, RELIEF_VERSION, PACE_VERSION, VERSION)
            or loaded["version"] != pin["version"] or loaded["sha256"] != pin["sha256"]):
        raise ValueError("观察记录归属不符")
    events = [json.loads(line) for line in (folder / "events.ndjson").read_text(
        encoding="utf8").splitlines() if line.strip()]
    telemetry = []
    with (folder / "maa/debug/asst.log").open(encoding="utf-8", errors="replace") as f:
        stats = parse(f, theme)
        f.seek(0)
        lines = f
        if theme == "Sami" and pin["version"] == VERSION:
            from . import sami_learning
            lines = sami_learning.observe(f, telemetry)
        result = summarize(events, lines, {})
    battles = result["battles"]
    paced = pin["version"] in (PACE_VERSION, VERSION)
    if pin["version"] in (GUARD_VERSION, RELIEF_VERSION) or paced:
        stats["errors"].update(guard_errors(
            stats["actions"], stats["pause_limits"], skill_pacing=paced))
    opening = []
    try:
        opening = opening_actions(stats["actions"], theme, pin["version"])
    except ValueError:
        stats["errors"]["bad_opening"] = 1
    relief = []
    try:
        relief = relief_actions(stats["actions"], theme, pin["version"])
    except ValueError:
        stats["errors"]["bad_relief"] = 1
    observed, sequence = {}, Counter()
    for row in stats["actions"]:
        if observed.setdefault(row["battle"], row["stage"]) != row["stage"]:
            stats["errors"]["mixed_stage"] = 1
        sequence[row["battle"]] += 1
        if row["seq"] != sequence[row["battle"]]:
            stats["errors"]["sequence_gap"] = 1
    aligned = bool(observed and not stats["errors"] and result["aligned"] and not result["conflicting_flags"]
                   and list(observed.values()) == [b["name"] for b in battles])
    settlement = result.get("settlement") or {}
    game_pass = None
    difficulty = read_json(folder / "params.json", {}).get("difficulty")
    if (aligned and sum(key(e) == "RoguelikeSettlement" for e in events) == 1
            and type(settlement.get("game_pass")) is bool and type(settlement.get("difficulty")) is int
            and settlement["difficulty"] >= 0 and type(difficulty) is int
            and difficulty in (-1, settlement["difficulty"])
            and not (folder / "manual_result.json").exists()):
        game_pass = settlement["game_pass"]
    repeats = redeployments(stats["actions"]) if aligned else []
    if repeats:
        with (folder / "maa/debug/asst.log").open(encoding="utf-8", errors="replace") as f:
            attach_cooling(f, repeats)
    battle_rows = [dict(id=bid, name=b["name"], outcome=b["outcome"] if b["ended"] else "unknown")
                   for bid, b in zip(observed, battles)] if aligned else []
    feedback = opening_feedback(opening, battle_rows, stats["actions"], telemetry) if aligned and opening else []
    return dict(run=folder.name, theme=theme, engine=pin["sha256"], mode="observe", aligned=aligned,
                skill_guard=pin["version"] in (GUARD_VERSION, RELIEF_VERSION) or paced,
                finish_guard=pin["version"] == RELIEF_VERSION or paced,
                skill_pacing=paced, relief_calls=relief if aligned else [], opening_calls=opening if aligned else [],
                game_pass=game_pass, training_eligible=False,
                redeployments=repeats, opening_feedback=feedback, battles=battle_rows, **stats)


def save(folder, theme):
    # Diagnostics are optional. Failure must not overwrite settlement or prevent cleanup.
    try:
        write_json(folder / "tactics-report.json", report(folder, theme))
    except Exception as exc:
        print("战术观察记录不完整，已跳过", exc, flush=True)
