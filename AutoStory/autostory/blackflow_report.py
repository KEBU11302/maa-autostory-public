"""Local HTML progress and per-profile evidence. No network or game controls."""
from __future__ import annotations

from collections import defaultdict
from html import escape
import json
import os
import re
from statistics import mean

from .blackflow_stats import focus_decision, samples, scored, select
from .common import now, read_json, write_json

LABELS = {"guard": "地面先手", "ranged": "高台先手", "native": "原版", "dynamic": "动态职业",
          "uncovered": "未覆盖",
          "win": "通过", "loss": "失败", "unknown": "待核验"}


def table(columns, rows):
    if not rows:
        return "<p>暂无符合条件的记录</p>"
    def row(values, tag):
        return "<tr>" + "".join(f"<{tag}>{escape(str(v))}</{tag}>" for v in values) + "</tr>"
    return ("<div><table><thead>" + row(columns, "th") + "</thead><tbody>"
            + "".join(row(values, "td") for values in rows) + "</tbody></table></div>")


def deployment_note(b, commands):
    notes = []
    if commands:
        notes.append(commands)
    if b.get("generic"):
        kind = {"handoff": "定点后通用接手", "interleaved": "定点与通用交错"}.get(
            b.get("deployment_source"), "混合部署" if commands else "通用选人")
        names = "、".join(b.get("generic_picks", [])[:3])
        notes.append(f'{kind} {b["generic"]} 次' + (f"（{names}）" if names else ""))
    if b.get("priority_pick"):
        notes.append("优先远程命令 " + b["priority_pick"])
    if b.get("waits"):
        notes.append(f'等费记录 {b["waits"]} 条')
    if b.get("removals"):
        notes.append(f'旧落点撤销 {b["removals"]} 次')
    if b.get("decision") and b.get("ended") and not b.get("verified"):
        notes.append("部署待核验，不计胜率")
    return " · ".join(notes) or "无指令证据"


def totals(rows):
    fights = [b for row in rows for b in row["battles"] if b["outcome"] != "unknown"]
    settlements = [r["settlement"] for r in rows]
    return [len(rows), f'{sum(b["outcome"] == "win" for b in fights)} / {len(fights)}',
            f'{mean(s["floor"] for s in settlements):.2f}',
            sum(s["boss"] > 0 for s in settlements),
            sum(s["game_pass"] is True for s in settlements)]


