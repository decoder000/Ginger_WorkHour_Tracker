"""Tracker service: wires the timer state machine, input rules, multi-window
hotkey workflow, per-window task cycles, corrections and persistence together.

Supports 3 to 5 (or more) concurrent Ginger 2025 windows:
* Active time is tracked across whichever Ginger 2025 window currently holds
  foreground focus (only one window can be foreground at any instant).
* Task cycles, topology checks, 1.5 s submit debouncing, and auto-download
  transitions are tracked independently per Ginger 2025 window, so switching
  between concurrent Ginger windows never mixes cycle times or topology flags.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable

from .backup import create_backup
from .config import Settings
from .debounce import Debouncer
from .ginger_telemetry import TaskHistoryMetrics
from .input_rules import Classified, Hotkey
from .metrics import DailyMetrics, compute_daily_metrics
from .state_machine import Bucket, TimerState, TimerStateMachine
from .storage import Storage, SubmissionRow, TaskRow
from .timeutil import Clock, local_day, system_clock

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmitResult:
    accepted: bool
    submission: SubmissionRow | None = None
    reason: str = ""


class Tracker:
    def __init__(self, storage: Storage, settings: Settings | None = None,
                 clock: Clock = system_clock, backups_dir: Path | None = None,
                 notify: Callable[[str], None] | None = None,
                 debug_log: Callable[[str, str], None] | None = None) -> None:
        self.storage = storage
        self.settings = settings or storage.load_settings()
        self.clock = clock
        self.backups_dir = backups_dir
        self.notify = notify or (lambda msg: log.info(msg))
        self.debug_log = debug_log
        self.sm = TimerStateMachine(self.settings.idle_timeout_s)
        self._debouncers: dict[str, Debouncer] = {}
        self.session_id: int | None = None
        self.tasks_by_window: dict[str, TaskRow] = {
            t.window_key: t for t in storage.open_tasks()
        }
        # window_key -> (fire_at_ts, window_label)
        self.pending_auto_starts: dict[str, tuple[float, str]] = {}
        self.active_window_key: str = ""
        self.active_window_label: str = ""
        self._last_flush = 0.0
        self._last_backup = 0.0
        self._task_history_cache: dict[str, TaskHistoryMetrics] = {}

    # ------------------------------------------------------------------
    # Active-window convenience views
    # ------------------------------------------------------------------
    def _debouncer_for(self, window_key: str) -> Debouncer:
        d = self._debouncers.get(window_key)
        if d is None:
            d = Debouncer(self.settings.submit_debounce_s)
            self._debouncers[window_key] = d
        return d

    @property
    def debouncer(self) -> Debouncer:
        return self._debouncer_for(self.active_window_key)

    @property
    def current_task(self) -> TaskRow | None:
        return self.tasks_by_window.get(self.active_window_key)

    @property
    def pending_auto_start(self) -> float | None:
        item = self.pending_auto_starts.get(self.active_window_key)
        return item[0] if item is not None else None

    def open_task_for(self, window_key: str) -> TaskRow | None:
        return self.tasks_by_window.get(window_key)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def recover_unfinished_sessions(self) -> int:
        """Close sessions left open by a crash / power loss. Time up to the
        last durable heartbeat is credited; the unknown gap after it is not."""
        count = 0
        for row in self.storage.unfinished_sessions():
            try:
                snap = json.loads(row["snapshot"] or "{}")
            except ValueError:
                snap = {}
            hb = float(row["heartbeat_at"] or row["started_at"])
            sm = TimerStateMachine.from_snapshot(snap)
            sm.stop(hb)
            self.storage.end_session(int(row["id"]), hb, sm.drain_credits(), sm.snapshot(),
                                     recovered=True)
            count += 1
        if count:
            self.notify(f"Recovered {count} unfinished session(s) from last run.")
        return count

    def _debug(self, tag: str, message: str) -> None:
        if self.debug_log is not None:
            try:
                self.debug_log(tag, message)
            except Exception:
                pass

    def start(self, focused: bool, window_key: str = "", window_label: str = "") -> int:
        now = self.clock()
        self.recover_unfinished_sessions()
        if focused:
            self.active_window_key = window_key
            self.active_window_label = window_label
        self.sm.start(now, focused)
        self.session_id = self.storage.create_session(now, self.sm.snapshot())
        self._last_flush = now
        self.backup("startup")
        if focused:
            self._debug(
                "TIMER",
                f"Ginger focused{self._tag(window_label)} -> waiting for map interaction (active worktimer paused)",
            )
        else:
            self._debug("TIMER", "Session started unfocused (active worktimer paused)")
        return self.session_id

    def shutdown(self) -> None:
        if self.session_id is None:
            return
        now = self.clock()
        for wkey, (fire_at, wlabel) in list(self.pending_auto_starts.items()):
            self._run_auto_start(wkey, wlabel, min(now, fire_at))
        self.sm.stop(now)
        self.storage.end_session(self.session_id, now, self.sm.drain_credits(), self.sm.snapshot())
        self.session_id = None
        self.backup("shutdown")

    def backup(self, reason: str = "auto") -> Path | None:
        if self.backups_dir is None:
            return None
        try:
            path = create_backup(self.storage.conn, self.backups_dir, self.settings.backup_keep, reason)
            self._last_backup = self.clock()
            return path
        except Exception:  # never let a failed backup break tracking
            log.exception("backup failed")
            return None

    # ------------------------------------------------------------------
    # Periodic driving
    # ------------------------------------------------------------------
    def _now(self) -> float:
        return max(self.clock(), self.sm.last_seen)

    def _select_window(self, window_key: str | None, window_label: str | None) -> tuple[str, str]:
        key = self.active_window_key if window_key is None else window_key
        if window_label is not None:
            label = window_label
        elif key == self.active_window_key:
            label = self.active_window_label
        else:
            existing = self.tasks_by_window.get(key)
            label = existing.window_label if existing else ""
        return key, label

    def tick(self, focused: bool | None = None, window_key: str | None = None,
             window_label: str | None = None) -> None:
        now = self._now()
        prev_state = self.sm.state
        if focused is not None:
            if focused and window_key is not None:
                self.active_window_key = window_key
                self.active_window_label = window_label or ""
            self.sm.set_focus(focused, now)
        self.sm.tick(now)
        new_state = self.sm.state
        if new_state != prev_state:
            if new_state is TimerState.UNFOCUSED and prev_state is TimerState.ACTIVE:
                self._debug("TIMER", "Active worktimer paused on unfocus (Ginger lost focus)")
            elif new_state is TimerState.IDLE and prev_state is TimerState.ACTIVE:
                self._debug(
                    "TIMER",
                    f"Active worktimer paused on idle timeout ({self.settings.idle_timeout_s:.0f}s without qualifying interaction)",
                )
            elif new_state is TimerState.IDLE and prev_state is TimerState.UNFOCUSED and self.sm.awaiting_action:
                self._debug(
                    "TIMER",
                    f"Ginger focused{self._tag(self.active_window_label)} -> waiting for map interaction (active worktimer paused)",
                )
        due = [(wk, fire_at, wl) for wk, (fire_at, wl) in self.pending_auto_starts.items()
               if now >= fire_at]
        for wk, fire_at, wl in sorted(due, key=lambda item: item[1]):
            self._run_auto_start(wk, wl, fire_at)
        if now - self._last_flush >= self.settings.flush_interval_s:
            self.flush(now)
        if (self.backups_dir is not None
                and now - self._last_backup >= self.settings.backup_interval_min * 60):
            self.backup("auto")

    def prune_closed_windows(self, live_window_keys: Iterable[str]) -> None:
        """Clean up pending timers and open tasks for HWND windows that closed."""
        live = set(live_window_keys)
        now = self._now()
        for wkey in list(self.pending_auto_starts):
            if wkey.startswith("hwnd:") and wkey not in live:
                self.pending_auto_starts.pop(wkey, None)
        for wkey, task in list(self.tasks_by_window.items()):
            if wkey.startswith("hwnd:") and wkey not in live:
                self.storage.close_task(task.id, now, reason="window_closed")
                self.tasks_by_window.pop(wkey, None)
                self._debouncers.pop(wkey, None)

    def flush(self, now: float | None = None) -> None:
        if self.session_id is None:
            return
        now = self._now() if now is None else now
        credits = self.sm.drain_credits()
        try:
            self.storage.flush(self.session_id, now, credits, self.sm.snapshot())
            self._last_flush = now
        except Exception:
            self.sm.requeue(credits)
            log.exception("flush failed")

    # ------------------------------------------------------------------
    # Input (strictly on the currently focused foreground Ginger window)
    # ------------------------------------------------------------------
    def on_input(self, classified: Classified, focused: bool,
                 window_key: str = "", window_label: str = "") -> None:
        """Handle one classified input event. Only events occurring while a
        Ginger 2025 window is the focused foreground window have any effect."""
        now = self._now()
        prev_state = self.sm.state
        if focused != self.sm.focused:
            self.sm.set_focus(focused, now)
            if not focused and prev_state is TimerState.ACTIVE:
                self._debug("TIMER", "Active worktimer paused on unfocus (Ginger lost focus)")
            elif focused and prev_state is TimerState.UNFOCUSED and self.sm.state is TimerState.IDLE:
                self._debug(
                    "TIMER",
                    f"Ginger focused{self._tag(window_label)} -> waiting for map interaction (active worktimer paused)",
                )
        if not focused:
            return
        self.active_window_key = window_key
        self.active_window_label = window_label
        if classified.counts:
            was_active = self.sm.state is TimerState.ACTIVE
            if self.sm.activity(now) and not was_active:
                self._debug(
                    "TIMER",
                    f"Active worktimer started on map/workspace input ({classified.reason}){self._tag(window_label)}",
                )
        if classified.hotkey is not None:
            self.handle_hotkey(classified.hotkey, window_key=window_key, window_label=window_label)

    def handle_hotkey(self, hotkey: Hotkey, window_key: str | None = None,
                      window_label: str | None = None) -> None:
        if hotkey is Hotkey.TOPOLOGY_CHECK:
            self.topology_check(window_key=window_key, window_label=window_label)
        elif hotkey is Hotkey.SUBMIT_MAP:
            self.submit_map(window_key=window_key, window_label=window_label)
        elif hotkey is Hotkey.NEW_TASK:
            self.new_task(source="hotkey", window_key=window_key, window_label=window_label)

    # ------------------------------------------------------------------
    # Task workflow (per Ginger window)
    # ------------------------------------------------------------------
    @staticmethod
    def _tag(label: str) -> str:
        return f" [{label}]" if label else ""

    def _run_auto_start(self, window_key: str, window_label: str, ts: float) -> None:
        self.pending_auto_starts.pop(window_key, None)
        task = self.storage.start_task(self.session_id, ts, "auto", window_key, window_label)
        self.tasks_by_window[window_key] = task
        self.notify(f"Next task cycle started (Auto-DL){self._tag(window_label)}.")

    def new_task(self, source: str = "manual", window_key: str | None = None,
                 window_label: str | None = None) -> TaskRow:
        now = self._now()
        wkey, wlabel = self._select_window(window_key, window_label)
        self.pending_auto_starts.pop(wkey, None)
        task = self.storage.start_task(self.session_id, now, source, wkey, wlabel)
        self.tasks_by_window[wkey] = task
        self.notify(f"New task cycle started{self._tag(wlabel)}.")
        return task

    def _ensure_task(self, now: float, window_key: str, window_label: str) -> TaskRow:
        task = self.tasks_by_window.get(window_key)
        if task is None:
            if window_key in self.pending_auto_starts:
                _, pending_lbl = self.pending_auto_starts[window_key]
                self._run_auto_start(window_key, window_label or pending_lbl, now)
            else:
                self.tasks_by_window[window_key] = self.storage.start_task(
                    self.session_id, now, "implicit", window_key, window_label
                )
            task = self.tasks_by_window[window_key]
        return task

    def topology_check(self, window_key: str | None = None,
                       window_label: str | None = None) -> TaskRow:
        now = self._now()
        wkey, wlabel = self._select_window(window_key, window_label)
        task = self._ensure_task(now, wkey, wlabel)
        updated = self.storage.mark_topology(task.id, now)
        self.tasks_by_window[wkey] = updated
        self.notify(f"Topology check #{updated.topology_checks} recorded{self._tag(wlabel)}.")
        return updated

    def submit_map(self, window_key: str | None = None,
                   window_label: str | None = None) -> SubmitResult:
        now = self._now()
        wkey, wlabel = self._select_window(window_key, window_label)
        if not self._debouncer_for(wkey).try_accept(now):
            self.notify(f"Duplicate Ctrl+A ignored (1.5s debounce){self._tag(wlabel)}.")
            return SubmitResult(False, None, "debounced")
        task = self.tasks_by_window.get(wkey)
        cycle = (now - task.started_at) if task is not None else None
        eff_label = wlabel or (task.window_label if task else "")
        sub = self.storage.record_submission(
            session_id=self.session_id, task=task, ts=now, day=local_day(now), delta=1,
            kind="hotkey", topology_checked=bool(task and task.topology_checked),
            cycle_seconds=cycle, window_label=eff_label)
        self.tasks_by_window.pop(wkey, None)
        if self.settings.auto_download:
            self.pending_auto_starts[wkey] = (now + self.settings.auto_download_delay_s, eff_label)
        suffix = "" if sub.topology_checked else " (no topology check)"
        self.notify(f"Map submitted{self._tag(eff_label)}{suffix}.")
        return SubmitResult(True, sub, "ok")

    # ------------------------------------------------------------------
    # Corrections
    # ------------------------------------------------------------------
    def undo_last_submission(self) -> SubmissionRow | None:
        now = self._now()
        sub = self.storage.last_live_submission()
        if sub is None:
            return None
        reopen = False
        discard: int | None = None
        target_wkey = self.active_window_key
        orig_task = self.storage.get_task(sub.task_id) if sub.task_id is not None else None
        if sub.kind == "hotkey" and orig_task is not None:
            target_wkey = orig_task.window_key
            cur = self.tasks_by_window.get(target_wkey)
            if cur is None:
                reopen = True
            elif (cur.source == "auto" and cur.started_at >= sub.submitted_at
                  and cur.topology_checks == 0):
                reopen, discard = True, cur.id
        self.storage.undo_submission(sub, now, reopen, discard)
        if reopen and orig_task is not None:
            self.pending_auto_starts.pop(target_wkey, None)
            reopened = self.storage.get_task(orig_task.id)
            if reopened is not None:
                self.tasks_by_window[target_wkey] = reopened
        self._debouncer_for(target_wkey).reset()
        self.notify(f"Last submission undone{self._tag(sub.window_label)}.")
        return sub

    def adjust(self, delta: int) -> SubmissionRow:
        if delta not in (1, -1):
            raise ValueError("delta must be +1 or -1")
        now = self._now()
        sub = self.storage.record_submission(
            session_id=self.session_id, task=None, ts=now, day=local_day(now), delta=delta,
            kind="manual", topology_checked=False, cycle_seconds=None,
            window_label=self.active_window_label)
        self.notify(f"Manual adjustment {delta:+d}.")
        return sub

    def flag_rework(self, flag: bool | None = None) -> SubmissionRow | None:
        sub = self.storage.last_live_submission()
        if sub is None:
            return None
        new_flag = (not sub.rework) if flag is None else flag
        self.storage.set_rework(sub.id, new_flag, self._now())
        self.notify("Last map flagged as Rework / Returned." if new_flag else "Rework flag cleared.")
        return self.storage.get_submission(sub.id)

    def add_note(self, text: str) -> SubmissionRow | None:
        sub = self.storage.last_live_submission()
        if sub is None:
            return None
        self.storage.set_note(sub.id, text.strip()[:500], self._now())
        return self.storage.get_submission(sub.id)

    def reset_shift(self, day: str | None = None) -> Path | None:
        """Create an automatic pre-reset SQLite backup snapshot and reset all
        time buckets, map submissions, and open tasks for ``day`` (default today)."""
        now = self._now()
        target_day = day or local_day(now)
        self.flush(now)
        backup_path = self.backup("pre_reset")
        if target_day == local_day(now):
            self.pending_auto_starts.clear()
            self.tasks_by_window.clear()
            self._task_history_cache.pop(target_day, None)
            for d in self._debouncers.values():
                d.reset()
            self.sm.drain_credits()
            for b in self.sm.totals:
                self.sm.totals[b] = 0.0
            self.sm.checkpoint = now
            self.sm.focus_entered_at = now if self.sm.focused else 0.0
            self.sm.last_activity = 0.0
            if self.sm.state in (TimerState.ACTIVE, TimerState.IDLE):
                if self.sm.focused:
                    self.sm.state = TimerState.IDLE
                    self.sm.awaiting_action = True
                else:
                    self.sm.state = TimerState.UNFOCUSED
                    self.sm.awaiting_action = False
        self.storage.reset_day(
            target_day,
            ts=now,
            session_id=self.session_id,
            snapshot=self.sm.snapshot(),
            backup_name=backup_path.name if backup_path else None,
        )
        self._last_flush = now
        b_note = f" (backup: {backup_path.name})" if backup_path else ""
        self.notify(f"Shift reset{b_note}.")
        return backup_path

    # ------------------------------------------------------------------
    # Pause / settings
    # ------------------------------------------------------------------
    def pause(self) -> None:
        prev = self.sm.state
        self.sm.pause(self._now())
        if prev is not TimerState.PAUSED and self.sm.state is TimerState.PAUSED:
            self._debug("TIMER", "Active worktimer manually paused")
        self.flush()

    def resume(self) -> None:
        prev = self.sm.state
        self.sm.resume(self._now())
        if prev is TimerState.PAUSED and self.sm.state is not TimerState.PAUSED:
            if self.sm.focused:
                self._debug(
                    "TIMER",
                    f"Manual pause cleared{self._tag(self.active_window_label)} -> waiting for map interaction",
                )
            else:
                self._debug("TIMER", "Manual pause cleared (unfocused)")
        self.flush()

    def toggle_pause(self) -> None:
        self.resume() if self.sm.state is TimerState.PAUSED else self.pause()

    def set_auto_download(self, enabled: bool) -> None:
        self.update_settings(replace(self.settings, auto_download=bool(enabled)))
        if not enabled:
            self.pending_auto_starts.clear()

    def update_settings(self, settings: Settings) -> None:
        settings.validate()
        self.storage.save_settings(settings)
        self.settings = settings
        now = self._now()
        self.sm.idle_timeout_s = settings.idle_timeout_s
        if (
            self.sm.state is TimerState.IDLE
            and not self.sm.awaiting_action
            and self.sm.focused
            and (now - self.sm.focus_entered_at) < settings.idle_timeout_s
        ):
            self.sm.awaiting_action = True
        self.sm.tick(now)
        for d in self._debouncers.values():
            d.interval_s = settings.submit_debounce_s

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------
    def day_metrics(self, day: str | None = None) -> DailyMetrics:
        now = self.clock()
        day = day or local_day(now)
        buckets, subs = self.storage.cached_day_snapshot(day)
        if self.session_id is not None:
            for cr in self.sm.pending_credits:
                if cr.day == day:
                    buckets[cr.bucket] += cr.seconds
            if day == local_day(now):
                for b, secs in self.sm.provisional(max(now, self.sm.last_seen)).items():
                    buckets[b] += secs
        return compute_daily_metrics(
            day,
            buckets,
            subs,
            self.settings.target_hours,
        )

    def task_history(self, day: str | None = None) -> TaskHistoryMetrics:
        target_day = day or local_day(self.clock())
        cached = self._task_history_cache.get(target_day)
        if cached is None:
            cached = self.storage.load_task_history(target_day)
            self._task_history_cache[target_day] = cached
        return cached

    def update_task_history(
        self, metrics: TaskHistoryMetrics, day: str | None = None
    ) -> TaskHistoryMetrics:
        target_day = day or local_day(self.clock())
        cur = self.task_history(target_day)
        if (
            metrics.submitted == cur.submitted
            and metrics.under_review == cur.under_review
            and metrics.approved == cur.approved
            and metrics.source == cur.source
        ):
            return cur
        self.storage.save_task_history(target_day, metrics)
        self._task_history_cache[target_day] = metrics
        return metrics

    def current_task_elapsed(self, window_key: str | None = None) -> float | None:
        key = self.active_window_key if window_key is None else window_key
        task = self.tasks_by_window.get(key)
        if task is None:
            return None
        return max(0.0, self.clock() - task.started_at)

    @property
    def state(self) -> TimerState:
        return self.sm.state


__all__ = ["Tracker", "SubmitResult", "Bucket", "TimerState"]
