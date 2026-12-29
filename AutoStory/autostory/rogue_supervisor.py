"""A parent can retry its own dead worker, never an arbitrary saved game."""
from __future__ import annotations

import os
import re
import time
import uuid
from contextlib import contextmanager

from . import rogue_host as host
from .common import now, read_json, write_json
from .runtime_state import identity_alive, make_identity

STOPPED = 10
BLOCKED = 11
BACKOFF = (15, 30, 60, 120, 300)


def check_parent():
    if not os.environ.get("AUTOSTORY_ROGUE_ATTEMPT"):
        return
    parent = dict(pid=int(os.environ["AUTOSTORY_ROGUE_PID"]),
                  pid_created=int(os.environ["AUTOSTORY_ROGUE_BIRTH"]))
    if not identity_alive(parent):
        raise InterruptedError("本次托管主循环已退出")


def owned(base, theme, session, attempt):
    state = read_json(base / "state.json", {})
    if (not attempt or not isinstance(state, dict) or state.get("session_ns") != session
            or state.get("attempt") != attempt or state.get("chapter") != theme
            or state.get("action") != "roguelike" or state.get("state") not in ("running", "waiting")
            or not re.fullmatch("[0-9a-f]{32}", str(state.get("run_id", "")))
            or not state.get("pid_created") or identity_alive(state)
            or (base / "resume.json").exists()):
        return None
    folder = base / state["run_id"]
    log = folder / "events.ndjson"
    if (not folder.is_dir() or folder.is_symlink() or state.get("terminal")
            or (folder / "terminal.json").exists()
            or state.get("event_bytes", 0) != (log.stat().st_size if log.exists() else 0)):
        return None
    return state


class Supervisor:
    def __init__(self, base, theme, session, check):
        self.base, self.theme, self.session, self.check = base, theme, session, check
        self.identity = make_identity("supervisor", theme)
        self.restore = ""
        self.failures = 0

    @contextmanager
    def announce(self, label, seconds=0, reason=""):
        self.check()
        path = self.base / "supervisor.json"
        write_json(path, dict(self.identity, session_ns=self.session, updated=now(), label=label,
                              message=reason, retry_at=time.time()+seconds if seconds else None,
                              failures=self.failures))
        try:
            yield
        finally:
            path.unlink(missing_ok=True)

    def wait(self, label, seconds, reason=""):
        with self.announce(label, seconds, reason):
            host.delay(seconds, self.check)

    def environment(self):
        self.check()
        self.attempt = uuid.uuid4().hex
        return dict(os.environ, AUTOSTORY_ROGUE_ATTEMPT=self.attempt,
                    AUTOSTORY_ROGUE_PID=str(self.identity["pid"]),
                    AUTOSTORY_ROGUE_BIRTH=str(self.identity["pid_created"]),
                    AUTOSTORY_ROGUE_RESTORE=self.restore)

    def retry(self, rc):
        self.check()
        if rc in (0, STOPPED, BLOCKED):
            self.restore = ""
            self.failures = 0
            return False
        # A map continuation may already own a new segment when it crashes.
        token = self.attempt
        prior = owned(self.base, self.theme, self.session, token)
        if not prior and self.restore:
            token = self.restore
            prior = owned(self.base, self.theme, self.session, token)
        if prior:
            self.restore = token
        else:
            # An explicit transport failure BEFORE ownership is safe to retry.
            # A crash before ownership gives no such guarantee.
            current = read_json(self.base / "state.json", {})
            if self.restore or rc != host.RETRY or current.get("attempt") == token:
                return False
        delay = BACKOFF[min(self.failures, len(BACKOFF)-1)]
        self.failures += 1
        reason = (prior or {}).get("message", "") if rc == host.RETRY else f"工作进程退出码 {rc}"
        label = "等待网络" if "网络" in reason or "断网" in reason else "等待恢复"
        print(now(), label, reason, f"{delay} 秒后复核", flush=True)
        self.wait(label, delay, reason)
        return True
