"""One isolated observation run per theme. Never initiate or resume gameplay here."""
from __future__ import annotations

import os
import re
import sys

from . import sami_native
from .common import DATA, MAA, ROOT, read_json, write_json

LEGACY_HOME = ROOT / "native" / "tactics-v1"
LEGACY_VERSION = "v6.21.1-tactics.observer1"
GUARD_HOME = ROOT / "native" / "tactics-v2"
GUARD_VERSION = "v6.21.1-tactics.guard2"
RELIEF_HOME = ROOT / "native" / "tactics-v3"
RELIEF_VERSION = "v6.21.1-tactics.relief3"
PACE_HOME = ROOT / "native" / "tactics-v4"
PACE_VERSION = "v6.21.1-tactics.pace4"
HOME = ROOT / "native" / "tactics-v5"
VERSION = "v6.21.1-tactics.opening5"
THEMES = ("Sami", "BlackFlow")
PIN = "tactics-engine.json"
HUD = tuple("resource/template/Battle/BattleFlag/" + f + ".png"
            for f in ("BattleHpFlag", "BattleHpFlag2", "BattleKillsFlag", "BattleOfficiallyBegin"))
RELIEF_FILES = ("resource/roguelike/Sami/autopilot/饥渴祭坛.json",
                "resource/roguelike/Sami/recruitment.json")
OPENING_FILE = "resource/roguelike/Sami/autopilot/还之彼身.json"


def engines():
    return {VERSION: HOME, PACE_VERSION: PACE_HOME, RELIEF_VERSION: RELIEF_HOME,
            GUARD_VERSION: GUARD_HOME, LEGACY_VERSION: LEGACY_HOME}


def version_for(home):
    return next((v for v, root in engines().items() if root == home), VERSION)


def bind_report():
    """Keep diagnostics on the worker's version even if files change mid-run."""
    try:
        from .tactics_report import save
    except Exception as exc:
        # Optional reports must not interrupt settlement, cleanup or save handling.
        print("战术报告未加载，本次仅保留原始记录", exc, flush=True)
        return None
    return save


def preview_message(home):
    if home == HOME:
        return "下一新局保留技能间隔和补位，银凇「还之彼身」开场等费时复核斑点能否先上场"
    if home == PACE_HOME:
        return "下一新局启用技能重试间隔、部署刷新与满击杀复核，保留银凇限定补位"
    if home == RELIEF_HOME:
        return "下一新局启用技能暂停与满击杀复核，银凇「饥渴祭坛」按战场状态尝试提前补重装"
    return ("下一新局仅采集战术建议，沿用现有选策" if home == LEGACY_HOME else
            "下一新局启用技能暂停复核，技能操作后重新取图，沿用现有选策")


def inventory(home, host):
    data = sami_native.inventory(home, host)
    data["version"] = version_for(home)
    for name in ("resource/tasks/Roguelike/BlackFlow.json", "resource/tasks/tasks.json"):
        data["host"][name] = sami_native.digest(host / name)
    if data["version"] in (GUARD_VERSION, RELIEF_VERSION, PACE_VERSION, VERSION):
        for name in HUD:
            data["host"][name] = sami_native.digest(host / name)
    if data["version"] in (RELIEF_VERSION, PACE_VERSION, VERSION):
        for name in RELIEF_FILES:
            data["host"][name] = sami_native.digest(host / name)
    if data["version"] == VERSION:
        data["host"][OPENING_FILE] = sami_native.digest(host / OPENING_FILE)
    return data


def verified(home, host):
    if (home / "resource").resolve(strict=True) != (host / "resource").resolve(strict=True):
        raise RuntimeError("战术观察内核资源目录不一致")
    current = inventory(home, host)
    if read_json(home / "manifest.json") != current:
        raise RuntimeError("战术观察内核、宿主依赖或资源已变动")
    return current["private"]["MaaCore.dll"]


