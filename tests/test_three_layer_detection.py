import ctypes
from ctypes import wintypes
import sys
import time
import unittest

from ginger_tracker.app import TAB_PREFERENCES, TrackerApp
from ginger_tracker.config import Settings
from ginger_tracker.detection import (
    VK_ESCAPE,
    VK_RETURN,
    VK_SPACE,
    ActionKind,
    DetectionDebugLogger,
    ThreeLayerDetectionPipeline,
)
from ginger_tracker.input_rules import Classified, EventKind, Hotkey
from ginger_tracker.ocr_reader import (
    CapturedFrame,
    OcrSnapshot,
    TransitionOcrReader,
    _WindowsNativeOcrBackend,
)
from ginger_tracker.uia_reader import (
    UIA_BUTTON,
    UIA_LIST,
    UIA_LIST_ITEM,
    UIA_STATUS_BAR,
    UIA_TEXT,
    UIA_TITLE_BAR,
    UIA_WINDOW,
    UiaNode,
    UiaWindowReader,
    _ComUiaBackend,
)
from ginger_tracker.win32_enum import Win32MultiWindowEnumerator, Win32RootWindow
from ginger_tracker.win32_input import HookEvent, RawChildControl, RawWindowRecord
from ginger_tracker.worker import DetectionWorker, apply_detection_actions

from .helpers import DAY, TrackerEnv

GINGER_EXE = r"C:\Program Files\Ginger\ginger-2025.exe"


class MockWin32Backend:
    """Mutable desktop mock supporting multiple ginger-2025.exe PIDs, owned
    modal popups, child controls, class names, and bounding rectangles."""

    def __init__(self, windows: list[RawWindowRecord] | None = None, fg_hwnd: int = 0) -> None:
        self.windows: dict[int, RawWindowRecord] = {
            w.hwnd: w for w in (windows or [])
        }
        self.fg_hwnd = fg_hwnd

    def set_window(self, rec: RawWindowRecord) -> None:
        self.windows[rec.hwnd] = rec

    def remove_window(self, hwnd: int) -> None:
        self.windows.pop(hwnd, None)

    def foreground_hwnd(self) -> int:
        return self.fg_hwnd

    def read_window(self, hwnd: int) -> RawWindowRecord | None:
        return self.windows.get(hwnd)

    def list_visible_windows(self) -> list[RawWindowRecord]:
        return [w for w in self.windows.values() if w.visible]


class MockUiaBackend:
    """Mutable per-HWND UIA tree mock with graceful error simulation."""

    def __init__(self) -> None:
        self.nodes_by_hwnd: dict[int, list[UiaNode]] = {}
        self.fail_hwnds: set[int] = set()
        self.calls: list[int] = []

    def read_hwnd_nodes(
        self, hwnd: int, *, is_popup: bool = False, max_nodes: int = 260
    ) -> list[UiaNode]:
        self.calls.append(hwnd)
        if hwnd in self.fail_hwnds:
            raise RuntimeError(f"Simulated UIA COM failure for hwnd={hwnd:#x}")
        raw = self.nodes_by_hwnd.get(hwnd, [])
        return [
            UiaNode(
                control_type=n.control_type,
                name=n.name,
                value=n.value,
                automation_id=n.automation_id,
                class_name=n.class_name,
                rect=n.rect,
                source_hwnd=hwnd,
                is_popup=is_popup or n.is_popup,
            )
            for n in raw[:max_nodes]
        ]

    def close(self) -> None:
        pass


class MockOcrBackend:
    """Mutable per-HWND OCR mock recording exact invocation counts and targets."""

    def __init__(self) -> None:
        self.text_by_hwnd: dict[int, str] = {}
        self.calls: list[tuple[int, RectTuple]] = []

    def recognize_window(
        self, root_win: Win32RootWindow, *, prefer_central_box: bool = False
    ) -> OcrSnapshot:
        target_hwnd = root_win.popups[0].hwnd if root_win.popups else root_win.hwnd
        target_rect = root_win.popups[0].rect if root_win.popups else root_win.rect
        self.calls.append((target_hwnd, target_rect))
        txt = self.text_by_hwnd.get(
            target_hwnd, self.text_by_hwnd.get(root_win.hwnd, "")
        )
        lines = tuple(ln.strip() for ln in txt.splitlines() if ln.strip())
        return OcrSnapshot(
            invoked=True,
            target_hwnd=target_hwnd,
            capture_rect=target_rect,
            text=txt,
            lines=lines,
            engine="mock_windows_ocr",
            elapsed_ms=8.5,
        )

    def close(self) -> None:
        pass


