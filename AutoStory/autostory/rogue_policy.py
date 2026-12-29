"""Per-run experiments on existing MAA plans. No UI access, no installed resource edits."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from .common import read_json, write_json
from .rogue_evidence import key, summarize, trial_ready
from .rogue_review import _groups

THEMES = {"Phantom": "傀影", "Mizuki": "水月", "Sami": "银凇", "Sarkaz": "萨卡兹",
          "JieGarden": "界园", "BlackFlow": "黑流"}
RUN = re.compile("[0-9a-f]{32}")
PLAN = "rogue_plan.json"
REPORT = "rogue_result.json"


def stamp(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def file_version(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def catalog(maa, theme, opener):
    """Identify the first slot already accepting this operator, never invent a tile."""
    if theme not in THEMES:
        raise ValueError(theme)
    resource = Path(maa) / "resource"
    root = resource / "roguelike" / theme
    recruitment = read_json(root / "recruitment.json")
    groups = {g["name"]: [o["name"] for o in g["opers"]] for g in recruitment["priority"]}
    solo = next((g for g, members in groups.items() if members == [opener]), None)
    originals, alternatives, ranks = {}, {}, {}
    for path in sorted((root / "autopilot").rglob("*.json")):
        plan = read_json(path)
        stage = plan["stage_name"]
        if not stage or stage in originals:
            raise ValueError(f"{theme} 作业名称缺失或重复")
        originals[stage] = plan
        if not solo or theme == "BlackFlow":
            continue
        rank = 1
        for index, step in enumerate(plan.get("deploy_plan", [])):
            order = step["groups"]
            if not any(opener in groups.get(g, []) for g in order):
                rank += len(order)
                continue
            if (groups.get(order[0], [])[:1] != [opener]
                    and all(g in groups for g in order) and len(set(order)) == len(order)):
                candidate = deepcopy(plan)
                candidate["deploy_plan"][index]["groups"] = [solo] + [g for g in order if g != solo]
                alternatives[stage] = candidate
                ranks[stage] = rank
            break
    revision = stamp([theme, recruitment, originals, alternatives,
                      read_json(resource / "tasks/Roguelike/base.json"),
                      read_json(resource / "tasks/Roguelike" / (theme + ".json"))])
    return dict(theme=theme, opener=opener, revision=revision, original=originals,
                priority=alternatives, ranks=ranks)


def _episodes(base, profiles):
    """Join saved segments by ID, retaining the distinction between a battle and a run."""
    parts = {}
    for file in base.glob("*/" + REPORT):
        if not RUN.fullmatch(file.parent.name) or file.parent.is_symlink():
            continue
        try:
            row = read_json(file)
        except (OSError, ValueError):
            continue
        if (isinstance(row, dict) and row.get("run") == file.parent.name
                and isinstance(row.get("parent"), str) and type(row.get("started")) is int
                and isinstance(row.get("opener"), str) and isinstance(row.get("selected"), list)
                and isinstance(row.get("battles"), list)
                and all(isinstance(b, dict) and isinstance(b.get("name"), str)
                        and b.get("variant") in ("official", "priority", "uncovered")
                        and b.get("outcome") in ("win", "loss", "unknown")
                        and type(b.get("eligible")) is bool for b in row["battles"])):
            parts[row["run"]] = row
    for group, _, good in _groups(parts):
        if not good:
            continue
        root = next(r for r in group if not r["parent"])
        if (root.get("profile") not in profiles or any(
                r.get("valid") is not True or r.get("profile") != root["profile"] for r in group)):
            continue
        terminal = [r for r in group if r.get("settled") is True]
        if (root["started"] != 1 or not root.get("core_seen") or len(terminal) > 1
                or (terminal and any(r["parent"] == terminal[0]["run"] for r in group))
                or any(r["selected"] != root["selected"] for r in group)):
            continue
        yield root, group, terminal[0] if terminal else None


def _observations(episodes, profile):
    for root, group, terminal in episodes:
        if not terminal or root["profile"] != profile:
            continue
        # A map seen twice within one exploration provides at most one observation.
        by_stage = defaultdict(list)
        for row in group:
            for b in row["battles"]:
                if b["eligible"]:
                    by_stage[b["name"]].append(b)
        for battles in by_stage.values():
            if len(battles) == 1:
                yield battles[0]


def results(base, profile):
    """Only finalized, unambiguous observations count toward the normal policy."""
    yield from _observations(_episodes(base, (profile,)), profile)


def decide(base, book, params, engine):
    profile = stamp([params, engine, book["revision"]])
    counts = defaultdict(Counter)
    lower = None
    if params["difficulty"] >= 0:
        if book["theme"] == "Sami" and params["difficulty"] > 0:
            lower = stamp([dict(params, difficulty=params["difficulty"] - 1), engine, book["revision"]])
        episodes = list(_episodes(base, (profile, lower) if lower else (profile,)))
        for battle in _observations(episodes, profile):
            counts[battle["name"]][battle["variant"], battle["outcome"]] += 1
    selected, records = [], {}
    for name in sorted(book["priority"]):
        row = counts[name]
        losses = row["official", "loss"]
        total = losses + row["official", "win"]
        won, lost = row["priority", "win"], row["priority", "loss"]
        unknown = row["priority", "unknown"]
        if not trial_ready(total, losses):
            reason = "原版样本不足或未达到失败门槛"
        elif not won and (unknown >= 2 or lost >= 2):
            reason = "试验未命中或连续失利，回退原版"
        elif won + lost >= 3 and (won + 1) * (total + 2) <= (total - losses + 1) * (won + lost + 2):
            reason = "试验表现未优于原版"
        else:
            reason = "优先原站位中的开局核心"
            selected.append(name)
        if total or won or lost or unknown:
            records[name] = dict(native=total, losses=losses, wins=won, failed=lost,
                                 pending=unknown, reason=reason)
    plan = dict(profile=profile, theme=book["theme"], opener=book["opener"], engine=engine,
                revision=book["revision"], difficulty=params["difficulty"], selected=selected,
                records=records)
    if book["theme"] == "Sami" and params["difficulty"] >= 0:
        from . import sami_learning
        plan["learning"] = sami_learning.review(base, episodes, plan, book["priority"], lower)
        blocked = plan["learning"]["blocked"]
        selected[:] = [name for name in selected if name not in blocked]
        for name, reason in blocked.items():
            if name in records:
                records[name]["reason"] = reason
        if trial := plan["learning"]["trial"]:
            selected.append(trial)
            if trial in records:
                records[trial]["reason"] = "单次试验，" + plan["learning"]["reason"]
    return plan


def prepare(folder, maa, params, engine, ticket=None, *, reference_engine=None):
    """A resume inherits the parent's exact experiment, including a legacy native run."""
    parent = ticket["run_id"] if ticket else ""
    if ticket:
        if not isinstance(parent, str) or not RUN.fullmatch(parent) or parent == folder.name:
            raise RuntimeError("续接局编号无效")
        prior = folder.parent / parent
        if not prior.is_dir() or prior.is_symlink():
            raise RuntimeError("续接原局不存在")
        plan = read_json(prior / PLAN)
        if plan is None:
            return None
        if plan.get("run") != parent or plan.get("theme") != params["theme"]:
            raise RuntimeError("续接原局主题或编号不一致")
        book = catalog(maa, plan["theme"], plan["opener"])
        if (plan["engine"] != engine or plan["revision"] != book["revision"]
                or not set(plan["selected"]) <= book["priority"].keys()):
            raise RuntimeError("内核或作业版本改变，无法原样续接")
    else:
        if type(params["difficulty"]) is not int or params["difficulty"] < -1:
            raise ValueError("新局需明确难度")
        book = catalog(maa, params["theme"], params["core_char_list"][0]["name"])
        plan = decide(folder.parent, book, params, reference_engine or engine)
        if reference_engine is not None:
            # Observe the same opener/overlay the normal worker would have chosen,
            # but never transfer its observations back into the normal profile.
            plan.update(reference_engine=reference_engine, engine=engine,
                        profile=stamp([params, engine, book["revision"]]))
    plan.update(run=folder.name, parent=parent)
    target = folder / "overlay/resource/roguelike" / plan["theme"] / "autopilot"
    if target.exists() or (folder / PLAN).exists():
        raise FileExistsError("本局已有部署方案")
    for name in plan["selected"]:
        write_json(target / (stamp(name) + ".json"), book["priority"][name])
    write_json(folder / PLAN, plan)
    return plan, book