def select(theme, folder, parent=None, *, home=None, host=None, preview=False):
    """Must run under the existing task lock. An old save never joins a new trial."""
    if theme not in THEMES:
        raise ValueError(theme)
    # Scratch test directories and unrelated workers cannot consume a queued pilot.
    if home is None and folder is not None and folder.parent != DATA / theme.lower():
        return None
    host = host or MAA
    if parent is not None:
        if parent.is_symlink() or parent.parent != folder.parent:
            raise ValueError("原探索目录无效")
        pin = read_json(parent / PIN)
        if pin is None and not (parent / PIN).exists():
            if (parent / "tactics-request.json").exists():
                raise RuntimeError("原探索缺少观察内核记录")
            return None
        if home is None:
            home = next((root for v, root in engines().items() if isinstance(pin, dict)
                         and pin.get("version") == v), None)
        if (not re.fullmatch(r"[0-9a-f]{32}", parent.name) or not isinstance(pin, dict)
                or home is None or pin.get("theme") != theme or pin.get("run") != parent.name
                or pin.get("version") != version_for(home) or pin.get("sha256") != verified(home, host)):
            raise RuntimeError("续接内核与原探索不一致，保留存档")
        if not preview and folder != parent:
            write_json(folder / PIN, dict(pin, run=folder.name))
        return home

    if home is None:
        queued = [h for h in engines().values() if (h / f"observe-{theme}.json").is_file()]
        if len(queued) > 1:
            raise RuntimeError("同一主题存在两份试验请求，保留现场")
        home = queued[0] if queued else HOME
    flag = home / f"observe-{theme}.json"
    if not flag.is_file():
        return None
    try:
        digest = verified(home, host)
        expected = dict(theme=theme, version=version_for(home), sha256=digest)
        if read_json(flag) != expected or read_json(home / f"probe-{theme}.json") != expected:
            return None
    except (ValueError, OSError, RuntimeError):
        return None
    if not preview:
        if (not re.fullmatch(r"[0-9a-f]{32}", folder.name) or folder.is_symlink()
                or (folder / PIN).exists() or (folder / "tactics-request.json").exists()):
            raise ValueError("观察局目录无效")
        # Consumed once even if the worker subsequently crashes.
        try:
            flag.rename(folder / "tactics-request.json")
        except FileNotFoundError:
            return None
        write_json(folder / PIN, dict(expected, run=folder.name))
    return home


def probe(theme):
    """Exercise the actual Python binding in a fresh process, without connect/start."""
    if theme not in THEMES:
        raise ValueError(theme)
    digest = verified(HOME, MAA)
    sys.path.insert(0, str(MAA / "Python"))
    from asst.asst import Asst
    work = ROOT / "_build-tactics" / "probe-v5" / theme
    work.mkdir(parents=True, exist_ok=True)
    with os.add_dll_directory(str(MAA)):
        if not Asst.load(path=HOME, user_dir=work):
            raise RuntimeError("资源加载失败")
        instance = Asst()
        record = sami_native.verify_loaded(Asst, instance, HOME)
        if record["sha256"] != digest:
            raise RuntimeError("试验内核在核对过程中发生变化")
        if not instance.append_task("Roguelike", {"theme": theme, "mode": 0, "starts_count": 1}):
            raise RuntimeError(f"内核不接受主题 {theme}")
        write_json(work / "native.json", record)
        write_json(HOME / f"probe-{theme}.json", dict(theme=theme, version=VERSION, sha256=digest))
        print(theme, VERSION, digest, "仅验证加载和任务入队，未连接设备")


def arm(theme):
    if theme not in THEMES:
        raise ValueError(theme)
    if any((h / f"observe-{theme}.json").exists() for h in engines().values() if h != HOME):
        raise RuntimeError("已有旧版观察请求，不能重复安排")
    expected = dict(theme=theme, version=VERSION, sha256=verified(HOME, MAA))
    if read_json(HOME / f"probe-{theme}.json") != expected:
        raise RuntimeError("缺少对应版本的加载验证")
    write_json(HOME / f"observe-{theme}.json", expected)


if __name__ == "__main__":
    import argparse
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("probe", "arm", "cancel"))
    cli.add_argument("theme", choices=THEMES)
    args = cli.parse_args()
    if args.action == "cancel":
        for home in engines().values():
            (home / f"observe-{args.theme}.json").unlink(missing_ok=True)
    elif args.action == "probe":
        probe(args.theme)
    else:
        arm(args.theme)