RectTuple = tuple[int, int, int, int]


class ThreeLayerPipelineLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TrackerEnv()
        self.t = self.env.tracker
        self.clock = self.env.clock
        self.win32 = MockWin32Backend()
        self.uia = MockUiaBackend()
        self.ocr = MockOcrBackend()
        self.dbg = DetectionDebugLogger(
            log_path=self.env.paths.detection_debug_log, enabled=False
        )
        self.pipeline = ThreeLayerDetectionPipeline(
            win32_enum=Win32MultiWindowEnumerator(backend=self.win32),
            uia_reader=UiaWindowReader(backend=self.uia),
            ocr_reader=TransitionOcrReader(backend=self.ocr, min_interval_s=0.2),
            debug_logger=self.dbg,
        )

    def tearDown(self) -> None:
        self.pipeline.close()
        self.env.cleanup()

    def _step_and_apply(self) -> list:
        desktop, actions = self.pipeline.step(now=self.clock())
        apply_detection_actions(self.t, actions)
        return actions

    def test_layer1_enumerates_multiple_windows_rects_classes_and_owned_popups(self) -> None:
        # Two separate ginger-2025.exe PIDs + an owned #32770 popup + an unowned same-PID QDialog
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x101,
                pid=5001,
                title="Ginger 2025 - Task #701",
                exe_path=GINGER_EXE,
                class_name="Qt652QWindowIcon",
                rect=(0, 0, 1280, 800),
            )
        )
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x102,
                pid=5002,
                title="Ginger 2025",
                exe_path=GINGER_EXE,
                class_name="Qt652QWindowIcon",
                rect=(1280, 0, 2560, 800),
            )
        )
        # Owned Win32 confirmation popup on W1 (with &Yes / &No child buttons)
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x191,
                pid=5001,
                title="Confirm",
                exe_path=GINGER_EXE,
                owner_hwnd=0x101,
                class_name="#32770",
                rect=(420, 300, 760, 440),
                is_popup=True,
                is_dialog_frame=True,
                child_controls=(
                    RawChildControl(0x192, "Static", "Are you sure you want to submit?", (440, 330, 740, 360)),
                    RawChildControl(0x193, "Button", "&Yes", (560, 390, 630, 420)),
                    RawChildControl(0x194, "Button", "&No", (645, 390, 715, 420)),
                ),
            )
        )
        # Same-PID unowned QDialog on PID 5002 (W2 in background!)
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x199,
                pid=5002,
                title="",
                exe_path=GINGER_EXE,
                owner_hwnd=0,
                class_name="QProgressDialog",
                rect=(1700, 320, 2040, 420),
                is_dialog_frame=True,
                child_controls=(
                    RawChildControl(0x19A, "Static", "Downloading task...", (1720, 350, 2000, 390)),
                ),
            )
        )
        self.win32.fg_hwnd = 0x191  # Modal popup of W1 has foreground focus

        snap = self.pipeline.win32_enum.enumerate(now=self.clock())
        self.assertEqual(len(snap.windows), 2)
        self.assertTrue(snap.focus_snapshot.focused)
        self.assertEqual(snap.focus_snapshot.window_label, "W1")
        self.assertEqual(snap.active_root_hwnd, 0x101)

        w1, w2 = snap.windows[0], snap.windows[1]
        self.assertEqual((w1.hwnd, w1.class_name, w1.rect), (0x101, "Qt652QWindowIcon", (0, 0, 1280, 800)))
        self.assertEqual(len(w1.popups), 1)
        self.assertIn("Yes", w1.popups[0].texts)
        self.assertEqual(len(w2.popups), 1)
        self.assertIn("Downloading task...", w2.popups[0].texts)

    def test_layer2_uia_reads_task_cues_and_verifies_submit_with_zero_ocr_calls(self) -> None:
        self.t.start(focused=True, window_key="hwnd:201", window_label="W1")
        # Bare Win32 title ("Ginger 2025"), task state exposed only via Layer 2 UIA!
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x201,
                pid=6001,
                title="Ginger 2025",
                exe_path=GINGER_EXE,
                rect=(100, 100, 1100, 750),
            )
        )
        self.win32.fg_hwnd = 0x201
        self.uia.nodes_by_hwnd[0x201] = [
            UiaNode(UIA_WINDOW, name="Ginger 2025"),
            UiaNode(UIA_TITLE_BAR, value="Ginger 2025"),
            UiaNode(UIA_BUTTON, name="Minimize"),
            UiaNode(UIA_BUTTON, name="Close"),
            UiaNode(UIA_STATUS_BAR, name="Status: Editing | Project: MetroGrid", rect=(100, 720, 1100, 750)),
            UiaNode(UIA_LIST, name="Tasks", automation_id="taskList"),
            UiaNode(UIA_LIST_ITEM, name="Tile_8841"),
        ]

        # 1. Layer 2 UIA detects loaded task -> has_active_task = True, 0 OCR calls
        self._step_and_apply()
        st = self.pipeline.state_for(0x201)
        self.assertTrue(st.has_active_task)
        self.assertFalse(st.pending_submit_check)
        self.assertIsNotNone(self.t.open_task_for("hwnd:201"))
        self.assertEqual(len(self.ocr.calls), 0)

        # 2. Ctrl+T marks topology checked
        self.clock.advance(25.0)
        apply_detection_actions(self.t, self.pipeline.on_ctrl_t(0x201, self.clock()))
        self.assertTrue(self.t.open_task_for("hwnd:201").topology_checked)

        # 3. Ctrl+A sets pending_submit_check = True WITHOUT incrementing map count
        self.clock.advance(15.0)
        accepted = self.pipeline.on_ctrl_a(0x201, self.clock())
        self.assertTrue(accepted)
        self.assertTrue(st.pending_submit_check)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # 4. UIA exposes custom confirmation dialog with "Yes" and "No" buttons
        yes_rect = (520, 420, 590, 452)
        no_rect = (605, 420, 675, 452)
        self.uia.nodes_by_hwnd[0x201].extend(
            [
                UiaNode(UIA_TEXT, name="Are you sure you want to submit this task?", class_name="QMessageBox"),
                UiaNode(UIA_BUTTON, name="Yes", class_name="QPushButton", rect=yes_rect, is_popup=True),
                UiaNode(UIA_BUTTON, name="No", class_name="QPushButton", rect=no_rect, is_popup=True),
            ]
        )
        self._step_and_apply()
        self.assertTrue(st.confirmation_visible)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)
        # Because UIA unambiguously read the confirmation dialog, OCR was still NOT needed!
        self.assertEqual(len(self.ocr.calls), 0)

        # 5. User clicks "Yes" button -> UIA shows "Submitting..." overlay -> +1 immediately (leading edge)
        self.clock.advance(0.4)
        self.pipeline.on_confirm_input(
            0x201, self.clock(), kind=EventKind.BUTTON_UP, button="left", pt=(550, 435)
        )
        self.uia.nodes_by_hwnd[0x201] = [
            UiaNode(UIA_TEXT, name="Submitting task to server...", class_name="OverlayDialog"),
        ]
        self._step_and_apply()
        self.assertTrue(st.submitting_seen)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        # Same dialog visible on the next poll tick must NOT double-count
        self.clock.advance(0.2)
        self._step_and_apply()
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)

        # 6. "Submitting" completes without error and workspace clears -> still exactly 1 map
        self.clock.advance(0.4)
        self.uia.nodes_by_hwnd[0x201] = [
            UiaNode(UIA_STATUS_BAR, name="Ready - No task loaded"),
            UiaNode(UIA_LIST, name="Tasks", automation_id="taskList"),
        ]
        self._step_and_apply()
        self.assertFalse(st.has_active_task)
        self.assertFalse(st.pending_submit_check)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        sub = self.env.storage.submissions_for_day(DAY)[0]
        self.assertTrue(sub.topology_checked)
        self.assertAlmostEqual(sub.cycle_seconds, 40.4, places=4)
        self.assertEqual(len(self.ocr.calls), 0)

    def test_layer2_failure_falls_back_to_layer3_ocr_only_during_transitions(self) -> None:
        self.t.start(focused=True, window_key="hwnd:301", window_label="W1")
        # Custom OpenGL/Direct2D Ginger window: bare static title + UIA raises / exposes nothing!
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x301,
                pid=7001,
                title="Ginger 2025",
                exe_path=GINGER_EXE,
                rect=(50, 50, 1050, 700),
            )
        )
        self.win32.fg_hwnd = 0x301
        self.uia.fail_hwnds.add(0x301)

        # Steady state (no transition): 10 polls must produce ZERO OCR calls!
        for _ in range(10):
            self.clock.advance(0.5)
            self._step_and_apply()
        self.assertEqual(len(self.ocr.calls), 0)
        st = self.pipeline.state_for(0x301)
        self.assertFalse(st.has_active_task)

        # Ctrl+A while has_active_task == False still arms the submit check (the task
        # may predate tracker start) but never increments on its own: 0 maps.
        self.assertTrue(self.pipeline.on_ctrl_a(0x301, self.clock()))
        self.assertTrue(st.pending_submit_check)
        self._step_and_apply()
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # User presses Ctrl+D -> enters after_ctrl_d transition -> Layer 3 OCR detects "Downloading..."
        self.pipeline.on_ctrl_d(0x301, self.clock())
        self.ocr.text_by_hwnd[0x301] = "Downloading task #9921..."
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertGreaterEqual(len(self.ocr.calls), 1)
        # Verify OCR captured ONLY hwnd 0x301's window rect, never full desktop
        self.assertEqual(self.ocr.calls[-1], (0x301, (50, 50, 1050, 700)))
        self.assertTrue(st.downloading_seen)
        self.assertFalse(st.has_active_task)

        # Downloading completes without error -> has_active_task = True!
        self.ocr.text_by_hwnd[0x301] = "Canvas ready"
        self.clock.advance(0.4)
        self._step_and_apply()
        self.assertTrue(st.has_active_task)
        self.assertIsNotNone(self.t.open_task_for("hwnd:301"))

        # Steady-state editing for 30 s: OCR stops completely outside transition!
        ocr_count_after_dl = len(self.ocr.calls)
        for _ in range(8):
            self.clock.advance(4.0)
            self._step_and_apply()
        self.assertEqual(len(self.ocr.calls), ocr_count_after_dl)

        # First Ctrl+A attempt: Layer 3 OCR detects a Topology Error banner!
        self.pipeline.on_ctrl_a(0x301, self.clock())
        self.assertTrue(st.pending_submit_check)
        self.ocr.text_by_hwnd[0x301] = "Topology Error: Self-intersection at vertex 14"
        self.clock.advance(0.3)
        actions = self._step_and_apply()
        self.assertTrue(any(a.kind is ActionKind.TOPOLOGY_ERROR for a in actions))
        self.assertFalse(st.pending_submit_check)
        self.assertTrue(st.has_active_task)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # Fix error, press Ctrl+A again -> OCR reads confirmation overlay -> user presses Enter
        self.ocr.text_by_hwnd[0x301] = "Do you want to submit this map?\nYes    No"
        self.clock.advance(2.0)
        self.pipeline.on_ctrl_a(0x301, self.clock())
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertTrue(st.confirmation_visible)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # User confirms with Enter -> OCR sees "Submitting..." -> then completes!
        self.pipeline.on_confirm_input(
            0x301, self.clock(), vk=VK_RETURN, kind=EventKind.KEY_DOWN
        )
        self.ocr.text_by_hwnd[0x301] = "Submitting..."
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertTrue(st.submitting_seen)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)

        self.ocr.text_by_hwnd[0x301] = "Workspace empty - Press Ctrl+D"
        self.clock.advance(0.35)
        self._step_and_apply()
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        self.assertFalse(st.has_active_task)
        self.assertFalse(st.pending_submit_check)

    def test_auto_dl_downloading_completion_and_cancel_paths_and_static_project_title(self) -> None:
        self.t.start(focused=True, window_key="hwnd:401", window_label="W1")
        # Window keeps a static project title ("Ginger 2025 - Project Highway") even after submit!
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x401,
                pid=8001,
                title="Ginger 2025 - Project Highway",
                exe_path=GINGER_EXE,
                rect=(0, 0, 1200, 800),
            )
        )
        self.win32.fg_hwnd = 0x401

        # 1. Initial launch with loaded project title sets has_active_task = True
        self._step_and_apply()
        st = self.pipeline.state_for(0x401)
        self.assertTrue(st.has_active_task)

        # 2. Ctrl+A -> Confirmation -> User presses Escape -> cancels without submitting
        self.pipeline.on_ctrl_a(0x401, self.clock())
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x491,
                pid=8001,
                title="Confirm Submission",
                exe_path=GINGER_EXE,
                owner_hwnd=0x401,
                class_name="#32770",
                rect=(400, 300, 700, 420),
                is_popup=True,
                is_dialog_frame=True,
                child_controls=(RawChildControl(0x492, "Button", "Yes", (450, 370, 520, 400)),),
            )
        )
        self.clock.advance(0.2)
        self._step_and_apply()
        self.assertTrue(st.confirmation_visible)

        self.pipeline.on_confirm_input(
            0x401, self.clock(), vk=VK_ESCAPE, kind=EventKind.KEY_DOWN
        )
        self.win32.remove_window(0x491)
        self.clock.advance(0.2)
        self._step_and_apply()
        self.assertFalse(st.pending_submit_check)
        self.assertTrue(st.has_active_task)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # 3. Ctrl+A -> Confirmation -> User presses Space -> Submitting popup -> completes!
        self.pipeline.on_ctrl_a(0x401, self.clock())
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x491,
                pid=8001,
                title="Confirm Submission",
                exe_path=GINGER_EXE,
                owner_hwnd=0x401,
                class_name="#32770",
                rect=(400, 300, 700, 420),
                is_popup=True,
                is_dialog_frame=True,
                child_controls=(RawChildControl(0x492, "Button", "Yes", (450, 370, 520, 400)),),
            )
        )
        self.clock.advance(0.2)
        self._step_and_apply()
        self.pipeline.on_confirm_input(
            0x401, self.clock(), vk=VK_SPACE, kind=EventKind.KEY_DOWN
        )
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x491,
                pid=8001,
                title="Submitting",
                exe_path=GINGER_EXE,
                owner_hwnd=0x401,
                class_name="QProgressDialog",
                rect=(420, 320, 680, 400),
                is_popup=True,
                is_dialog_frame=True,
                child_controls=(RawChildControl(0x493, "Static", "Submitting...", (440, 340, 660, 380)),),
            )
        )
        self.clock.advance(0.2)
        self._step_and_apply()
        self.win32.remove_window(0x491)
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        self.assertFalse(st.has_active_task)

        # Static project title ("Ginger 2025 - Project Highway") remains unchanged:
        # must NOT falsely re-activate has_active_task on the cleared workspace!
        self.clock.advance(1.0)
        self._step_and_apply()
        self.assertFalse(st.has_active_task)

        # 4. Now Ginger's built-in Auto-DL pops "Downloading..." WITHOUT Ctrl+D and finishes!
        self.win32.set_window(
            RawWindowRecord(
                hwnd=0x495,
                pid=8001,
                title="Downloading",
                exe_path=GINGER_EXE,
                owner_hwnd=0x401,
                class_name="QProgressDialog",
                rect=(420, 320, 680, 400),
                is_popup=True,
                is_dialog_frame=True,
                child_controls=(RawChildControl(0x496, "Static", "Downloading next task...", (440, 340, 660, 380)),),
            )
        )
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertTrue(st.downloading_seen)

        self.win32.remove_window(0x495)
        self.clock.advance(0.4)
        self._step_and_apply()
        self.assertTrue(st.has_active_task)
        task = self.t.open_task_for("hwnd:401")
        self.assertIsNotNone(task)
        self.assertEqual(task.source, "auto")

    def test_multi_window_isolation_topology_error_in_w1_while_w2_submits(self) -> None:
        self.t.start(focused=True, window_key="hwnd:501", window_label="W1")
        self.win32.set_window(
            RawWindowRecord(0x501, 9001, "Ginger 2025 - Tile A1", GINGER_EXE, rect=(0, 0, 900, 700))
        )
        self.win32.set_window(
            RawWindowRecord(0x502, 9002, "Ginger 2025 - Tile B2", GINGER_EXE, rect=(900, 0, 1800, 700))
        )
        self.win32.fg_hwnd = 0x501
        self._step_and_apply()

        st1 = self.pipeline.state_for(0x501)
        st2 = self.pipeline.state_for(0x502)
        self.assertTrue(st1.has_active_task)
        self.assertTrue(st2.has_active_task)

        # Press Ctrl+A in W1 -> W1 pops Topology Error; simultaneously press Ctrl+A in W2 -> W2 submits!
        self.clock.advance(30.0)
        self.pipeline.on_ctrl_a(0x501, self.clock())
        self.win32.set_window(
            RawWindowRecord(
                0x511, 9001, "Topology Error", GINGER_EXE, owner_hwnd=0x501,
                class_name="#32770", is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0x512, "Static", "Polygon overlap detected", (10, 10, 200, 40)),),
            )
        )

        self.win32.fg_hwnd = 0x502
        self.pipeline.on_ctrl_a(0x502, self.clock())
        self.win32.set_window(
            RawWindowRecord(
                0x521, 9002, "Confirm", GINGER_EXE, owner_hwnd=0x502,
                class_name="#32770", is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0x522, "Button", "Yes", (1000, 350, 1080, 385)),),
            )
        )
        self.clock.advance(0.2)
        self._step_and_apply()

        # W1 cleared pending_submit_check and kept has_active_task = True; W2 is awaiting confirmation!
        self.assertFalse(st1.pending_submit_check)
        self.assertTrue(st1.has_active_task)
        self.assertTrue(st2.pending_submit_check)
        self.assertTrue(st2.confirmation_visible)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # Confirm W2 and clear W2's workspace
        self.pipeline.on_confirm_input(0x502, self.clock(), vk=VK_RETURN, kind=EventKind.KEY_DOWN)
        self.win32.remove_window(0x521)
        self.win32.set_window(
            RawWindowRecord(0x502, 9002, "Ginger 2025", GINGER_EXE, rect=(900, 0, 1800, 700))
        )
        self.clock.advance(0.3)
        self._step_and_apply()

        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        self.assertFalse(st2.has_active_task)
        self.assertTrue(st1.has_active_task)
        self.assertIsNotNone(self.t.open_task_for("hwnd:501"))
        self.assertIsNone(self.t.open_task_for("hwnd:502"))

    def test_download_error_no_click_cancel_and_ocr_tentative_no_dismissal(self) -> None:
        self.t.start(focused=True, window_key="hwnd:701", window_label="W1")
        self.win32.set_window(
            RawWindowRecord(0x701, 4401, "Ginger 2025", GINGER_EXE, rect=(0, 0, 1000, 700))
        )
        self.win32.fg_hwnd = 0x701
        self.uia.fail_hwnds.add(0x701)

        # 1. Ctrl+D -> Downloading -> "No tasks available" error keeps has_active_task = False
        self.pipeline.on_ctrl_d(0x701, self.clock())
        self.ocr.text_by_hwnd[0x701] = "Downloading..."
        self.clock.advance(0.3)
        self._step_and_apply()
        st = self.pipeline.state_for(0x701)
        self.assertTrue(st.downloading_seen)

        self.ocr.text_by_hwnd[0x701] = "No tasks available in queue"
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertFalse(st.has_active_task)
        self.assertIsNone(self.t.open_task_for("hwnd:701"))

        # 2. Load a real task via title + verify positive "0 topology errors" is NOT treated as an error
        self.ocr.text_by_hwnd[0x701] = "Topology check passed (0 errors)"
        self.win32.set_window(
            RawWindowRecord(0x701, 4401, "Ginger 2025 - Task #777", GINGER_EXE, rect=(0, 0, 1000, 700))
        )
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertTrue(st.has_active_task)

        # 3. OCR-only confirmation dialog where user clicks "No" (no button rects exposed):
        # tentative dialog click occurs, dialog closes, no Submitting appears, and Task #777 stays loaded!
        self.pipeline.on_ctrl_a(0x701, self.clock())
        self.ocr.text_by_hwnd[0x701] = "Are you sure you want to submit?\nYes   No"
        self.clock.advance(0.3)
        self._step_and_apply()
        self.assertTrue(st.confirmation_visible)

        self.pipeline.on_confirm_input(
            0x701, self.clock(), kind=EventKind.BUTTON_UP, button="left", pt=(600, 400)
        )
        # Dialog dismissed, task still loaded, no Submitting
        self.ocr.text_by_hwnd[0x701] = ""
        self.clock.advance(0.3)
        self._step_and_apply()
        self.clock.advance(0.9)
        self._step_and_apply()
        self.assertFalse(st.pending_submit_check)
        self.assertTrue(st.has_active_task)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)


