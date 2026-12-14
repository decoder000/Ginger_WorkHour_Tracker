"""Pure timer state machine for Active / Idle / Paused / Unfocused time.

The machine never reads the clock itself: every call receives ``now``
(epoch seconds). That makes it fully deterministic and unit-testable.

States
------
STOPPED    No session running. Nothing is credited.
ACTIVE     Ginger is focused and a counting action happened within the last
           ``idle_timeout_s`` seconds.
IDLE       Ginger is focused but no counting action has happened yet (after
           session start / resume / refocus) or the idle timeout elapsed.
PAUSED     Manual pause. Overrides focus; input is ignored.
UNFOCUSED  Ginger is not the foreground window.

Crediting rule for ACTIVE
-------------------------
Time is credited lazily up to a ``checkpoint``. While ACTIVE, the gap after
the most recent counting action is *pending*: if another counting action
arrives before the idle timeout, the whole gap becomes Active time; if the
timeout elapses first, the gap is credited retroactively as Idle time
(starting at the last action). So hovering/thinking for 10 s between two
clicks is Active, but 3 minutes of hovering with no clicks is entirely Idle.

Plain cursor movement is never passed to :meth:`activity` (see
:mod:`ginger_tracker.input_rules`), so it can never extend Active time.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .timeutil import split_by_day


class TimerState(str, Enum):
    STOPPED = "stopped"
    ACTIVE = "active"
    IDLE = "idle"
    PAUSED = "paused"
    UNFOCUSED = "unfocused"


class Bucket(str, Enum):
    ACTIVE = "active"
    IDLE = "idle"
    PAUSED = "paused"
    UNFOCUSED = "unfocused"


_STATE_BUCKET = {
    TimerState.ACTIVE: Bucket.ACTIVE,
    TimerState.IDLE: Bucket.IDLE,
    TimerState.PAUSED: Bucket.PAUSED,
    TimerState.UNFOCUSED: Bucket.UNFOCUSED,
}


@dataclass(frozen=True)
class Credit:
    bucket: Bucket
    day: str
    seconds: float


def empty_totals() -> dict[Bucket, float]:
    return {b: 0.0 for b in Bucket}


class TimerStateMachine:
    def __init__(self, idle_timeout_s: float = 180.0, max_tick_gap_s: float = 300.0) -> None:
        self.idle_timeout_s = float(idle_timeout_s)
        # A gap between calls larger than this (e.g. system sleep/hibernate)
        # is not credited to any bucket.
        self.max_tick_gap_s = float(max_tick_gap_s)
        self.state = TimerState.STOPPED
        self.focused = False
        self.awaiting_action = False
        self.checkpoint = 0.0
        self.last_activity = 0.0
        self.focus_entered_at = 0.0
        self.last_seen = 0.0
        self.totals = empty_totals()
        self._pending: list[Credit] = []
        self.transitions: deque[tuple[float, TimerState, TimerState]] = deque(maxlen=128)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _credit(self, bucket: Bucket, start: float, end: float) -> None:
        for day, secs in split_by_day(start, end):
            if secs <= 0:
                continue
            self.totals[bucket] += secs
            if self._pending and self._pending[-1].bucket is bucket and self._pending[-1].day == day:
                prev = self._pending[-1]
                self._pending[-1] = Credit(bucket, day, prev.seconds + secs)
            else:
                self._pending.append(Credit(bucket, day, secs))

    def _set_state(self, new: TimerState, now: float) -> None:
        if new != self.state:
            self.transitions.append((now, self.state, new))
            self.state = new

    def _idle_deadline(self) -> float:
        if self.state is TimerState.IDLE and self.awaiting_action:
            return self.focus_entered_at + self.idle_timeout_s
        return self.last_activity + self.idle_timeout_s

    def _check_idle(self, now: float) -> None:
        """Transition to settled IDLE only once ``idle_timeout_s`` has elapsed
        without a counting action.

        * From ``ACTIVE``: credits active work up to ``last_activity`` and
          credits the full ``>= idle_timeout_s`` inactive gap retroactively to
          ``Bucket.IDLE``.
        * From pre-action focused standby (``IDLE`` with ``awaiting_action``):
          credits the ``>= idle_timeout_s`` inactive gap to ``Bucket.IDLE``
          only once the configured idle threshold is reached.
        """
        deadline = self._idle_deadline()
        if now < deadline:
            return
        if self.state is TimerState.ACTIVE:
            self._credit(Bucket.ACTIVE, self.checkpoint, self.last_activity)
            self._credit(Bucket.IDLE, max(self.last_activity, self.checkpoint), now)
            self.checkpoint = now
            self.awaiting_action = False
            self._set_state(TimerState.IDLE, deadline)
        elif self.state is TimerState.IDLE and self.awaiting_action:
            self._credit(Bucket.IDLE, self.checkpoint, now)
            self.checkpoint = now
            self.awaiting_action = False

    def _settle(self, now: float) -> None:
        """Credit everything up to ``now`` for the current state."""
        self._check_idle(now)
        if self.state is TimerState.STOPPED:
            self.checkpoint = now
            return
        if self.state is TimerState.IDLE and self.awaiting_action:
            # Focus ended (unfocus / pause / stop / sleep) before any counting
            # action occurred AND before idle_timeout_s elapsed: neither Active
            # work nor the Idle threshold was reached.
            self._credit(Bucket.UNFOCUSED, self.checkpoint, now)
            self.checkpoint = now
            self.awaiting_action = False
            return
        self._credit(_STATE_BUCKET[self.state], self.checkpoint, now)
        self.checkpoint = now

    def _observe(self, now: float) -> float:
        """Handle clock anomalies; returns the (possibly clamped) ``now``."""
        if self.state is not TimerState.STOPPED:
            if now < self.checkpoint:
                # Wall clock moved backwards: re-anchor, credit nothing.
                self.checkpoint = now
                self.last_activity = min(self.last_activity, now)
            elif self.last_seen and now - self.last_seen > self.max_tick_gap_s:
                # Suspend/hibernate gap: settle up to the last observed
                # instant, skip the gap, and resume as focused standby/unfocused.
                self._settle(self.last_seen)
                self.checkpoint = now
                self.focus_entered_at = now
                if self.state is TimerState.ACTIVE:
                    self.awaiting_action = self.focused
                    self._set_state(TimerState.IDLE, now)
                elif self.state is TimerState.IDLE and self.focused:
                    self.awaiting_action = True
        self.last_seen = now
        return now

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def start(self, now: float, focused: bool) -> None:
        if self.state is not TimerState.STOPPED:
            return
        self.focused = focused
        self.awaiting_action = bool(focused)
        self.checkpoint = now
        self.focus_entered_at = now if focused else 0.0
        self.last_activity = 0.0
        self.last_seen = now
        self._set_state(TimerState.IDLE if focused else TimerState.UNFOCUSED, now)

    def stop(self, now: float) -> None:
        self._observe(now)
        if self.state is TimerState.STOPPED:
            return
        self._settle(now)
        self.awaiting_action = False
        self._set_state(TimerState.STOPPED, now)

    def tick(self, now: float) -> None:
        self._observe(now)
        if self.state is TimerState.ACTIVE or (
            self.state is TimerState.IDLE and self.awaiting_action
        ):
            self._check_idle(now)
            # Within idle_timeout_s the gap stays pending (not credited as Idle).
        elif self.state is not TimerState.STOPPED:
            self._settle(now)

    def activity(self, now: float) -> bool:
        """Report a counting action (key press, button press, drag, wheel).
        Returns True if it was counted as active work."""
        self._observe(now)
        if not self.focused or self.state in (TimerState.STOPPED, TimerState.PAUSED,
                                              TimerState.UNFOCUSED):
            return False
        self._check_idle(now)
        if self.state is TimerState.IDLE:
            if self.awaiting_action:
                # Pre-action open/focus waiting time before the first genuine
                # interaction is NEVER credited as Active worktime (nor as
                # premature Idle below idle_timeout_s).
                self._credit(Bucket.UNFOCUSED, self.checkpoint, now)
                self.awaiting_action = False
            else:
                self._credit(Bucket.IDLE, self.checkpoint, now)
            self._set_state(TimerState.ACTIVE, now)
        else:  # ACTIVE, gap below the timeout -> the gap is active work
            self._credit(Bucket.ACTIVE, self.checkpoint, now)
        self.checkpoint = now
        self.last_activity = now
        return True

    def set_focus(self, focused: bool, now: float) -> None:
        self._observe(now)
        if focused == self.focused:
            return
        self.focused = focused
        if self.state in (TimerState.STOPPED, TimerState.PAUSED):
            self.awaiting_action = False
            return
        self._settle(now)
        if focused:
            self.focus_entered_at = now
            self.awaiting_action = True
            self._set_state(TimerState.IDLE, now)
        else:
            self.awaiting_action = False
            self._set_state(TimerState.UNFOCUSED, now)

    def pause(self, now: float) -> None:
        self._observe(now)
        if self.state in (TimerState.STOPPED, TimerState.PAUSED):
            return
        self._settle(now)
        self.awaiting_action = False
        self._set_state(TimerState.PAUSED, now)

    def resume(self, now: float) -> None:
        self._observe(now)
        if self.state is not TimerState.PAUSED:
            return
        self._settle(now)
        if self.focused:
            self.focus_entered_at = now
            self.awaiting_action = True
            self._set_state(TimerState.IDLE, now)
        else:
            self.awaiting_action = False
            self._set_state(TimerState.UNFOCUSED, now)

    def drain_credits(self) -> list[Credit]:
        out, self._pending = self._pending, []
        return out

    def requeue(self, credits: list[Credit]) -> None:
        """Put back credits whose persistence failed (retried next flush)."""
        self._pending = list(credits) + self._pending

    @property
    def pending_credits(self) -> tuple[Credit, ...]:
        return tuple(self._pending)

    def provisional(self, now: float) -> dict[Bucket, float]:
        """Uncredited time up to ``now`` as it *would* be credited if the
        machine were settled at ``now`` (for live display only)."""
        extra = empty_totals()
        if self.state is TimerState.STOPPED or now <= self.checkpoint:
            return extra
        if self.state is TimerState.ACTIVE:
            deadline = self._idle_deadline()
            if now >= deadline:
                extra[Bucket.ACTIVE] += max(0.0, self.last_activity - self.checkpoint)
                extra[Bucket.IDLE] += now - max(self.last_activity, self.checkpoint)
            else:
                extra[Bucket.ACTIVE] += now - self.checkpoint
        elif self.state is TimerState.IDLE and self.awaiting_action:
            deadline = self._idle_deadline()
            if now >= deadline:
                extra[Bucket.IDLE] += now - self.checkpoint
            else:
                extra[Bucket.UNFOCUSED] += now - self.checkpoint
        else:
            extra[_STATE_BUCKET[self.state]] += now - self.checkpoint
        return extra

    def live_totals(self, now: float) -> dict[Bucket, float]:
        prov = self.provisional(now)
        return {b: self.totals[b] + prov[b] for b in Bucket}

    # ------------------------------------------------------------------
    # Persistence (crash recovery)
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "focused": self.focused,
            "awaiting_action": self.awaiting_action,
            "checkpoint": self.checkpoint,
            "last_activity": self.last_activity,
            "focus_entered_at": self.focus_entered_at,
            "idle_timeout_s": self.idle_timeout_s,
        }

    @classmethod
    def from_snapshot(cls, snap: dict[str, Any], max_tick_gap_s: float = 300.0) -> "TimerStateMachine":
        m = cls(float(snap.get("idle_timeout_s", 180.0)), max_tick_gap_s)
        m.state = TimerState(snap.get("state", "stopped"))
        m.focused = bool(snap.get("focused", False))
        m.checkpoint = float(snap.get("checkpoint", 0.0))
        m.last_activity = float(snap.get("last_activity", 0.0))
        m.focus_entered_at = float(snap.get("focus_entered_at", m.checkpoint))
        if "awaiting_action" in snap:
            m.awaiting_action = bool(snap.get("awaiting_action", False))
        else:
            m.awaiting_action = (
                m.state is TimerState.IDLE
                and m.focused
                and (m.checkpoint - m.focus_entered_at) < m.idle_timeout_s
            )
        m.last_seen = m.checkpoint
        return m