def publish(base, history, message, active=False, target=5):
    base.mkdir(parents=True, exist_ok=True)
    stamp = now()
    groups = defaultdict(list)
    for row in history:
        s = row.get("settlement") or {}
        if (row["state"] == "done" and row["started"] == 1 and s.get("difficulty") == target
                and row["core_seen"] and not row.get("conflicting_flags")
                and all(type(s.get(k)) is int for k in ("floor", "boss"))
                and isinstance(s.get("game_pass"), bool)):
            groups[(row["profile"], row["opener"], row.get("mode", "adaptive"),
                    row.get("route", "standard"))].append(row)
    overview, changes, recent, attempts = [], [], [], []
    for (profile, opener, mode, route), runs in groups.items():
        name = {"adaptive": "自动选策", "native": "原版对照", "reference": "历史原版",
                "focused": "自适应连刷"}[mode]
        if route == "no_employ_bonus":
            name += " · 应急助力不加分"
        overview.append([opener + " · " + name, profile[:6], *totals(runs)])
    incomplete = sum(r["state"] == "done" and r["started"] == 1 and not r.get("settlement")
                     for r in history)
    for profile, opener in sorted({(r["profile"], r["opener"]) for r in history}):
        focused = any(r["profile"] == profile and r.get("mode") == "focused" for r in history)
        history_slice = list(samples(history, profile, target, include_rejections=True, focused=focused))
        for name, rev in sorted({(b["name"], b["revision"]) for b in history_slice}):
            past = [b for b in history_slice if b["name"] == name and b["revision"] == rev]
            def score(v):
                items = [b for b in past if b["variant"] == v and scored(b)]
                return f'{sum(b["outcome"] == "win" for b in items)} / {len(items)}' if items else "—"
            suggestion = (focus_decision(past, name, rev)["variant"] if focused
                          else select(past, name, rev))
            rotating = past[-1].get("rotate") and suggestion != past[-1]["variant"]
            changes.append([opener + (" · 自适应" if focused else ""), name,
                            score("guard"), score("ranged"), score("native"),
                            sum(bool(b.get("costly")) for b in past if scored(b)),
                            "、".join(sorted({LABELS[b["variant"]] for b in past if b.get("blocked")})) or "—",
                            LABELS[suggestion] + ("（缺结算轮换）" if rotating else ""),
                            rev[:6], score("dynamic"), sum(bool(b.get("inconclusive")) for b in past)])
    for row in history[-12:][::-1]:
        if row["started"] == 1 and row.get("mode") != "reference":
            settlement = row.get("settlement") or {}
            flags = []
            if row.get("resumed"):
                flags.append("已续接")
            if row["state"] == "running":
                flags.append("进行中")
            elif row["state"] != "done":
                flags.append("中断")
            elif row.get("conflicting_flags"):
                flags.append("胜负标志冲突")
            elif not settlement:
                flags.append("已确认失败，缺少结算" if row.get("confirmed_defeat") else "缺少结算")
            elif type(settlement.get("game_pass")) is bool:
                flags.append("通关" if settlement["game_pass"] else "未通关")
            else:
                flags.append("结算不完整")
            if not row.get("core_seen") and (row["battles"] or row["state"] != "running"):
                flags.append("未核实指定干员")
            opening = row.get("opening_recruits", row.get("recruits", [])[:3])
            known = [b["outcome"] for b in row["battles"] if b["outcome"] in ("win", "loss")]
            attempts.append([row["started_at"][5:19].replace("T", " "), row["opener"],
                             "、".join(opening) or "—", f'{known.count("win")} / {len(known)}', " · ".join(flags)])
        for b in reversed(row["battles"]):
            commands = " → ".join(x[0] + ("（已撤销）" if i in b.get("voided", []) else "")
                                  for i, x in enumerate(b.get("commands", [])[:6]))
            hp = f'{b["hp_start"]} → {b["hp_last"]}' if "hp_drop" in b else "—"
            if hp != "—" and b["outcome"] == "loss":
                hp += "（仅采样）"
            kind = {"battle_normal": "普通", "battle_elite": "紧急", "hide_battle": "隐藏"}.get(b["node"], "其他")
            recent.append([(b["at"] or "")[5:19].replace("T", " "), b["floor"] or "—", b["name"],
                           kind, LABELS[b["variant"]], LABELS[b["outcome"]],
                           hp + (" 高损耗" if b.get("costly") else ""),
                           deployment_note(b, commands)])
    data = dict(updated=stamp, active=active, message=message, target=target,
                overview=overview, decisions=changes, recent=recent,
                incomplete=incomplete, attempts=attempts)
    write_json(base / "progress.json", data)
    write_page(base, data)


def route_details(base, current):
    if not re.fullmatch("[a-f0-9]{32}", current or ""):
        return {}
    try:
        with (base / current / "events.ndjson").open("rb") as events:
            events.seek(max(0, events.seek(0, 2) - 262144))
            lines = events.read().splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        if b"BlackFlowRoutingDecision" not in line:
            continue
        try:
            event = json.loads(line)
            d = event["details"]
            if event["what"] == "BlackFlowRoutingDecision" and type(d["floor"]) is int:
                return d
        except (ValueError, KeyError, TypeError):
            continue
    return {}


def route_title(d):
    return f'第 {d["floor"]} 层 · {d.get("node_name") or "选路"}' if d else "—"


def last_route(base, current):
    return route_title(route_details(base, current))


