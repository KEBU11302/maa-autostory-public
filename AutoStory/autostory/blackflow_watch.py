"""Progress checks for opt-in BlackFlow loops. No input or task dispatch here."""
from __future__ import annotations

from collections import deque


MAP_STALL = "同层空闲地图持续未推进，保留原局"
REPEAT_STALL = "操作持续重复，保留现场"
LIMITS = {"地图": 60, "招募": 90, "商店": 75}
PREFIXES = {"地图": ("MapPrepare", "Movement", "MovePreview", "MapZoom"),
            "招募": ("Recruit", "RoguelikeRecruit", "Roles", "Squad"),
            "商店": ("ScrapTrade", "StageTrader", "Trader")}


class ProgressWatch:
    def __init__(self):
        self.actions = deque(maxlen=12)
        self.reset(None, 0)

    def reset(self, route, now):
        self.route = route
        self.since = self.last_action = now
        self.actions.clear()
        self.phase = self.confirmed_at = None

    def action(self, task, action, now):
        if action not in ("ClickSelf", "ClickRect", "Swipe", "ClickRand"):
            return
        phase = next((p for p, names in PREFIXES.items() if task.startswith(names)), None)
        if not phase or phase != self.phase or now - self.last_action > 25:
            self.actions.clear()
            self.since = now
        self.phase = phase
        self.last_action = now
        self.confirmed_at = None
        if not phase:
            return
        self.actions.append(task)
        # A sustained single action or exact A/B cycle. A third action or a
        # broken alternation restarts the timer, even within the same scene.
        if len(self.actions) >= 3 and self.actions[-1] != self.actions[-3]:
            self.actions.clear()
            self.actions.append(task)
            self.since = now

    def repeated(self, now):
        if (self.phase and len(self.actions) == self.actions.maxlen
                and now - self.last_action <= 25 and self.last_action - self.since >= LIMITS[self.phase]):
            return self.phase
        return None

    def check(self, now, idle_map):
        """Return a stop reason. Only a positively identified idle map can resume."""
        phase = self.repeated(now)
        if phase:
            return f"{phase}{REPEAT_STALL}（{self.actions[-1]}）"
        if not self.route or now - self.last_action < 150:
            return None
        floor = self.route.get("floor")
        if type(floor) is not int or not 1 <= floor <= 5 or not idle_map(floor):
            self.confirmed_at = None
        elif self.confirmed_at is None or now - self.confirmed_at > 30:
            self.confirmed_at = now
        elif now - self.confirmed_at >= 8:
            return MAP_STALL
        return None
