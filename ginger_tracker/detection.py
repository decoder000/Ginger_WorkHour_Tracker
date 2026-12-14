"""Signal classification, Unified Per-HWND State Machine, and Diagnostic Logger.

Combines Layer 1 (Win32 multi-window + owned popup enumeration), Layer 2
(Windows UI Automation control/text reader), and Layer 3 (targeted,
transition-only Windows native OCR) into a deterministic per-HWND task and
submission verification state machine.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

from .ginger_telemetry import GingerTelemetryReader, TaskHistoryMetrics, TelemetryEvent
from .input_rules import EventKind
from .ocr_reader import EMPTY_OCR_SNAPSHOT, OcrSnapshot, TransitionOcrReader
from .uia_reader import EMPTY_UIA_SNAPSHOT, UiaSnapshot, UiaWindowReader
from .win32_enum import (
    Rect,
    Win32DesktopSnapshot,
    Win32MultiWindowEnumerator,
    Win32RootWindow,
    rect_contains,
    strip_win32_mnemonic,
)

# Virtual-key codes for confirmation / cancellation dialog responses
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_N = 0x4E
VK_Y = 0x59

CONFIRM_KEYS = frozenset({VK_RETURN, VK_SPACE, VK_Y})
CANCEL_KEYS = frozenset({VK_ESCAPE, VK_N})

TRANSITION_DEFAULT_S = 15.0
TRANSITION_TOPOLOGY_S = 4.0
PENDING_SUBMISSION_TTL_S = 20.0
PENDING_SUBMISSION_COOLDOWN_S = 4.0
CONFIRM_DISMISS_GRACE_S = 0.75
# Shared cross-source (telemetry <-> window/UIA/OCR) submission dedup window
SUBMISSION_DEDUP_WINDOW_S = 30.0
# Telemetry lint/topology errors block UI submit increments for this long
TELEMETRY_TOPO_BLOCK_S = 3.0
TELEMETRY_POLL_S = 0.3
DEBUG_LOG_MAX_BYTES = 2_000_000

_BARE_APP_TITLES = frozenset(
    {
        "",
        "ginger",
        "ginger 2025",
        "ginger-2025",
        "ginger-2025.exe",
        "ginger2025",
        "ginger2025.exe",
        "untitled",
    }
)

_AFFIRMATIVE_BUTTON_LABELS = frozenset(
    {
        "yes",
        "ok",
        "okay",
        "confirm",
        "submit",
        "submit map",
        "submit task",
    }
)

_CANCEL_BUTTON_LABELS = frozenset(
    {
        "no",
        "cancel",
        "abort",
    }
)

_TOPOLOGY_PASS_PHRASES = (
    "0 topology error",
    "no topology error",
    "no topology issue",
    "topology ok",
    "topology valid",
    "topology passed",
    "topology check passed",
    "topology clean",
    "0 errors",
    "no errors found",
)

_TOPOLOGY_ERROR_PATTERNS = (
    "topology error",
    "topology check failed",
    "topology failed",
    "topology invalid",
    "topology issue",
    "topology violation",
    "self-intersection",
    "self intersection",
    "overlapping polygon",
    "polygon overlap",
    "feature overlap",
    "invalid geometry",
    "geometry error",
    "invalid topology",
    "unclosed polygon",
    "unclosed ring",
    "dangling node",
    "dangling edge",
    "dangling segment",
    "gap detected",
    "gap error",
    "sliver polygon",
    "fix topology",
    "cannot submit: topology",
    "errors found in topology",
    "topology validation failed",
)

_TRANSFER_ERROR_PATTERNS = (
    "download failed",
    "failed to download",
    "no tasks available",
    "no task available",
    "task queue empty",
    "queue is empty",
    "submission failed",
    "submit failed",
    "failed to submit",
    "upload failed",
    "connection error",
    "connection failed",
    "network error",
    "server error",
    "request timed out",
)

_DOWNLOADING_RE = re.compile(
    r"\b(?:downloading|fetching\s+task|acquiring\s+task|loading\s+task|requesting\s+task)\b",
    re.IGNORECASE,
)

_SUBMITTING_RE = re.compile(
    r"\b(?:submitting|uploading\s+(?:map|task|submission)|sending\s+submission|saving\s+submission)\b",
    re.IGNORECASE,
)

_CONFIRM_PROMPT_PHRASES = (
    "are you sure",
    "do you want to submit",
    "want to submit",
    "confirm submit",
    "confirm submission",
    "submit this map",
    "submit this task",
    "submit current",
    "submit map?",
    "submit task?",
    "ready to submit",
    "complete and submit",
    "finish and submit",
    "proceed with submission",
)

_CONFIRM_DIALOG_TITLES = frozenset(
    {
        "confirm",
        "confirmation",
        "confirm submission",
        "confirm submit",
        "submit",
        "submit map",
        "submit task",
    }
)

_EMPTY_WORKSPACE_PHRASES = (
    "no task loaded",
    "no active task",
    "no map loaded",
    "workspace empty",
    "empty workspace",
    "workspace is empty",
    "no project loaded",
    "waiting for task",
    "press ctrl+d",
    "0 tasks loaded",
    "no task selected",
)

_LOADED_LABEL_RE = re.compile(
    r"\b(?:task|tile|map|project|job|work\s*item|feature)\s*(?:id|#|:|-)\s*[A-Za-z0-9_#.-]+"
    r"|\b(?:task|tile)\s+#?\d+\b"
    r"|\b(?:task\s+loaded|editing\s+task|active\s+task)\b",
    re.IGNORECASE,
)

_OCR_YES_WORD_RE = re.compile(r"\byes\b", re.IGNORECASE)


class ActionKind(str, Enum):
    TASK_LOADED = "task_loaded"
    TOPOLOGY_CHECKED = "topology_checked"
    TOPOLOGY_ERROR = "topology_error"
    MAP_SUBMITTED = "map_submitted"
    SUBMIT_CANCELLED = "submit_cancelled"


@dataclass(frozen=True)
class DetectionAction:
    kind: ActionKind
    ts: float
    hwnd: int
    window_key: str
    window_label: str
    source: str = ""
    detail: str = ""


@dataclass(frozen=True)
class WindowSignals:
    is_downloading: bool = False
    is_submitting: bool = False
    is_confirm_prompt: bool = False
    has_yes_button: bool = False
    has_cancel_button: bool = False
    yes_button_rects: tuple[Rect, ...] = ()
    cancel_button_rects: tuple[Rect, ...] = ()
    has_topology_error: bool = False
    topology_error_text: str = ""
    has_transfer_error: bool = False
    transfer_error_text: str = ""
    is_workspace_empty: bool = False
    has_loaded_task_cue: bool = False
    cue_signature: str = ""


def _norm_btn_label(label: str) -> str:
    cleaned = strip_win32_mnemonic(label).strip().casefold()
    return cleaned.strip(" .!?:[]()")


def _text_has_topology_error(text: str) -> bool:
    low = text.casefold()
    if any(ok in low for ok in _TOPOLOGY_PASS_PHRASES):
        return False
    return any(pat in low for pat in _TOPOLOGY_ERROR_PATTERNS)


def _clean_loaded_title(title: str) -> str:
    """Return a normalized non-empty task cue from a Win32 window title, or
    ``""`` if the title is bare, empty-workspace, or a transient progress caption."""
    t = (title or "").strip()
    if not t:
        return ""
    low = t.casefold()
    if low in _BARE_APP_TITLES:
        return ""
    if any(p in low for p in _EMPTY_WORKSPACE_PHRASES):
        return ""
    if low in _CONFIRM_DIALOG_TITLES:
        return ""
    if _DOWNLOADING_RE.search(t) or _SUBMITTING_RE.search(t) or _text_has_topology_error(t):
        return ""
    # Strip generic "Ginger 2025" prefix/suffix to verify real task/document content exists.
    stripped = re.sub(
        r"^(?:ginger(?:\s*[-_]?\s*2025)?(?:\.exe)?)\s*[-:|/·—–]*\s*",
        "",
        t,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        r"\s*[-:|/·—–]*\s*(?:ginger(?:\s*[-_]?\s*2025)?(?:\.exe)?)$",
        "",
        stripped,
        flags=re.IGNORECASE,
    ).strip()
    if not stripped or stripped.casefold() in ("empty", "none", "idle", "welcome", "login"):
        return ""
    return t


def classify_window_signals(
    win32_win: Win32RootWindow,
    uia_snap: UiaSnapshot = EMPTY_UIA_SNAPSHOT,
    ocr_snap: OcrSnapshot = EMPTY_OCR_SNAPSHOT,
) -> WindowSignals:
    """Classify combined Layer 1 (Win32), Layer 2 (UIA), and Layer 3 (OCR)
    observations for a single ``ginger-2025.exe`` root HWND."""
    dialog_texts: list[str] = []
    workspace_texts: list[str] = []
    yes_rects: list[Rect] = []
    cancel_rects: list[Rect] = []
    has_yes_btn = False
    has_cancel_btn = False

    def _push(dst: list[str], text: str) -> None:
        s = text.strip()
        if s and s not in dst:
            dst.append(s)

    if win32_win.title:
        _push(workspace_texts, win32_win.title)

    # Layer 1: Win32 owned popups & child controls
    for pop in win32_win.popups:
        if pop.title:
            _push(dialog_texts, pop.title)
        for ctrl in pop.child_controls:
            txt = strip_win32_mnemonic(ctrl.text)
            cls_l = ctrl.class_name.casefold()
            if "button" in cls_l:
                b_norm = _norm_btn_label(txt)
                if b_norm in _AFFIRMATIVE_BUTTON_LABELS:
                    has_yes_btn = True
                    if ctrl.rect != (0, 0, 0, 0):
                        yes_rects.append(ctrl.rect)
                elif b_norm in _CANCEL_BUTTON_LABELS:
                    has_cancel_btn = True
                    if ctrl.rect != (0, 0, 0, 0):
                        cancel_rects.append(ctrl.rect)
            if txt:
                _push(dialog_texts, txt)

    for ctrl in win32_win.child_controls:
        txt = strip_win32_mnemonic(ctrl.text)
        cls_l = ctrl.class_name.casefold()
        if "button" in cls_l:
            b_norm = _norm_btn_label(txt)
            if b_norm == "yes":
                has_yes_btn = True
                if ctrl.rect != (0, 0, 0, 0):
                    yes_rects.append(ctrl.rect)
            elif b_norm in _CANCEL_BUTTON_LABELS:
                has_cancel_btn = True
                if ctrl.rect != (0, 0, 0, 0):
                    cancel_rects.append(ctrl.rect)
        if txt:
            _push(workspace_texts, txt)

    # Layer 2: Windows UI Automation
    for dt in uia_snap.dialog_texts:
        _push(dialog_texts, dt)
    for st in uia_snap.status_texts:
        _push(workspace_texts, st)
    for lb in uia_snap.project_task_labels:
        _push(workspace_texts, lb)
    for btn in uia_snap.buttons:
        b_norm = _norm_btn_label(btn.label)
        b_aid = btn.automation_id.strip().casefold()
        if b_norm == "yes" or (btn.is_popup and b_norm in _AFFIRMATIVE_BUTTON_LABELS) or b_aid in ("yes", "yesbutton", "btn_yes", "btnyes"):
            has_yes_btn = True
            if btn.rect != (0, 0, 0, 0) and btn.rect not in yes_rects:
                yes_rects.append(btn.rect)
        elif b_norm in _CANCEL_BUTTON_LABELS or b_aid in ("no", "nobutton", "cancel", "cancelbutton", "btn_no", "btn_cancel"):
            has_cancel_btn = True
            if btn.rect != (0, 0, 0, 0) and btn.rect not in cancel_rects:
                cancel_rects.append(btn.rect)

    # Layer 3: Targeted Transition OCR
    if ocr_snap.invoked and ocr_snap.text:
        for ln in ocr_snap.lines or (ocr_snap.text,):
            _push(dialog_texts, ln)
            _push(workspace_texts, ln)
        if _OCR_YES_WORD_RE.search(ocr_snap.text):
            has_yes_btn = True

    all_combined = [*dialog_texts, *(t for t in workspace_texts if t not in dialog_texts)]

    # 1. Topology Error detection
    topo_err = ""
    for txt in all_combined:
        if _text_has_topology_error(txt):
            topo_err = txt
            break

    # 2. Download / Submit transfer error detection
    xfer_err = ""
    if not topo_err:
        for txt in all_combined:
            low = txt.casefold()
            if any(p in low for p in _TRANSFER_ERROR_PATTERNS):
                xfer_err = txt
                break

    # 3. Downloading / Submitting progress dialog or overlay detection
    is_downloading = False
    is_submitting = False
    if not topo_err and not xfer_err:
        for txt in all_combined:
            low = txt.casefold()
            if "failed" in low or "error" in low:
                continue
            if _DOWNLOADING_RE.search(txt):
                is_downloading = True
            if _SUBMITTING_RE.search(txt):
                is_submitting = True

    # 4. Submit Confirmation prompt detection
    is_confirm = False
    if not topo_err and not xfer_err and not is_downloading and not is_submitting:
        has_prompt_phrase = any(
            any(p in txt.casefold() for p in _CONFIRM_PROMPT_PHRASES)
            for txt in all_combined
        )
        has_confirm_popup_title = any(
            pop.title.strip().casefold() in _CONFIRM_DIALOG_TITLES
            for pop in win32_win.popups
            if pop.title
        )
        has_popup_yes_no = bool(win32_win.popups and has_yes_btn)
        if has_prompt_phrase or has_confirm_popup_title or has_popup_yes_no:
            is_confirm = True

    # 5. Empty workspace vs. Loaded task state
    explicit_empty = any(
        any(p in txt.casefold() for p in _EMPTY_WORKSPACE_PHRASES)
        for txt in workspace_texts
    )
    title_cue = _clean_loaded_title(win32_win.title)
    uia_loaded_labels: list[str] = []
    for txt in (*uia_snap.project_task_labels, *uia_snap.status_texts):
        low = txt.casefold()
        if any(p in low for p in _EMPTY_WORKSPACE_PHRASES):
            continue
        if _LOADED_LABEL_RE.search(txt):
            uia_loaded_labels.append(txt.strip())

    ocr_loaded_labels: list[str] = []
    if ocr_snap.invoked and not explicit_empty:
        for ln in ocr_snap.lines:
            low = ln.casefold()
            if any(p in low for p in _EMPTY_WORKSPACE_PHRASES):
                continue
            if _LOADED_LABEL_RE.search(ln):
                ocr_loaded_labels.append(ln.strip())

    uia_count = uia_snap.task_list_count
    is_empty = explicit_empty or (
        uia_count == 0 and not title_cue and not uia_loaded_labels and not ocr_loaded_labels
    )

    has_loaded = False
    sig_parts: list[str] = []
    if not is_empty:
        if title_cue:
            has_loaded = True
            sig_parts.append(f"title:{title_cue}")
        if uia_count is not None and uia_count > 0:
            has_loaded = True
            sig_parts.append(f"cnt:{uia_count}")
        if uia_loaded_labels:
            has_loaded = True
            sig_parts.append("uia:" + "|".join(uia_loaded_labels[:3]))
        if not has_loaded and ocr_loaded_labels:
            has_loaded = True
            sig_parts.append("ocr:" + "|".join(ocr_loaded_labels[:2]))

    return WindowSignals(
        is_downloading=is_downloading,
        is_submitting=is_submitting,
        is_confirm_prompt=is_confirm,
        has_yes_button=has_yes_btn,
        has_cancel_button=has_cancel_btn,
        yes_button_rects=tuple(yes_rects),
        cancel_button_rects=tuple(cancel_rects),
        has_topology_error=bool(topo_err),
        topology_error_text=topo_err,
        has_transfer_error=bool(xfer_err),
        transfer_error_text=xfer_err,
        is_workspace_empty=is_empty,
        has_loaded_task_cue=has_loaded,
        cue_signature=";".join(sig_parts),
    )


def needs_transition_ocr(
    state: "HwndLifecycleState",
    win32_win: Win32RootWindow,
    uia_snap: UiaSnapshot,
    pre_signals: WindowSignals,
    now: float,
) -> bool:
    """Return True ONLY when ``state`` is in an active transition window AND
    Layer 1 (Win32) + Layer 2 (UIA) signals are empty or ambiguous.

    A newly opened owned popup whose Win32 title/child text is completely blank
    (custom-drawn Qt dialog, e.g. a mouse-only toolbar / context-menu submit)
    also qualifies, so "Submitting" is never missed even without Ctrl+A.
    Steady-state editing (no popups, no transition) still costs zero OCR."""
    blank_popup = bool(win32_win.popups) and all(
        not (p.title or "").strip() and not any(t.strip() for t in p.texts)
        for p in win32_win.popups
    )
    if not state.in_transition(now) and not blank_popup:
        return False
    # If Layer 1 or Layer 2 already produced an unambiguous transition hit, skip OCR.
    if (
        pre_signals.has_topology_error
        or pre_signals.has_transfer_error
        or pre_signals.is_downloading
        or pre_signals.is_submitting
        or pre_signals.is_confirm_prompt
    ):
        return False
    reason = state.transition_reason
    if reason in ("after_ctrl_d", "auto_dl") and uia_snap.available:
        if pre_signals.has_loaded_task_cue and (
            pre_signals.cue_signature != state.pre_download_signature
            and pre_signals.cue_signature != state.cleared_cue_signature
        ):
            return False
    if reason == "after_confirm" and uia_snap.available and pre_signals.is_workspace_empty:
        return False
    return True


# ----------------------------------------------------------------------
# Diagnostic Debug Logger (%LOCALAPPDATA%\GingerTracker\detection_debug.log)
# ----------------------------------------------------------------------
class DetectionDebugLogger:
    """Lightweight diagnostic logger toggled via Preferences (off by default).

    Writes detected window titles, UIA strings, OCR dialog hits, and per-HWND
    state transitions to ``%LOCALAPPDATA%\\GingerTracker\\detection_debug.log``
    with per-HWND snapshot deduplication and 2 MB single-backup rotation.
    """

    def __init__(self, log_path: Path | None = None, enabled: bool = False) -> None:
        self.log_path = log_path
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self._last_digest_by_hwnd: dict[int, tuple[object, ...]] = {}

    def configure(self, *, enabled: bool, log_path: Path | None = None) -> None:
        with self._lock:
            if log_path is not None:
                self.log_path = log_path
            was_enabled = self.enabled
            self.enabled = bool(enabled)
            if not self.enabled:
                self._last_digest_by_hwnd.clear()
            elif not was_enabled and self.log_path is not None:
                self._write_line_unlocked("SESSION", "Detection diagnostic debug logging enabled")

    def log_event(self, tag: str, message: str) -> None:
        if not self.enabled or self.log_path is None:
            return
        with self._lock:
            if self.enabled and self.log_path is not None:
                self._write_line_unlocked(tag, message)

    def log_observation(
        self,
        win: Win32RootWindow,
        uia: UiaSnapshot,
        ocr: OcrSnapshot,
        signals: WindowSignals,
        state: "HwndLifecycleState",
    ) -> None:
        if not self.enabled or self.log_path is None:
            return
        pop_titles = tuple((p.title, p.texts) for p in win.popups)
        digest = (
            win.title,
            pop_titles,
            uia.all_texts,
            uia.task_list_count,
            ocr.text if ocr.invoked else "",
            state.has_active_task,
            state.pending_submit_check,
            state.downloading_seen,
            state.confirmation_visible,
            state.submitting_seen,
            signals.has_topology_error,
        )
        with self._lock:
            if not self.enabled or self.log_path is None:
                return
            if self._last_digest_by_hwnd.get(win.hwnd) == digest:
                return
            self._last_digest_by_hwnd[win.hwnd] = digest
            parts = [
                f"{win.window_label} ({win.window_key})",
                f"title={win.title!r}",
                f"class={win.class_name!r}",
            ]
            if win.popups:
                pop_desc = [
                    f"{p.class_name or 'Popup'}:{list(p.texts)!r}" for p in win.popups
                ]
                parts.append(f"popups=[{', '.join(pop_desc)}]")
            if uia.available or uia.all_texts:
                parts.append(
                    f"uia={list(uia.all_texts[:10])!r} count={uia.task_list_count}"
                )
            else:
                parts.append("uia=unavailable")
            if ocr.invoked:
                parts.append(f"ocr({ocr.engine})={ocr.text!r}")
            parts.append(
                f"state(active_task={state.has_active_task}, "
                f"pending_submit={state.pending_submit_check}, "
                f"dl={signals.is_downloading}, confirm={signals.is_confirm_prompt}, "
                f"submitting={signals.is_submitting}, topo_err={signals.has_topology_error})"
            )
            self._write_line_unlocked("OBSERVE", " | ".join(parts))

    def _write_line_unlocked(self, tag: str, message: str) -> None:
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size >= DEBUG_LOG_MAX_BYTES:
                rotated = self.log_path.with_name(self.log_path.name + ".1")
                os.replace(self.log_path, rotated)
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{stamp} [{tag}] {message}\n")
        except Exception:
            pass


# ----------------------------------------------------------------------
# Shared Cross-Source Submission Deduplication (Telemetry <-> Window/UIA/OCR)
# ----------------------------------------------------------------------
@dataclass
class PendingSubmission:
    """Background verification entry for a submit triggered while Ginger was focused."""
    hwnd: int
    timestamp: float
    counted: bool = False


@dataclass
class SubmissionRecord:
    ts: float
    window_key: str
    pid: int
    task_id: str
    task_name: str
    source: str  # "ui" | "telemetry"
    detail: str = ""


class SubmissionDeduplicator:
    """Pairs each accepted window/UIA/OCR submission with at most one
    ``C:\\Ginger 2026`` telemetry submission (and vice versa) inside a shared
    time window so one real map submission never increments +2.

    Same-source repeats are handled by each detector's own lock (the per-HWND
    "Submitting" cycle lock and the telemetry reader's event-key dedup), so
    only cross-source pairs are matched here. A matched record is consumed so
    each counted submission absorbs exactly one opposite-source sighting.
    """

    def __init__(self, window_s: float = SUBMISSION_DEDUP_WINDOW_S) -> None:
        self.window_s = float(window_s)
        self.records: list[SubmissionRecord] = []

    def clear(self) -> None:
        self.records.clear()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        self.records = [r for r in self.records if r.ts >= cutoff]

    @staticmethod
    def _matches(rec: SubmissionRecord, cand: SubmissionRecord) -> bool:
        if rec.task_id and cand.task_id and rec.task_id == cand.task_id:
            return True
        if rec.task_name and cand.task_name and rec.task_name == cand.task_name:
            return True
        if rec.task_id and cand.task_id and rec.task_id != cand.task_id:
            return False
        if rec.task_name and cand.task_name and rec.task_name != cand.task_name:
            return False
        same_window = bool(rec.window_key) and rec.window_key == cand.window_key
        same_pid = rec.pid > 0 and rec.pid == cand.pid
        return same_window or same_pid

    def check_and_register(self, cand: SubmissionRecord) -> SubmissionRecord | None:
        """Return the matching opposite-source record (and consume it) if
        ``cand`` duplicates an already-counted submission; otherwise register
        ``cand`` and return ``None``."""
        self._prune(cand.ts)
        for idx, rec in enumerate(self.records):
            if rec.source == cand.source:
                continue
            if self._matches(rec, cand):
                return self.records.pop(idx)
        self.records.append(cand)
        return None


# ----------------------------------------------------------------------
# Unified Per-HWND State Machine
# ----------------------------------------------------------------------
@dataclass
class HwndLifecycleState:
    hwnd: int
    window_key: str
    window_label: str = ""
    has_active_task: bool = False
    pending_submit_check: bool = False
    pid: int = 0

    # Per-HWND / per-cycle "Submitting" debounce lock
    submitting_active: bool = False
    submitting_counted: bool = False
    counted_at: float = -1e18
    ctrl_a_had_task: bool = False
    topology_checked_in_cycle: bool = False
    last_known_empty: bool = False
    telemetry_block_until: float = 0.0

    # Download tracking (Ctrl+D & Auto-DL)
    downloading_seen: bool = False
    download_requested_at: float | None = None
    pre_download_signature: str = ""

    # Submit confirmation & verification tracking
    ctrl_a_at: float | None = None
    pre_submit_signature: str = ""
    confirmation_visible: bool = False
    confirmation_seen: bool = False
    confirmation_closed_at: float | None = None
    user_confirmed: bool = False
    tentative_click_confirm: bool = False
    fast_key_confirmed: bool = False
    user_confirmed_at: float | None = None
    submitting_seen: bool = False

    # Transition window scheduling (controls Layer 3 OCR & fast polling)
    transition_until: float = 0.0
    transition_reason: str = ""

    # Signature latching so static project titles do not falsely re-arm an empty workspace
    last_cue_signature: str = ""
    cleared_cue_signature: str | None = None
    last_topology_error: str = ""
    last_yes_button_rects: tuple[Rect, ...] = field(default_factory=tuple)
    last_cancel_button_rects: tuple[Rect, ...] = field(default_factory=tuple)

    def in_transition(self, now: float) -> bool:
        return (
            now <= self.transition_until
            or self.pending_submit_check
            or self.downloading_seen
            or self.confirmation_visible
            or self.submitting_seen
            or self.submitting_active
        )

    def release_submit_lock(self) -> None:
        """Unlock the per-cycle "Submitting" debounce so the next cycle counts."""
        self.submitting_active = False
        self.submitting_counted = False

    def enter_transition(self, reason: str, now: float, duration_s: float = TRANSITION_DEFAULT_S) -> None:
        self.transition_reason = reason
        self.transition_until = max(self.transition_until, now + duration_s)

    def clear_submit_attempt(self) -> None:
        self.pending_submit_check = False
        self.ctrl_a_at = None
        self.confirmation_visible = False
        self.confirmation_seen = False
        self.confirmation_closed_at = None
        self.user_confirmed = False
        self.tentative_click_confirm = False
        self.fast_key_confirmed = False
        self.user_confirmed_at = None
        self.submitting_seen = False
        if self.transition_reason in ("after_ctrl_a", "awaiting_confirmation", "after_confirm"):
            self.transition_reason = ""
            self.transition_until = 0.0


class ThreeLayerDetectionPipeline:
    """Deterministic 3-layer detection engine (Win32 + UIA + Transition OCR)
    driving an isolated ``HwndLifecycleState`` per ``ginger-2025.exe`` HWND."""

    def __init__(
        self,
        win32_enum: Win32MultiWindowEnumerator,
        uia_reader: UiaWindowReader | None = None,
        ocr_reader: TransitionOcrReader | None = None,
        debug_logger: DetectionDebugLogger | None = None,
        auto_dl_transition_s: float = 5.0,
        telemetry: GingerTelemetryReader | None = None,
        dedup_window_s: float = SUBMISSION_DEDUP_WINDOW_S,
        telemetry_poll_s: float = TELEMETRY_POLL_S,
    ) -> None:
        self.win32_enum = win32_enum
        self.uia_reader = uia_reader if uia_reader is not None else UiaWindowReader()
        self.ocr_reader = ocr_reader if ocr_reader is not None else TransitionOcrReader()
        self.debug_logger = debug_logger if debug_logger is not None else DetectionDebugLogger()
        self.auto_dl_transition_s = auto_dl_transition_s
        self.states_by_hwnd: dict[int, HwndLifecycleState] = {}
        self.last_desktop: Win32DesktopSnapshot | None = None
        self.telemetry = telemetry
        if self.telemetry is not None and self.telemetry.debug_logger is None:
            self.telemetry.debug_logger = self.debug_logger
        self.telemetry_poll_s = max(0.0, float(telemetry_poll_s))
        self._last_telemetry_poll = -1e18
        self.dedup = SubmissionDeduplicator(dedup_window_s)
        self.pending_submissions: dict[int, PendingSubmission] = {}
        self._submit_cooldown_until_by_hwnd: dict[int, float] = {}

    def state_for(self, hwnd: int, window_key: str = "", window_label: str = "") -> HwndLifecycleState:
        st = self.states_by_hwnd.get(hwnd)
        if st is None:
            wkey = window_key or f"hwnd:{int(hwnd):x}"
            st = HwndLifecycleState(hwnd=hwnd, window_key=wkey, window_label=window_label)
            self.states_by_hwnd[hwnd] = st
        else:
            if window_label:
                st.window_label = window_label
        return st

    @property
    def task_history(self) -> TaskHistoryMetrics:
        if self.telemetry is None:
            return TaskHistoryMetrics()
        return self.telemetry.task_history

    def any_in_transition(self, now: float) -> bool:
        return bool(self.pending_submissions) or any(
            st.in_transition(now) for st in self.states_by_hwnd.values()
        )

    def reset_all_states(self) -> None:
        self.states_by_hwnd.clear()
        self.pending_submissions.clear()
        self._submit_cooldown_until_by_hwnd.clear()
        self.dedup.clear()
        if self.telemetry is not None:
            self.telemetry.clear_dedup_history()

    def clear_submission_dedup(self) -> None:
        """Forget recent submissions (e.g. after Undo) so a re-submit counts."""
        self.dedup.clear()
        self._submit_cooldown_until_by_hwnd.clear()
        for st in self.states_by_hwnd.values():
            st.release_submit_lock()
        if self.telemetry is not None:
            self.telemetry.clear_dedup_history()
        self.debug_logger.log_event("DEDUP_RESET", "Shared submission dedup history cleared")

    def _is_foreground_hwnd(self, hwnd: int) -> bool:
        if not hwnd:
            return False
        if self.last_desktop is None:
            return True
        if self.last_desktop.active_root_hwnd == hwnd or self.last_desktop.foreground_hwnd == hwnd:
            return True
        win = self.last_desktop.by_hwnd(hwnd)
        return bool(win is not None and win.is_foreground)

    def _is_in_submit_cooldown(self, hwnd: int, now: float) -> bool:
        return bool(hwnd) and now < self._submit_cooldown_until_by_hwnd.get(hwnd, 0.0)

    def _record_pending_submission(self, hwnd: int, now: float) -> None:
        if not hwnd:
            return
        self.pending_submissions[hwnd] = PendingSubmission(
            hwnd=hwnd, timestamp=now, counted=False
        )

    def _clear_pending_submission(self, hwnd: int) -> None:
        if hwnd:
            self.pending_submissions.pop(hwnd, None)

    def _expire_pending_submissions(self, now: float) -> None:
        for h in [h for h, until in self._submit_cooldown_until_by_hwnd.items() if now >= until]:
            self._submit_cooldown_until_by_hwnd.pop(h, None)
        for h, entry in list(self.pending_submissions.items()):
            if entry.counted:
                self.pending_submissions.pop(h, None)
                continue
            if (now - entry.timestamp) >= PENDING_SUBMISSION_TTL_S:
                self.pending_submissions.pop(h, None)
                st = self.states_by_hwnd.get(h)
                if st is not None and st.pending_submit_check:
                    st.clear_submit_attempt()
                    self.debug_logger.log_event(
                        "TIMEOUT",
                        f"Pending background submission expired after {PENDING_SUBMISSION_TTL_S:.0f}s "
                        f"without verification on {st.window_label or st.window_key}",
                    )

    # ------------------------------------------------------------------
    # Hotkey & Confirmation Input Feed
    # ------------------------------------------------------------------
    def _resolve_root_hwnd(self, hwnd: int) -> tuple[int, str, str]:
        if self.last_desktop is not None:
            win = self.last_desktop.by_hwnd(hwnd)
            if win is not None:
                return win.hwnd, win.window_key, win.window_label
            if self.last_desktop.active_root_hwnd:
                awin = self.last_desktop.by_hwnd(self.last_desktop.active_root_hwnd)
                if awin is not None:
                    return awin.hwnd, awin.window_key, awin.window_label
        if hwnd in self.states_by_hwnd:
            st = self.states_by_hwnd[hwnd]
            return st.hwnd, st.window_key, st.window_label
        return hwnd, (f"hwnd:{int(hwnd):x}" if hwnd else ""), ""

    def on_ctrl_d(
        self, hwnd: int, now: float, window_key: str = "", window_label: str = ""
    ) -> None:
        root_hwnd, rk, rl = self._resolve_root_hwnd(hwnd)
        if not root_hwnd:
            return
        st = self.state_for(root_hwnd, window_key or rk, window_label or rl)
        if st.pending_submit_check:
            st.clear_submit_attempt()
            self._clear_pending_submission(root_hwnd)
        if not st.submitting_active:
            st.release_submit_lock()
        st.download_requested_at = now
        st.pre_download_signature = st.last_cue_signature
        st.last_topology_error = ""
        st.enter_transition("after_ctrl_d", now, TRANSITION_DEFAULT_S)
        self.debug_logger.log_event(
            "HOTKEY", f"Ctrl+D on {st.window_label or st.window_key} -> enter after_ctrl_d transition"
        )

    def on_ctrl_t(
        self, hwnd: int, now: float, window_key: str = "", window_label: str = ""
    ) -> list[DetectionAction]:
        root_hwnd, rk, rl = self._resolve_root_hwnd(hwnd)
        if not root_hwnd:
            return []
        st = self.state_for(root_hwnd, window_key or rk, window_label or rl)
        st.last_topology_error = ""
        if not st.last_known_empty:
            st.topology_checked_in_cycle = True
        if not st.in_transition(now):
            st.enter_transition("after_ctrl_t", now, TRANSITION_TOPOLOGY_S)
        self.debug_logger.log_event(
            "HOTKEY", f"Ctrl+T on {st.window_label or st.window_key}"
        )
        return [
            DetectionAction(
                kind=ActionKind.TOPOLOGY_CHECKED,
                ts=now,
                hwnd=st.hwnd,
                window_key=st.window_key,
                window_label=st.window_label,
            )
        ]

    def on_ctrl_a(
        self, hwnd: int, now: float, window_key: str = "", window_label: str = ""
    ) -> bool:
        """On Ctrl+A in a matched ``ginger-2025.exe`` window, set
        ``pending_submit_check = True`` without incrementing the map count.

        The check is armed even when ``has_active_task`` is still False (e.g.
        Ginger Tracker started mid-task on a Qt window exposing no task cues),
        so the confirmation dialog and "Submitting" overlay are observed via
        transition OCR. Ctrl+A alone never increments the count."""
        root_hwnd, rk, rl = self._resolve_root_hwnd(hwnd)
        if not root_hwnd:
            return False
        st = self.state_for(root_hwnd, window_key or rk, window_label or rl)
        st.ctrl_a_had_task = st.has_active_task or (
            st.topology_checked_in_cycle and not st.last_known_empty
        )
        if not st.has_active_task:
            self.debug_logger.log_event(
                "HOTKEY",
                f"Ctrl+A on {st.window_label or st.window_key} with has_active_task=False "
                f"-> arming submit check anyway (task may predate tracker start)",
            )
        if not st.submitting_active:
            st.submitting_counted = False
        st.pending_submit_check = True
        st.ctrl_a_at = now
        st.pre_submit_signature = st.last_cue_signature
        st.confirmation_visible = False
        st.confirmation_seen = False
        st.confirmation_closed_at = None
        st.user_confirmed = False
        st.tentative_click_confirm = False
        st.fast_key_confirmed = False
        st.user_confirmed_at = None
        st.submitting_seen = False
        st.last_topology_error = ""
        self._record_pending_submission(root_hwnd, now)
        st.enter_transition("after_ctrl_a", now, PENDING_SUBMISSION_TTL_S)
        self.debug_logger.log_event(
            "HOTKEY",
            f"Ctrl+A on {st.window_label or st.window_key} -> pending_submit_check=True (awaiting verification)",
        )
        return True

    def on_confirm_input(
        self,
        hwnd: int,
        now: float,
        *,
        vk: int = 0,
        kind: EventKind | None = None,
        button: str | None = None,
        pt: tuple[int, int] | None = None,
    ) -> list[DetectionAction]:
        """Process confirmation or cancellation inputs (Yes click, Enter,
        Space, Y, or Escape / No / Cancel) for a window with
        ``pending_submit_check == True``."""
        root_hwnd, rk, rl = self._resolve_root_hwnd(hwnd)
        if not root_hwnd or root_hwnd not in self.states_by_hwnd:
            return []
        st = self.states_by_hwnd[root_hwnd]
        if not st.pending_submit_check:
            if (
                button == "left"
                and kind in (None, EventKind.BUTTON_DOWN, EventKind.BUTTON_UP)
                and pt is not None
                and any(rect_contains(r, pt[0], pt[1]) for r in st.last_yes_button_rects)
                and self._is_foreground_hwnd(root_hwnd)
            ):
                if not st.submitting_active:
                    st.submitting_counted = False
                st.pending_submit_check = True
                st.pre_submit_signature = st.last_cue_signature
                st.user_confirmed = True
                st.confirmation_seen = True
                st.user_confirmed_at = now
                self._record_pending_submission(root_hwnd, now)
                st.enter_transition("after_confirm", now, PENDING_SUBMISSION_TTL_S)
                self.debug_logger.log_event(
                    "CONFIRM",
                    f"Submit triggered via Yes/Submit button click at {pt} on {st.window_label or st.window_key}",
                )
            return []

        # Keyboard confirmation / cancellation
        if kind in (None, EventKind.KEY_DOWN) and vk:
            if vk in CANCEL_KEYS:
                st.clear_submit_attempt()
                self._clear_pending_submission(root_hwnd)
                self.debug_logger.log_event(
                    "CONFIRM",
                    f"Submit cancelled via key vk=0x{vk:02x} on {st.window_label or st.window_key}",
                )
                return [
                    DetectionAction(
                        kind=ActionKind.SUBMIT_CANCELLED,
                        ts=now,
                        hwnd=st.hwnd,
                        window_key=st.window_key,
                        window_label=st.window_label,
                        detail="key_cancel",
                    )
                ]
            if vk in CONFIRM_KEYS:
                st.user_confirmed = True
                st.fast_key_confirmed = True
                st.user_confirmed_at = now
                self._record_pending_submission(root_hwnd, now)
                st.enter_transition("after_confirm", now, PENDING_SUBMISSION_TTL_S)
                self.debug_logger.log_event(
                    "CONFIRM",
                    f"Submit confirmed via key vk=0x{vk:02x} on {st.window_label or st.window_key}",
                )
                return []

        # Mouse left-click confirmation / cancellation
        if button == "left" and kind in (None, EventKind.BUTTON_DOWN, EventKind.BUTTON_UP):
            if pt is not None:
                x, y = pt
                if any(rect_contains(r, x, y) for r in st.last_cancel_button_rects):
                    st.clear_submit_attempt()
                    self._clear_pending_submission(root_hwnd)
                    self.debug_logger.log_event(
                        "CONFIRM",
                        f"Submit cancelled via No/Cancel button click at {pt} on {st.window_label or st.window_key}",
                    )
                    return [
                        DetectionAction(
                            kind=ActionKind.SUBMIT_CANCELLED,
                            ts=now,
                            hwnd=st.hwnd,
                            window_key=st.window_key,
                            window_label=st.window_label,
                            detail="click_cancel",
                        )
                    ]
                if any(rect_contains(r, x, y) for r in st.last_yes_button_rects):
                    st.user_confirmed = True
                    st.confirmation_seen = True
                    st.user_confirmed_at = now
                    self._record_pending_submission(root_hwnd, now)
                    st.enter_transition("after_confirm", now, PENDING_SUBMISSION_TTL_S)
                    self.debug_logger.log_event(
                        "CONFIRM",
                        f"Submit confirmed via Yes button click at {pt} on {st.window_label or st.window_key}",
                    )
                    return []
                if st.confirmation_visible:
                    st.tentative_click_confirm = True
                    st.user_confirmed_at = now
                    self._record_pending_submission(root_hwnd, now)
                    st.enter_transition("after_confirm", now, PENDING_SUBMISSION_TTL_S)
                    self.debug_logger.log_event(
                        "CONFIRM",
                        f"Tentative dialog click at {pt} while confirmation visible on {st.window_label or st.window_key}",
                    )
            else:
                # Explicit programmatic confirm click (pt omitted)
                st.user_confirmed = True
                st.confirmation_seen = True
                st.user_confirmed_at = now
                self._record_pending_submission(root_hwnd, now)
                st.enter_transition("after_confirm", now, PENDING_SUBMISSION_TTL_S)
                self.debug_logger.log_event(
                    "CONFIRM",
                    f"Submit confirmed via click on {st.window_label or st.window_key}",
                )
        return []

    # ------------------------------------------------------------------
    # Three-Layer Poll Step
    # ------------------------------------------------------------------
    def _inspect_window(
        self, st: HwndLifecycleState, win: Win32RootWindow, ts: float
    ) -> list[DetectionAction]:
        # Layer 2: UIA inspection on active window, any pending-submission HWND,
        # any window with popups, any window in transition, or any window without an active task yet.
        should_read_uia = (
            win.is_foreground
            or win.hwnd in self.pending_submissions
            or bool(win.popups)
            or st.in_transition(ts)
            or not st.has_active_task
        )
        uia_snap = (
            self.uia_reader.inspect_window(win)
            if should_read_uia
            else EMPTY_UIA_SNAPSHOT
        )

        pre_signals = classify_window_signals(win, uia_snap, EMPTY_OCR_SNAPSHOT)

        # Layer 3: Targeted Windows OCR ONLY during active transitions when
        # Win32 + UIA text is empty or ambiguous (and only on foreground or
        # transitioning Ginger window — never full desktop).
        ocr_snap = EMPTY_OCR_SNAPSHOT
        if needs_transition_ocr(st, win, uia_snap, pre_signals, ts):
            ocr_snap = self.ocr_reader.read_during_transition(win, ts)
            signals = (
                classify_window_signals(win, uia_snap, ocr_snap)
                if ocr_snap.invoked
                else pre_signals
            )
        else:
            signals = pre_signals

        win_actions = self._advance_hwnd_state(st, win, signals, ts)
        self.debug_logger.log_observation(win, uia_snap, ocr_snap, signals, st)
        return win_actions

    def _check_unlisted_pending_hwnd(
        self, saved_hwnd: int, desktop: Win32DesktopSnapshot, ts: float
    ) -> list[DetectionAction]:
        """Inspect a saved pending-submission HWND directly even if it was not
        returned in ``desktop.windows`` (e.g. backgrounded/unlisted window)."""
        backend = getattr(self.win32_enum, "_backend", None)
        read_fn = getattr(backend, "read_window", None)
        if not callable(read_fn):
            return []
        try:
            rec = read_fn(saved_hwnd)
        except Exception:
            return []
        if rec is None:
            return []
        st = self.state_for(saved_hwnd)
        children = (
            self.win32_enum._read_children(rec, limit=32)
            if hasattr(self.win32_enum, "_read_children")
            else rec.child_controls
        )
        win = Win32RootWindow(
            hwnd=rec.hwnd,
            pid=rec.pid or st.pid,
            window_key=st.window_key,
            window_label=st.window_label,
            title=rec.title,
            class_name=rec.class_name,
            exe_path=rec.exe_path,
            rect=rec.rect,
            is_foreground=(rec.hwnd == desktop.foreground_hwnd),
            focused_hwnd=desktop.foreground_hwnd if rec.hwnd == desktop.foreground_hwnd else 0,
            popups=(),
            child_controls=children,
        )
        if win.pid:
            st.pid = win.pid
        return self._inspect_window(st, win, ts)

    def step(self, now: float | None = None) -> tuple[Win32DesktopSnapshot, list[DetectionAction]]:
        """Execute one deterministic 3-layer scan on the background worker thread."""
        ts = time.time() if now is None else now
        self._expire_pending_submissions(ts)
        desktop = self.win32_enum.enumerate(now=ts)
        self.last_desktop = desktop
        actions: list[DetectionAction] = []

        live_hwnds = {w.hwnd for w in desktop.windows}
        keep_hwnds = live_hwnds | set(self.pending_submissions.keys())
        for stale_hwnd in [h for h in self.states_by_hwnd if h not in keep_hwnds]:
            self.states_by_hwnd.pop(stale_hwnd, None)
        self.ocr_reader.prune_hwnds(keep_hwnds)

        for win in desktop.windows:
            st = self.state_for(win.hwnd, win.window_key, win.window_label)
            st.pid = win.pid
            if self.telemetry is not None and win.exe_path:
                self.telemetry.adopt_exe_path(win.exe_path)

        # Poll C:\Ginger 2026 first so UI submissions in this tick see fresh
        # task/user metadata for cross-source deduplication.
        actions.extend(self._poll_telemetry(desktop, ts))

        checked_hwnds: set[int] = set()
        for win in desktop.windows:
            st = self.state_for(win.hwnd, win.window_key, win.window_label)
            actions.extend(self._inspect_window(st, win, ts))
            checked_hwnds.add(win.hwnd)

        # Check any pending_submissions entries by their saved HWND even if
        # GetForegroundWindow() is now a different window or it wasn't listed.
        for saved_hwnd in list(self.pending_submissions):
            if saved_hwnd not in checked_hwnds:
                actions.extend(self._check_unlisted_pending_hwnd(saved_hwnd, desktop, ts))

        return desktop, actions

    # ------------------------------------------------------------------
    # C:\Ginger 2026 Telemetry Integration
    # ------------------------------------------------------------------
    def _poll_telemetry(
        self, desktop: Win32DesktopSnapshot, now: float
    ) -> list[DetectionAction]:
        if self.telemetry is None:
            return []
        if (now - self._last_telemetry_poll) < self.telemetry_poll_s:
            return []
        self._last_telemetry_poll = now
        try:
            events = self.telemetry.poll(now)
        except Exception as exc:  # telemetry must never break UI detection
            self.debug_logger.log_event("TELEMETRY_ERROR", f"poll failed: {exc!r}")
            return []
        out: list[DetectionAction] = []
        for ev in events:
            out.extend(self.handle_telemetry_event(ev, desktop))
        return out

    def _window_for_telemetry(
        self, ev: TelemetryEvent, desktop: Win32DesktopSnapshot | None
    ) -> tuple[Win32RootWindow | None, bool]:
        """Map a telemetry event to a Ginger root window. Returns
        ``(window, exact_pid_match)``."""
        wins = list(desktop.windows) if desktop is not None else []
        pid = ev.pid
        if not pid and ev.user_id and self.telemetry is not None:
            pid = self.telemetry.pid_for_user(ev.user_id)
        if pid:
            for w in wins:
                if w.pid == pid:
                    return w, True
        if len(wins) == 1:
            return wins[0], False
        if desktop is not None and desktop.active_root_hwnd:
            awin = desktop.by_hwnd(desktop.active_root_hwnd)
            if awin is not None:
                return awin, False
        if len(self.pending_submissions) == 1:
            pending_hwnd = next(iter(self.pending_submissions))
            for w in wins:
                if w.hwnd == pending_hwnd:
                    return w, False
        return None, False

    def handle_telemetry_event(
        self, ev: TelemetryEvent, desktop: Win32DesktopSnapshot | None = None
    ) -> list[DetectionAction]:
        desktop = desktop if desktop is not None else self.last_desktop
        win, exact = self._window_for_telemetry(ev, desktop)
        st = self.states_by_hwnd.get(win.hwnd) if win is not None else None
        if win is not None:
            wkey, wlbl, pid = win.window_key, win.window_label, win.pid
        else:
            ident = str(ev.pid) if ev.pid else (ev.user_id or "ginger")
            wkey, wlbl, pid = f"telemetry:{ident}", "", ev.pid
        hwnd = win.hwnd if win is not None else 0
        who = f"{wlbl or wkey} pid={ev.pid} user_id={ev.user_id!r} role={ev.role!r}"

        if ev.kind == "topology_error":
            if st is not None and exact:
                st.telemetry_block_until = now_block = ev.ts + TELEMETRY_TOPO_BLOCK_S
                st.topology_checked_in_cycle = False
                st.release_submit_lock()
                self.debug_logger.log_event(
                    "TOPOLOGY_ERROR",
                    f"Telemetry lint/topology error on {who}: {ev.detail} "
                    f"-> UI submit increments blocked until t={now_block:.2f}",
                )
            return []

        if ev.kind == "topology_cleared":
            if st is not None and exact:
                st.telemetry_block_until = 0.0
                self.debug_logger.log_event(
                    "TOPOLOGY_CLEARED",
                    f"Telemetry lint/topology error cleared on {who}: {ev.detail}",
                )
            return []

        if ev.kind == "task_loaded":
            if st is not None and exact:
                if not st.submitting_active:
                    st.release_submit_lock()
                st.telemetry_block_until = 0.0
                if not st.has_active_task:
                    st.has_active_task = True
                    st.cleared_cue_signature = None
                    self.debug_logger.log_event(
                        "TASK_LOADED",
                        f"Telemetry task load on {who} task_id={ev.task_id!r} "
                        f"task_name={ev.task_name!r} -> has_active_task=True",
                    )
                    return [
                        DetectionAction(
                            kind=ActionKind.TASK_LOADED,
                            ts=ev.ts,
                            hwnd=hwnd,
                            window_key=wkey,
                            window_label=wlbl,
                            source="detected",
                            detail=f"telemetry:{ev.task_name or ev.task_id}",
                        )
                    ]
            return []

        if ev.kind != "map_submitted":
            return []

        if st is not None and exact and st.last_topology_error:
            self.debug_logger.log_event(
                "DEDUP_SKIP",
                f"Telemetry submit ignored on {who}: topology error dialog still visible",
            )
            return []

        had_pending = bool(hwnd and hwnd in self.pending_submissions)
        act = self._accept_submission(
            source="telemetry",
            now=ev.ts,
            hwnd=hwnd,
            window_key=wkey,
            window_label=wlbl,
            pid=pid,
            task_id=ev.task_id,
            task_name=ev.task_name,
            detail=f"{ev.source}:{ev.detail}",
            user_id=ev.user_id,
            role=ev.role,
        )
        if act is None:
            return []
        if st is not None and (exact or had_pending):
            # Telemetry confirmed the submission: settle this window's cycle so the
            # UI path cannot add a second +1 when "Submitting" or a cleared
            # workspace is observed afterwards.
            st.has_active_task = False
            st.topology_checked_in_cycle = False
            st.clear_submit_attempt()
            st.submitting_counted = True
            st.counted_at = ev.ts
            if st.last_cue_signature:
                st.cleared_cue_signature = st.last_cue_signature
        return [act]

    def _accept_submission(
        self,
        *,
        source: str,
        now: float,
        hwnd: int,
        window_key: str,
        window_label: str,
        pid: int,
        task_id: str = "",
        task_name: str = "",
        detail: str = "",
        user_id: str = "",
        role: str = "",
    ) -> DetectionAction | None:
        """Single gate for every +1: applies the shared cross-source dedup
        window and writes ``[MAP_INCREMENT]`` / ``[DEDUP_SKIP]`` diagnostics."""
        cand = SubmissionRecord(
            ts=now,
            window_key=window_key,
            pid=pid,
            task_id=task_id,
            task_name=task_name,
            source=source,
            detail=detail,
        )
        where = f"{window_label or window_key} pid={pid}"
        if self._is_in_submit_cooldown(hwnd, now):
            self.debug_logger.log_event(
                "DEDUP_SKIP",
                f"Submission skipped on {where}: HWND {hwnd:#x} in "
                f"{PENDING_SUBMISSION_COOLDOWN_S:.0f}s cooldown",
            )
            return None
        pending_entry = self.pending_submissions.get(hwnd) if hwnd else None
        if pending_entry is not None and pending_entry.counted:
            self.pending_submissions.pop(hwnd, None)
            return None
        prior = self.dedup.check_and_register(cand)
        if prior is not None:
            self.debug_logger.log_event(
                "DEDUP_SKIP",
                f"Cross-source duplicate skipped on {where}: {source}:{detail} matched "
                f"{prior.source}:{prior.detail} counted {now - prior.ts:.2f}s earlier "
                f"(task_id={task_id or prior.task_id!r} task_name={task_name or prior.task_name!r})",
            )
            return None
        if pending_entry is not None:
            pending_entry.counted = True
            self.pending_submissions.pop(hwnd, None)
        if hwnd:
            self._submit_cooldown_until_by_hwnd[hwnd] = now + PENDING_SUBMISSION_COOLDOWN_S
        self.debug_logger.log_event(
            "MAP_INCREMENT",
            f"+1 map via {source}:{detail} on {where} user_id={user_id!r} role={role!r} "
            f"task_id={task_id!r} task_name={task_name!r}",
        )
        return DetectionAction(
            kind=ActionKind.MAP_SUBMITTED,
            ts=now,
            hwnd=hwnd,
            window_key=window_key,
            window_label=window_label,
            source=source,
            detail=detail,
        )

    def _telemetry_meta_for(self, st: HwndLifecycleState) -> tuple[str, str, str, str]:
        if self.telemetry is None or not st.pid:
            return ("", "", "", "")
        try:
            return self.telemetry.metadata_for_pid(st.pid)
        except Exception:
            return ("", "", "", "")

    def _complete_submission(
        self, st: HwndLifecycleState, signals: WindowSignals, now: float, detail: str
    ) -> DetectionAction | None:
        """Settle a UI-verified submission cycle on ``st`` and return a +1
        action unless the shared dedup window says telemetry already counted it."""
        prev_sig = st.pre_submit_signature
        st.has_active_task = False
        st.topology_checked_in_cycle = False
        st.clear_submit_attempt()
        st.submitting_counted = True
        st.counted_at = now
        if signals.cue_signature and signals.cue_signature != prev_sig:
            # A brand-new task cue already replaced the submitted task's cue
            st.cleared_cue_signature = None
        else:
            st.cleared_cue_signature = signals.cue_signature
        # Brief Auto-DL observation window so custom-drawn Auto-DL "Downloading"
        # overlays are caught immediately if Auto-DL starts right after submit.
        if self.auto_dl_transition_s > 0:
            st.enter_transition("auto_dl", now, self.auto_dl_transition_s)
        self.debug_logger.log_event(
            "SUBMIT_VERIFIED",
            f"Map submission verified on {st.window_label or st.window_key} ({detail})",
        )
        uid, role, tid, tname = self._telemetry_meta_for(st)
        return self._accept_submission(
            source="ui",
            now=now,
            hwnd=st.hwnd,
            window_key=st.window_key,
            window_label=st.window_label,
            pid=st.pid,
            task_id=tid,
            task_name=tname,
            detail=detail,
            user_id=uid,
            role=role,
        )

    @staticmethod
    def _submitting_layers(
        win: Win32RootWindow, signals: WindowSignals
    ) -> str:
        """Describe which layer(s) surfaced the "Submitting" text (for diagnostics)."""
        layers: list[str] = []
        if win.title and _SUBMITTING_RE.search(win.title):
            layers.append(f"win32_title={win.title!r}")
        for pop in win.popups:
            hit = next(
                (t for t in (pop.title, *pop.texts) if t and _SUBMITTING_RE.search(t)),
                "",
            )
            if hit:
                layers.append(f"win32_popup={hit!r}")
                break
        return ", ".join(layers) or "uia/ocr"

    def _handle_submitting(
        self,
        st: HwndLifecycleState,
        win: Win32RootWindow,
        signals: WindowSignals,
        now: float,
        source_desc: str,
    ) -> list[DetectionAction]:
        """Leading-edge "Submitting" handling with a per-HWND / per-cycle lock.

        In ``ginger-2025.exe`` the topology check and user confirmation both
        happen *before* "Submitting" is shown, so its first sighting (without an
        error on screen) is a reliable submission signal regardless of whether
        ``has_active_task`` / ``pending_submit_check`` were ever set.
        """
        st.submitting_seen = True
        st.enter_transition("after_confirm", now, TRANSITION_DEFAULT_S)
        if st.submitting_active:
            return []  # same dialog across poll ticks: locked
        st.submitting_active = True
        where = f"{st.window_label or st.window_key} pid={st.pid}"
        self.debug_logger.log_event(
            "SUBMITTING_HIT",
            f"'Submitting' on {where} via {source_desc} "
            f"(has_active_task={st.has_active_task}, pending_submit={st.pending_submit_check})",
        )
        if now < st.telemetry_block_until:
            self.debug_logger.log_event(
                "DEDUP_SKIP",
                f"'Submitting' on {where} ignored: telemetry topology/lint error active",
            )
            return []
        if st.submitting_counted and (now - st.counted_at) <= TRANSITION_DEFAULT_S:
            self.debug_logger.log_event(
                "DEDUP_SKIP",
                f"'Submitting' on {where} skipped: cycle already counted "
                f"{now - st.counted_at:.2f}s ago (per-HWND lock)",
            )
            st.clear_submit_attempt()
            st.submitting_seen = True
            return []
        act = self._complete_submission(st, signals, now, "submitting_detected")
        # Keep the window in transition while the dialog stays up
        st.submitting_seen = True
        return [act] if act is not None else []

    def _advance_hwnd_state(
        self,
        st: HwndLifecycleState,
        win: Win32RootWindow,
        signals: WindowSignals,
        now: float,
    ) -> list[DetectionAction]:
        out: list[DetectionAction] = []
        st.window_label = win.window_label
        if signals.yes_button_rects:
            st.last_yes_button_rects = signals.yes_button_rects
        elif not signals.is_confirm_prompt:
            st.last_yes_button_rects = ()
        if signals.cancel_button_rects:
            st.last_cancel_button_rects = signals.cancel_button_rects
        elif not signals.is_confirm_prompt:
            st.last_cancel_button_rects = ()

        # --------------------------------------------------------------
        # 1. Topology Error guard (any layer)
        # --------------------------------------------------------------
        if signals.has_topology_error:
            was_pending = st.pending_submit_check
            st.clear_submit_attempt()
            self._clear_pending_submission(st.hwnd)
            st.release_submit_lock()
            st.topology_checked_in_cycle = False
            st.has_active_task = True
            st.cleared_cue_signature = None
            if was_pending or signals.topology_error_text != st.last_topology_error:
                st.last_topology_error = signals.topology_error_text
                self.debug_logger.log_event(
                    "TOPOLOGY_ERROR",
                    f"Topology error on {st.window_label or st.window_key}: "
                    f"{signals.topology_error_text!r} -> pending_submit_check=False, has_active_task=True",
                )
                out.append(
                    DetectionAction(
                        kind=ActionKind.TOPOLOGY_ERROR,
                        ts=now,
                        hwnd=st.hwnd,
                        window_key=st.window_key,
                        window_label=st.window_label,
                        detail=signals.topology_error_text,
                    )
                )
            return out
        st.last_topology_error = ""

        # --------------------------------------------------------------
        # 2. "Submitting" (any layer) -> +1 once per cycle, unconditionally
        # --------------------------------------------------------------
        if signals.is_submitting and not signals.has_transfer_error:
            return self._handle_submitting(
                st, win, signals, now, self._submitting_layers(win, signals)
            )
        if st.submitting_active:
            # "Submitting" cleared: always unlock so the next submission cycle can count.
            st.submitting_active = False
            st.submitting_seen = False
            st.submitting_counted = False
            self.debug_logger.log_event(
                "SUBMITTING_CLEARED",
                f"'Submitting' cleared on {st.window_label or st.window_key} -> cycle lock released",
            )

        # --------------------------------------------------------------
        # 3. Pending Submit Check Lifecycle
        # --------------------------------------------------------------
        if st.pending_submit_check:
            if signals.has_transfer_error:
                st.clear_submit_attempt()
                self._clear_pending_submission(st.hwnd)
                st.has_active_task = True
                self.debug_logger.log_event(
                    "SUBMIT_ERROR",
                    f"Submit error on {st.window_label or st.window_key}: {signals.transfer_error_text!r}",
                )
                out.append(
                    DetectionAction(
                        kind=ActionKind.SUBMIT_CANCELLED,
                        ts=now,
                        hwnd=st.hwnd,
                        window_key=st.window_key,
                        window_label=st.window_label,
                        detail=signals.transfer_error_text,
                    )
                )
                return out

            if signals.is_confirm_prompt:
                st.confirmation_visible = True
                st.confirmation_seen = True
                st.confirmation_closed_at = None
                st.enter_transition("awaiting_confirmation", now, TRANSITION_DEFAULT_S)
                return out

            if st.confirmation_visible:
                st.confirmation_visible = False
                st.confirmation_closed_at = now

            confirmed = (
                st.user_confirmed or st.tentative_click_confirm or st.fast_key_confirmed
            )

            # Verification Path B: Confirmation appeared & user confirmed, and workspace
            # cleared without error (or immediately transitioned to Auto-DL / new task).
            # Covers fast submissions whose "Submitting" flashed between poll ticks.
            # A blind key confirm only counts when a task was known at Ctrl+A time,
            # so Ctrl+A + Enter on an empty workspace can never produce +1.
            path_b_eligible = st.confirmation_seen or (
                st.fast_key_confirmed and st.ctrl_a_had_task
            )
            if path_b_eligible and confirmed:
                cue_cleared_or_changed = bool(
                    st.pre_submit_signature
                    and (
                        not signals.has_loaded_task_cue
                        or signals.cue_signature != st.pre_submit_signature
                    )
                )
                workspace_cleared = (
                    signals.is_workspace_empty
                    or signals.is_downloading
                    or cue_cleared_or_changed
                )
                if workspace_cleared:
                    if now < st.telemetry_block_until:
                        self.debug_logger.log_event(
                            "DEDUP_SKIP",
                            f"Workspace-cleared submit on {st.window_label or st.window_key} ignored: telemetry topology/lint error active",
                        )
                        st.clear_submit_attempt()
                        return out
                    act = self._complete_submission(st, signals, now, "workspace_cleared")
                    if act is not None:
                        out.append(act)
                elif (
                    st.confirmation_seen
                    and st.user_confirmed
                    and not st.tentative_click_confirm
                    and st.confirmation_closed_at is not None
                    and (now - st.confirmation_closed_at) >= CONFIRM_DISMISS_GRACE_S
                    and not signals.has_loaded_task_cue
                    and now >= st.telemetry_block_until
                ):
                    # Explicit Yes / Enter / Space / Y confirmation on a bare-title window
                    # where "Submitting" flashed between poll ticks and no error appeared.
                    act = self._complete_submission(st, signals, now, "confirm_dismissed")
                    if act is not None:
                        out.append(act)
                elif (
                    st.confirmation_closed_at is not None
                    and (now - st.confirmation_closed_at) >= CONFIRM_DISMISS_GRACE_S
                    and signals.has_loaded_task_cue
                ):
                    # Dialog closed after tentative click, no Submitting appeared, and the
                    # exact same task remains loaded -> user clicked No / dismissed dialog.
                    st.clear_submit_attempt()
                    self._clear_pending_submission(st.hwnd)
                    self.debug_logger.log_event(
                        "CONFIRM",
                        f"Confirmation closed with loaded task unchanged on {st.window_label or st.window_key} -> cancelled",
                    )
                    out.append(
                        DetectionAction(
                            kind=ActionKind.SUBMIT_CANCELLED,
                            ts=now,
                            hwnd=st.hwnd,
                            window_key=st.window_key,
                            window_label=st.window_label,
                            detail="dialog_dismissed_task_intact",
                        )
                    )
                    return out

            # Safety expiration if Ctrl+A never produced confirmation or submitting
            if (
                st.pending_submit_check
                and st.hwnd not in self.pending_submissions
                and now > st.transition_until
            ):
                st.clear_submit_attempt()
                self.debug_logger.log_event(
                    "TIMEOUT",
                    f"Pending submit check expired without confirmation on {st.window_label or st.window_key}",
                )
                return out

            if st.pending_submit_check:
                return out

        # --------------------------------------------------------------
        # 3. "Downloading" Dialog / Overlay Lifecycle (Ctrl+D & Auto-DL)
        # --------------------------------------------------------------
        if signals.is_downloading:
            if not st.downloading_seen:
                self.debug_logger.log_event(
                    "DOWNLOADING",
                    f"Downloading detected on {st.window_label or st.window_key}",
                )
            st.downloading_seen = True
            st.enter_transition(
                st.transition_reason or "auto_dl", now, TRANSITION_DEFAULT_S
            )
            return out

        if st.downloading_seen and not signals.is_downloading:
            st.downloading_seen = False
            if signals.has_transfer_error or signals.is_workspace_empty:
                st.download_requested_at = None
                st.transition_reason = ""
                st.transition_until = 0.0
                self.debug_logger.log_event(
                    "DOWNLOAD_FAILED",
                    f"Download ended without loaded task on {st.window_label or st.window_key}",
                )
                return out

            source = "hotkey" if st.download_requested_at is not None else "auto"
            st.has_active_task = True
            st.release_submit_lock()
            st.cleared_cue_signature = None
            if signals.cue_signature:
                st.last_cue_signature = signals.cue_signature
            st.download_requested_at = None
            st.transition_reason = ""
            st.transition_until = 0.0
            self.debug_logger.log_event(
                "TASK_LOADED",
                f"Downloading completed on {st.window_label or st.window_key} -> has_active_task=True (source={source})",
            )
            out.append(
                DetectionAction(
                    kind=ActionKind.TASK_LOADED,
                    ts=now,
                    hwnd=st.hwnd,
                    window_key=st.window_key,
                    window_label=st.window_label,
                    source=source,
                    detail="downloading_completed",
                )
            )
            return out

        # --------------------------------------------------------------
        # 4. Passive / Synchronous Win32 Title & UIA Task Cues
        # --------------------------------------------------------------
        st.last_known_empty = signals.is_workspace_empty
        if signals.is_workspace_empty:
            st.cleared_cue_signature = None
            st.last_cue_signature = ""
            st.topology_checked_in_cycle = False
            if st.has_active_task:
                st.has_active_task = False
                self.debug_logger.log_event(
                    "WORKSPACE_EMPTY",
                    f"Workspace empty cue on {st.window_label or st.window_key} -> has_active_task=False",
                )
            return out

        if signals.has_loaded_task_cue:
            st.last_cue_signature = signals.cue_signature
            can_activate = (
                st.cleared_cue_signature is None
                or signals.cue_signature != st.cleared_cue_signature
            )
            if can_activate:
                st.cleared_cue_signature = None
                if not st.has_active_task:
                    source = "hotkey" if st.download_requested_at is not None else "detected"
                    st.has_active_task = True
                    st.release_submit_lock()
                    st.has_active_task = True
                    st.download_requested_at = None
                    st.transition_reason = ""
                    st.transition_until = 0.0
                    self.debug_logger.log_event(
                        "TASK_LOADED",
                        f"Loaded task cue on {st.window_label or st.window_key} ({signals.cue_signature!r}) -> has_active_task=True",
                    )
                    out.append(
                        DetectionAction(
                            kind=ActionKind.TASK_LOADED,
                            ts=now,
                            hwnd=st.hwnd,
                            window_key=st.window_key,
                            window_label=st.window_label,
                            source=source,
                            detail=signals.cue_signature,
                        )
                    )
                elif (
                    st.download_requested_at is not None
                    and signals.cue_signature != st.pre_download_signature
                ):
                    st.download_requested_at = None
                    st.transition_reason = ""
                    st.transition_until = 0.0
                    self.debug_logger.log_event(
                        "TASK_REPLACED",
                        f"New task cue after Ctrl+D on {st.window_label or st.window_key} ({signals.cue_signature!r})",
                    )
                    out.append(
                        DetectionAction(
                            kind=ActionKind.TASK_LOADED,
                            ts=now,
                            hwnd=st.hwnd,
                            window_key=st.window_key,
                            window_label=st.window_label,
                            source="hotkey",
                            detail=signals.cue_signature,
                        )
                    )

        if st.transition_until and now > st.transition_until:
            st.download_requested_at = None
            st.transition_reason = ""
            st.transition_until = 0.0

        return out

    def close(self) -> None:
        self.uia_reader.close()
        self.ocr_reader.close()
