"""Windows multi-window focus & low-level input listener via ctypes.

* Primary window detection inspects the foreground window's owning Windows
  process executable name via ``GetWindowThreadProcessId`` +
  ``QueryFullProcessImageNameW`` (with Toolhelp32 snapshot fallback), treating
  any window owned by ``ginger-2025.exe`` (case-insensitive) as a valid Ginger
  2025 window regardless of its window title.
* Supports 3 to 5 (or more) concurrent ``ginger-2025.exe`` windows: enumerates
  all matching top-level windows, assigns stable slot labels (``W1..Wn``),
  resolves owned child dialogs back to their parent ``ginger-2025.exe`` window
  slot, and treats ONLY the single currently focused foreground window as
  active.
* Configurable process/title override allows matching custom executable names
  or window titles when testing without live Ginger 2025 tasks.
* Low-level keyboard and mouse hooks (WH_KEYBOARD_LL / WH_MOUSE_LL) run on a
  dedicated thread with its own Win32 message loop, passing every event onward
  via CallNextHookEx without interfering with Ginger 2025.
"""

from __future__ import annotations

import ctypes
import logging
import ntpath
import os
import queue
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Protocol

from .config import DEFAULT_PROCESS_NAME
from .focus import (
    UNFOCUSED_SNAPSHOT,
    FocusSnapshot,
    WindowInfo,
    WindowRegistry,
    hwnd_key,
    window_matches,
)
from .input_rules import (
    ALT_KEYS,
    CTRL_KEYS,
    VK_ESCAPE,
    Classified,
    EventKind,
    InputClassifier,
    RawInput,
)

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_QUIT = 0x0012
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_MOUSEWHEEL, WM_XBUTTONDOWN, WM_XBUTTONUP, WM_MOUSEHWHEEL = 0x020A, 0x020B, 0x020C, 0x020E
LLKHF_INJECTED, LLMHF_INJECTED = 0x10, 0x01
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GW_OWNER = 4
GA_ROOT = 2
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_POPUP = 0x80000000
WS_EX_DLGMODALFRAME = 0x00000001
WS_EX_TOOLWINDOW = 0x00000080
ERROR_ALREADY_EXISTS = 183

_BUTTON_MSGS = {
    WM_LBUTTONDOWN: (EventKind.BUTTON_DOWN, "left"),
    WM_LBUTTONUP: (EventKind.BUTTON_UP, "left"),
    WM_RBUTTONDOWN: (EventKind.BUTTON_DOWN, "right"),
    WM_RBUTTONUP: (EventKind.BUTTON_UP, "right"),
    WM_MBUTTONDOWN: (EventKind.BUTTON_DOWN, "middle"),
    WM_MBUTTONUP: (EventKind.BUTTON_UP, "middle"),
}
_VK_BUTTONS = {0x01: "left", 0x02: "right", 0x04: "middle", 0x05: "x1", 0x06: "x2"}

DRAG_THROTTLE_S = 0.1
FOREGROUND_CACHE_S = 0.2
WINDOW_SCAN_INTERVAL_S = 2.5
EXE_CACHE_TTL_S = 30.0
MAX_HOOK_QUEUE = 2048


@dataclass(frozen=True)
class HookEvent:
    ts: float
    classified: Classified
    hwnd: int = 0
    vk: int = 0
    kind: EventKind | None = None
    button: str | None = None
    pt: tuple[int, int] | None = None


@dataclass(frozen=True)
class RawChildControl:
    hwnd: int
    class_name: str
    text: str
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)


@dataclass(frozen=True)
class RawWindowRecord:
    hwnd: int
    pid: int
    title: str
    exe_path: str
    visible: bool = True
    owner_hwnd: int = 0
    is_tool_window: bool = False
    class_name: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_popup: bool = False
    is_dialog_frame: bool = False
    child_controls: tuple[RawChildControl, ...] = ()


class WindowBackend(Protocol):
    """Abstraction over Win32 window/process queries (enables deterministic
    multi-window process-matching integration tests)."""

    def foreground_hwnd(self) -> int: ...
    def read_window(self, hwnd: int) -> RawWindowRecord | None: ...
    def list_visible_windows(self) -> list[RawWindowRecord]: ...


if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ULONG_PTR),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
    ]
    user32.PostThreadMessageW.argtypes = [
        wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    ]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE


