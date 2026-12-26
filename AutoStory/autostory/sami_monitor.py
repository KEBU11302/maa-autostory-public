"""Observe one Sami loop and publish a local page. No emulator calls or input."""
import argparse
import html
import json
import re
import time

from .common import DATA, now, read_json, write_json
from .runtime_state import identity_alive, process_creation_marker

BASE = DATA / "sami"
PAGE = BASE / "银凇实时进度.html"
RESULT = {"MissionCompletedFlag": "胜利", "MissionFailedFlag": "失败"}


def events(path):
    if path.is_file():
        for text in path.read_text(encoding="utf8", errors="replace").splitlines():
            try:
                yield json.loads(text)
            except ValueError:
                continue


def history(folder, filename):
    chain = []
    while folder not in chain:
        chain.append(folder)
        parent = read_json(folder / "resumed.json", {}).get("run_id", "")
        if not re.fullmatch("[a-f0-9]{32}", parent):
            break
        folder = BASE / parent
    for part in reversed(chain):
        yield from events(part / filename)
        if filename == "events.ndjson":
            proof = read_json(part / "sync_recovery.json", {})
            if (proof.get("success") is True and proof.get("stage")
                    and proof.get("evidence") and (BASE / proof["evidence"]).is_file()):
                yield {"what": "VerifiedSyncResult", "details": proof}


def snapshot():
    state = read_json(BASE / "state.json", {})
    run = state.get("run_id", "")
    if not re.fullmatch("[a-f0-9]{32}", run):
        raise ValueError("无有效探索记录")
    folder = BASE / run
    floor = read_json(folder / "resumed.json", {}).get("floor", "")
    fights = []
    for event in history(folder, "events.ndjson"):
        detail = event.get("details", {})
        key = event.get("what") or detail.get("task", "").split("@")[-1]
        if key == "NextLevel":
            floor = detail.get("result", {}).get("text") or floor
        elif key == "StageInfo":
            fights.append([event["time"][11:19], detail.get("name", ""), "作战中"])
        elif fights and key == "RoguelikeCombatEnd" and fights[-1][2] == "作战中":
            fights[-1][2] = "待结算"
        elif (key == "VerifiedSyncResult" and fights and fights[-1][2] == "待结算"
              and fights[-1][1] == detail["stage"]):
            fights[-1][2] = "胜利"
        elif fights and key in RESULT:
            old = fights[-1][2]
            fights[-1][2] = RESULT[key] if old in ("作战中", "待结算", RESULT[key]) else "待核实"
    guards = []
    for e in history(folder, "guard.ndjson"):
        phase = "编队" if e.get("what") == "SamiFormationGuard" else "技能页"
        d = e["details"]
        status = "已识别" if d.get("confirmed") else "未确认"
        extra = f"点击 {d['clicks']} 次" if "clicks" in d else ("已复查" if d.get("rechecked") else "首次识别")
        guards.append([e["time"][11:19], phase, status, extra])
    log = folder / "maa/debug/asst.log"
    with log.open("rb") as f:
        f.seek(max(0, log.stat().st_size - 384 * 1024))
        tail = f.read().decode("utf8", errors="replace")
    recent = re.findall(r'SubTaskCompleted .*?"task":"([^"]+)"', tail)
    numbers = re.findall(r'\[(\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d))\..*?Kills: (\d+ / \d+)', tail)
    kills = ""
    if fights and fights[-1][2] == "作战中" and numbers and numbers[-1][1] >= fights[-1][0]:
        kills = numbers[-1][2]
    params = read_json(folder / "params.json", {})
    difficulty = params.get("difficulty")
    if difficulty == -1:
        difficulty = read_json(BASE / "difficulty.json", {}).get("target")
    return dict(at=now(), run=run, state=state.get("state"), message=state.get("message", ""),
                version=read_json(folder / "maa/native.json", {}).get("version", "默认内核"),
                floor=floor, fights=fights, guards=guards, difficulty=difficulty, kills=kills,
                task=recent[-1] if recent else "", idle=round(time.time() - log.stat().st_mtime))


def page(data):
    def esc(s):
        return html.escape(str(s))

    def rows(items, fallback):
        return "".join("<tr>" + "".join(f"<td>{esc(x)}</td>" for x in row) + "</tr>"
                       for row in reversed(items)) or f'<tr><td>{fallback}</td></tr>'

    fights = data["fights"]
    wins = sum(row[2] == "胜利" for row in fights)
    losses = sum(row[2] == "失败" for row in fights)
    refresh = '<meta http-equiv="refresh" content="5">' if data["watching"] else ""
    message = data["message"].strip()
    message = {"StartExplore": "开始探索", "MissionCompletedFlag": "上一场胜利",
               "MissionFailedFlag": "上一场失败", "NextLevel": "进入新楼层",
               "RoguelikeCombatEnd": "战斗结束，等待结算"}.get(message, message.replace("StageInfo ", "作战中 · "))
    line = (f'最近任务　{esc(data["task"])}　 ·　日志距今 {data["idle"]} 秒'
            if data["state"] == "running" else "未占用模拟器，已保留本局记录")
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>银凇止境 · 实时进度</title><style>
body{{background:#101c32;color:#edf8ff;font:16px/1.7 'Microsoft YaHei',sans-serif;max-width:780px;margin:5vh auto;padding:0 6vw}}
header,small{{color:#a5c4db}} b{{color:#64e8d9}}h1{{font-size:30px}}h2{{font-size:18px;margin-top:2em}}
table{{border-collapse:collapse;width:100%}}td{{padding:9px;border-bottom:1px solid #32405a}}
td:first-child{{color:#abc5db}}td:last-child{{text-align:right}}section{{background:#1a3050;padding:18px 22px;border-radius:12px}}
</style><header>探索者的银凇止境　 /　{esc(data["version"])}　 /　{esc(data["at"][11:19])} 更新</header>
<h1>目标难度 {esc(data["difficulty"])}　{esc(data["floor"])}</h1>
<section><b>{esc(data["health"])}</b>　{esc(message)}　{esc(data["kills"])}
<br><small>{line}</small></section>
<h2>本局战斗　{wins} 胜　{losses} 负</h2><table>{rows(fights, "等待首战")}</table>
<h2>维什戴尔复查</h2><table>{rows(data["guards"][-8:], "本局尚未收到重选复查记录")}</table>
<p><small>运行编号　{esc(data["run"])}<br>仅统计明确结算的战斗。续接保留本局战绩，换局时重新统计。</small></p></html>"""


def main(pid):
    marker = process_creation_marker(pid)
    if marker is None:
        raise SystemExit("连刷进程不存在")
    identity = dict(pid=pid, pid_created=marker)
    last = None
    changed = time.monotonic()
    while True:
        alive = identity_alive(identity)
        try:
            data = snapshot()
            progress = (data["run"], data["message"], data["kills"], data["task"], len(data["guards"]))
            if progress != last:
                changed, last = time.monotonic(), progress
            data["watching"] = alive
            if not alive:
                health = "连刷进程已结束"
            elif data["state"] != "running":
                health = "等待续接或下一局"
            elif data["idle"] > 60 or time.monotonic() - changed > 150:
                health = "长时间没有进展，需核实"
            else:
                health = "运行中"
            data["health"] = health
            write_json(BASE / "monitor.json", data)
            temp = PAGE.with_suffix(".tmp")
            temp.write_text(page(data), encoding="utf8")
            temp.replace(PAGE)
        except (OSError, ValueError, KeyError) as e:
            print(now(), e, flush=True)
        if not alive:
            break
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("pid", type=int)
    main(parser.parse_args().pid)
