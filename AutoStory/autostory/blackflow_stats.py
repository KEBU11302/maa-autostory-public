"""Conservative attribution of MAA callbacks and ranked deployments to one exploration."""
from __future__ import annotations

from collections import Counter

from .blackflow_plans import DYNAMIC_STAGES, VARIANTS, alternate
from .rogue_evidence import END_FLAGS, key, summarize, trace, trial_ready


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
    elif not trial_ready(total, losses):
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
