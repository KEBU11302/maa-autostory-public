"""Local-only observer. Never import the device layer, acquire game locks or issue input."""
import datetime as dt
import json
import math
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .runtime_state import identity_alive

ROOT = Path(__file__).resolve().parents[1] / "runtime"
ADDRESS = ("127.0.0.1", 18744)
TZ = dt.timezone(dt.timedelta(hours=8))
THEMES = {"Sami": "银凇止境", "BlackFlow": "黑流树海"}


def stamp(t):
    return dt.datetime.fromtimestamp(t, TZ).strftime("%m-%d %H:%M:%S")


def epoch(text):
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0


def read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(path.name)
    return data


def tail(path, size=262144):
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - size))
            return stream.read(size).decode("utf8", "replace").splitlines()
    except FileNotFoundError:
        return []


def battle(folder):
    rows = []
    floor = ""
    for line in tail(folder / "events.ndjson"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        d = event.get("details") or {}
        key = event.get("what") or d.get("task", "").split("@")[-1]
        if key == "NextLevel":
            floor = (d.get("result") or {}).get("text") or floor
        elif key == "BlackFlowRoutingDecision":
            floor = f"第 {d.get('floor')} 层"
        elif key == "StageInfo":
            rows.append(dict(time=stamp(epoch(event.get("time"))), name=d.get("name", "未知"), result="待核实"))
        elif rows and key in ("MissionCompletedFlag", "MissionFailedFlag"):
            rows[-1]["result"] = "通过" if key == "MissionCompletedFlag" else "失败"
    return floor, rows


def snapshot(root, now, alive=identity_alive):
    alerts = []
    def alert(code, reason, action, *paths):
        alerts.append(dict(code=code, reason=reason, action=action,
                           evidence=[str(p.relative_to(root)) for p in paths if p.is_file()]))

    worker = read(root / "worker.json")
    live = bool(worker and alive(worker))
    states = {"Sami": read(root / "sami/state.json"), "BlackFlow": read(root / "blackflow/loop.json")}
    theme = worker.get("chapter") if live else None
    if theme not in THEMES:
        theme = max(states, key=lambda k: epoch(states[k].get("updated")))
    state = states[theme]
    home = root / theme.lower()
    status = home / ("state.json" if theme == "Sami" else "loop.json")
    run = state.get("current" if theme == "BlackFlow" else "run_id") or ""
    if run and not re.fullmatch("[a-f0-9]{32}", run):
        raise ValueError("invalid run")
    folder = home / run
    evidence = (status, folder / "events.ndjson", folder / "maa/debug/asst.log", folder / "saved.png")
    floor, rows = battle(folder) if run else ("", [])
    ticket = read(home / "resume.json")
    phase = state.get("state")
    message = state.get("message", "")
    progress = epoch(state.get("updated"))
    if theme == "BlackFlow" and phase == "running" and run:
        child = read(folder / "state.json")
        progress = max(progress, epoch(child.get("updated")))
        message = child.get("message") or message
    age = max(0, int(now-progress)) if progress else None
    active = phase == "running" and alive(state)
    mode = "未运行"
    if (home / "STOP").exists() or (root / "care/PAUSE").exists():
        mode = "暂停标记存在"
    elif phase == "blocked" and message.startswith("已保存银凇探索") and ticket.get("run_id") == run:
        mode, floor = "已存档让行", ticket.get("floor", floor)
        if now > max(ticket.get("after", 0), progress) + 3600:
            alert("resume_late", "存档等待超过一小时", "先核实其他托管是否结束，再检查续跑进程。", *evidence, home/"resume.json")
    elif phase in ("blocked", "error"):
        mode = "中断"
        alert("interrupted", THEMES[theme]+"中断", "检查末次截图和核心日志，核实原局入口，避免重复开局。", *evidence)
    elif phase == "running":
        mode = "运行中" if active else "进程未确认"
        if not active and age is not None and age > 30:
            alert("worker_lost", "记录显示运行，但进程身份不匹配", "核实进程和前台，保留原局。", *evidence)
        elif active and age is not None and age >= 780:
            alert("stalled", "超过 13 分钟没有进度更新", "先排除长战斗、维护和用户操作，再判断是否恢复。", *evidence)
    elif phase == "waiting" or (home/"yielded").exists():
        mode = "等待其他任务"
    elif phase == "done":
        mode = "本轮结束"
    elif phase == "stopped":
        mode = "已停止"

    clock = dt.datetime.fromtimestamp(now, TZ)
    slot = (clock - dt.timedelta(hours=8)).strftime("%Y%m%d") + ("-08" if 8 <= clock.hour < 20 else "-20")
    evening = root / "care" / clock.strftime("%Y%m%d-20") / "result.json"
    if clock.hour == 19 and evening.is_file():
        slot = evening.parent.name
    result = root / "care" / slot / "result.json"
    care = read(result)
    count = sum(x.get("verified", 0) for x in care.get("fights", []))
    if care.get("state") == "stopped":
        alert("care_stopped", "日常中断", "核对最后一场结算与余额，再补剩余任务。", result, result.parent/"stopped.png")
    if care.get("state") == "running" and now-epoch(care.get("updated")) > 900:
        alert("care_stale", "日常超过 15 分钟无记录", "核对代理战斗和任务锁。", result)
    if active and care.get("state") == "running":
        alert("overlap", "肉鸽与日常同时标记为运行", "核对任务锁及两份记录，暂勿启动第二个任务。", status, result, root/"worker.json")
    shift_path = root/"shift243/schedule.json"
    shift = read(shift_path)
    when = "未启用"
    if shift.get("enabled") and not (shift_path.parent/"PAUSE").exists():
        duty = "换班" if shift.get("mid_done") else "整理宿舍"
        due = math.ceil(shift["switch_at" if shift.get("mid_done") else "rest_at"]/900)*900
        if shift.get("pending_rest"):
            duty, due = "安排宿舍", shift["switched_at"]
        when = stamp(due)+" "+duty
        if now-due > 900:
            alert("shift_late", duty+"已延误超过 15 分钟", "核对换班日志和当前页面，避免重复排班。", shift_path, shift_path.parent/"rotation.log")
    train = root/"mastery/state.json"
    mastery = read(train)
    eta = epoch(mastery.get("next_check_after"))
    target = mastery.get("active")
    training = "暂无在训记录"
    if target:
        training = f"{target[0]} · {target[1]} 技能专精 {target[2]}"
    if mastery.get("pending"):
        alert("pending", "训练启动待核实", "先回读训练室，禁止重复确认。", train)
    if target and eta and now-eta > 10800 and not (train.parent/"PAUSE").exists():
        alert("training_late", "训练预计结束后超过一个检查周期", "核实训练倒计时与人选。", train)
    return dict(time=stamp(now), theme=THEMES[theme], mode=mode, message=message[:180],
                run=run, age=age, floor=floor, owner=worker.get("chapter") if live else None,
                battles=rows[-10:], passed=sum(x["result"]=="通过" for x in rows), total=len(rows),
                care=dict(slot=slot, state=care.get("state"), count=count, spent=care.get("spent"),
                          remaining=care.get("remaining"), drops=care.get("drops", {})),
                shift=dict(team={1:"A", 2:"B"}.get(shift.get("active"), "未知"), next=when),
                mastery=dict(name=training, coach=mastery.get("coach"), eta=stamp(eta) if eta else None,
                             due=bool(eta and now>=eta)), alerts=alerts)
