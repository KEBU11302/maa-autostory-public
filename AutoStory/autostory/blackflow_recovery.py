"""Eligibility checks and single-use entry points for resuming a BlackFlow trial."""
from __future__ import annotations

import json
import time

from .blackflow_stats import key
from .blackflow_watch import MAP_STALL, REPEAT_STALL
from .common import read_json, write_json

TARGET = 5
MAX_AGE = 20 * 60


def recent(path):
    # Windows last-write and Python wall-clock timestamps can differ by a
    # fraction of a millisecond immediately after the writer closes the file.
    return path.is_file() and -.01 <= time.time() - path.stat().st_mtime < MAX_AGE


def callback_records(path, markers):
    """Treat a truncated recovery log as missing evidence."""
    with path.open(encoding="utf8", errors="replace") as stream:
        for line in stream:
            if "append_callback | " not in line or not any(tag in line for tag in markers):
                continue
            try:
                record = json.loads(line[line.index("{"):])
            except ValueError:
                yield "", {}
                return
            yield line, record


def retryable_opening(folder, result, serial, *, paused=False):
    """Require a fresh handoff or an explicitly resumed matching loop interruption."""
    tickets = (folder / "resumed.json").exists()
    if (result.get("state") != "error" or result.get("started") != 1
            or result.get("entry_difficulty") != TARGET or result.get("battles") != []
            or result.get("recruits") != [] or result.get("settlement") is not None
            or (tickets and (not paused or not result.get("resumed") or (folder / "tickets_resumed.json").exists()))
            or (folder / "next.json").exists()):
        return False
    events = folder / "events.ndjson"
    debug = folder / "maa/debug/asst.log"
    if not events.is_file() or not debug.is_file():
        return False
    if paused:
        loop = read_json(folder.parent / "loop.json", {})
        state = read_json(folder / "state.json", {})
        if (loop.get("current") != folder.name or loop.get("state") != "running"
                or not loop.get("resume_from_ns") or loop["resume_from_ns"] != state.get("accepted_ns")
                or state.get("state") != "error" or not state.get("started")
                or state["started"] != result.get("started_at")):
            return False
    elif not recent(events):
        return False
    try:
        event = json.loads(events.read_text(encoding="utf8"))
    except ValueError:
        return False
    if not isinstance(event, dict) or key(event) != "StartExplore":
        return False
    connected = failed = False
    for line, record in callback_records(debug, ("ConnectionInfo ", "SubTaskError ")):
        if not line:
            return False
        info = record.get("details", {})
        if "ConnectionInfo " in line and "address" in info:
            if info["address"] != serial:
                return False
            connected = True
        if "SubTaskError " in line:
            tasks = ("BlackFlow@Roguelike@Begin",) if tickets else (
                "BlackFlow@Roguelike@SquadConfirmRewardPopup", "BlackFlow@Roguelike@LastRewardConfirm")
            failed = record.get("taskchain") == "Roguelike" and record.get("pre_task") in tasks
    return connected and failed


def opening_overlay(folder, roi):
    prefix = "BlackFlow@Roguelike@"
    # The difficulty plugin can click the card even with DoNothing. Accept the
    # recruitment page if the confirmation has already disappeared.
    rules = {
        prefix + "Begin": {"next": [prefix + "StartExplore"]},
        prefix + "StartExplore": {"template": prefix + "LastRewardConfirm.png",
                                  "action": "DoNothing", "roi": roi, "templThreshold": .92,
                                  "postDelay": 0, "next": [prefix + "RolesConfirm", prefix + "RecruitMain"]},
        prefix + "RolesConfirm": {"roi": roi, "templThreshold": .92, "maxTimes": 1, "exceededNext": []},
    }
    write_json(folder / "overlay/resource/tasks/roles_retry.json", rules)


def retryable_map(folder, result, serial):
    """A protected Stop on a planner dead end, never an abandoned or lost run."""
    if (result.get("state") != "done" or result.get("started") != 1 or result.get("settlement")
            or result.get("confirmed_defeat") or not result.get("aligned") or result.get("conflicting_flags")
            or result.get("entry_difficulty") != TARGET or (folder / "map_resumed.json").exists()
            or any(b["outcome"] != "win" for b in result["battles"])):
        return None
    debug = folder / "maa/debug/asst.log"
    if not recent(debug):
        return None
    connected = stopped = failed = False
    floor = None
    markers = ("ConnectionInfo ", "BlackFlowRoutingDecision", "BlackFlowStrategyResult", "ExitThenAbandon")
    for line, record in callback_records(debug, markers):
        if not line:
            return None
        details = record.get("details", {})
        if "ConnectionInfo " in line and "address" in details:
            if details["address"] != serial:
                return None
            connected = True
        if record.get("what") == "BlackFlowRoutingDecision":
            floor = details.get("floor")
            failed = stopped = False
        if record.get("what") == "BlackFlowStrategyResult":
            failed = (details.get("outcome") == "planning_failed"
                      and details.get("termination_reason") == "no eligible safe candidate")
            stopped = False
        if (failed and "SubTaskStart " in line and details.get("action") == "Stop"
                and details.get("task", "").split("@")[-1] == "ExitThenAbandon"):
            stopped = True
    if connected and failed and stopped and type(floor) is int and 1 <= floor <= 5:
        return floor
    return None


