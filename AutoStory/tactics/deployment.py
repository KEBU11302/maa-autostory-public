"""Evaluate evidence for an observed deployment. This module never requests input."""
from collections import Counter

import cv2


def collect_pairs(folder, report, characters):
    if not report["aligned"] or report.get("errors"):
        return []
    roles = {}
    for char in characters.values():
        if char.get("name") and char.get("profession"):
            roles.setdefault(char["name"], set()).add(char["profession"].lower())
    actions = {(a["battle"], a["seq"]): a for a in report["actions"]}
    counts = Counter((s["battle"], s["sample_seq"]) for s in report["samples"])
    pairs = []
    for sample in report["samples"]:
        token = sample["battle"], sample["sample_seq"]
        action = actions.get(token)
        if (counts[token] != 1 or not action or action["cause"] not in ("deploy", "fallback_deploy")
                or action.get("helper_ok") is not True or action["fresh"] is not True
                or sample["stage"] != action["stage"] or not all(sample.get(k) is True for k in ("before", "after"))
                or sample.get("from") != action["frame"] or sample.get("to") != action["frame"]+1
                or any(type(action.get(k)) is not int or not 0 <= action[k] < 100 for k in ("x", "y"))
                or len(roles.get(action["unit"], set())) != 1):
            continue
        files = [list(folder.glob(f"*_{token[0]}-{token[1]}-{side}.jpg")) for side in ("before", "after")]
        if all(len(matches) == 1 and matches[0].is_file() and not matches[0].is_symlink() for matches in files):
            pairs.append((action, next(iter(roles[action["unit"]])), files[0][0], files[1][0]))
    return pairs


def assess(action, role, before, after, frames, point):
    # Role and tile changes are supporting evidence, never proof of an operator's identity.
    result = dict(battle=action["battle"], seq=action["seq"], stage=action["stage"],
                  requested=action["unit"], tile=[action["x"], action["y"]], center=point,
                  status="insufficient", identity_verified=False)
    if (not point or not before.get("pause_button") or not after.get("pause_button")
            or not action.get("cost_valid") or not action.get("kills_valid")
            or (before["dp"], before["kills"], before["total"]) !=
               (action["cost"], action["kills"], action["total"])
            or after["total"] != before["total"] or after["kills"] < before["kills"]):
        return result
    x, y = point
    if not (38 <= x <= 1242 and 130 <= y <= 560):
        return result
    cards = before["cards"]
    candidates = [c for c in cards if c["role"] == role]
    if len(candidates) > 1:
        # After a deployment the hand shifts. DP regeneration can change "ready",
        # but class, price, cooldown and order of every other card must agree.
        def signature(hand):
            return [(c["role"], c["cost"], c["cooling"]) for c in hand]
        old, new = signature(cards), signature(after["cards"])
        if any(r == "unknown" or not 0 < price <= 99 for r, price, _ in old + new):
            return result
        candidates = [c for i, c in enumerate(cards)
                      if c["role"] == role and old[:i]+old[i+1:] == new
                      and sum(r == role and price == c["cost"] for r, price, _ in old) == 1]
    if role == "unknown" or len(candidates) != 1:
        return result
    card = candidates[0]
    if not card["ready"] or card["cooling"] or not 0 < card["cost"] <= before["dp"]:
        return result
    def keys(cards):
        return Counter((c["role"], c["cost"]) for c in cards)
    removed = keys(before["cards"]) == keys(after["cards"]) + keys([card])
    spent = before["dp"] - after["dp"]
    # Allow DP regenerated while MAA drags the card. Ignore all large board transitions.
    diff = cv2.absdiff(*frames).max(axis=2) > 45
    tile_change = float(diff[y-68:y+8, x-37:x+37].mean())
    board_change = float(diff[110:540, 120:1160].mean())
    result.update(card_removed=removed, net_dp=spent, card_cost=card["cost"],
                  same_role_cards=sum(c["role"] == role for c in cards),
                  tile_change=round(tile_change, 4), board_change=round(board_change, 4))
    if (removed and 0 < spent <= card["cost"] <= spent+5 and board_change < .10
            and tile_change >= max(.18, board_change*4)):
        result["status"] = "consistent"
    return result
