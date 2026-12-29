"""Distinguish watching MuMu from taking control during an active Sami run."""
import ctypes
import threading
import time
from ctypes import wintypes as wt


def game_rect(user, hwnd):
    """MuMu's nemuwin child covers the Android image, excluding desktop chrome."""
    rect = wt.RECT()
    found = False

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(child, _):
        nonlocal found
        name = ctypes.create_unicode_buffer(64)
        handle = wt.HWND(child)
        user.GetClassNameW(handle, name, len(name))
        if name.value == "nemuwin" and user.IsWindowVisible(handle):
            found = bool(user.GetWindowRect(handle, ctypes.byref(rect)))
        return not found

    user.EnumChildWindows(wt.HWND(hwnd), visit, 0)
    return rect if found else None


def observe():
    user = ctypes.windll.user32
    user.GetForegroundWindow.restype = wt.HWND
    hwnd = user.GetForegroundWindow()
    if not hwnd or user.IsIconic(wt.HWND(hwnd)):
        return None
    title = ctypes.create_unicode_buffer(512)
    user.GetWindowTextW(wt.HWND(hwnd), title, len(title))
    if not any(s in title.value.lower() for s in ("明日方舟", "mumu", "arknights")):
        return None
    rect = game_rect(user, hwnd)
    if rect is None:
        return None
    pos = wt.POINT()
    if not user.GetCursorPos(ctypes.byref(pos)):
        raise OSError("无法判断模拟器输入")
    inside = rect.left <= pos.x < rect.right and rect.top <= pos.y < rect.bottom
    if not inside or user.GetForegroundWindow() != hwnd:
        return None
    down = bool(user.GetAsyncKeyState(1) & 0x8000)
    return hwnd, (pos.x, pos.y), down


class Gesture:
    """Count distinct presses, never repeated polling samples of a single click."""
    DOUBLE = 1.2
    HOLD = .7
    DRAG = 24

    def __init__(self):
        self.hwnd = self.origin = self.pressed_at = self.last_click = None

    def feed(self, sample, now):
        if sample is None:
            self.__init__()
            return None
        hwnd, pos, down = sample
        if hwnd != self.hwnd:
            self.__init__()
            self.hwnd = hwnd
        if not down:
            if self.pressed_at is not None:
                self.last_click = self.pressed_at
                self.pressed_at = None
            return None
        if self.pressed_at is None:
            self.pressed_at, self.origin = now, pos
            if self.last_click is not None and now - self.last_click <= self.DOUBLE:
                return "游戏画面内连续点击"
        elapsed = now - self.pressed_at
        dx, dy = pos[0] - self.origin[0], pos[1] - self.origin[1]
        if elapsed >= .08 and dx*dx + dy*dy >= self.DRAG**2:
            return "游戏画面内拖动"
        if elapsed >= self.HOLD:
            return "游戏画面内长按"
        return None


class InputWatch:
    """Latch short clicks between core polls. Keep only the last sample in memory."""
    def __init__(self):
        self.reason = "输入状态异常"
        self.active = threading.Event()
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._watch, daemon=True)

    def _watch(self):
        gesture = Gesture()
        failures = 0
        while not self.closed.is_set():
            try:
                current = observe()
                reason = gesture.feed(current, time.monotonic())
                failures = 0
            except Exception as exc:
                failures += 1
                if failures < 3:
                    gesture = Gesture()
                    self.closed.wait(.075)
                    continue
                reason = "输入检测连续异常 " + type(exc).__name__
            if reason:
                self.reason = reason
                self.active.set()
                return
            self.closed.wait(.025 if current else .05)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.closed.set()
        self.thread.join(timeout=1)
