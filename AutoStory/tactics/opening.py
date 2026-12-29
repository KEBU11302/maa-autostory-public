"""Inspect one captured frame at a time. Debug-only, never attaches to Android."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter_ns

import cv2
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "_build-tactics"
RES = ROOT.parent / "resource"
ROLES = ("unknown", "pioneer", "warrior", "tank", "sniper", "caster",
         "medic", "support", "special", "drone")


def single_life(frame, tower):
    """Recognize the narrow red 1 beside the blue tower. Other values stay unknown."""
    if frame.shape != (720, 1280, 3):
        return False
    hits = cv2.matchTemplate(frame[:60, 400:1050], tower, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(hits)
    if not score >= .94:
        return False
    region = frame[y:y+35, x+440:x+540].astype(np.int16)
    b, g, r = cv2.split(region)
    mask = np.uint8((r-g >= 40) & (r-b >= 34) & (r >= 158))
    blobs = cv2.connectedComponentsWithStats(mask)[2][1:]
    if len(blobs) != 1:
        return False
    left, top, w, h, _ = blobs[0]
    if not (33 <= left <= 37 and 8 <= top <= 11 and 5 <= w <= 7 and 15 <= h <= 18):
        return False
    digit = mask[top:top+h, left:left+w]
    # Require a diagonal at the top and a straight right-hand stroke below it.
    return bool(digit[2:6, :2].any() and not digit[6:, :-3].any()
                and digit[6:, -3:].any(axis=1).all() and not digit[:2, :2].any())


def interpret(raw, one):
    """Identify a cost conflict by class. Never infer identity or lane coverage."""
    if len(raw) < 9 or (len(raw)-4) % 5:
        return dict(advice="unknown")
    kills, total, dp, active = raw[:4]
    if not (0 <= kills <= total and 0 < total <= 999 and 0 <= dp <= 999 and active in (0, 1)):
        return dict(advice="unknown")
    cards = []
    for i in range(4, len(raw), 5):
        role, cost, ready, cooling, x = raw[i:i+5]
        if not (0 <= role < len(ROLES) and ready in (0, 1) and cooling in (0, 1)
                and 0 <= x < 1280 and (not cards or x > cards[-1]["x"])):
            return dict(advice="unknown")
        cards.append(dict(role=ROLES[role], cost=cost, ready=bool(ready), cooling=bool(cooling), x=x))
    result = dict(kills=kills, total=total, dp=dp, pause_button=bool(active),
                  life=1 if one else None, cards=cards, advice="no_signal")
    if not one or kills or not active:
        return result
    tanks = [c for c in cards if c["role"] == "tank"]
    snipers = [c for c in cards if c["role"] == "sniper"]
    if len(tanks) == len(snipers) == 1:
        tank, sniper = tanks[0], snipers[0]
        if (tank["ready"] and not sniper["ready"] and not tank["cooling"] and not sniper["cooling"]
                and 0 < tank["cost"] <= dp < sniper["cost"] <= 99):
            result.update(advice="review_tank_first", missing_dp=sniper["cost"]-dp)
    return result


def run_pairs(run):
    sys.path.insert(0, str(ROOT))
    from autostory import tactics_report
    from tactics.deployment import collect_pairs

    run = run.resolve(strict=True)
    theme = {"sami": "Sami", "blackflow": "BlackFlow"}[run.parent.name]
    report = tactics_report.report(run, theme)
    chars = json.loads((RES / "battle_data.json").read_text(encoding="utf8"))["chars"]
    return collect_pairs(run / "maa/debug/tactics", report, chars)


def inspect_frames(work, paths, run):
    folder = BUILD / "bin/Debug"
    tower = cv2.imdecode(np.fromfile(RES / "template/Battle/BattleFlag/BattleHpFlag.png",
                                     np.uint8), cv2.IMREAD_COLOR)
    rows, checks = [], []
    pairs = run_pairs(run) if run else []
    paths = list(dict.fromkeys([*paths, *(p for pair in pairs for p in pair[2:])]))
    if not paths:
        raise ValueError("No complete aligned deployment captures")
    with os.add_dll_directory(str(folder)):
        dll = ctypes.WinDLL(str(folder / "MaaCore.dll"))
        for function, path in ((dll.AsstSetUserDir, work), (dll.AsstLoadResource, RES.parent)):
            function.argtypes = [ctypes.c_char_p]
            function.restype = ctypes.c_uint8
            if not function(str(path).encode()):
                raise RuntimeError(function.__name__)
        read = dll.AutoStoryOpening
        read.argtypes = (ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.c_int)
        read.restype = ctypes.c_int
        for path in paths:
            frame = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
            if frame is None or frame.shape != (720, 1280, 3):
                raise ValueError(f"Expected a 1280x720 capture: {path}")
            output = (ctypes.c_int * 164)()
            start = perf_counter_ns()
            count = read(frame.tobytes(), frame.nbytes, output, len(output))
            if not 0 <= count <= len(output):
                raise RuntimeError(f"Native analysis failed for {path}, status {count}")
            row = interpret(output[:count], single_life(frame, tower))
            rows.append(dict(file=str(path), debug_ms=round((perf_counter_ns()-start)/1e6, 2), **row))
        if pairs:
            from tactics.deployment import assess
            project = dll.AutoStoryTile
            project.argtypes = (ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int))
            project.restype = ctypes.c_int
            readings = dict(zip(paths, rows))
            for action, role, before, after in pairs:
                coords = (ctypes.c_int * 2)()
                ok = project(action["stage"].encode(), action["x"], action["y"], coords)
                frames = [cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR) for path in (before, after)]
                checks.append(assess(action, role, readings[before], readings[after], frames,
                                     list(coords) if ok else None))
    (work / "opening.json").write_text(json.dumps(dict(mode="offline", training_eligible=False,
        frames=rows, deployments=checks), ensure_ascii=False, indent=2), encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", type=Path, nargs="*")
    parser.add_argument("--run", type=Path, help="Path to one Sami or BlackFlow observation run")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.images and not args.run:
        parser.error("Provide one or more images or --run")
    if args.worker:
        inspect_frames(args.worker, args.images, args.run)
        return
    work = Path(tempfile.mkdtemp(prefix="opening-", dir=BUILD))
    print(work / "opening.json", flush=True)
    with (work / "debug.log").open("wb") as log:
        extra = ["--run", args.run] if args.run else []
        subprocess.run([sys.executable, "-X", "utf8", "-B", __file__, "--worker", work, *extra, *args.images],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    report = json.loads((work / "opening.json").read_text(encoding="utf8"))
    for row in report["frames"]:
        print(Path(row["file"]).name, row["advice"], row.get("dp"), row["debug_ms"])
    for row in report["deployments"]:
        print(row["stage"], row["requested"], row["status"], row.get("tile_change"))


if __name__ == "__main__":
    main()
