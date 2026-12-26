"""Conservative attribution of MAA callbacks and ranked deployments to one exploration."""
from __future__ import annotations

from collections import Counter
import json
import re

from .blackflow_plans import VARIANTS, alternate

RANK = re.compile(r"best deploy is\s+(.+?)\s+with rank\s+(\d+)\s*$")
REMOVED = re.compile(r"remove deploy failed oper\s+\([^,]+,\s*([^)]+)\)\s+\((\d+),\s*(\d+)\)")
RECRUIT = re.compile(r"Choose oper:\s*(.+?)\s+\( elite ")
END_FLAGS = {"MissionCompletedFlag": "win", "MissionFailedFlag": "loss", "MissionFailedFlag2": "loss"}


def trace(lines, locations=None):
    """Read a single worker's own log. A cost wait is not a deployment."""
    records, recruits = [], []
    current = None
    opening = None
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
            if opening is None and kind in ("BlackFlowRoutingDecision", "StageInfo", "StageInfoError"):
                opening = recruits[:3]
            if kind == "StageInfo":
                current = dict(name=event["details"]["name"], commands=[], voided=[], waits=0, generic=0)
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
            elif "remove deploy failed oper" in line and (match := REMOVED.search(line)):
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


def summarize(events, lines, manifest, locations=None):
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
        else:
            hit = (aligned and v in VARIANTS[:2] and bool(battle["commands"])
                   and not battle["voided"])
        battle["verified"] = hit
    return dict(started=started, battles=battles, recruits=recruits, opening_recruits=opening, aligned=aligned,
                conflicting_flags=any(b.get("evidence") == "conflicting_flags" for b in battles),
                settlement=settlements[0] if len(settlements) == 1 else None,
                confirmed_defeat=confirmed and not settlements and started == 1 and aligned)


def samples(results, profile, difficulty, *, include_rejections=False, focused=False):
    for result in results:
        if focused and (result.get("entry_difficulty") != difficulty
                        or result.get("mode") not in ("native", "focused")
                        or result.get("route", "standard") != "standard"):
            continue
        s = result.get("settlement") or {}
        if (result.get("mode") == "reference" or result.get("profile") != profile or result.get("started") != 1
                or result.get("state") != "done" or not result.get("core_seen")
                or not result.get("aligned") or result.get("conflicting_flags")):
            continue
        complete = s.get("difficulty") == difficulty and type(s.get("game_pass")) is bool
        failed = (not s and result.get("confirmed_defeat")
                  and result.get("entry_difficulty") == difficulty)
        for b in result["battles"]:
            if (b["node"] != "battle_normal" or b["variant"] not in VARIANTS
                    or b.get("alternate") != alternate(b["name"], b["variant"], focused=focused)):
                continue
            if focused and (not b.get("ended") or b.get("evidence") not in END_FLAGS
                            or END_FLAGS[b["evidence"]] != b.get("outcome")):
                continue
            if b.get("voided"):
                if (include_rejections and (complete or failed) and b["outcome"] == "loss"
                        and b["variant"] != "native"):
                    yield dict(b, blocked=True)
                elif (include_rejections and (complete or failed) and b["outcome"] == "win"
                      and b["variant"] == "guard" and alternate(b["name"], "ranged")
                      and (len(set(b["voided"])) >= 2 or b.get("costly"))):
                    # A successful rescue does not establish that the formation worked.
                    yield dict(b, retest=True)
            elif complete and b["verified"] and b["outcome"] in ("win", "loss"):
                yield b
            elif (include_rejections and failed and b is result["battles"][-1]
                  and b["verified"] and b["outcome"] == "loss" and b.get("ended")
                  and b.get("evidence") == "MissionFailedFlag"):
                # Two defeat flags, but no score page. Rotate the next attempt
                # without adding a scored loss or permanently blocking a plan.
                yield dict(b, rotate=True)


def scored(battle):
    return not battle.get("voided") and not battle.get("rotate")


def focus_decision(history, name, revision):
    """Gate experiments on verified native results for this exact layout."""
    matched = [b for b in history if b["name"] == name and b["revision"] == revision]
    baseline = [b for b in matched if b["variant"] == "native" and scored(b)]
    losses = sum(b["outcome"] == "loss" for b in baseline)
    total = len(baseline)
    choice = "native"
    if total < 4:
        reason = "原版有效样本不足 4 场"
    elif losses < 3 or losses * 5 < total * 3:
        reason = "原版未达到试验条件"
    elif name in ("灌水贤者", "生存习性") and not any(b["variant"] != "native" for b in matched):
        choice = "ranged"
        reason = "首次试用高台先手覆盖两路"
    else:
        choice = select(matched, name, revision, focused=True)
        reason = "按同图实绩选策" if choice != "native" else "根据试验记录回退原版"
    return dict(variant=choice, native_total=total, native_losses=losses, reason=reason,
                revision=revision)


def select(history, name, revision, *, focused=False):
    """Try an alternative after failure, then compare smoothed rates and periodically retest."""
    matched = [b for b in history if b["name"] == name and b["revision"] == revision]
    blocked = {b["variant"] for b in matched if b.get("blocked")}
    if focused:
        # Retire each failed experiment independently. One blocked formation
        # must not keep the other zero-win formation in rotation forever.
        for v in VARIANTS[:2]:
            results = [b["outcome"] for b in matched if b["variant"] == v and scored(b)]
            if len(results) >= 2 and "win" not in results:
                blocked.add(v)
    choices = [v for v in VARIANTS if v == "native" or v not in blocked]
    if matched and matched[-1].get("retest") and "ranged" in choices:
        return "ranged"
    past = [b for b in matched if b["variant"] in choices and scored(b)]
    counts = Counter(b["variant"] for b in past)
    wins = Counter()
    for battle in past:
        if battle["outcome"] == "win":
            wins[battle["variant"]] += .25 if battle.get("costly") else 1
    # Back off after both custom orders fail twice with no wins.
    if all(counts[v] >= 2 and not wins[v] for v in VARIANTS[:2]):
        return "native"
    if matched and matched[-1].get("rotate") and len(choices) > 1:
        last_variant = matched[-1]["variant"]
        start = VARIANTS.index(last_variant) + 1
        order = VARIANTS[start:] + VARIANTS[:start]
        return next(v for v in order if v in choices and v != last_variant)
    if not past:
        return choices[0]
    last = past[-1]
    if (focused and last["variant"] != "native" and counts[last["variant"]] == 1
            and last["outcome"] == "win" and not last.get("costly")):
        return last["variant"]
    if last["outcome"] == "loss" or last.get("costly") or len(past) % 5 == 0:
        for v in choices:
            if not counts[v]:
                return v
    if len(past) % 8 == 0:
        return min(choices, key=counts.__getitem__)
    return max(choices, key=lambda v: (wins[v] + 1) / (counts[v] + 2))