def employ_timeout(debug):
    """Match only exhaustion of the confirmation step after leaving an employ node."""
    exhausted = False
    with debug.open(encoding="utf8", errors="replace") as stream:
        for line in stream:
            if '"cur_task":' in line and '"cur_retry":' in line:
                exhausted = False
                if '"cur_task":"BlackFlow@Roguelike@EmployLeave"' in line:
                    try:
                        details = json.loads(line[line.index("{"):])["details"]
                        exhausted = (details["cur_retry"] == details["retry_times"] == 20
                                     and "BlackFlow@Roguelike@EmployLeaveConfirm" in details["to_be_recognized"])
                    except (KeyError, ValueError, TypeError):
                        return False
    return exhausted


def shop_timeout(folder):
    with (folder / "maa/debug/asst.log").open("rb") as f:
        f.seek(max(0, f.seek(0, 2) - 131072))
        rows = [line for line in f if b'"cur_retry":' in line and b'"cur_task":' in line]
    return bool(rows and all(key in rows[-1] for key in (
        b'"cur_task":"BlackFlow@Roguelike@ScrapTradeAction"', b'"cur_retry":20,"retry_times":20',
        b'"to_be_recognized":["BlackFlow@Roguelike@ScrapTradeBuyConfirm"]')))


def paused_floor(folder, result, serial):
    """Require a matching interruption, then let run_one recheck the live map twice."""
    loop = read_json(folder.parent / "loop.json", {})
    state = read_json(folder / "state.json", {})
    interrupted = state.get("state") == "stopped" and state.get("message") == "肉鸽已让行，保留当前探索"
    failed = state.get("state") == "error"
    if failed and REPEAT_STALL in str(state.get("message")):
        return None
    if (loop.get("current") != folder.name or not (interrupted or failed)
            or state.get("accepted_ns") not in (loop.get("resume_from_ns", loop.get("accepted_ns")), loop.get("accepted_ns"))
            or result.get("state") != state.get("state") or result.get("started") != 1
            or result.get("started_at") != state.get("started")
            or result.get("entry_difficulty") != TARGET or result.get("settlement")
            or result.get("confirmed_defeat") or not result.get("aligned")
            or result.get("conflicting_flags") or not result.get("core_seen")
            or any(b.get("outcome") != "win" for b in result["battles"])
            or (folder / "next.json").exists()):
        return None
    debug = folder / "maa/debug/asst.log"
    addresses = {r["details"]["address"] for _, r in callback_records(debug, ["ConnectionInfo "])
                 if "address" in r.get("details", {})}
    if addresses != {serial}:
        return None
    lines = (folder / "events.ndjson").read_text(encoding="utf8").splitlines()
    event = json.loads(lines[-1]) if lines else {}
    shop = event.get("details", {}).get("node_type") == "scrap_shop" and shop_timeout(folder)
    if (folder / "map_resumed.json").exists():
        previous = read_json(folder / "last_resume_event.json", {})
        if previous.get("time") == event.get("time") or (not previous and not shop):
            return None
    if failed:
        lost_focus = state.get("message") in ("设备或游戏不在前台", "等待网络恢复", "工作进程异常退出")
        if state.get("message") == MAP_STALL:
            proof = read_json(folder / "idle_map.json", {})
            if (result.get("mode") != "focused" or loop.get("mode") != "focused"
                    or loop.get("state") != "running" or type(proof.get("accepted_ns")) is not int
                    or proof.get("accepted_ns") != state.get("accepted_ns")
                    or proof.get("route") != event.get("details") or not recent(folder / "idle_map.json")
                    or (folder / "map_resumed.json").exists()):
                return None
        elif not (lost_focus or shop) and (event.get("details", {}).get("node_type") != "employ" or not employ_timeout(debug)):
            return None
    floor = event.get("details", {}).get("floor")
    if event.get("what") == "BlackFlowRoutingDecision" and type(floor) is int and 1 <= floor <= 5:
        return floor
    return None


def map_overlay(folder):
    prefix = "BlackFlow@Roguelike@"
    # Replace any prior role recovery entry. No click on the portal or a zoom toggle.
    write_json(folder / "overlay/resource/tasks/roles_retry.json", {
        prefix + "Begin": {"next": [prefix + "NextLevel"]},
        prefix + "StartExplore": {"action": "Stop", "next": []},
    })