def evaluate(folder, prepared):
    """Read a finished worker's evidence without changing its saved history."""
    plan, book = prepared
    events = [json.loads(line) for line in (folder / "events.ndjson").read_text(
        encoding="utf8").splitlines() if line.strip()]
    manifest, locations = {}, {}
    for name, original in book["original"].items():
        variant = "priority" if name in plan["selected"] else "official"
        data = book[variant][name] if variant == "priority" else original
        manifest[name] = dict(variant=variant, decision=True)
        locations[name] = [step["location"] for step in data.get("deploy_plan", []) for _ in step["groups"]]
    operators = []
    with (folder / "maa/debug/asst.log").open(encoding="utf8", errors="replace") as f:
        lines = f
        if plan["theme"] == "Sami":
            from . import sami_learning
            lines = sami_learning.observe(f, operators, plan["opener"])
        summary = summarize(events, lines, manifest, locations)
    settlements = [e for e in events if key(e) == "RoguelikeSettlement"]
    final = summary.get("settlement") or {}
    settled = (len(settlements) == 1 and type(final.get("difficulty")) is int
               and final["difficulty"] >= 0 and plan["difficulty"] in (-1, final["difficulty"])
               and type(final.get("game_pass")) is bool)
    valid = (summary["aligned"] and not summary["conflicting_flags"] and (not settlements or settled)
             and not (folder / "manual_result.json").exists())
    battles = []
    for b in summary["battles"]:
        name, variant = b["name"], b["variant"]
        eligible = (name in book["priority"] and b.get("entrance") == "normal"
                    and b["ended"] and b["outcome"] in ("win", "loss"))
        hit = (b["verified"] and not b.get("removals")
               and all(1 <= rank <= len(locations.get(name, [])) for _, rank in b.get("commands", [])))
        if variant == "priority":
            hit = hit and [plan["opener"], book["ranks"][name]] in b.get("commands", [])
        battles.append(dict(name=name, eligible=eligible, variant=variant,
                            outcome=b["outcome"] if hit else "unknown", result=b["outcome"],
                            source=b.get("deployment_source"), node=b.get("entrance")))
    row = dict(run=folder.name, parent=plan["parent"], profile=plan["profile"], selected=plan["selected"],
               actual_difficulty=final["difficulty"] if settled else None,
               game_pass=final["game_pass"] if settled and valid else None,
               opener=plan["opener"], started=summary["started"], settled=settled, valid=valid,
               aligned=summary["aligned"] and not summary["conflicting_flags"],
               core_seen=plan["opener"] in summary["opening_recruits"], battles=battles)
    if operators and summary["aligned"] and [o["name"] for o in operators] == [b["name"] for b in battles]:
        for battle, evidence in zip(battles, operators):
            battle["observations"] = evidence
    return row


