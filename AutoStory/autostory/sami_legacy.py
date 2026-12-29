"""Read evidence for an old Sami worker that ended on RecruitWithoutButton.

Only the legacy guard1 completion record is eligible. No device operations here.
"""
import datetime as dt
import json
import re

from . import sami_native
from .common import read_json
from .rogue_checkpoint import TERMINAL, bound
from .rogue_evidence import key

MESSAGES = {"TaskChainStart": 10001, "TaskChainCompleted": 10002, "TaskChainError": 10000,
            "TaskChainStopped": 10004, "SubTaskCompleted": 20002, "SubTaskExtraInfo": 20003}
SAVED_KEYS = {"StartExplore", "NextLevel", "StageInfo", "RoguelikeCombatEnd", "MissionCompletedFlag"}


def callbacks(lines, pid):
    for line in lines:
        head, separator, payload = line.partition("Assistant::append_callback | ")
        if not separator:
            continue
        name, _, data = payload.partition(" ")
        if name not in MESSAGES:
            continue
        event = json.loads(data)
        if (f"[Px{pid}]" not in head or event.get("taskchain") != "Roguelike"
                or "msg" in event or "time" in event):
            raise ValueError("日志存在其他任务")
        yield dict(msg=MESSAGES[name], **event)


def match(events, sparse, floors, recruit_floor):
    if (not events or not sparse or events[0]["msg"] != 10001 or events[-1]["msg"] != 10002
            or sum(e["msg"] == 10002 for e in events) != 1 or not events[0].get("uuid")
            or any(e.get("uuid") != events[0]["uuid"] or e["msg"] in (10000, 10004)
                   or key(e) in TERMINAL for e in events)
            or not bound(events, "Sami", False) or key(events[-2]) != "ExceededLimit"
            or key(sparse[-1]) != "MissionCompletedFlag"):
        return None
    expected = [{k: v for k, v in e.items() if k != "time"} for e in sparse]
    if [e for e in events if key(e) in SAVED_KEYS] != expected:
        return None
    end = events[-2]
    details = end.get("details", {})
    if (end.get("first") != ["Sami@Roguelike@Begin"] or details.get("task") != "RecruitWithoutButton"
            or details.get("max_times") != 10 or details.get("exec_times") != 10
            or [key(e) for e in events[-12:-2]] != ["RecruitWithoutButton"] * 10):
        return None
    return recruit_floor(events, {}, floors)


def delayed_recruit(events, ticket, limit):
    """A resumed selection may finish on the server after the local click guard stops."""
    if (not ticket.get("recruit_retry") or ticket.get("live") != "recruit"
            or not bound(events, "Sami", True)
            or any(key(e) in TERMINAL or key(e) in ("StageInfo", "NextLevel")
                   or e.get("msg") in (10000, 10002) for e in events)):
        return False
    steps = [key(e) for e in events if e.get("msg") == 20002
             and e.get("first") == ["Sami@Roguelike@Begin"] and key(e) != "NextAfterLoadingText"]
    return (steps[:3] == ["Begin", "ChooseOperFlag", "ChooseOper"]
            and len(steps) >= 3 + limit and set(steps[3:]) == {"ChooseOperConfirm"})


def chosen_supporter(folder, chars):
    """Use the one explicit MAA selection, never an OCR guess from a list of candidates."""
    choices = []
    try:
        with (folder / "maa/debug/asst.log").open(encoding="utf8", errors="replace") as lines:
            for line in lines:
                if "RoguelikeRecruitTaskPlugin::select_oper | Choose oper: " in line:
                    choices.append(line.split("Choose oper: ", 1)[1].partition(" ( elite ")[0].strip())
    except OSError:
        return None
    if len(choices) != 1:
        return None
    matches = [row for row in chars.values() if row.get("name") == choices[0]
               and row.get("profession") == "SUPPORT" and row.get("name_en")]
    if len(matches) == 1:
        return matches[0]["name"], matches[0]["name_en"].upper()


def candidate(base, state, floors, recruit_floor, native):
    """A candidate is insufficient to resume. Independently verify live portal and scene."""
    run = state.get("run_id")
    if (state.get("state") != "done" or state.get("chapter") != "Sami"
            or state.get("action") != "roguelike" or state.get("message") != "本轮结束，复核入口"
            or not isinstance(run, str) or not re.fullmatch("[0-9a-f]{32}", run)
            or type(state.get("pid")) is not int or state["pid"] <= 0 or not native):
        return None
    folder = base / run
    if (folder.is_symlink() or not folder.is_dir() or (base / "resume.json").exists()
            or any((folder / name).exists() for name in (
                "resumed.json", "terminal.json", "manual_result.json", "tactics-engine.json",
                "rogue_plan.json", "rogue_result.json", "sync_recovery.json"))):
        return None
    try:
        start = dt.datetime.fromisoformat(state["started"])
        finish = dt.datetime.fromisoformat(state["updated"])
        params = read_json(folder / "params.json")
        info = read_json(folder / "maa/native.json")
        difficulty = params["difficulty"]
        if (not 0 < (finish - start).total_seconds() <= 5400 or params["theme"] != "Sami"
                or params["mode"] != 0 or params["starts_count"] != 1
                or type(difficulty) is not int or not 0 <= difficulty <= 15
                or info["version"] != sami_native.VERSION
                or info["sha256"] != sami_native.digest(native / "MaaCore.dll")
                or any(info["paths"][name] != str(native / name) for name in sami_native.PRIVATE)):
            return None
        sparse = [json.loads(line) for line in (folder / "events.ndjson").read_text(
            encoding="utf8").splitlines() if line.strip()]
        if not all(start <= dt.datetime.fromisoformat(e["time"]) <= finish for e in sparse):
            return None
        with (folder / "maa/debug/asst.log").open(encoding="utf8", errors="replace") as stream:
            events = list(callbacks(stream, state["pid"]))
        floor = match(events, sparse, floors, recruit_floor)
        if floor:
            return dict(run_id=run, floor=floor, date=start.strftime("%Y/%m/%d"), difficulty=difficulty,
                        legacy_limit=True, recruit_retry=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        return None
    return None