class BackgroundWorkerAndPreferencesDebugLogTests(unittest.TestCase):
    def test_background_worker_and_preferences_debug_log_toggle(self) -> None:
        # Off by default
        self.assertFalse(Settings().detection_debug_log)

        env = TrackerEnv()
        try:
            win32 = MockWin32Backend(
                [RawWindowRecord(0x601, 3100, "Ginger 2025 - Task #601", GINGER_EXE, rect=(0, 0, 800, 600))],
                fg_hwnd=0x601,
            )
            uia = MockUiaBackend()
            uia.nodes_by_hwnd[0x601] = [UiaNode(UIA_STATUS_BAR, name="Status: Task #601 Active")]
            ocr = MockOcrBackend()
            dbg = DetectionDebugLogger(log_path=env.paths.detection_debug_log, enabled=False)
            pipeline = ThreeLayerDetectionPipeline(
                win32_enum=Win32MultiWindowEnumerator(backend=win32),
                uia_reader=UiaWindowReader(backend=uia),
                ocr_reader=TransitionOcrReader(backend=ocr, min_interval_s=0.05),
                debug_logger=dbg,
            )
            worker = DetectionWorker(
                pipeline=pipeline,
                steady_poll_s=0.03,
                transition_poll_s=0.02,
            ).start(wait_first_scan=0.5)
            try:
                self.assertTrue(worker.focus_snapshot.focused)
                self.assertEqual(worker.focus_snapshot.window_label, "W1")
                # Debug log file must NOT exist while toggle is OFF
                self.assertFalse(env.paths.detection_debug_log.exists())

                env.tracker.start(focused=True, window_key="hwnd:601", window_label="W1")
                app = TrackerApp(env.tracker, env.paths, use_hooks=False)
                app.worker = worker
                try:
                    # Toggle Debug Log ON via Preferences UI toggle
                    app._toggle_details(animate=False)
                    app._switch_tab(TAB_PREFERENCES, animate=False)
                    app._toggle_debug_log()
                    self.assertTrue(env.tracker.settings.detection_debug_log)
                    self.assertTrue(env.storage.load_settings().detection_debug_log)

                    # Drive Ctrl+A -> OCR confirmation -> Enter -> Submitting -> complete through app.queue + pump
                    uia.nodes_by_hwnd[0x601] = []  # force Layer 3 OCR fallback during transition
                    ocr.text_by_hwnd[0x601] = "Are you sure you want to submit?\nYes   No"
                    app.queue.put(
                        HookEvent(
                            ts=time.time(),
                            classified=Classified(True, "key_press", Hotkey.SUBMIT_MAP),
                            hwnd=0x601,
                            kind=EventKind.KEY_DOWN,
                        )
                    )
                    app.pump()
                    time.sleep(0.08)
                    # Map count still 0 before confirmation + completion!
                    self.assertEqual(env.tracker.day_metrics().net_maps, 0)

                    ocr.text_by_hwnd[0x601] = "Submitting..."
                    app.queue.put(
                        HookEvent(
                            ts=time.time(),
                            classified=Classified(True, "key_press"),
                            hwnd=0x601,
                            vk=VK_RETURN,
                            kind=EventKind.KEY_DOWN,
                        )
                    )
                    app.pump()
                    time.sleep(0.08)

                    win32.set_window(
                        RawWindowRecord(0x601, 3100, "Ginger 2025", GINGER_EXE, rect=(0, 0, 800, 600))
                    )
                    ocr.text_by_hwnd[0x601] = "No task loaded"
                    time.sleep(0.08)
                    app.pump()

                    self.assertEqual(env.tracker.day_metrics().net_maps, 1)
                    self.assertTrue(env.paths.detection_debug_log.exists())
                    log_text = env.paths.detection_debug_log.read_text(encoding="utf-8")
                    self.assertIn("Ginger 2025 - Task #601", log_text)
                    self.assertIn("ocr(mock_windows_ocr)", log_text)
                    self.assertIn("SUBMIT_VERIFIED", log_text)
                finally:
                    app.on_close()
            finally:
                worker.stop()
        finally:
            env.cleanup()


