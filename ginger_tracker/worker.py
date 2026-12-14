"""Background worker thread running the 3-layer Ginger 2025 detection pipeline.

Executes Layer 1 (full multi-window Win32 enumeration), Layer 2 (COM Windows
UI Automation), and Layer 3 (transition-only Windows native OCR) completely off
the Tkinter main thread so UI animations, hover-free input hooks, and timer
updates run with zero stutter or blocking.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .detection import (
    CANCEL_KEYS,
    CONFIRM_KEYS,
    ActionKind,
    DetectionAction,
    DetectionDebugLogger,
    ThreeLayerDetectionPipeline,
)
from .focus import UNFOCUSED_SNAPSHOT, FocusSnapshot
from .ginger_telemetry import GingerTelemetryReader, TaskHistoryMetrics, default_ginger_dir
from .input_rules import EventKind, Hotkey
from .ocr_reader import TransitionOcrReader
from .tracker import Tracker
from .uia_reader import UiaWindowReader
from .win32_enum import Win32MultiWindowEnumerator

log = logging.getLogger(__name__)

STEADY_POLL_S = 0.18
TRANSITION_POLL_S = 0.075
MAX_CMD_QUEUE = 1024
MAX_ACTION_QUEUE = 512


@dataclass(frozen=True)
class HwndStateView:
    hwnd: int
    window_key: str
    window_label: str
    has_active_task: bool
    pending_submit_check: bool
    downloading: bool = False
    awaiting_confirm: bool = False
    submitting: bool = False


@dataclass(frozen=True)
class _WorkerCmd:
    kind: str
    ts: float = 0.0
    hwnd: int = 0
    window_key: str = ""
    window_label: str = ""
    hotkey: Hotkey | None = None
    vk: int = 0
    ev_kind: EventKind | None = None
    button: str | None = None
    pt: tuple[int, int] | None = None
    title_patterns: tuple[str, ...] = ()
    process_names: tuple[str, ...] = ()
    debug_enabled: bool = False
    debug_path: Path | None = None
    ginger_dir: Path | None = None
    flag: bool = False


def apply_detection_actions(tracker: Tracker, actions: Sequence[DetectionAction]) -> None:
    """Apply verified ``DetectionAction`` events emitted by the 3-layer
    per-HWND state machine onto ``tracker``."""
    for act in actions:
        wkey, wlbl = act.window_key, act.window_label
        tag = f" [{wlbl}]" if wlbl else ""
        if act.kind is ActionKind.TASK_LOADED:
            existing = tracker.open_task_for(wkey)
            if act.source == "detected" and existing is not None:
                continue
            if (
                act.source == "auto"
                and existing is not None
                and existing.source == "auto"
                and existing.topology_checks == 0
                and abs(act.ts - existing.started_at) <= 5.0
            ):
                continue
            src = "auto" if act.source == "auto" else ("hotkey" if act.source == "hotkey" else "detected")
            if src == "auto":
                tracker.pending_auto_starts.pop(wkey, None)
                task = tracker.storage.start_task(tracker.session_id, tracker._now(), "auto", wkey, wlbl)
                tracker.tasks_by_window[wkey] = task
                tracker.notify(f"Next task cycle started (Auto-DL){tag}.")
            else:
                tracker.new_task(source=src, window_key=wkey, window_label=wlbl)
        elif act.kind is ActionKind.TOPOLOGY_CHECKED:
            tracker.topology_check(window_key=wkey, window_label=wlbl)
        elif act.kind is ActionKind.TOPOLOGY_ERROR:
            tracker.notify(f"Submit blocked: topology error{tag}.")
        elif act.kind is ActionKind.MAP_SUBMITTED:
            tracker.submit_map(window_key=wkey, window_label=wlbl)
        elif act.kind is ActionKind.SUBMIT_CANCELLED:
            tracker.notify(f"Submit cancelled{tag}.")


class DetectionWorker:
    """Dedicated background worker owning the 3-layer detection pipeline."""

    def __init__(
        self,
        *,
        title_patterns: Sequence[str] | None = None,
        process_names: Sequence[str] | None = None,
        sandbox_hwnds: set[int] | None = None,
        debug_log_path: Path | None = None,
        debug_log_enabled: bool = False,
        pipeline: ThreeLayerDetectionPipeline | None = None,
        steady_poll_s: float = STEADY_POLL_S,
        transition_poll_s: float = TRANSITION_POLL_S,
        ginger_dir: Path | None = None,
        enable_telemetry: bool = True,
    ) -> None:
        self.steady_poll_s = steady_poll_s
        self.transition_poll_s = transition_poll_s
        if pipeline is not None:
            self.pipeline = pipeline
        else:
            enum = Win32MultiWindowEnumerator(
                title_patterns=title_patterns,
                process_names=process_names,
                sandbox_hwnds=sandbox_hwnds,
            )
            dbg = DetectionDebugLogger(log_path=debug_log_path, enabled=debug_log_enabled)
            telemetry = (
                GingerTelemetryReader(
                    ginger_dir if ginger_dir is not None else default_ginger_dir(),
                    debug_logger=dbg,
                    prime_existing=True,
                    auto_adopt_exe=True,
                )
                if enable_telemetry
                else None
            )
            self.pipeline = ThreeLayerDetectionPipeline(
                win32_enum=enum,
                uia_reader=UiaWindowReader(),
                ocr_reader=TransitionOcrReader(),
                debug_logger=dbg,
                telemetry=telemetry,
            )

        self._cmd_queue: "queue.Queue[_WorkerCmd]" = queue.Queue(maxsize=MAX_CMD_QUEUE)
        self._action_queue: "queue.Queue[DetectionAction]" = queue.Queue(maxsize=MAX_ACTION_QUEUE)
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._state_lock = threading.Lock()
        self._latest_focus: FocusSnapshot = UNFOCUSED_SNAPSHOT
        self._latest_states: dict[str, HwndStateView] = {}
        self._latest_task_history: TaskHistoryMetrics = TaskHistoryMetrics()
        self._any_pending_submit = False
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Thread lifecycle
    # ------------------------------------------------------------------
    def start(self, wait_first_scan: float = 0.5) -> "DetectionWorker":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_event.clear()
        self._ready_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="GingerDetectionWorker", daemon=True
        )
        self._thread.start()
        if wait_first_scan > 0:
            self._ready_event.wait(wait_first_scan)
        return self

    def stop(self, timeout: float = 1.5) -> None:
        self._stop_event.set()
        self._wake.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._thread = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # Lock-free / O(1) Main-Thread Accessors & Command Senders
    # ------------------------------------------------------------------
    @property
    def focus_snapshot(self) -> FocusSnapshot:
        with self._state_lock:
            return self._latest_focus

    def hwnd_states(self) -> dict[str, HwndStateView]:
        with self._state_lock:
            return dict(self._latest_states)

    def state_view_for(self, window_key: str) -> HwndStateView | None:
        with self._state_lock:
            return self._latest_states.get(window_key)

    @property
    def any_pending_submit(self) -> bool:
        with self._state_lock:
            return self._any_pending_submit

    @property
    def task_history(self) -> TaskHistoryMetrics:
        with self._state_lock:
            return self._latest_task_history

    def drain_actions(self) -> list[DetectionAction]:
        items: list[DetectionAction] = []
        while True:
            try:
                items.append(self._action_queue.get_nowait())
            except queue.Empty:
                break
        return items

    def _enqueue(self, cmd: _WorkerCmd, wake: bool = True) -> None:
        try:
            self._cmd_queue.put_nowait(cmd)
        except queue.Full:
            try:
                self._cmd_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._cmd_queue.put_nowait(cmd)
            except queue.Full:
                pass
        if wake:
            self._wake.set()

    def notify_hotkey(
        self,
        hotkey: Hotkey,
        hwnd: int,
        ts: float | None = None,
        window_key: str = "",
        window_label: str = "",
    ) -> None:
        self._enqueue(
            _WorkerCmd(
                kind="hotkey",
                ts=time.time() if ts is None else ts,
                hwnd=hwnd,
                window_key=window_key,
                window_label=window_label,
                hotkey=hotkey,
            ),
            wake=True,
        )

    def notify_input(
        self,
        hwnd: int,
        ts: float,
        *,
        vk: int = 0,
        ev_kind: EventKind | None = None,
        button: str | None = None,
        pt: tuple[int, int] | None = None,
    ) -> None:
        """Forward only confirmation/cancellation-relevant keys & clicks while a
        submit check is pending (or immediately after Ctrl+A)."""
        is_relevant_key = (
            ev_kind is EventKind.KEY_DOWN and vk in (CONFIRM_KEYS | CANCEL_KEYS)
        )
        is_relevant_click = (
            button == "left" and ev_kind in (EventKind.BUTTON_DOWN, EventKind.BUTTON_UP)
        )
        if not (is_relevant_key or is_relevant_click):
            return
        self._enqueue(
            _WorkerCmd(
                kind="confirm_input",
                ts=ts,
                hwnd=hwnd,
                vk=vk,
                ev_kind=ev_kind,
                button=button,
                pt=pt,
            ),
            wake=True,
        )

    def configure(
        self,
        *,
        title_patterns: Sequence[str],
        process_names: Sequence[str],
        debug_log_enabled: bool,
        debug_log_path: Path | None = None,
        ginger_dir: Path | str | None = None,
    ) -> None:
        gdir = (
            Path(str(ginger_dir).strip())
            if ginger_dir is not None and str(ginger_dir).strip()
            else None
        )
        self._enqueue(
            _WorkerCmd(
                kind="configure",
                title_patterns=tuple(title_patterns),
                process_names=tuple(process_names),
                debug_enabled=bool(debug_log_enabled),
                debug_path=debug_log_path,
                ginger_dir=gdir,
            ),
            wake=True,
        )

    def set_active_task_by_key(self, window_key: str, active: bool) -> None:
        self._enqueue(
            _WorkerCmd(kind="set_active", window_key=window_key, flag=bool(active)),
            wake=True,
        )

    def reset_states(self) -> None:
        self._enqueue(_WorkerCmd(kind="reset"), wake=True)

    def clear_submission_dedup(self) -> None:
        """Forget recent submissions (after Undo) so a genuine re-submit counts."""
        self._enqueue(_WorkerCmd(kind="clear_dedup"), wake=True)

    def force_scan(self) -> None:
        self._wake.set()

    # ------------------------------------------------------------------
    # Worker Loop (runs exclusively on GingerDetectionWorker thread)
    # ------------------------------------------------------------------
    def _push_actions(self, actions: Sequence[DetectionAction]) -> None:
        for act in actions:
            try:
                self._action_queue.put_nowait(act)
            except queue.Full:
                try:
                    self._action_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._action_queue.put_nowait(act)
                except queue.Full:
                    pass

    def _process_commands(self) -> None:
        while True:
            try:
                cmd = self._cmd_queue.get_nowait()
            except queue.Empty:
                break

            if cmd.kind == "hotkey" and cmd.hotkey is not None:
                if cmd.hotkey is Hotkey.NEW_TASK:
                    self.pipeline.on_ctrl_d(
                        cmd.hwnd, cmd.ts, cmd.window_key, cmd.window_label
                    )
                elif cmd.hotkey is Hotkey.TOPOLOGY_CHECK:
                    self._push_actions(
                        self.pipeline.on_ctrl_t(
                            cmd.hwnd, cmd.ts, cmd.window_key, cmd.window_label
                        )
                    )
                elif cmd.hotkey is Hotkey.SUBMIT_MAP:
                    self.pipeline.on_ctrl_a(
                        cmd.hwnd, cmd.ts, cmd.window_key, cmd.window_label
                    )
            elif cmd.kind == "confirm_input":
                self._push_actions(
                    self.pipeline.on_confirm_input(
                        cmd.hwnd,
                        cmd.ts,
                        vk=cmd.vk,
                        kind=cmd.ev_kind,
                        button=cmd.button,
                        pt=cmd.pt,
                    )
                )
            elif cmd.kind == "configure":
                self.pipeline.win32_enum.configure(
                    cmd.title_patterns, cmd.process_names
                )
                self.pipeline.debug_logger.configure(
                    enabled=cmd.debug_enabled, log_path=cmd.debug_path
                )
                if cmd.ginger_dir is not None and self.pipeline.telemetry is not None:
                    self.pipeline.telemetry.set_ginger_dir(cmd.ginger_dir)
                if cmd.debug_enabled and self.pipeline.telemetry is not None:
                    self.pipeline.telemetry.log_metadata_summary()
            elif cmd.kind == "set_active":
                for st in self.pipeline.states_by_hwnd.values():
                    if st.window_key == cmd.window_key:
                        st.has_active_task = cmd.flag
                        if cmd.flag:
                            st.cleared_cue_signature = None
            elif cmd.kind == "reset":
                self.pipeline.reset_all_states()
            elif cmd.kind == "clear_dedup":
                self.pipeline.clear_submission_dedup()

    def _publish_snapshot(self, focus_snap: FocusSnapshot) -> None:
        views: dict[str, HwndStateView] = {}
        any_pending = bool(self.pipeline.pending_submissions)
        for st in self.pipeline.states_by_hwnd.values():
            if st.pending_submit_check:
                any_pending = True
            views[st.window_key] = HwndStateView(
                hwnd=st.hwnd,
                window_key=st.window_key,
                window_label=st.window_label,
                has_active_task=st.has_active_task,
                pending_submit_check=st.pending_submit_check,
                downloading=st.downloading_seen,
                awaiting_confirm=st.confirmation_visible,
                submitting=st.submitting_seen or st.submitting_active,
            )
        hist = self.pipeline.task_history
        with self._state_lock:
            self._latest_focus = focus_snap
            self._latest_states = views
            self._latest_task_history = hist
            self._any_pending_submit = any_pending

    def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                self._wake.clear()
                try:
                    self._process_commands()
                    now = time.time()
                    desktop, actions = self.pipeline.step(now=now)
                    if actions:
                        self._push_actions(actions)
                    self._publish_snapshot(desktop.focus_snapshot)
                except Exception:
                    log.exception("DetectionWorker step failed")
                finally:
                    self._ready_event.set()

                if self._stop_event.is_set():
                    break
                wait_s = (
                    self.transition_poll_s
                    if self.pipeline.any_in_transition(time.time())
                    else self.steady_poll_s
                )
                self._wake.wait(timeout=wait_s)
        finally:
            try:
                self.pipeline.close()
            except Exception:
                pass
