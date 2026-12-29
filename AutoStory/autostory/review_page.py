"""HTML for the on-demand local review. No raw file names or device identifiers."""
from html import escape

from . import ops, rogue_review
from .common import now


def _when(at):
    stamp = ops._stamp(at)
    return stamp.strftime('%m-%d %H:%M') if stamp else '时间未知'


def _difficulty(row):
    return '难度未核实' if row['difficulty'] is None else f'难度 {row["difficulty"]}'


def _table(columns, rows):
    head = ''.join(f'<th>{item}</th>' for item in columns)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(str(value))}</td>' for value in row) + '</tr>'
                   for row in rows)
    return (f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{body}</tbody></table></div>')


def _summary(row):
    pct = row['loss_pct']
    return [row['wins'], row['losses'], row['pending'], row['manual'],
            f'{pct:.1f}%' if pct is not None else '—']


def _panel(theme, report):
    if not report['stages'] and not report['incidents'] and not report['settled']:
        return f'<article><h2>{report["theme"]}</h2><p>还没有可复盘的记录。</p></article>'
    rows = report['stages']
    losses = report['losses']
    top = [row for row in rows if row['losses']][:5]
    bars = []
    for row in top:
        n = row['losses']
        bars.append(f'<li><span>{escape(row["name"])}</span>'
                    f'<span class="track"><i style="width:{100*n/top[0]["losses"]:.2f}%"></i></span>'
                    f'<b>{n} 负</b><small>{row["wins"]} 胜 · {row["pending"]} 待核实</small></li>')
    if top:
        priority = report['focus'][:2]
        if priority:
            focus = '优先复查 ' + '、'.join(
                f'{escape(row["name"])}（{escape(row["opener"])}，难度 {row["difficulty"]}，'
                f'{row["wins"]} 胜 {row["losses"]} 负）' for row in priority) + '。'
        elif any(row['losses'] >= 3 and row['loss_pct'] is not None for row in rows):
            name = next(row['name'] for row in rows if row['losses'] >= 3 and row['loss_pct'] is not None)
            focus = f'优先复查 {escape(name)} 的原始记录。同首发、同难度样本不足，暂不建议调整作业。'
        else:
            focus = '单关重复失败的证据不足，暂不推荐调整作业。'
        ranking = f'<h3>失败次数最多的关卡</h3><ol>{"".join(bars)}</ol><p>{focus}</p>'
    else:
        ranking = '<p>还没有明确的单关失败记录。</p>'
    diagnostics = []
    for issue in report['incidents']:
        action = '已续接并进入战斗' if issue['resumed'] else '未确认续接，先核对地图和原局入口'
        diagnostics.append(f'{_when(issue["at"])} · {escape(issue["floor"])} 换层后识别重试'
                           f' {issue["retries"]} 次耗尽。{action}。')
    if report['checks']:
        diagnostics.append(f'编队与技能复查 {report["checks"]} 次，未确认 {report["unconfirmed"]} 次。')
    if report['voided']:
        diagnostics.append(f'{report["voided"]} 场出现部署指令失效记录，需结合战斗画面确认原因。')
    notes = ''.join(f'<p class="note">{line}</p>' for line in diagnostics)
    columns = ['胜', '负', '待核实', '手动', '败率']
    stages = _table(['关卡', *columns, '部署异常'],
                    [[s['name'], *_summary(s), s['voided']] for s in rows])
    setups = _table(['计划首发', '结算难度', *columns],
                    [[s['opener'] or '未知', _difficulty(s), *_summary(s)] for s in report['setups']])
    recent = _table(['开战时间', '关卡', '计划首发', '结算难度', '部署异常'],
                    [[_when(s['at']), s['name'], s['opener'] or '未知', _difficulty(s),
                      '有' if s['voided'] else '—'] for s in report['recent']])
    history = (f'<details id="{theme}-recent"><summary>最近的单关失败</summary>{recent}</details>'
               if losses else '')
    return f"""<article>
<h2>{report['theme']}</h2>
<div class="line"><strong>{report['wins']} 胜</strong><b>{losses} 负</b>
<span>{report['pending']} 待核实</span><span>{report['manual']} 手动</span></div>
<p class="sub">整局结算 {report['settled']} 次，其中通关 {report['cleared']} 次。
另有 {report['incomplete']} 组记录未确认结算。</p>
{notes}{ranking}
{history}
<details id="{theme}-stages"><summary>全部 {len(rows)} 个关卡</summary>{stages}</details>
<details id="{theme}-setups"><summary>按计划首发与结算难度查看</summary>{setups}</details>
<p class="sub">已读取 {report['segments']} 个任务目录，超出范围 {report['omitted']} 个。</p>
</article>"""


def render(data):
    reports = rogue_review.collect(data)
    panels = ''.join(_panel(k, report) for k, report in zip(rogue_review.THEMES, reports))
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>肉鸽复盘 · AutoStory</title><style>{ops._STYLE}{_CSS}</style></head>
<body><main>
<header><div><h1>肉鸽复盘</h1><p class="sub">{_when(now())} 更新 · 每分钟刷新</p></div>
<a class="task-link" href="/">← 值班台</a></header>
<p class="alerts" id="notice" role="status" hidden></p>
<div class="panels">{panels}</div>
<footer>每个主题取最近 {rogue_review.LIMIT} 个任务目录。续接记录按原局合并，单关与整局分开统计。
单关需有战斗结束及一致的胜负标记。手动接管、冲突和待核实场次不计入败率。
明确胜负少于 3 场或不超过其余样本时，败率显示为横线。
分组比较要求同关卡、计划首发和结算难度，每局同图只出现一次，至少 4 场、3 负且败率达到 60%。
实际选策还需核对资源版本和部署指令。
首发取自开局配置，实际招募和技能释放需另行核实。</footer>
</main><script src="/refresh.js"></script></body></html>"""


_CSS = """
.panels {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(445px,100%),1fr)); gap:18px}
article {background:var(--panel); border:1px solid var(--line); border-radius:14px; min-width:0;
         padding:clamp(14px,2vw,24px); overflow-wrap:anywhere}
h2 {font-size:20px} h3 {font-size:14px; margin:22px 0 8px}
.line {display:flex; flex-wrap:wrap; align-items:baseline; gap:4px 16px; margin:12px 0}
.line strong,.line b {font-size:24px} strong,summary {color:var(--accent)}
b {color:var(--err)} small,.line span {color:var(--muted)}
.note {border-left:2px solid var(--warn); padding-left:12px; font-size:14px}
ol {padding:0; margin:0} ol li {display:grid; grid-template-columns:7em 1fr 4em; gap:6px;
  align-items:center; padding:6px 0; font-variant-numeric:tabular-nums}
li b {text-align:right} li small {grid-column:2/4; line-height:1.1}
.track,i {display:block; height:6px; background:var(--line); border-radius:4px}
i {background:var(--err)} details {border-top:1px solid var(--line)}
summary {cursor:pointer; padding:11px 0} .scroll {overflow-x:auto}
table {width:100%; white-space:nowrap; border-collapse:collapse; font-size:13px}
th,td {padding:7px; text-align:right; border-bottom:1px solid var(--line)}
th:first-child,td:first-child {text-align:left} th {color:var(--muted)}
"""
