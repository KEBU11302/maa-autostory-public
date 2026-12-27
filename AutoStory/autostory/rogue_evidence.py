"""Common Roguelike callback, selection and deployment evidence. No device access."""
from __future__ import annotations

import json
import re


def trial_ready(total, losses):
    return total >= 4 and losses >= 3 and losses * 5 >= total * 3


RANKED = ("guard", "ranged", "official", "priority")
RANK = re.compile(r"best deploy is\s+(.+?)\s+with rank\s+(\d+)\s*$")
REMOVED = re.compile(r"remove deploy failed oper\s+\([^,]+,\s*([^)]+)\)\s+\((\d+),\s*(\d+)\)")
RECRUIT = re.compile(r"Choose oper:\s*(.+?)\s+\( elite ")
GENERIC = re.compile(r"best oper is\s+(.+?)(?:\s+with cost being\s+\d+)?\s*$")
FORCED = re.compile(r"\buse_air_defense\s+(1|true)\b", re.I)
END_FLAGS = {"MissionCompletedFlag": "win", "MissionFailedFlag": "loss", "MissionFailedFlag2": "loss"}


def trace(lines, locations=None):
    """Read a single worker's own log. A cost wait is not a deployment."""
    records, recruits = [], []
    current = None
    opening = None
    entrance = ""
    for line in lines:
        if "Choose oper:" in line and (m := RECRUIT.search(line)):
            recruits.append(m[1])
        if "Assistant::append_callback | SubTaskCompleted " in line and "Stage" in line:
            try:
                completed = json.loads(line[line.index("{"):])
                task = completed["details"]["task"].split("@")[-1]
            except (ValueError, KeyError, TypeError, AttributeError):
                entrance = ""
                continue
            if completed.get("taskchain") == "Roguelike" and task.startswith("Stage"):
                if task in ("StageCombatOpsEnter", "StageCombatOpsEnterAI6"):
                    entrance = "normal"
                elif task in ("StageEmergencyOpsEnter", "StageEmergencyOpsEnterAI6"):
                    entrance = "emergency"
                elif task.startswith(("StageDreadfulFoe", "StageFerociousPresage")):
                    entrance = "boss"
                elif task == "Stages":
                    entrance = ""
        elif "Assistant::append_callback | SubTaskExtraInfo " in line:
            try:
                event = json.loads(line[line.index("{"):])
            except (ValueError, IndexError):
                current = None
                continue
            if event.get("taskchain") != "Roguelike":
                continue
            kind = event.get("what")
            if opening is None and kind in ("BlackFlowRoutingDecision", "StageInfo", "StageInfoError"):
                opening = recruits[:3]
            if kind == "StageInfo":
                current = dict(name=event["details"]["name"], commands=[], voided=[], waits=0, generic=0,
                               picks_before=list(recruits), generic_picks=[], first_generic_after=None,
                               priority_pick=None, removals=0, entrance=entrance)
                entrance = ""
                forced, pending, entered = False, None, False
                records.append(current)
            elif kind in ("RoguelikeCombatEnd", "StageInfoError", "RoguelikeSettlement"):
                entrance = ""
                current = None
        elif current is not None:
            if "use_air_defense" in line:
                forced, pending, entered = bool(FORCED.search(line)), None, False
            elif "best deploy is" in line:
                forced, pending, entered = False, None, False
                if "waiting for cost" in line:
                    current["waits"] += 1
                elif (match := RANK.search(line)):
                    current["commands"].append([match[1], int(match[2])])
            elif "best oper is" in line:
                current["generic"] += 1
                if current["first_generic_after"] is None:
                    current["first_generic_after"] = len(current["commands"])
                pick = GENERIC.search(line)
                name = pick[1] if pick else None
                if name and len(current["generic_picks"]) < 6:
                    current["generic_picks"].append(name)
                pending, forced, entered = name if forced else None, False, False
            elif pending and "BattleHelper::deploy_oper | enter" in line:
                entered = True
            elif "No best oper" in line or "Tiles full while calc best plan" in line:
                forced, pending, entered = False, None, False
            elif "FORCE RANGED OPER DEPLOY END" in line:
                # END can also occur in native mode. Require the forced decision,
                # its chosen operator and a deployment call in this same battle.
                if pending and entered:
                    current["priority_pick"] = pending
                forced, pending, entered = False, None, False
            elif "remove deploy failed oper" in line and (match := REMOVED.search(line)):
                current["removals"] += 1
                # This log names the old tile. A new order for the same operator
                # may already have been issued on a different tile.
                slots = (locations or {}).get(current["name"], [])
                tile = [int(match[2]), int(match[3])]
                for i in reversed(range(len(current["commands"]))):
                    name, rank = current["commands"][i]
                    if name == match[1].strip() and 1 <= rank <= len(slots) and slots[rank-1] == tile:
                        if i not in current["voided"]:
                            current["voided"].append(i)
                        break
    return records, recruits, recruits[:3] if opening is None else opening


