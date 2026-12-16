"""Conservative attribution of MAA callbacks and ranked deployments to one exploration."""
from __future__ import annotations

from collections import Counter
import json
import re

from .blackflow_plans import VARIANTS, alternate

RANK = re.compile(r"best deploy is\s+(.+?)\s+with rank\s+(\d+)\s*$")
RECRUIT = re.compile(r"Choose oper:\s*(.+?)\s+\( elite ")
END_FLAGS = {"MissionCompletedFlag": "win", "MissionFailedFlag": "loss", "MissionFailedFlag2": "loss"}


def trace(lines):
    """Read a single worker's own log. A cost wait is not a deployment."""
    records, recruits = [], []
    current = None
    for line in lines:
        if "Choose oper:" in line and (m := RECRUIT.search(line)):
            recruits.append(m[1])
        if "Assistant::append_callback | SubTaskExtraInfo " in line:
            try:
                event = json.loads(line[line.index("{"):])
            except (ValueError, IndexError):
                current = None
                continue
            if event.get("taskchain") != "Roguelike":
                continue
            kind = event.get("what")
            if kind == "StageInfo":
                current = dict(name=event["details"]["name"], commands=[], waits=0, generic=0)
                records.append(current)
            elif kind in ("RoguelikeCombatEnd", "StageInfoError", "RoguelikeSettlement"):
                current = None
        elif current is not None:
            if "best deploy is" in line:
                if "waiting for cost" in line:
                    current["waits"] += 1
                elif (match := RANK.search(line)):
                    current["commands"].append([match[1], int(match[2])])
            elif "best oper is" in line:
                current["generic"] += 1
    return records, recruits


def key(event):
    if event.get("taskchain") != "Roguelike":
        return ""
    if event.get("msg") == 20003:
        return event.get("what", "")
    if event.get("msg") == 20002:
        return (event.get("details") or {}).get("task", "").split("@")[-1]
    return ""


def summarize(events, lines, manifest):
    """One fresh run per process. Missing or ambiguous evidence never trains."""
    battles, settlements = [], []
    started = 0
    current = None
    node = {}
    for event in events:
        kind = key(event)
        data = event.get("details") or {}
        if kind == "StartExplore":
            started += 1
            current, node = None, {}
        elif kind == "BlackFlowRoutingDecision":
            current, node = None, data
        elif kind == "StageInfo":
            name = data["name"]
            current = dict(name=name, at=event.get("time"), floor=node.get("floor"),
                           node=node.get("node_type"), outcome="unknown", ended=False,
                           **manifest.get(name, {"variant": "uncovered", "revision": ""}))
            battles.append(current)
            node = {}
        elif kind == "StageInfoError":
            current = None
        elif kind == "RoguelikeCombatEnd" and current:
            current["ended"] = True
        elif kind in END_FLAGS and current and current["ended"]:
            current.update(outcome=END_FLAGS[kind], evidence=kind)
            current = None
        elif kind == "RoguelikeSettlement":
            settlements.append(data)
            # In some defeats MissionFailedFlag2 arrives just after settlement.
            # Settlement alone is not proof that the last combat was lost.
    records, recruits = trace(lines)
    aligned = [r["name"] for r in records] == [b["name"] for b in battles]
    for i, battle in enumerate(battles):
        if aligned:
            battle.update(records[i])
        v = battle["variant"]
        if v == "native":
            hit = aligned and not battle["commands"] and bool(battle["generic"])
        else:
            hit = aligned and v in VARIANTS[:2] and bool(battle["commands"])
        battle["verified"] = hit
    return dict(started=started, battles=battles, recruits=recruits, aligned=aligned,
                settlement=settlements[0] if len(settlements) == 1 else None)


def samples(results, profile, difficulty):
    for result in results:
        s = result.get("settlement") or {}
        if (result.get("mode") == "reference" or result.get("profile") != profile or result.get("started") != 1
                or result.get("state") != "done" or s.get("difficulty") != difficulty
                or type(s.get("game_pass")) is not bool or not result.get("core_seen")):
            continue
        for b in result["battles"]:
            if (b["verified"] and b["outcome"] in ("win", "loss")
                    and b["node"] == "battle_normal"
                    and b.get("alternate") == alternate(b["name"], b["variant"])):
                yield b


def select(history, name, revision):
    """Try an alternative after failure, then compare smoothed rates and periodically retest."""
    past = [b for b in history if b["name"] == name and b["revision"] == revision]
    counts = Counter(b["variant"] for b in past)
    wins = Counter()
    for battle in past:
        if battle["outcome"] == "win":
            wins[battle["variant"]] += .25 if battle.get("costly") else 1
    if not past:
        return "guard"
    last = past[-1]
    if last["outcome"] == "loss" or last.get("costly") or len(past) % 5 == 0:
        for v in VARIANTS:
            if not counts[v]:
                return v
    # Back off after both custom orders fail twice with no wins.
    if all(counts[v] >= 2 and not wins[v] for v in VARIANTS[:2]):
        return "native"
    if len(past) % 8 == 0:
        return min(VARIANTS, key=counts.__getitem__)
    return max(VARIANTS, key=lambda v: (wins[v] + 1) / (counts[v] + 2))