def record(folder, prepared):
    row = evaluate(folder, prepared)
    write_json(folder / REPORT, row)
    return row


def preview_sami(base, maa, params, native):
    book = catalog(maa, "Sami", params["core_char_list"][0]["name"])
    print(f'银凇 · 原版 {len(book["original"])} 张 · 可调整顺序 {len(book["priority"])} 张')
    if (base / "resume.json").exists():
        print("检测到中断探索，续接沿用原局配置。以下只预览下一次新开局。")
    if params.get("difficulty") is None:
        print("尚未记录目标难度，新开局按实际入口核实。")
        return 0
    plan = decide(base, book, params, file_version(native / "MaaCore.dll"))
    print(f'目标难度 {plan["difficulty"]} · {params["squad"]} · {plan["opener"]}')
    for name, row in plan["records"].items():
        print(f'{name}  原版 {row["losses"]} 负 / {row["native"]} 场  {row["reason"]}')
    if learning := plan.get("learning"):
        print(f'同难度单关 {learning["local"]} 条，其中缺整局结算但有独立证据 {learning["recovered"]} 条'
              f'，相邻低难度参考 {learning["reference"]} 条')
        early = [(name, row.get("early_cooling_win", 0), row.get("early_cooling_loss", 0))
                 for name, row in learning["stages"].items()
                 if row.get("early_cooling_win") or row.get("early_cooling_loss")]
        if early:
            print("核心部署后 10 秒内出现连续冷却识别，期间无撤退调用",
                  "、".join(f"{name} {w}胜{l}负" for name, w, l in early))
        for name, reason in learning["blocked"].items():
            if name not in plan["records"]:
                print(name, reason)
        if learning["incompatible_reference"]:
            print("敌人总数无法对应，忽略低一级参考", "、".join(learning["incompatible_reference"]))
        if learning["trial"]:
            print("单次试验", learning["trial"], learning["reason"])
    print("本次调整（静态作业）", "、".join(plan["selected"]) or "无，同配置有效败绩未达到试验条件")
    return 0
