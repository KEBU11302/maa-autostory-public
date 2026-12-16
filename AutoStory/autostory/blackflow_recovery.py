"""Eligibility checks and single-use entry points for resuming a BlackFlow trial."""
from __future__ import annotations

import json
import time

from .blackflow_stats import key
from .common import write_json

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


def retryable_opening(folder, result, serial):
    """Only a fresh, failed handoff between squad selection and first recruitment."""
    if (result.get("state") != "error" or result.get("started") != 1
            or result.get("entry_difficulty") != TARGET or result.get("battles") != []
            or result.get("recruits") != [] or result.get("settlement") is not None
            or (folder / "resumed.json").exists() or (folder / "next.json").exists()):
        return False
    events = folder / "events.ndjson"
    debug = folder / "maa/debug/asst.log"
    if not recent(events) or not debug.is_file():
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
            failed = (record.get("taskchain") == "Roguelike"
                      and record.get("pre_task") == "BlackFlow@Roguelike@SquadConfirmRewardPopup")
    return connected and failed


def opening_overlay(folder, roi):
    prefix = "BlackFlow@Roguelike@"
    # A new MaaCore instance initializes its opening recruitment state on the
    # StartExplore callback. Match the selected card without touching the game.
    # The next step alone can click, inside the double-checked card.
    rules = {
        prefix + "Begin": {"next": [prefix + "StartExplore"]},
        prefix + "StartExplore": {"template": prefix + "LastRewardConfirm.png",
                                  "action": "DoNothing", "roi": roi, "templThreshold": .92,
                                  "postDelay": 0, "next": [prefix + "RolesConfirm"]},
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


def map_overlay(folder):
    prefix = "BlackFlow@Roguelike@"
    # Replace any prior role recovery entry. No click on the portal or a zoom toggle.
    write_json(folder / "overlay/resource/tasks/roles_retry.json", {
        prefix + "Begin": {"next": [prefix + "NextLevel"]},
        prefix + "StartExplore": {"action": "Stop", "next": []},
    })