def route_note(d):
    if not d or "action_points_before" not in d:
        return ""
    reasons = {"risk_avoidance": "规避风险", "route_cost": "路线消耗", "preferred_goal": "偏好目标",
               "resource_reserve": "资源预留", "safety_fallback": "安全回退", "development": "发育",
               "tie_break": "同分择优"}
    parts = [reasons.get(d.get("reason_category"), "原生规划"),
             f'行动力 {d["action_points_before"]} → {d.get("action_points_after", "—")}',
             f'安全余量 {d.get("safety_margin", "—")}']
    alternatives = [str(row.get("node_type", "未知")) for row in (d.get("runners_up") or [])
                    if isinstance(row, dict)]
    if alternatives:
        parts.append("备选 " + "、".join(alternatives[:3]))
    if d.get("route_search_time_exhausted") or d.get("route_search_expansions_exhausted"):
        parts.append("路线搜索达到预算上限")
    return "<p>" + escape(" · ".join(parts)) + "</p>"


def _focus_table(base, loop):
    current = loop.get("current")
    if loop.get("mode") != "focused" or not re.fullmatch("[a-f0-9]{32}", current or ""):
        return ""
    manifest = read_json(base / current / "manifest.json", {})
    rows = []
    for name, entry in manifest.items():
        decision = entry.get("decision")
        if decision and (entry["variant"] != "native" or decision["native_losses"] >= 3):
            rows.append([name, f'{decision["native_losses"]} / {decision["native_total"]}',
                         LABELS[entry["variant"]], decision["reason"]])
    if not rows:
        return ""
    return ("<h2>自适应连刷 · 本局计划</h2>" +
            table(["地图", "原版失败 / 核实场次", "本局部署", "选用原因"], rows) +
            "<p>按本局开始前的普通作战记录选取。未列出的地图沿用原版，实际部署以战斗记录为准。</p>")