def physical_buttons_down() -> set[str]:
    if not IS_WINDOWS:
        return set()
    return {name for vk, name in _VK_BUTTONS.items() if user32.GetAsyncKeyState(vk) & 0x8000}


def _any_vk_physically_down(vks: frozenset[int]) -> bool:
    if not IS_WINDOWS:
        return False
    return any(bool(user32.GetAsyncKeyState(vk) & 0x8000) for vk in vks)


def _root_hwnd_at_point(pt: tuple[int, int]) -> int:
    """Resolve the top-level root HWND under screen coordinates ``pt``."""
    if not IS_WINDOWS:
        return 0
    try:
        h = int(user32.WindowFromPoint(wintypes.POINT(pt[0], pt[1])) or 0)
        if not h:
            return 0
        root = int(user32.GetAncestor(h, GA_ROOT) or 0)
        return root or h
    except Exception:
        return 0


def _pid_for_hwnd(hwnd: int) -> int:
    if not IS_WINDOWS or not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    try:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _same_window_family(hwnd_a: int, hwnd_b: int) -> bool:
    """Return True if ``hwnd_a`` and ``hwnd_b`` are the same window, share an
    owner relationship, or belong to the same process (e.g. a Qt dialog popup)."""
    if not hwnd_a or not hwnd_b:
        return False
    if hwnd_a == hwnd_b:
        return True
    if not IS_WINDOWS:
        return False
    try:
        if int(user32.GetWindow(hwnd_a, GW_OWNER) or 0) == hwnd_b:
            return True
        if int(user32.GetWindow(hwnd_b, GW_OWNER) or 0) == hwnd_a:
            return True
    except Exception:
        pass
    pid_a = _pid_for_hwnd(hwnd_a)
    pid_b = _pid_for_hwnd(hwnd_b)
    return bool(pid_a and pid_a == pid_b)


def _toolhelp_exe_for_pid(pid: int) -> str:
    """Fallback process executable name lookup via Toolhelp32 snapshot."""
    if not IS_WINDOWS or pid <= 0:
        return ""
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return ""
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return ""
        while True:
            if int(entry.th32ProcessID) == pid:
                return entry.szExeFile
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return ""