def key(event):
    if event.get("taskchain") != "Roguelike":
        return ""
    if event.get("msg") == 20003:
        return event.get("what", "")
    if event.get("msg") == 20002:
        return (event.get("details") or {}).get("task", "").split("@")[-1]
    return ""


def summarize(events, lines, manifest, locations=None, *, dynamic=()):
    """One fresh run per process. Missing or ambiguous evidence never trains."""
    battles, settlements = [], []
    started = 0
    current = None
    node = {}
    awaiting_confirmation = confirmed = False
    flagged = None
    for event in events:
        kind = key(event)
        data = event.get("details") or {}
        if kind in ("StartExplore", "BlackFlowRoutingDecision", "StageInfo", "StageInfoError"):
            awaiting_confirmation = confirmed = False
            flagged = None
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
            awaiting_confirmation = kind == "MissionFailedFlag"
            flagged = current
            current = None
        elif kind in END_FLAGS and flagged and END_FLAGS[kind] != flagged["outcome"]:
            flagged.update(outcome="unknown", evidence="conflicting_flags")
            awaiting_confirmation = confirmed = False
        elif kind == "MissionFailedFlag2" and awaiting_confirmation:
            confirmed = True
        elif kind == "RoguelikeSettlement":
            settlements.append(data)
            # In some defeats MissionFailedFlag2 arrives just after settlement.
            # Settlement alone is not proof that the last combat was lost.
    records, recruits, opening = trace(lines, locations)
    aligned = [r["name"] for r in records] == [b["name"] for b in battles]
    for i, battle in enumerate(battles):
        if aligned:
            battle.update(records[i])
        v = battle["variant"]
        if v == "native":
            hit = aligned and not battle["commands"] and bool(battle["generic"])
        elif v == "dynamic":
            hit = (aligned and battle["name"] in dynamic and not battle["commands"]
                   and bool(battle["priority_pick"]) and not battle["removals"])
        else:
            hit = (aligned and v in RANKED and bool(battle["commands"])
                   and not battle["voided"])
        if aligned:
            after = battle["first_generic_after"]
            if not battle["commands"]:
                source = "generic" if battle["generic"] else "unknown"
            elif after is None:
                source = "fixed"
            elif after == len(battle["commands"]):
                source = "handoff"
            else:
                source = "interleaved"
            battle["deployment_source"] = source
            # Mixed outcomes describe the opener only if two distinct planned
            # positions preceded the handoff. Never infer a tile from the rank alone.
            if v in RANKED and battle.get("decision") and after is not None:
                slots = (locations or {}).get(battle["name"], [])
                used = {tuple(slots[rank - 1]) for _, rank in battle["commands"][:after]
                        if 1 <= rank <= len(slots)}
                hit = hit and source == "handoff" and len(used) >= 2
        battle["verified"] = hit
    return dict(started=started, battles=battles, recruits=recruits, opening_recruits=opening, aligned=aligned,
                conflicting_flags=any(b.get("evidence") == "conflicting_flags" for b in battles),
                settlement=settlements[0] if len(settlements) == 1 else None,
                confirmed_defeat=confirmed and not settlements and started == 1 and aligned)