def write_page(base, data=None):
    if data is None:
        data = read_json(base / "progress.json", {})
    loop = read_json(base / "loop.json", {})
    stamp = data.get("updated", "")
    target = data.get("target", 5)
    overview, changes, recent, attempts = (data.get(k, []) for k in
                                          ("overview", "decisions", "recent", "attempts"))
    incomplete = data.get("incomplete", 0)
    message = data.get("message") or "等待 MAA 写入第一条探索记录"
    status = "运行中" if data.get("active") else "未运行"
    if "让行" in message and not data.get("active"):
        status = "已暂停"
        if attempts and attempts[0][-1] == "中断":
            attempts = [[*attempts[0][:-1], "暂停 · 已保留探索"], *attempts[1:]]
    if loop.get("state") == "running" and loop.get("updated", "") > stamp:
        status, message, stamp = "运行中", "正在准备下一局探索", loop["updated"]
    elif loop.get("updated", "") >= stamp and loop.get("state") in ("blocked", "stopped", "waiting", "between"):
        state = loop["state"]
        status = {"blocked": "已暂停", "stopped": "已停止", "waiting": "等待中", "between": "局间等待"}[state]
        if state == "blocked":
            if data.get("active") or "让行" not in message:
                message = "连刷已暂停，请检查游戏现场"
        else:
            message = loop["message"]
        stamp = loop["updated"]
    route = route_details(base, loop.get("current"))
    changes = [row + ["—"] * (11 - len(row)) for row in changes]
    metrics = [("本轮已结束", loop.get("completed", "—")), ("结局通关", loop.get("wins", "—")),
               ("开局核心", loop.get("opening", "—")), ("最近选路", route_title(route))]
    cards = "".join(f"<section>{label}<strong>{escape(str(value))}</strong></section>" for label, value in metrics)
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>黑流树海 · 实时进度</title>
<noscript><meta http-equiv="refresh" content="8"></noscript>
<style>
body{{background:#0e1c22;color:#eaf6f5;font:15px/1.6 "Microsoft YaHei",sans-serif;
margin:32px auto;padding:0 18px;max-width:1120px;font-variant-numeric:tabular-nums}}
small,p,th,section{{color:#afcaca}}h1{{font-size:clamp(22px,4vw,32px);margin:10px 0}}
h2{{font-size:18px;margin:24px 0 10px}}b{{margin-right:14px}}header{{display:flex;flex-wrap:wrap;justify-content:space-between}}
article{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:20px}}
div,section{{overflow:auto;background:#192f37;border-radius:10px}}
section{{padding:14px 18px;font-size:13px}}strong{{display:block;font-size:21px;color:#86efd2}}
table{{width:100%;border-collapse:collapse}}th{{font-weight:500;background:#213b44}}
td,th{{border-bottom:1px solid #2e4a51;text-align:left;padding:10px 14px;white-space:nowrap}}
tr:last-child td{{border:0}}p{{font-size:13px}}td:last-child{{white-space:normal;min-width:100px}}
@media(max-width:760px){{article{{grid-template-columns:repeat(2,1fr)}}strong{{font-size:17px}}section{{padding:10px}}}}
</style></head><body><main>
<header><small>集成战略　 /　 MAA 肉鸽进度</small><small>最后更新　{escape(stamp[:19].replace('T',' ') or '暂无')}　·　每 8 秒检查更新</small></header>
<h1>沉沦者的黑流树海</h1><b style="color:{'#82eac6' if status=='运行中' else '#ffd08a'}">● {status}</b>{escape(message)}
<article>{cards}</article>
{route_note(route)}
{_focus_table(base, loop)}
<h2>最近探索</h2>
{table(["开始时间","指定干员","开局招募记录","单关通过 / 已知","状态"], attempts[:5])}
<h2>最近战斗</h2>
{table(["进入时间","层","地图","节点","计划","单关结果","观测生命值","部署指令（前六次）"], recent[:30])}
<p>指令记录核心的操作尝试，不能证明实际落地。混合部署只评估开局策略，通用接手后的胜负也受后续操作影响。</p>
<h2>保密等级 {target} · 完整新局</h2>
{table(["方案","配置","结算局数","单关通过 / 已知","平均通过层数","击败首领的局数","通关局数"], overview)}
<p>另有 {incomplete} 局缺少完整结算，未计入上表。每局路线和招募可能不同，少量样本不足以证明胜率变化。</p>
<h2>单图优化 · 通过次数 / 已验证次数</h2>
{table(["开局","地图","地面先手","高台先手","原版","高损耗","异常停用","下次建议","策略版本","动态职业","部署待核验"], changes)}
<p>单图只统计已结算且能核对部署的普通作战。撤销落点后失败会停用对应方案。两次失败标志确认末关失守但缺少结算时，若部署可核对，下次试用其他可用方案，不计入胜率。</p>
</main><p id="notice" role="status" style="position:fixed;top:0;right:10px;background:#192f37"></p>
<script>
if (location.protocol === 'file:') {{
  setTimeout(() => location.reload(), 8000);
}} else {{
  async function refresh() {{
    try {{
      const response = await fetch(location.href, {{cache:'no-store'}});
      if (!response.ok) throw Error();
      const page = new DOMParser().parseFromString(await response.text(),'text/html');
      const next = page.querySelector('main'), current = document.querySelector('main');
      if (!next) throw Error();
      if (!current.isEqualNode(next)) current.replaceWith(next);
      document.getElementById('notice').textContent = '';
    }} catch {{
      document.getElementById('notice').textContent = '暂时无法连接本机进度页，已保留上次记录，正在重试。';
    }} finally {{ setTimeout(refresh, 8000); }}
  }}
  setTimeout(refresh, 8000);
}}
</script></body></html>"""
    temp = base / f"progress-{os.getpid()}.tmp"
    temp.write_text(doc, encoding="utf8")
    os.replace(temp, base / "实时进度.html")