@unittest.skipUnless(sys.platform == "win32", "Live Windows UIA and Windows.Media.Ocr test")
class LiveWindowsUiaAndOcrIntegrationTests(unittest.TestCase):
    def test_live_com_uia_and_windows_media_ocr_on_rendered_dialog(self) -> None:
        # 1. Test live in-process Windows.Media.Ocr on a GDI-rendered dialog frame
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.DrawTextW.argtypes = [
            wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT
        ]
        user32.DrawTextW.restype = ctypes.c_int
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
        gdi32.SetBkMode.restype = ctypes.c_int
        gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.DWORD]
        gdi32.SetTextColor.restype = wintypes.DWORD
        gdi32.CreateFontW.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPCWSTR,
        ]
        gdi32.CreateFontW.restype = wintypes.HFONT

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        w, h = 340, 90
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32

        hdc_screen = user32.GetDC(None)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        bits = ctypes.c_void_p()
        gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(BITMAPINFOHEADER),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        hbmp = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        old_bmp = gdi32.SelectObject(hdc_mem, hbmp)
        ctypes.memset(bits, 0xFF, w * h * 4)
        gdi32.SetBkMode(hdc_mem, 1)
        gdi32.SetTextColor(hdc_mem, 0x000000)
        hfont = gdi32.CreateFontW(28, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 4, 0, "Segoe UI")
        old_font = gdi32.SelectObject(hdc_mem, hfont)
        rc = wintypes.RECT(14, 24, w - 14, h - 10)
        user32.DrawTextW(hdc_mem, "Submitting task 402", -1, ctypes.byref(rc), 0)
        bgra = ctypes.string_at(bits, w * h * 4)
        gdi32.SelectObject(hdc_mem, old_font)
        gdi32.DeleteObject(hfont)
        gdi32.SelectObject(hdc_mem, old_bmp)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)

        ocr_backend = _WindowsNativeOcrBackend()
        try:
            snap = ocr_backend.recognize_bgra_frame(
                CapturedFrame(hwnd=1, rect=(0, 0, w, h), width=w, height=h, bgra=bgra)
            )
            if snap.engine != "unavailable":
                self.assertTrue(snap.invoked)
                self.assertIn("submitting", snap.text.casefold())
        finally:
            ocr_backend.close()

        # 2. Test live COM IUIAutomation reader on a real HWND without raising
        import tkinter as tk

        root = tk.Tk()
        root.title("Ginger 2025 - Live UIA Probe")
        root.update()
        wid = root.winfo_id()
        hwnd = int(user32.GetParent(wid) or wid)
        uia_backend = _ComUiaBackend()
        try:
            nodes = uia_backend.read_hwnd_nodes(hwnd)
            self.assertGreater(len(nodes), 0)
        finally:
            uia_backend.close()
            root.destroy()


if __name__ == "__main__":
    unittest.main()
