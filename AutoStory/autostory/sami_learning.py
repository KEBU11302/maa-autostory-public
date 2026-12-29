"""Bounded Sami experiments. No device access and no changes to game results."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
import re

from .common import read_json
from .rogue_evidence import GENERIC, RANK, REMOVED

CALLBACK = "Assistant::append_callback | "
THREAD = re.compile(r"\[Px\d+\]\[Tx\d+\]")
DIFFICULTY = re.compile(r"Detected difficulty text: (\d+)\s*$")
KILLS = re.compile(r"Kills: (\d+) / (\d+)\s*$")
READY = re.compile(r"\] Skill (.+?) is ready\s*$")
COOLING = re.compile(r"\] start matching cooling (\d+)\s*$")
WAIT = re.compile(r"best deploy is (.+?) with rank (\d+) but now waiting for cost\.\s*$")


class _Opener:
    """Measure when the first scripted deployment is next seen cooling, on one thread."""

    def __init__(self, name, record):
        self.name = name
        self.record = record
        self.trace = record["opening_trace"] = dict(unit=name)
        self.start = self.slot = self.matched = self.previous = None
        self.reading = self.hit = False
        self.generic = False
        self.done = False
        self.waits = Counter()

    def take(self, line):
        if self.done:
            return
        if "best deploy is" in line and self.start is None:
            if (match := WAIT.search(line)) and match[1] == self.name:
                self.waits[match[2]] += 1
                return
            if (match := RANK.search(line)) and match[1] != self.name:
                self.trace.setdefault("prior_rank", int(match[2]))
                return
        if "best deploy is" in line and (match := RANK.search(line)) and match[1] == self.name:
            if self.start is not None:
                self.trace["repeat"] = True
                self.done = True
                return
            try:
                self.start = datetime.fromisoformat(line[1:24])
            except ValueError:
                self.done = True
                return
            self.trace.update(rank=int(match[2]), waits=self.waits[match[2]],
                              first_order=not self.generic and not self.record["ranked"],
                              retreat_calls=0, skill_calls=0)
            return
        if "best oper is" in line:
            self.generic = True
            if (match := GENERIC.search(line)) and match[1] == self.name:
                self.done = True
            return
        if self.start is None:
            return
        if "remove deploy failed oper" in line and (match := REMOVED.search(line)) and match[1].strip() == self.name:
            self.trace["removed"] = True
            self.done = True
        elif "BattleHelper::retreat_oper | enter" in line:
            self.trace["retreat_calls"] += 1
        elif "BattleHelper::update_deployment | enter" in line:
            if self.reading:
                self.previous = None
            self.reading, self.hit, self.slot = True, False, None
        elif self.reading:
            if "BattleHelper::update_deployment | leave" in line:
                self.reading = False
                if self.hit is False:
                    self.previous = None
                    return
                self.trace.setdefault("first_match_ms", self.hit)
                if self.previous is not None and 0 < self.hit - self.previous <= 1000:
                    self.trace["cooling_ms"] = self.previous
                    self.trace["confirmed_ms"] = self.hit
                    self.done = True
                self.previous = self.hit
            elif "start matching cooling" in line and (match := COOLING.search(line)):
                self.slot, self.matched = match[1], None
            elif self.slot is not None:
                if (self.matched is None and f"] The best match is {{ name: {self.name}, matched: " in line
                        and line.rstrip().endswith(" } " + self.name)):
                    try:
                        self.matched = round((datetime.fromisoformat(line[1:24]) - self.start).total_seconds() * 1000)
                    except ValueError:
                        self.slot = None
                    return
                if (line.rstrip().endswith("] stop matching cooling " + self.slot)
                        and self.matched is not None and self.matched > 0):
                    self.hit = self.matched
                self.slot = None


def _finished_without_settlement(folder, plan, row):
    """Check a single closed worker, not an abandoned, paused or resumable run."""
    if row.get("settled") is not False or row.get("game_pass") is not None or row["parent"]:
        return False
    try:
        if (read_json(folder / "terminal.json", {}).get("event") != "MissionFailedFlag2"
                or read_json(folder / "maa/native.json", {}).get("sha256") != plan["engine"]
                or (folder / "manual_result.json").exists()):
            return False
        old = read_json(folder / "rogue_plan.json")
        if (old["run"] != row["run"] or old["profile"] != plan["profile"]
                or old["engine"] != plan["engine"] or old["revision"] != plan["revision"]
                or old["difficulty"] != plan["difficulty"] or old["theme"] != "Sami"
                or old["selected"] != row["selected"] or old.get("reference_engine")):
            return False
        with (folder / "maa/debug/asst.log").open(encoding="utf8", errors="replace") as log:
            return _closed_log(log, plan["difficulty"], row["battles"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _closed_log(lines, difficulty, battles):
    """Match OCR, task, battle flags and exit in order. Never infer a final battle loss."""
    route, seen, owner, level = [], [], None, None
    for line in lines:
        if CALLBACK not in line and "Detected difficulty text:" not in line:
            continue
        thread = THREAD.search(line)
        if not thread:
            return False
        if match := DIFFICULTY.search(line):
            if route != ["start", "begin"] or thread[0] != owner[0] or int(match[1]) != difficulty:
                return False
            level = int(match[1])
            continue
        label, _, payload = line.partition(CALLBACK)[2].partition(" ")
        if label not in ("TaskChainStart", "SubTaskCompleted", "SubTaskExtraInfo",
                         "TaskChainCompleted", "TaskChainError", "TaskChainStopped"):
            continue
        event = json.loads(payload)
        if event.get("taskchain") != "Roguelike":
            continue
        identity = (thread[0], event.get("taskid"), event.get("uuid"))
        if label == "TaskChainStart":
            if owner or type(identity[1]) is not int or identity[1] < 1 or not identity[2]:
                return False
            owner = identity
            route.append("start")
            continue
        if identity != owner or route[-1] == "closed" or label in ("TaskChainError", "TaskChainStopped"):
            return False
        if label == "TaskChainCompleted":
            route.append("closed")
            continue
        details = event.get("details") or {}
        key = event.get("what") if label == "SubTaskExtraInfo" else details.get("task", "").split("@")[-1]
        if key in ("Abandon", "AbandonConfirm", "ExitThenAbandon", "GamePass", "RoguelikeSettlement",
                   "StageInfoError"):
            return False
        if key in ("StageInfo", "RoguelikeCombatEnd", "MissionCompletedFlag", "MissionFailedFlag"):
            if route != ["start", "begin", "startexplore"]:
                return False
        if key in ("Begin", "StartExplore", "MissionFailedFlag2", "ClickToStartPointAfterFailed"):
            if event.get("first") != ["Sami@Roguelike@Begin"]:
                return False
            route.append(key.lower())
        elif key == "StageInfo":
            if seen and seen[-1][1] is None:
                return False
            seen.append([details["name"], None])
        elif key == "RoguelikeCombatEnd":
            if not seen or seen[-1][1] is not None:
                return False
            seen[-1][1] = "unknown"
        elif key in ("MissionCompletedFlag", "MissionFailedFlag"):
            if not seen or seen[-1][1] != "unknown":
                return False
            seen[-1][1] = "win" if key == "MissionCompletedFlag" else "loss"
    return (level == difficulty and bool(seen) and seen[-1][1] in ("loss", "unknown")
            and route == ["start", "begin", "startexplore", "missionfailedflag2",
                          "clicktostartpointafterfailed", "closed"]
            and seen == [[b["name"], b.get("result")] for b in battles])


def _battles(base, segment):
    """Reconstruct missing telemetry in memory for pre-upgrade reports only."""
    battles = segment["battles"]
    if base is None or not battles or all(isinstance(battle.get("observations"), dict)
                                          and "opening_trace" in battle["observations"] for battle in battles):
        return battles
    records = []
    try:
        with (base / segment["run"] / "maa/debug/asst.log").open(encoding="utf8", errors="replace") as log:
            for _ in observe(log, records, segment.get("opener", "维什戴尔")):
                pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return battles
    if [o["name"] for o in records] != [b["name"] for b in battles]:
        return battles
    return [dict(battle, observations=record) for battle, record in zip(battles, records)]


def _confirmed_cooling(trace):
    start, end = trace.get("cooling_ms"), trace.get("confirmed_ms")
    return (type(start) is int and type(end) is int and 0 < start < end <= start + 1000
            and not trace.get("removed") and not trace.get("repeat"))


def _early_cooling(trace):
    return (_confirmed_cooling(trace) and trace["cooling_ms"] <= 10000
            and type(trace.get("retreat_calls")) is int and trace["retreat_calls"] == 0)


def _first_and_cooling(battle, opener):
    obs = battle.get("observations")
    if not isinstance(obs, dict) or obs.get("name") != battle["name"]:
        return False
    trace = obs.get("opening_trace")
    return (isinstance(trace, dict) and trace.get("unit") == opener
            and trace.get("first_order") is True and _early_cooling(trace))


def review(base, episodes, plan, candidates, lower):
    """Separate observed outcomes from evidence about a particular deployment."""
    stages = defaultdict(Counter)
    variants = defaultdict(lambda: defaultdict(Counter))
    totals, lower_totals = defaultdict(set), defaultdict(set)
    local = recovered = reference = 0
    for root, group, terminal in episodes:
        adjacent = root["profile"] == lower
        if any(r.get("aligned") is not True or r.get("opener") != plan["opener"] for r in group):
            continue
        if terminal:
            if (type(terminal.get("actual_difficulty")) is not int
                    or terminal["actual_difficulty"] != plan["difficulty"] - int(adjacent)
                    or type(terminal.get("game_pass")) is not bool):
                continue
        elif (adjacent or len(group) != 1
              or not _finished_without_settlement(base / root["run"], plan, root)):
            continue
        normal = defaultdict(list)
        for segment in group:
            for battle in _battles(base, segment):
                name, result = battle["name"], battle.get("result")
                obs = battle.get("observations")
                if not isinstance(obs, dict) or obs.get("name") != name:
                    obs = {}
                total = obs.get("enemy_total")
                if type(total) is not int or total <= 0:
                    total = None
                node = battle.get("node") or "unknown"
                if not adjacent and result in ("win", "loss", "unknown"):
                    variants[name][f"{node}/{total or '?'}"][result] += 1
                if battle.get("node") == "normal":
                    normal[name].append(battle)
                    if total:
                        (lower_totals if adjacent else totals)[name].add(total)
                if not adjacent and name in root["selected"]:
                    stages[name]["tried"] += 1
                if result not in ("win", "loss"):
                    if not adjacent:
                        stages[name]["unresolved"] += 1
                    continue
                if adjacent:
                    reference += 1
                    stages[name]["lower_" + result] += 1
                else:
                    local += 1
                    recovered += int(not terminal)
                    stages[name][result] += 1
                    if not terminal:
                        stages[name]["recovered"] += 1
                    if obs:
                        trace = obs.get("opening_trace")
                        if isinstance(trace, dict) and trace.get("unit") == plan["opener"]:
                            if _confirmed_cooling(trace):
                                stages[name]["opener_cooling"] += 1
                                if _early_cooling(trace):
                                    stages[name]["early_cooling_" + result] += 1
                            if trace.get("removed") is True:
                                stages[name]["opener_removals"] += 1
                        for field in ("ranked", "skills"):
                            values = obs.get(field)
                            count = values.get(plan["opener"], 0) if isinstance(values, dict) else None
                            if type(count) is int and count > 0:
                                stages[name]["opener_" + field] += count
                                if field == "ranked" and count > 1:
                                    stages[name]["opener_repeat_battles"] += 1
        # One vote per independent exploration. Repeated maps with mixed or
        # ambiguous evidence are visible in the review but do not drive a trial.
        for name, rows in normal.items():
            if name not in candidates:
                continue
            variant = "priority" if name in root["selected"] else "official"
            outcome = rows[0]["outcome"]
            if outcome not in ("win", "loss") or not all(
                    b["eligible"] and b["variant"] == variant and b["outcome"] == b.get("result") == outcome
                    and b.get("source") in ("fixed", "handoff") for b in rows):
                continue
            prefix = ("lower_" if adjacent else "") + ("verified_" if variant == "official" else "priority_")
            stages[name][prefix + outcome] += 1
            if variant == "official" and all(_first_and_cooling(b, plan["opener"]) for b in rows):
                stages[name][("lower_" if adjacent else "") + "first_cooling_" + outcome] += 1

    # Both selection paths write one stage-wide overlay. A conflict must
    # also veto a normal four-sample decision made before this review.
    mixed = sorted(name for name, values in totals.items() if len(values) > 1)
    blocked, incompatible = {}, []
    for name in sorted(candidates):
        row = stages.get(name, Counter())
        if name in mixed:
            blocked[name] = "同难度普通节点敌人总数不同，保留原顺序"
        elif (row["first_cooling_loss"] >= 2 and row["first_cooling_loss"] > row["first_cooling_win"]
              and row["priority_win"] <= row["priority_loss"]):
            blocked[name] = "核心已首发且早期冷却的多局记录中败多胜少，暂停提前部署"
        # A different lower-level layout must not trigger a transfer, or
        # veto sufficient independent evidence from this difficulty.
        if (row["verified_loss"] and (row["lower_verified_loss"] or row["lower_priority_win"])
                and (lower_totals[name] != totals[name] or len(lower_totals[name]) > 1)):
            incompatible.append(name)

    has_selection = any(name not in blocked for name in plan["selected"])
    options = []
    for name in candidates:
        row = stages.get(name, Counter())
        wins, losses = row["verified_win"], row["verified_loss"]
        if (name in blocked or has_selection or row["tried"] or losses <= wins or not losses
                or any(plan["records"].get(name, {}).get(k) for k in ("wins", "failed", "pending"))):
            continue
        # Never import lower-level wins into the current win rate.
        if losses >= 2:
            reason = "同难度多局失利"
        elif name in incompatible:
            continue
        elif row["lower_priority_win"] >= 2 and not row["lower_priority_loss"]:
            reason = "当前难度失利，低一级优先部署核心已验证两胜且无败绩"
        elif (row["lower_verified_loss"] - row["lower_first_cooling_loss"] > row["lower_verified_win"]
              and not row["lower_priority_loss"]):
            reason = "当前难度失利，低一级同关也有独立失败记录"
        else:
            continue
        options.append((wins - losses, -losses, name, reason))
    trial, reason = min(options)[2:] if options else (None, "")
    return dict(local=local, recovered=recovered, reference=reference, trial=trial, reason=reason,
                variants={name: dict(groups) for name, groups in sorted(variants.items())},
                mixed_totals=mixed, blocked=blocked, incompatible_reference=incompatible,
                stages={k: dict(v) for k, v in sorted(stages.items())})


def observe(lines, records, opener="维什戴尔"):
    """Observe calls on the battle thread only. No inferred deaths, leaks or successful skills."""
    current = owner = pending = None
    for line in lines:
        yield line
        if "Assistant::append_callback | SubTaskExtraInfo " in line:
            try:
                event = json.loads(line.partition("SubTaskExtraInfo ")[2])
            except ValueError:
                current = None
                continue
            if not isinstance(event, dict) or event.get("taskchain") != "Roguelike":
                continue
            kind = event.get("what")
            if kind in ("RoguelikeCombatEnd", "StageInfoError", "RoguelikeSettlement"):
                current = None
            elif kind == "StageInfo":
                details = event.get("details")
                if not isinstance(details, dict) or not isinstance(details.get("name"), str):
                    current = None
                    records.append(dict(name=None))
                    continue
                thread = THREAD.search(line)
                owner, pending = thread[0] if thread else None, None
                current = dict(name=details["name"], ranked=Counter(), skills=Counter(),
                               retreats=0, last_kills=None, enemy_total=None)
                opening = _Opener(opener, current)
                totals = Counter()
                records.append(current)
            continue
        if not current or not owner or owner not in line:
            continue
        opening.take(line)
        if "BattleHelper::use_skill | enter" in line:
            if pending:
                current["skills"][pending] += 1
                if pending == opener and opening.start is not None and not opening.done:
                    opening.trace["skill_calls"] += 1
            pending = None
            continue
        # A ready icon only identifies the immediately following call on the same thread.
        pending = None
        if "best deploy is" in line and (match := RANK.search(line)):
            current["ranked"][match[1]] += 1
        elif "Skill " in line and (match := READY.search(line)):
            pending = match[1]
        elif "BattleHelper::retreat_oper | enter" in line:
            current["retreats"] += 1
        elif "Kills: " in line and (match := KILLS.search(line)):
            kills, total = map(int, match.groups())
            if 0 <= kills <= total and total > 0:
                totals[total] += 1
                current["enemy_total"] = total if len(totals) == 1 and totals[total] >= 2 else None
                current["last_kills"] = [kills, total]
