"""Select the private Sami build before loading any MaaCore in this worker."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET

from .common import MAA, ROOT

HOME = ROOT / "native" / "sami-v1"
VERSION = "v6.21.1-sami.guard1"
PRIVATE = ("MaaCore.dll", "MaaUtils.dll")
HOST = PRIVATE + ("DirectML.dll", "fastdeploy_ppocr_maa.dll", "onnxruntime_maa.dll",
                  "opencv_world4_maa.dll", "resource/tasks/Roguelike/base.json",
                  "resource/tasks/Roguelike/Sami.json", "Python/asst/asst.py")


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def inventory(home, host):
    return {"version": VERSION, "private": {name: digest(home / name) for name in PRIVATE},
            "host": {name: digest(host / name) for name in HOST}}


def resolve_native(home=HOME, host=MAA, *, stage=False):
    """Fallback is allowed only before loading any DLL. Never mix versions."""
    if not stage and not (home / "enabled").is_file():
        return None, "未启用专用内核"
    try:
        if (home / "resource").resolve(strict=True) != (host / "resource").resolve(strict=True):
            return None, "专用资源路径不一致"
        expected = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
        if expected != inventory(home, host):
            return None, "主程序、依赖、任务规则或专用内核已变动"
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"无法验证专用内核 {exc}"
    return home, VERSION


def loaded_paths(asst_class):
    """Check actual module handles, including the Python binding's fallback path."""
    from ctypes import wintypes as wt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.argtypes = (wt.LPCWSTR,)
    kernel.GetModuleHandleW.restype = wt.HMODULE
    kernel.GetModuleFileNameW.argtypes = (wt.HMODULE, wt.LPWSTR, wt.DWORD)
    kernel.GetModuleFileNameW.restype = wt.DWORD
    paths = {}
    for name, handle in (("MaaCore.dll", asst_class._Asst__lib._handle),
                         ("MaaUtils.dll", kernel.GetModuleHandleW("MaaUtils.dll"))):
        buf = ctypes.create_unicode_buffer(32768)
        if not handle or not 0 < kernel.GetModuleFileNameW(handle, buf, len(buf)) < len(buf):
            raise RuntimeError(f"无法核对已加载的 {name}")
        paths[name] = str(Path(buf.value).resolve(strict=True))
    return paths


def verify_loaded(asst_class, instance, home):
    from . import tactics_native
    paths = loaded_paths(asst_class)
    version = instance.get_version()
    trial = home in tactics_native.engines().values()
    expected = tactics_native.version_for(home) if trial else VERSION
    if version != expected or any(Path(paths[name]) != (home / name).resolve(strict=True) for name in PRIVATE):
        raise RuntimeError(f"肉鸽内核实际加载路径或版本不符 {version} {paths}")
    if trial:
        tactics_native.verified(home, MAA)
    return {"version": version, "paths": paths, "sha256": digest(home / "MaaCore.dll")}


def rotation_disabled(task_file=None):
    """Only an explicit disabled setting for this exact Windows job may release a slot."""
    if task_file is None:
        if os.name != "nt" or not os.environ.get("SystemRoot"):
            return False
        task_file = Path(os.environ["SystemRoot"]) / "System32/Tasks/AutoStory-BaseShift-243"
    try:
        task = ET.parse(task_file)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        return (task.findtext("t:RegistrationInfo/t:URI", namespaces=ns) == r"\AutoStory-BaseShift-243"
                and task.findtext("t:Settings/t:Enabled", namespaces=ns) == "false")
    except (ET.ParseError, OSError, ValueError, LookupError):
        return False


def switch(action, home=HOME, host=MAA):
    flag = home / "enabled"
    if action == "enable":
        verified, reason = resolve_native(home, host, stage=True)
        if verified is None:
            raise RuntimeError(reason)
        flag.write_text(VERSION + "\n", encoding="utf-8")
    elif action == "disable":
        flag.unlink(missing_ok=True)
    elif action != "status":
        raise ValueError(action)
    return resolve_native(home, host)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="切换下一次银凇任务使用的内核，不连接模拟器")
    parser.add_argument("action", choices=("status", "disable", "enable"), default="status", nargs="?")
    selected, reason = switch(parser.parse_args().action)
    print("银凇任务使用", selected or MAA, reason)