# ----------------------------------------------------------------------
# Input hooks
# ----------------------------------------------------------------------
class InputHookThread(threading.Thread):
    """Installs low-level keyboard/mouse hooks and pushes :class:`HookEvent`
    items for counting actions and workflow hotkeys onto ``out_queue``."""

    def __init__(self, out_queue: "queue.Queue[HookEvent]") -> None:
        super().__init__(name="GingerTrackerHooks", daemon=True)
        self.out_queue = out_queue
        self.classifier = InputClassifier(
            button_probe=physical_buttons_down,
            ctrl_probe=self._is_ctrl_down if IS_WINDOWS else None,
            alt_probe=self._is_alt_down if IS_WINDOWS else None,
        )
        self._thread_id = 0
        self._last_drag = 0.0
        self._last_hwnd = 0
        self._ready = threading.Event()
        self.error: str | None = None
        self._kb_proc = HOOKPROC(self._keyboard_proc) if IS_WINDOWS else None
        self._ms_proc = HOOKPROC(self._mouse_proc) if IS_WINDOWS else None

    def _is_ctrl_down(self) -> bool:
        return bool(self.classifier.keys_down & CTRL_KEYS) or _any_vk_physically_down(CTRL_KEYS)

    def _is_alt_down(self) -> bool:
        return bool(self.classifier.keys_down & ALT_KEYS) or _any_vk_physically_down(ALT_KEYS)

    def _emit(self, raw: RawInput, pt: tuple[int, int] | None = None, click_hwnd: int = 0) -> None:
        fg_hwnd = int(user32.GetForegroundWindow() or 0) if IS_WINDOWS else 0
        if fg_hwnd != self._last_hwnd:
            self.classifier.keys_down.clear()
            self.classifier.buttons_down.clear()
            self._last_hwnd = fg_hwnd

        # For mouse input, require the cursor target window to belong to the
        # active foreground window's family. This ensures taskbar clicks,
        # external window clicks, and focus-activating clicks onto an unfocused
        # Ginger window never start the active worktimer.
        is_mouse = raw.kind in (
            EventKind.BUTTON_DOWN,
            EventKind.BUTTON_UP,
            EventKind.WHEEL,
            EventKind.MOUSE_MOVE,
        )
        if is_mouse and click_hwnd and fg_hwnd and not _same_window_family(click_hwnd, fg_hwnd):
            if raw.kind is EventKind.BUTTON_UP and raw.button:
                self.classifier.buttons_down.discard(raw.button)
            return

        hwnd = click_hwnd or fg_hwnd
        c = self.classifier.classify(raw)
        is_cancel_key = raw.kind is EventKind.KEY_DOWN and raw.vk == VK_ESCAPE
        if not (c.counts or c.hotkey or is_cancel_key):
            return
        if c.reason == "drag":
            if raw.ts - self._last_drag < DRAG_THROTTLE_S:
                return
            self._last_drag = raw.ts
        ev = HookEvent(
            ts=raw.ts,
            classified=c,
            hwnd=hwnd,
            vk=raw.vk,
            kind=raw.kind,
            button=raw.button,
            pt=pt,
        )
        try:
            self.out_queue.put_nowait(ev)
        except queue.Full:
            try:
                self.out_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.out_queue.put_nowait(ev)
            except queue.Full:
                pass

    def _keyboard_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code == 0:
                kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                injected = bool(kb.flags & LLKHF_INJECTED)
                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self._emit(RawInput(EventKind.KEY_DOWN, time.time(), vk=kb.vkCode, injected=injected))
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    self._emit(RawInput(EventKind.KEY_UP, time.time(), vk=kb.vkCode, injected=injected))
        except Exception:
            log.exception("keyboard hook error")
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _mouse_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code == 0:
                ms = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                injected = bool(ms.flags & LLMHF_INJECTED)
                now = time.time()
                pt = (int(ms.pt.x), int(ms.pt.y))
                if w_param == WM_MOUSEMOVE:
                    if self.classifier.buttons_down and (now - self._last_drag >= DRAG_THROTTLE_S):
                        self._emit(
                            RawInput(EventKind.MOUSE_MOVE, now, injected=injected),
                            pt=pt,
                            click_hwnd=_root_hwnd_at_point(pt),
                        )
                elif w_param in _BUTTON_MSGS:
                    kind, button = _BUTTON_MSGS[w_param]
                    self._emit(
                        RawInput(kind, now, button=button, injected=injected),
                        pt=pt,
                        click_hwnd=_root_hwnd_at_point(pt),
                    )
                elif w_param in (WM_XBUTTONDOWN, WM_XBUTTONUP):
                    button = "x1" if (ms.mouseData >> 16) & 0xFFFF == 1 else "x2"
                    kind = EventKind.BUTTON_DOWN if w_param == WM_XBUTTONDOWN else EventKind.BUTTON_UP
                    self._emit(
                        RawInput(kind, now, button=button, injected=injected),
                        pt=pt,
                        click_hwnd=_root_hwnd_at_point(pt),
                    )
                elif w_param in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                    self._emit(
                        RawInput(EventKind.WHEEL, now, injected=injected),
                        pt=pt,
                        click_hwnd=_root_hwnd_at_point(pt),
                    )
        except Exception:
            log.exception("mouse hook error")
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def run(self) -> None:
        if not IS_WINDOWS:
            self.error = "Input hooks are only available on Windows."
            self._ready.set()
            return
        self._thread_id = kernel32.GetCurrentThreadId()
        hmod = kernel32.GetModuleHandleW(None)
        kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc, hmod, 0)
        ms = user32.SetWindowsHookExW(WH_MOUSE_LL, self._ms_proc, hmod, 0)
        if not kb or not ms:
            self.error = f"SetWindowsHookExW failed (error {ctypes.get_last_error()})"
            log.error(self.error)
        self._ready.set()
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if kb:
                user32.UnhookWindowsHookEx(kb)
            if ms:
                user32.UnhookWindowsHookEx(ms)

    def start_and_wait(self, timeout: float = 5.0) -> "InputHookThread":
        self.start()
        self._ready.wait(timeout)
        return self

    def stop(self) -> None:
        if IS_WINDOWS and self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)


