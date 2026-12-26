"""Conservative attribution of MAA callbacks and ranked deployments to one exploration."""
from __future__ import annotations

from collections import Counter
import json
import re

from .blackflow_plans import DYNAMIC_STAGES, VARIANTS, alternate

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
                current = dict(name=event["details"]["name"], commands=[], voided=[], waits=0, generic=0,
                               picks_before=list(recruits), generic_picks=[], first_generic_after=None,
                               priority_pick=None, removals=0)
                forced, pending, entered = False, None, False
                records.append(current)
            elif kind in ("RoguelikeCombatEnd", "StageInfoError", "RoguelikeSettlement"):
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
            hit = (aligned and v in VARIANTS[:2] and bool(battle["commands"])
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
            if v in VARIANTS[:2] and battle.get("decision") and after is not None:
                slots = (locations or {}).get(battle["name"], [])
                used = {tuple(slots[rank - 1]) for _, rank in battle["commands"][:after]
                        if 1 <= rank <= len(slots)}
                hit = hit and source == "handoff" and len(used) >= 2
        battle["verified"] = hit
    return dict(started=started, battles=battles, recruits=recruits, opening_recruits=opening, aligned=aligned,
                conflicting_flags=any(b.get("evidence") == "conflicting_flags" for b in battles),
                settlement=settlements[0] if len(settlements) == 1 else None,
                confirmed_defeat=confirmed and not settlements and started == 1 and aligned)


def samples(results, profile, difficulty, *, include_rejections=False, focused=False, policy=None):
    if focused:
        results = [r for r in results if r.get("profile") == profile]
        recorded = [r["policy"] for r in results if r.get("policy")]
        policy = policy or (recorded[-1] if recorded else None)
        # Old native observations have no resource stamp. Use them only to
        # bootstrap the first recorded configuration, never after a change.
        legacy = not recorded or all(tag == policy for tag in recorded)
    for result in results:
        if focused and result.get("policy") != policy and (result.get("policy") or not legacy):
            continue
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
            dynamic = (focused and result.get("mode") == "focused" and b["variant"] == "dynamic"
                       and b["name"] in DYNAMIC_STAGES)
            if (b["node"] != "battle_normal" or (b["variant"] not in VARIANTS and not dynamic)
                    or b.get("alternate") != alternate(b["name"], b["variant"], focused=focused)):
                continue
            if focused and (not b.get("ended") or b.get("evidence") not in END_FLAGS
                            or END_FLAGS[b["evidence"]] != b.get("outcome")):
                continue
            if dynamic and (not b.get("priority_pick") or b.get("commands") or b.get("removals")):
                if include_rejections and complete:
                    yield dict(b, inconclusive=True)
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
                # Use only information known at the start of this battle.
                picks = b.get("picks_before", result.get("opening_recruits", []))
                if focused and b["variant"] == "native" and {"卡达", "克洛丝", "圣聆初雪"}.intersection(picks):
                    yield dict(b, early_output=True)
                else:
                    yield b
            elif (focused and include_rejections and complete and b.get("decision")
                  and b["variant"] != "native" and not b["verified"]):
                yield dict(b, inconclusive=True)
            elif (include_rejections and failed and b is result["battles"][-1]
                  and b["verified"] and b["outcome"] == "loss" and b.get("ended")
                  and b.get("evidence") == "MissionFailedFlag"):
                # Two defeat flags, but no score page. Rotate the next attempt
                # without adding a scored loss or permanently blocking a plan.
                yield dict(b, rotate=True)


def scored(battle):
    return not battle.get("voided") and not battle.get("rotate") and not battle.get("inconclusive")


def focus_decision(history, name, revision):
    """Gate experiments on verified native results for this exact layout."""
    matched = [b for b in history if b["name"] == name and b["revision"] == revision]
    baseline = [b for b in matched if b["variant"] == "native" and scored(b)]
    losses = sum(b["outcome"] == "loss" for b in baseline)
    output_losses = sum(b["outcome"] == "loss" and bool(b.get("early_output")) for b in baseline)
    dynamic = name in DYNAMIC_STAGES and (output_losses >= 3 or any(b["variant"] == "dynamic" for b in matched))
    total = len(baseline)
    choice = "native"
    if total < 4:
        reason = "原版有效样本不足 4 场"
    elif losses < 3 or losses * 5 < total * 3:
        reason = "原版未达到试验条件"
    elif name in DYNAMIC_STAGES and not any(b["variant"] != "native" for b in matched):
        choice = "dynamic" if dynamic else "ranged"
        reason = (f"{output_losses} 场败局有高台选人记录，先阻挡再优先远程" if dynamic
                  else "首次试用高台先手覆盖两路")
    else:
        choice = select(matched, name, revision, focused=True, dynamic=dynamic)
        reason = "按同图实绩选策" if choice != "native" else "根据试验记录回退原版"
        if matched[-1].get("inconclusive"):
            reason = "上次部署证据不足，未计入胜负"
    return dict(variant=choice, native_total=total, native_losses=losses, reason=reason,
                revision=revision)


def select(history, name, revision, *, focused=False, dynamic=False):
    """Try an alternative after failure, then compare smoothed rates and periodically retest."""
    matched = [b for b in history if b["name"] == name and b["revision"] == revision]
    blocked = {b["variant"] for b in matched if b.get("blocked")}
    order = ("dynamic", "ranged", "guard", "native") if focused and dynamic else VARIANTS
    if focused:
        # Retire each failed experiment independently. One blocked formation
        # must not keep the other zero-win formation in rotation forever.
        for v in order[:-1]:
            results = [b["outcome"] for b in matched if b["variant"] == v and scored(b)]
            misses = sum(b["variant"] == v and bool(b.get("inconclusive")) for b in matched)
            if (len(results) >= 2 and "win" not in results) or (not results and misses >= 2):
                blocked.add(v)
    choices = [v for v in order if v == "native" or v not in blocked]
    if matched and matched[-1].get("retest") and "ranged" in choices:
        return "ranged"
    past = [b for b in matched if b["variant"] in choices and scored(b)]
    counts = Counter(b["variant"] for b in past)
    wins = Counter()
    for battle in past:
        if battle["outcome"] == "win":
            wins[battle["variant"]] += .25 if battle.get("costly") else 1
    # Back off after both custom orders fail twice with no wins.
    if all(counts[v] >= 2 and not wins[v] for v in order[:-1]):
        return "native"
    if matched and (matched[-1].get("rotate") or matched[-1].get("inconclusive")) and len(choices) > 1:
        last_variant = matched[-1]["variant"]
        start = order.index(last_variant) + 1
        return next(v for v in order[start:] + order[:start] if v in choices and v != last_variant)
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
