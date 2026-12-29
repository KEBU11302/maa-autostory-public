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
        last = None
        for last in events(part / filename):
            yield last
        if filename == "events.ndjson":
            manual = read_json(part / "manual_result.json", {})
            if (manual.get("success") is True and manual.get("stage")
                    and manual.get("evidence") == "manual-victory.png"
                    and (part / "manual-victory.png").is_file()):
                yield {"what": "ManualResult", "details": manual}
            proof = read_json(part / "sync_recovery.json", {})
            if (proof.get("success") is True and proof.get("stage")
                    and isinstance(proof.get("evidence"), str)
                    and BASE / proof["evidence"] == part / "after-sync.png"
                    and (part / "after-sync.png").is_file()):
                # Only attribute a missing CombatEnd to the last stage of this segment.
                interrupted = (last and last.get("what") == "StageInfo"
                               and last.get("details", {}).get("name") == proof["stage"]
                               and isinstance(proof.get("at"), str) and isinstance(last.get("time"), str)
                               and bool(last["time"]) and proof["at"] >= last["time"])
                yield {"what": "VerifiedSyncResult", "details": proof, "interrupted": bool(interrupted)}


def deployment_note(log):
    """A completed drag is an input attempt. Only a screenshot can prove placement."""
    if '"what":"StageInfo"' not in log:
        return ""
    battle = log.rsplit('"what":"StageInfo"', 1)[1]
    names = []
    waiting = ""
    swipes = None
    for line in battle.splitlines():
        if "BattleHelper::deploy_oper | enter" in line:
            swipes = 0
        elif swipes is not None and "Swipe with scaled coordinates" in line:
            swipes += 1
        elif "best deploy is " in line:
            match = re.search(r"best deploy is (.+?) with rank \d+( but now waiting for cost\.)?$", line)
            if match:
                waiting = match[1] if match[2] else ""
                if not waiting and swipes is not None and swipes >= 2:
                    names.append(match[1])
                swipes = None
    result = "已发送部署拖动　" + "、".join(names) if names else "暂无完整部署拖动记录"
    return result + ("　等待费用　" + waiting if waiting else "")


def snapshot():
    state = read_json(BASE / "state.json", {})
    supervisor = read_json(BASE / "supervisor.json", {})
    if (isinstance(supervisor, dict) and supervisor.get("action") == "supervisor"
            and supervisor.get("chapter") == "Sami" and identity_alive(supervisor)):
        state = dict(state, state="recovering" if supervisor.get("label") == "核实原局" else "waiting",
                     message=" · ".join(filter(None, (supervisor.get("label"), supervisor.get("message")))))
    elif state.get("state") == "running" and not identity_alive(state):
        state = dict(state, state="blocked", message="探索进程已结束，等待核实")
    run = state.get("run_id", "")
    if not re.fullmatch("[a-f0-9]{32}", run):
        if state.get("state") == "waiting":
            return dict(at=now(), run="", state="waiting", message=state["message"], version="等待启动",
                        floor="", fights=[], guards=[], difficulty="—", kills="", deploy="", task="", idle=0)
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
        elif (key == "ManualResult" and fights and fights[-1][2] in ("作战中", "待结算")
              and fights[-1][1] == detail["stage"]):
            fights[-1][2] = "胜利（手动接管）"
        elif key == "VerifiedSyncResult" and fights and fights[-1][1] == detail["stage"]:
            if fights[-1][2] == "待结算":
                fights[-1][2] = "胜利"
            elif fights[-1][2] == "作战中" and event.get("interrupted"):
                fights[-1][2] = "胜利（画面复核）"
        elif fights and key in RESULT:
            old = fights[-1][2]
            fights[-1][2] = RESULT[key] if old in ("作战中", "待结算", RESULT[key]) else "待核实"
    # A stage start without a result is only live while its worker is still running.
    for index, fight in enumerate(fights):
        if fight[2] in ("作战中", "待结算") and (index != len(fights) - 1 or state.get("state") != "running"):
            fight[2] = "待核实"
    guards = []
    for e in history(folder, "guard.ndjson"):
        phase = "编队" if e.get("what") == "SamiFormationGuard" else "技能页"
        d = e["details"]
        status = "已识别" if d.get("confirmed") else "未确认"
        extra = f"点击 {d['clicks']} 次" if "clicks" in d else ("已复查" if d.get("rechecked") else "首次识别")
        guards.append([e["time"][11:19], phase, status, extra])
    log = folder / "maa/debug/asst.log"
    tail, idle = "", 0
    if log.is_file():
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 384 * 1024))
            tail = f.read().decode("utf8", errors="replace")
        idle = round(time.time() - log.stat().st_mtime)
    recent = re.findall(r'SubTaskCompleted .*?"task":"([^"]+)"', tail)
    numbers = re.findall(r'\[(\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d))\..*?Kills: (\d+ / \d+)', tail)
    kills = ""
    deploy = ""
    if tail and fights and fights[-1][2] == "作战中" and state.get("state") == "running":
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 4 * 1024**2))
            deploy = deployment_note(f.read().decode("utf8", errors="replace"))
    if fights and fights[-1][2] == "作战中" and numbers and numbers[-1][1] >= fights[-1][0]:
        kills = numbers[-1][2]
    params = read_json(folder / "params.json", {})
    difficulty = params.get("difficulty")
    if difficulty == -1:
        difficulty = read_json(BASE / "difficulty.json", {}).get("target")
    return dict(at=now(), run=run, state=state.get("state"), message=state.get("message", ""),
                version=read_json(folder / "maa/native.json", {}).get("version", "默认内核"),
                floor=floor, fights=fights, guards=guards, difficulty=difficulty, kills=kills, deploy=deploy,
                task=recent[-1] if recent else "", idle=idle)


def page(data):
    def esc(s):
        return html.escape(str(s))

    def rows(items, fallback):
        return "".join("<tr>" + "".join(f"<td>{esc(x)}</td>" for x in row) + "</tr>"
                       for row in reversed(items)) or f'<tr><td>{fallback}</td></tr>'

    fights = data["fights"]
    wins = sum(row[2].startswith("胜利") for row in fights)
    manual = sum(row[2] == "胜利（手动接管）" for row in fights)
    losses = sum(row[2] == "失败" for row in fights)
    refresh = '<meta http-equiv="refresh" content="5">' if data["watching"] else ""
    message = data["message"].strip()
    stage_label = "作战中 · " if data["state"] == "running" else "最近作战 · "
    message = {"StartExplore": "开始探索", "MissionCompletedFlag": "上一场胜利",
               "MissionFailedFlag": "上一场失败", "NextLevel": "进入新楼层",
               "RoguelikeCombatEnd": "战斗结束，等待结算"}.get(message, message.replace("StageInfo ", stage_label))
    line = (f'最近任务　{esc(data["task"])}　 ·　日志距今 {data["idle"]} 秒'
            if data["state"] == "running" else "未占用模拟器，已保留本局记录")
    if data["state"] == "recovering":
        line = "正在核实原局，禁止新开探索"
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
<br><small>{line}</small>{'<br>'+esc(data['deploy']) if data.get('deploy') else ''}</section>
<h2>本局战斗　{wins} 胜　{losses} 负　<small>含手动接管 {manual} 场</small></h2><table>{rows(fights, "等待首战")}</table>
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
            elif data["state"] in ("waiting", "recovering"):
                health = "主循环托管中"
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
