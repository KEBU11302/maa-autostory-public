"""Bring back only the configured host while a supervised run owns both locks."""
from __future__ import annotations

import time

from . import startup, startup_controls
from .common import DeviceUnavailableError, is_transient_device_error, settings

RETRY = 75


class WaitForHost(RuntimeError):
    """Retry from the parent, without holding the device or all-task lock."""


def transient(exc):
    if isinstance(exc, WaitForHost) or is_transient_device_error(exc):
        return True
    if isinstance(exc, RuntimeError) and str(exc) in (
            "模拟器前台有变化", "模拟器正在使用，让行", "已有后台任务正在控制模拟器",
            "MAA 正在运行任务，后台助手暂停，避免同时控制模拟器", "不切走其他应用"):
        return True
    if not isinstance(exc, DeviceUnavailableError):
        return False
    import care
    return (getattr(exc, "adb_stderr", "") == f"error: device '{care.SERIAL}' not found"
            or str(exc).startswith(("目标 MuMu 实例尚未就绪", "等待指定 MuMu 实例启动超时",
                                    "MuMu 实例启动失败", "MuMu 实例查询或启动失败")))


def delay(seconds, guard):
    for _ in range(seconds):
        guard()
        time.sleep(1)
    guard()


def game_absent(d):
    # A launcher in front of a backgrounded game must not steal focus.
    lines = d.raw("-s", d.serial, "shell", "ps", "-A", timeout=5).decode("utf8", "replace").splitlines()
    if len(lines) < 2 or not lines[0].split() or lines[0].split()[-1] not in ("NAME", "CMD"):
        return False
    names = {row.split()[-1] for row in lines[1:] if row.strip()}
    return "system_server" in names and startup.GAME not in names


def ensure_foreground(d, guard):
    for _ in range(2):
        guard()
        front = startup.foreground(d)
        if front == startup.GAME:
            return False
        if front not in startup.LAUNCHERS or not game_absent(d):
            raise WaitForHost("等待游戏返回前台，未切换应用")
        time.sleep(.4)
    guard()
    # LocalDevice.raw also checks the exact launcher right before monkey.
    d.raw("-s", d.serial, "shell", "monkey", "-p", startup.GAME,
          "-c", "android.intent.category.LAUNCHER", "1")
    d.invalidate_frame()
    for _ in range(12):
        delay(1, guard)
        front = startup.foreground(d)
        if front == startup.GAME:
            return True
        if front and front not in startup.LAUNCHERS:
            break
    raise WaitForHost("游戏启动后尚未就绪")


def connect(guard):
    import care
    guard()
    cfg = settings()
    p = cfg.get("mumu") or {}
    if (cfg.get("device") != care.SERIAL or type(p.get("index")) is not int
            or p["index"] != 0 or p.get("name") != "明日方舟"):
        raise RuntimeError("托管实例配置已变化，未切换设备")
    try:
        d = care.LocalDevice(launch=p.get("auto_launch") is True, launch_guard=guard)
    except DeviceUnavailableError as exc:
        if str(exc).startswith(f"指定模拟器 {care.SERIAL} 不在线"):
            raise WaitForHost("等待指定实例 ADB 就绪") from exc
        raise
    if d.serial != care.SERIAL:
        raise RuntimeError("模拟器端口已变化")
    return d, ensure_foreground(d, guard)


def wake_cached(d, v, guard, *, launched=False):
    """Wake only the cached title. Never tap an update, installer or account prompt."""
    previous = None
    used = set()
    resource_misses = 0
    transition_frames = 0
    for _ in range(36):
        guard()
        d.guard()
        im = d.shot()
        texts = v.texts(im)
        if not launched and not any(t["text"] in ("开始唤醒", "网络检测") for t in texts):
            return im
        state = startup.classify(texts, startup.GAME)["state"]
        if state == "attention":
            raise RuntimeError("游戏启动需人工处理，保留现场")
        if state == "login_start":
            button = startup_controls.start_button(im, texts, v)
            if not button:
                # The START diamond pulses. A dim frame breaks the pair, but
                # the three fixed header anchors still identify the resource page.
                if resource_misses < 8 and startup_controls.resource_header(texts):
                    resource_misses += 1
                    previous = None
                    delay(1, guard)
                    continue
                raise RuntimeError("未核实已登录的游戏启动按钮")
            key = (button["text"], int(button["x"]), int(button["y"]))
            if key == previous and key[0] not in used:
                guard()
                d.tap(*key[1:], .5)
                used.add(key[0])
                launched = True
                transition_frames = 5
            previous = key
        elif (state == "unknown" and transition_frames and
              not any(t["text"] in ("终端", "编队", "继续探索", "开始探索") for t in texts)):
            # Fade frames between resource START, wake-up and home are not
            # usable entrances. Wait without sending further input.
            transition_frames -= 1
            previous = None
        elif state in ("loading", "download") or not texts or (
                launched and state == "unknown" and not used
                and not any(t["text"] in ("终端", "编队", "继续探索", "开始探索") for t in texts)):
            previous = None
        else:
            return im
        delay(1, guard)
    raise WaitForHost("等待游戏启动完成")
