"""Map-specific candidate plans for BlackFlow. No changes to the installed MAA files."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .common import read_json, write_json

# Main ground, ranged carry, second ground (often a second exit), healer.
# xy and facing in MAA's top-left coordinate system. No hardcoded operator names.
POSITIONS = {
    "猎犬病原": "33R 32R 23R 24R",
    "遗忘时间": "12U 22U 13U 23U",
    "急不可耐": "35R 34R 25R 24R",
    "灌水贤者": "72L 83L 74L 82D",
    "虫虫游戏厅": "83L 92L 84L 95L",
    "无主地": "53L 54L 63L 64L",
    "本性难移": "83U 73R 84D 74R",
    "远北猎场": "51D 42R 41R 63U",
    "枝头陷阱": "62L 61L 72L 63U",
    "木本玉米": "52L 62L 54D 63L",
    "预算否决": "74L 63D 75U 85L",
    # The first wave uses the top lane. Keep the carry between both blockers
    # so its three-row range also reaches the bottom exit.
    "生存习性": "43R 34R 45R 14R",
    "辟路行进": "41D 51D 52L 61L",
    "趁火打劫": "24R 33U 11R 15U",
    "焦土之家": "51D 42R 61D 62L",
    "黑色逆流": "43D 45U 54D 55U",
    "圆石技艺": "91L 93U 81L 94U",
}
FACING = dict(L="left", R="right", U="up", D="down")
BLOCK = ["挡人先锋", "情报官", "机械师", "领主", "近卫", "奶盾", "地面阻挡", "其他地面"]
RANGE = ["益达", "元素", "新能", "高台输出", "速狙", "其他高台"]
SECOND = ["机械师", "奶盾", "重装", "地面远程", "地面阻挡", "其他地面"]
HEAL = ["单奶", "群奶", "奶"]
VARIANTS = ("guard", "ranged", "native")
DYNAMIC_STAGES = frozenset(("灌水贤者", "生存习性"))


def dynamic_plan(name):
    """Let MaaCore pick tiles. A ranked deploy_plan would bypass role selection."""
    if name not in DYNAMIC_STAGES:
        raise ValueError(name)
    return dict(stage_name=name, role_order=["caster", "sniper"],
                force_air_defense_when_deploy_blocking_num=dict(
                    melee_num=1, air_defense_num=1, ban_medic=True))


RANGED_ALTERNATIVES = {
    # Cover the lower road at x=6 within the carry's range.
    "灌水贤者": "64L 53L 72L 83L",
    # The four fallback tiles observed after the central formation was invalidated.
    "猎犬病原": "43R 14R 54R 12R",
    # Move the first blocker from the exit to the path below the ranged carry.
    "辟路行进": "63R 51D 44R 54U",
    # Both lanes intersect the upward-facing carry's range. A left-facing
    # wide-range medic on the next tile can reach both defenders.
    "趁火打劫": "34R 33U 21R 43L",
    # Intercept nearer to the spawns, leaving the centre clear for healing.
    "生存习性": "53R 44R 55R 34R",
    # Face across the two lanes. Facing left leaves the lower exit uncovered.
    "虫虫游戏厅": "83L 92D 84L 95U",
}


def alternate(name, variant, *, focused=False):
    if variant == "dynamic" and focused and name in DYNAMIC_STAGES:
        return fingerprint(dynamic_plan(name))
    if variant != "ranged":
        return None
    if focused and name == "灌水贤者":
        # The mechanic opening often recruits Click. Facing right covers
        # both (6,4) and (7,2) even with her initial three-by-three range.
        return "64L 53R 72L 83L"
    return RANGED_ALTERNATIVES.get(name)


def plan(name, variant, tiles, groups, positions=None):
    if variant not in VARIANTS[:2]:
        raise ValueError(variant)
    commands = []
    for token, roles, kind in zip((positions or POSITIONS[name]).split(), (BLOCK, RANGE, SECOND, HEAL),
                                  (1, 2, 1, 2), strict=True):
        x, y = map(int, token[:2])
        if not (tiles[y][x]["buildableType"] & kind):
            raise ValueError(f"{name} 位置失效 {token}")
        if not set(roles) <= groups:
            raise ValueError(f"招募分组不兼容 {set(roles) - groups}")
        commands.append(dict(groups=roles, location=[x, y], direction=FACING[token[2]]))
    if len({tuple(c["location"]) for c in commands}) != len(commands):
        raise ValueError(f"{name} 重复站位")
    # Single-exit maps can heal the first defender before deploying a second.
    if sum(t["tileKey"] == "tile_end" for row in tiles for t in row) == 1:
        commands[2:] = reversed(commands[2:])
    if variant == "ranged":
        commands[0], commands[1] = commands[1], commands[0]
    return dict(stage_name=name, deploy_plan=commands)


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def policy_id(maa):
    # Resource updates can change MAA behavior without replacing the binary.
    resource = Path(maa) / "resource"
    return fingerprint([read_json(resource / name) for name in (
        "roguelike/BlackFlow/recruitment.json", "roguelike/BlackFlow/strategy.json",
        "tasks/Roguelike/base.json", "tasks/Roguelike/BlackFlow.json")])


def candidates(maa, *, focused=False):
    resource = Path(maa) / "resource"
    theme = resource / "roguelike/BlackFlow"
    groups = {g["name"] for g in read_json(theme / "recruitment.json")["priority"]}
    # Don't replace any upstream stage, including files named differently from their stage.
    native = {read_json(p)["stage_name"] for p in (theme / "autopilot").rglob("*.json")}
    tiles = {}
    for p in (resource / "Arknights-Tile-Pos").glob("ro6_*.json"):
        m = read_json(p)
        name = m["name"]
        if name in POSITIONS and name not in native:
            tiles.setdefault(name, []).append(m["tiles"])
    for name, layouts in sorted(tiles.items()):
        if any(layout != layouts[0] for layout in layouts):
            continue
        variants = {v: plan(name, v, layouts[0], groups) for v in VARIANTS[:2]}
        # Keep the base revision stable when only the alternate formation changes.
        # The alternate itself is matched separately before reusing observations.
        revision = fingerprint([layouts[0], variants])
        if positions := alternate(name, "ranged", focused=focused):
            variants["ranged"] = plan(name, "ranged", layouts[0], groups, positions)
        if focused and name in DYNAMIC_STAGES:
            variants["dynamic"] = dynamic_plan(name)
        yield name, revision, variants


def pace_defeat(maa, root):
    """Wait for the first result page instead of tapping through the loading screen."""
    tasks = Path(maa) / "resource/tasks/Roguelike"
    base = read_json(tasks / "base.json", {})
    theme = read_json(tasks / "BlackFlow.json", {})
    prefix = "BlackFlow@Roguelike@"
    flag = prefix + "MissionFailedFlag"
    click = prefix + "ClickToStartPoint"
    once = prefix + "AutoStoryDefeatWait"
    before = ["Roguelike@Stages#next", "Roguelike@MissionFailedFlag2", "Roguelike@ClickToStartPoint"]
    rule = base.get("Roguelike@ClickToStartPoint", {})
    follow = rule.get("next", [])
    if (theme.get(flag) != {"template": flag + ".png"} or click in theme or once in theme
            or base.get("Roguelike@MissionFailedFlag", {}).get("next") != before
            or rule.get("algorithm") != "JustReturn" or rule.get("action") != "ClickRect"
            or rule.get("specificRect") != [261, 640, 31, 32] or rule.get("postDelay") != 1500
            or not follow or follow[0] != before[1] or follow[-1] != before[-1]):
        return False
    # Only the first fallback click after MissionFailedFlag gets a longer delay.
    # The original successor list checks the result before any further input.
    write_json(Path(root) / "resource/tasks/defeat_wait.json", {
        flag: {"next": ["BlackFlow@" + task for task in before[:-1]] + [once]},
        once: {"baseTask": click, "postDelay": 8200},
    })
    return True


def adjust_routing(maa, root):
    """Remove only the bonuses for an employment page that immediately exits."""
    resource = Path(maa) / "resource"
    theme = resource / "roguelike/BlackFlow"
    tasks = read_json(resource / "tasks/Roguelike/BlackFlow.json", {})
    prefix = "BlackFlow@Roguelike@"
    if tasks.get(prefix + "Page-Employ") != {"algorithm": "JustReturn", "next": [prefix + "EmployLeave"]}:
        return False
    routes = read_json(theme / "node_execution.json", {}).get("routes", [])
    handlers = [r.get("task") for r in routes if "employ" in r.get("node_types", [])]
    if handlers != [prefix + "Page-Employ"]:
        return False
    strategy = read_json(theme / "strategy.json", {})
    if strategy.get("schema_version") != 15:
        return False
    targets = {"ending1_floor2_employ", "ending1_late_employ"}
    for module in strategy.get("modules", []):
        if module.get("id") != "ending_development":
            continue
        milestones = module.get("milestones", [])
        affected = [m for m in milestones if m.get("id") in targets]
        if ({m["id"] for m in affected} != targets or
                any(m.get("kind") != "preferred" or m.get("selector") != {"node_types": ["employ"]}
                    for m in affected)):
            return False
        module["milestones"] = [m for m in milestones if m["id"] not in targets]
        write_json(Path(root) / "resource/roguelike/BlackFlow/strategy.json", strategy)
        return True
    return False


def build_overlay(maa, root, choose, *, focused=False):
    resource = Path(root) / "resource"
    if resource.exists():
        raise FileExistsError("禁止复用已有策略目录")
    # Guard both confirmation and entry. Never discard a save for a retry.
    prefix = "BlackFlow@Roguelike@"
    guards = {prefix + k: {"action": "Stop", "next": []}
              for k in ("Abandon", "AbandonConfirm", "ExitThenAbandon")}
    write_json(resource / "tasks/guard.json", guards)
    manifest = {}
    for name, revision, variants in candidates(maa, focused=focused):
        v = choose(name, revision)
        if v != "native" and v not in variants:
            raise ValueError(v)
        manifest[name] = {"variant": v, "revision": revision, "alternate": alternate(name, v, focused=focused)}
        if v != "native":
            write_json(resource / "roguelike/BlackFlow/autopilot" / (name + ".json"), variants[v])
    return manifest