# ----------------------------------------------------------------------
# Win32 window/process query backend
# ----------------------------------------------------------------------
class _Win32WindowBackend:
    def __init__(self, own_pid: int, sandbox_hwnds: set[int]) -> None:
        self.own_pid = own_pid
        self.sandbox_hwnds = sandbox_hwnds
        # pid -> (exe_path, expires_at_monotonic)
        self._exe_cache: dict[int, tuple[str, float]] = {}

    def foreground_hwnd(self) -> int:
        if not IS_WINDOWS:
            return 0
        return int(user32.GetForegroundWindow() or 0)

    def exe_for_pid(self, pid: int) -> str:
        if not IS_WINDOWS or pid <= 0:
            return ""
        now_m = time.monotonic()
        cached = self._exe_cache.get(pid)
        if cached is not None and now_m < cached[1]:
            return cached[0]
        exe = ""
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            try:
                size = wintypes.DWORD(1024)
                buf = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    exe = buf.value
            finally:
                kernel32.CloseHandle(h)
        if not exe:
            exe = _toolhelp_exe_for_pid(pid)
        if exe:
            if len(self._exe_cache) > 256:
                self._exe_cache.clear()
            self._exe_cache[pid] = (exe, now_m + EXE_CACHE_TTL_S)
        return exe

    @staticmethod
    def _window_text(hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    @staticmethod
    def _window_class(hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(128)
        n = user32.GetClassNameW(hwnd, buf, 128)
        return buf.value if n > 0 else ""

    @staticmethod
    def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
        rc = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        return (0, 0, 0, 0)

    def read_child_controls(self, parent_hwnd: int, limit: int = 64) -> tuple[RawChildControl, ...]:
        if not IS_WINDOWS or not parent_hwnd or not user32.IsWindow(parent_hwnd):
            return ()
        children: list[RawChildControl] = []

        @WNDENUMPROC
        def _child_cb(chwnd: int, _lparam: int) -> bool:
            if len(children) >= limit:
                return False
            try:
                if not user32.IsWindowVisible(chwnd):
                    return True
                txt = self._window_text(int(chwnd)).strip()
                cls = self._window_class(int(chwnd))
                rect = self._window_rect(int(chwnd))
                if txt or cls:
                    children.append(RawChildControl(int(chwnd), cls, txt, rect))
            except Exception:
                pass
            return True

        try:
            user32.EnumChildWindows(parent_hwnd, _child_cb, 0)
        except Exception:
            pass
        return tuple(children)

    def read_window(self, hwnd: int, include_children: bool = False) -> RawWindowRecord | None:
        if not IS_WINDOWS or not hwnd or not user32.IsWindow(hwnd):
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        is_sandbox = int(hwnd) in self.sandbox_hwnds
        owner = int(user32.GetWindow(hwnd, GW_OWNER) or 0)
        is_sandbox_popup = owner in self.sandbox_hwnds if owner else False
        if pid.value == self.own_pid and not (is_sandbox or is_sandbox_popup):
            return None
        title = self._window_text(hwnd)
        cls_name = self._window_class(hwnd)
        rect = self._window_rect(hwnd)
        style = int(user32.GetWindowLongW(hwnd, GWL_STYLE) or 0)
        ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) or 0)
        is_popup = bool(style & WS_POPUP) or bool(owner)
        is_dlg = bool(ex_style & WS_EX_DLGMODALFRAME) or cls_name in (
            "#32770",
            "QDialog",
            "QMessageBox",
            "QProgressDialog",
        )
        children = self.read_child_controls(int(hwnd)) if include_children else ()
        if is_sandbox or is_sandbox_popup:
            # Mock Sandbox windows (and their owned confirmation dialogs)
            # simulate ginger-2025.exe windows during Test Mode without
            # polluting the shift database.
            return RawWindowRecord(
                hwnd=int(hwnd),
                pid=pid.value,
                title=title,
                exe_path=DEFAULT_PROCESS_NAME,
                visible=bool(user32.IsWindowVisible(hwnd)),
                owner_hwnd=owner if is_sandbox_popup else 0,
                is_tool_window=False,
                class_name=cls_name,
                rect=rect,
                is_popup=is_sandbox_popup,
                is_dialog_frame=is_sandbox_popup or is_dlg,
                child_controls=children,
            )
        exe = self.exe_for_pid(pid.value)
        return RawWindowRecord(
            hwnd=int(hwnd),
            pid=pid.value,
            title=title,
            exe_path=exe,
            visible=bool(user32.IsWindowVisible(hwnd)),
            owner_hwnd=owner,
            is_tool_window=bool(ex_style & WS_EX_TOOLWINDOW),
            class_name=cls_name,
            rect=rect,
            is_popup=is_popup,
            is_dialog_frame=is_dlg,
            child_controls=children,
        )

    def list_visible_windows(self) -> list[RawWindowRecord]:
        if not IS_WINDOWS:
            return []
        records: list[RawWindowRecord] = []

        @WNDENUMPROC
        def _cb(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                rec = self.read_window(int(hwnd))
                if rec is not None:
                    records.append(rec)
            except Exception:
                log.debug("EnumWindows callback skipped hwnd=%s", hwnd)
            return True

        user32.EnumWindows(_cb, 0)
        return records


# ----------------------------------------------------------------------
# Multi-window foreground detector
# ----------------------------------------------------------------------
class ForegroundDetector:
    """Detects all running ``ginger-2025.exe`` windows (e.g. 3 to 5 concurrent
    instances) while identifying ONLY the single currently focused foreground
    ``ginger-2025.exe`` window as active."""

    def __init__(
        self,
        title_patterns: list[str] | None = None,
        process_names: list[str] | None = None,
        backend: WindowBackend | None = None,
    ) -> None:
        self.title_patterns = [] if title_patterns is None else list(title_patterns)
        self.process_names = (
            [DEFAULT_PROCESS_NAME] if process_names is None else list(process_names)
        )
        self.registry = WindowRegistry()
        self._own_pid = os.getpid()
        self.sandbox_hwnds: set[int] = set()
        self._backend: WindowBackend = backend or _Win32WindowBackend(
            self._own_pid, self.sandbox_hwnds
        )
        self._use_default_backend = backend is None
        self._cached_matches: tuple[WindowInfo, ...] = ()
        self._last_scan = 0.0
        self._fg_cache_hwnd = -1
        self._fg_cache_until = 0.0
        self._fg_cache_snap: FocusSnapshot = UNFOCUSED_SNAPSHOT
        self.last_title = ""
        self.last_exe = ""
        self.last_external_title = ""
        self.last_external_exe = ""

    def configure(self, title_patterns: list[str], process_names: list[str]) -> None:
        self.title_patterns = list(title_patterns)
        self.process_names = list(process_names)
        self.invalidate_cache()

    def invalidate_cache(self) -> None:
        self._last_scan = 0.0
        self._fg_cache_until = 0.0

    def _resolve_root_window(
        self,
        rec: RawWindowRecord,
        t_pats: list[str],
        p_names: list[str],
    ) -> RawWindowRecord:
        """If ``rec`` is a visible modal dialog or floating panel owned by a
        visible matching ``ginger-2025.exe`` main window, resolve it to that
        parent window so focus, hotkeys, and task cycles stay on the parent
        ``W1..W5`` slot."""
        cur = rec
        visited = {cur.hwnd}
        for _ in range(6):
            if not cur.owner_hwnd or cur.owner_hwnd in visited:
                break
            visited.add(cur.owner_hwnd)
            owner = self._backend.read_window(cur.owner_hwnd)
            if owner is None or not owner.visible:
                break
            if window_matches(owner.title, owner.exe_path, t_pats, p_names):
                cur = owner
            else:
                break
        return cur

    def scan_matching_windows(
        self,
        title_patterns: list[str] | None = None,
        process_names: list[str] | None = None,
        update_registry: bool = True,
    ) -> list[WindowInfo]:
        """Enumerate all currently open top-level windows matching the target
        process executable (``ginger-2025.exe``) or title override."""
        if self._use_default_backend and not IS_WINDOWS:
            return []
        t_pats = self.title_patterns if title_patterns is None else title_patterns
        p_names = self.process_names if process_names is None else process_names
        visible = self._backend.list_visible_windows()
        by_hwnd = {r.hwnd: r for r in visible}
        seen_keys: set[str] = set()
        found: list[WindowInfo] = []

        for rec in visible:
            if not window_matches(rec.title, rec.exe_path, t_pats, p_names):
                continue
            if rec.is_tool_window:
                continue
            # Skip owned child dialogs whose parent Ginger window is also visible.
            if rec.owner_hwnd and rec.owner_hwnd in by_hwnd:
                owner = by_hwnd[rec.owner_hwnd]
                if owner.visible and window_matches(owner.title, owner.exe_path, t_pats, p_names):
                    continue
            key = hwnd_key(rec.hwnd)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            display_title = rec.title or ntpath.basename(rec.exe_path.replace("/", "\\"))
            label = (
                self.registry.register(key, display_title)
                if update_registry
                else (self.registry.label_for(key) or f"W{len(found) + 1}")
            )
            found.append(
                WindowInfo(
                    rec.hwnd,
                    rec.pid,
                    rec.title,
                    rec.exe_path,
                    key,
                    label,
                    class_name=rec.class_name,
                    rect=rec.rect,
                )
            )

        if update_registry:
            self.registry.sync_live_keys(w.window_key for w in found)
            found.sort(
                key=lambda w: int(w.window_label[1:]) if w.window_label[1:].isdigit() else 999
            )
            self._cached_matches = tuple(found)
            self._last_scan = time.monotonic()
        return found

    def inspect_hwnd(self, hwnd: int, scan_interval_s: float = WINDOW_SCAN_INTERVAL_S) -> FocusSnapshot:
        """Resolve a specific HWND (e.g. captured by a hook event or current
        foreground window) into a :class:`FocusSnapshot`."""
        if self._use_default_backend and not IS_WINDOWS:
            return UNFOCUSED_SNAPSHOT
        now_m = time.monotonic()
        if hwnd == self._fg_cache_hwnd and now_m < self._fg_cache_until:
            return self._fg_cache_snap
        if now_m - self._last_scan >= scan_interval_s:
            self.scan_matching_windows()
        if not hwnd:
            snap = FocusSnapshot(focused=False, matching_windows=self._cached_matches)
            self._fg_cache_hwnd, self._fg_cache_until, self._fg_cache_snap = (
                hwnd, now_m + FOREGROUND_CACHE_S, snap
            )
            return snap
        rec = self._backend.read_window(hwnd)
        if rec is None:
            snap = FocusSnapshot(focused=False, matching_windows=self._cached_matches)
            self._fg_cache_hwnd, self._fg_cache_until, self._fg_cache_snap = (
                hwnd, now_m + FOREGROUND_CACHE_S, snap
            )
            return snap

        self.last_title = rec.title
        self.last_exe = rec.exe_path
        if rec.title or rec.exe_path:
            self.last_external_title = rec.title
            self.last_external_exe = (
                ntpath.basename(rec.exe_path.replace("/", "\\")) if rec.exe_path else ""
            )

        if not window_matches(rec.title, rec.exe_path, self.title_patterns, self.process_names):
            snap = FocusSnapshot(
                focused=False,
                hwnd=rec.hwnd,
                title=rec.title,
                exe_path=rec.exe_path,
                matching_windows=self._cached_matches,
            )
            self._fg_cache_hwnd, self._fg_cache_until, self._fg_cache_snap = (
                hwnd, now_m + FOREGROUND_CACHE_S, snap
            )
            return snap

        root_rec = self._resolve_root_window(rec, self.title_patterns, self.process_names)
        key = hwnd_key(root_rec.hwnd)
        display_title = root_rec.title or ntpath.basename(root_rec.exe_path.replace("/", "\\"))
        label = self.registry.register(key, display_title)
        if all(w.window_key != key for w in self._cached_matches):
            self.scan_matching_windows()
        snap = FocusSnapshot(
            focused=True,
            hwnd=root_rec.hwnd,
            window_key=key,
            window_label=label,
            title=root_rec.title or rec.title,
            exe_path=root_rec.exe_path or rec.exe_path,
            matching_windows=self._cached_matches,
        )
        self._fg_cache_hwnd, self._fg_cache_until, self._fg_cache_snap = (
            hwnd, now_m + FOREGROUND_CACHE_S, snap
        )
        return snap

    def poll(self) -> FocusSnapshot:
        if self._use_default_backend and not IS_WINDOWS:
            return UNFOCUSED_SNAPSHOT
        return self.inspect_hwnd(self._backend.foreground_hwnd())

    def is_ginger_focused(self) -> bool:
        return self.poll().focused


# ----------------------------------------------------------------------
# Single instance
# ----------------------------------------------------------------------
_mutex_handle = None


def acquire_single_instance(name: str = "Local\\GingerTrackerSingleInstance") -> bool:
    """True if this is the only running instance (two instances would
    double-count time)."""
    global _mutex_handle
    if not IS_WINDOWS:
        return True
    _mutex_handle = kernel32.CreateMutexW(None, False, name)
    return ctypes.get_last_error() != ERROR_ALREADY_EXISTS


def focus_existing_instance(window_title: str = "Ginger Tracker") -> bool:
    """Bring an already-running Ginger Tracker window to the front when the
    user launches the Desktop shortcut a second time."""
    if not IS_WINDOWS:
        return False
    hwnd = user32.FindWindowW(None, window_title)
    if not hwnd:
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True
