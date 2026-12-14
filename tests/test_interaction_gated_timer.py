"""Tests for the interaction-gated active worktimer.

Verifies that:
(a) Opening or focusing ginger-2025.exe alone does NOT advance active worktime;
(b) Passive mouse movement (hover) without clicks/drags or key input while
    focused does NOT start active worktime;
(c) Mouse clicks/drags (polygon draw/edit/map pan), wheel zoom, or editing
    keystrokes while ginger-2025.exe is focused DO start and advance active
    worktime (strictly from the interaction instant, never crediting prior
    open/focused waiting time);
(d) Losing focus or exceeding the idle timeout pauses active worktime cleanly
    until a new qualifying interaction arrives;
(e) Status indicator and detection_debug.log reflect waiting/active/paused
    timer transitions clearly when Debug Log is enabled.
"""

import gc
import queue
import unittest
from unittest.mock import patch

from ginger_tracker.app import TrackerApp
from ginger_tracker.detection import DetectionDebugLogger
from ginger_tracker.input_rules import (
    EventKind,
    InputClassifier,
    RawInput,
    VK_ESCAPE,
    VK_LMENU,
    VK_LWIN,
    VK_TAB,
)
from ginger_tracker.state_machine import TimerState
from ginger_tracker.win32_input import InputHookThread

from .helpers import DAY, TrackerEnv


class InteractionGatedWorktimerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TrackerEnv(idle_timeout_s=60.0)
        self.t = self.env.tracker
        self.clock = self.env.clock
        self.clf = InputClassifier()
        self.dbg = DetectionDebugLogger(
            log_path=self.env.paths.detection_debug_log, enabled=True
        )
        self.t.debug_log = self.dbg.log_event

    def tearDown(self) -> None:
        self.env.cleanup()

    def _feed(self, kind: EventKind, *, focused: bool = True, **kw) -> None:
        c = self.clf.classify(RawInput(kind, self.clock(), **kw))
        self.t.on_input(c, focused=focused, window_key="hwnd:101", window_label="W1")

    def test_open_or_focused_ginger_alone_never_advances_active_worktime(self) -> None:
        # (a) Ginger opens in background, then gains focus, sits open for 45 s
        self.t.start(focused=False)
        for _ in range(15):
            self.clock.advance(1.0)
            self.t.tick(focused=False)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 0.0)

        # Ginger gains focus (including Alt+Tab window switch) -> still 0 Active!
        self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")
        self._feed(EventKind.KEY_DOWN, vk=VK_LMENU)
        self._feed(EventKind.KEY_DOWN, vk=VK_TAB)
        self._feed(EventKind.KEY_UP, vk=VK_TAB)
        self._feed(EventKind.KEY_UP, vk=VK_LMENU)
        for _ in range(45):
            self.clock.advance(1.0)
            self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")

        self.assertIs(self.t.state, TimerState.IDLE)
        self.assertTrue(self.t.sm.awaiting_action)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 0.0)

    def test_passive_hover_while_focused_never_starts_active_worktime(self) -> None:
        # (b) Passive mouse movement without any button held must never start timer
        self.t.start(focused=True, window_key="hwnd:101", window_label="W1")
        for _ in range(40):
            self.clock.advance(1.0)
            self._feed(EventKind.MOUSE_MOVE, focused=True)
            self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")

        self.assertIs(self.t.state, TimerState.IDLE)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 0.0)

        # Even if a real click arrives at t=40s, the prior 40s of hover/sitting is
        # NOT retroactively credited as Active worktime!
        self._feed(EventKind.BUTTON_DOWN, button="left")
        self._feed(EventKind.BUTTON_UP, button="left")
        self.assertIs(self.t.state, TimerState.ACTIVE)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 0.0)

    def test_clicks_drags_wheel_and_editing_keys_start_and_advance_active_worktime(self) -> None:
        # (c) Sit focused for 20 s (must stay 0), then draw/drag/pan/zoom/type
        self.t.start(focused=True, window_key="hwnd:101", window_label="W1")
        self.clock.advance(20.0)
        self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 0.0)

        # Left-button press + drag (drawing polygon / moving vertex) for 10 s
        self._feed(EventKind.BUTTON_DOWN, button="left")
        for _ in range(10):
            self.clock.advance(1.0)
            self._feed(EventKind.MOUSE_MOVE)
        self._feed(EventKind.BUTTON_UP, button="left")
        self.assertIs(self.t.state, TimerState.ACTIVE)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 10.0)

        # Scroll-wheel zoom 5 s later
        self.clock.advance(5.0)
        self._feed(EventKind.WHEEL)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 15.0)

        # Workspace editing key press 5 s later (e.g. 'E' key)
        self.clock.advance(5.0)
        self._feed(EventKind.KEY_DOWN, vk=0x45)
        self._feed(EventKind.KEY_UP, vk=0x45)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 20.0)

    def test_unfocus_and_idle_timeout_pause_active_worktime_until_new_input(self) -> None:
        # (d) Active work -> unfocus -> refocus without input (stays paused) ->
        # new input resumes -> exceed idle timeout -> pauses until next input.
        self.t.start(focused=True, window_key="hwnd:101", window_label="W1")
        self._feed(EventKind.BUTTON_DOWN, button="left")
        self.clock.advance(15.0)
        self._feed(EventKind.BUTTON_UP, button="left")
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 15.0)

        # Lose focus -> active worktimer pauses immediately
        self.t.tick(focused=False)
        self.assertIs(self.t.state, TimerState.UNFOCUSED)
        self.clock.advance(30.0)
        self.t.tick(focused=False)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 15.0)

        # Regain focus with no interaction for 25 s -> timer MUST remain paused
        self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")
        self.clock.advance(25.0)
        self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")
        self.assertIs(self.t.state, TimerState.IDLE)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 15.0)

        # New wheel zoom resumes active counting from NOW (prior 25 s not added)
        self._feed(EventKind.WHEEL)
        self.clock.advance(10.0)
        self._feed(EventKind.KEY_DOWN, vk=0x45)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 25.0)

        # Exceed 60 s idle timeout -> timer pauses cleanly at 25.0 s Active
        self.clock.advance(60.0)
        self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")
        self.assertIs(self.t.state, TimerState.IDLE)
        self.assertFalse(self.t.sm.awaiting_action)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 25.0)
        self.assertAlmostEqual(self.t.day_metrics(DAY).idle_s, 60.0)

        # Verify Debug Log captured all timer transitions cleanly
        log_text = self.env.paths.detection_debug_log.read_text(encoding="utf-8")
        self.assertIn("[TIMER]", log_text)
        self.assertIn("waiting for map interaction", log_text)
        self.assertIn("Active worktimer started on map/workspace input", log_text)
        self.assertIn("Active worktimer paused on unfocus", log_text)
        self.assertIn("Active worktimer paused on idle timeout", log_text)

    def test_status_indicator_distinguishes_waiting_focused_from_active(self) -> None:
        self.t.start(focused=True, window_key="hwnd:101", window_label="W1")
        app = TrackerApp(self.t, self.env.paths, use_hooks=False)
        try:
            # Focused but awaiting map interaction -> hollow dot + "Focused" + secondary fg
            app.refresh(schedule=False)
            self.assertEqual(app.status_lbl.cget("text"), "Focused")
            self.assertEqual(app.status_dot._state_key, (app.palette.accent, True))
            self.assertEqual(app.status_lbl.cget("fg"), app.palette.text_secondary)

            # Genuine click -> solid green dot + "Active" + primary fg
            self._feed(EventKind.BUTTON_DOWN, button="left")
            app.refresh(schedule=False)
            self.assertEqual(app.status_lbl.cget("text"), "Active")
            self.assertEqual(
                app.status_dot._state_key,
                (app.palette.status[TimerState.ACTIVE].dot, False),
            )
            self.assertEqual(app.status_lbl.cget("fg"), app.palette.text_primary)
        finally:
            app.on_close()
            gc.collect()

    def test_focus_never_sets_last_activity_and_stray_button_up_or_esc_tab_ignored(self) -> None:
        self.t.start(focused=True, window_key="hwnd:101", window_label="W1")
        # Opening / focusing Ginger must NOT populate last_activity
        self.assertEqual(self.t.sm.last_activity, 0.0)

        # Stray WM_LBUTTONUP (e.g. releasing a taskbar or desktop launch click after
        # Ginger already became foreground) must NOT start active worktime
        self._feed(EventKind.BUTTON_UP, button="left")
        # Standalone Tab, Esc, Alt, Win must NOT start active worktime
        for vk in (VK_TAB, VK_ESCAPE, VK_LMENU, VK_LWIN):
            self._feed(EventKind.KEY_DOWN, vk=vk)
            self._feed(EventKind.KEY_UP, vk=vk)

        self.clock.advance(25.0)
        self.t.tick(focused=True, window_key="hwnd:101", window_label="W1")
        self.assertIs(self.t.state, TimerState.IDLE)
        self.assertEqual(self.t.sm.last_activity, 0.0)
        self.assertAlmostEqual(self.t.day_metrics(DAY).active_s, 0.0)

    def test_hook_drops_taskbar_and_focus_activating_clicks_before_ginger_is_foreground(self) -> None:
        out_q: "queue.Queue" = queue.Queue()
        hook = InputHookThread(out_q)

        # Simulate: Chrome (0x100) is foreground; user clicks Ginger (0x200) to focus it.
        # 1. WM_LBUTTONDOWN hits click_hwnd=0x200 while fg_hwnd=0x100 -> dropped!
        with patch("ginger_tracker.win32_input.IS_WINDOWS", True), \
             patch("ginger_tracker.win32_input.user32.GetForegroundWindow", return_value=0x100), \
             patch("ginger_tracker.win32_input._same_window_family", return_value=False):
            hook._emit(RawInput(EventKind.BUTTON_DOWN, 10.0, button="left"), pt=(400, 400), click_hwnd=0x200)
        self.assertTrue(out_q.empty())

        # 2. Windows switches foreground to Ginger (0x200); WM_LBUTTONUP arrives ->
        #    buttons_down was cleared on fg change, so stray BUTTON_UP is ignored!
        with patch("ginger_tracker.win32_input.IS_WINDOWS", True), \
             patch("ginger_tracker.win32_input.user32.GetForegroundWindow", return_value=0x200), \
             patch("ginger_tracker.win32_input._same_window_family", return_value=True):
            hook._emit(RawInput(EventKind.BUTTON_UP, 10.05, button="left"), pt=(400, 400), click_hwnd=0x200)
        self.assertTrue(out_q.empty())

        # 3. Genuine click INSIDE already-focused Ginger (0x200) -> emitted!
        with patch("ginger_tracker.win32_input.IS_WINDOWS", True), \
             patch("ginger_tracker.win32_input.user32.GetForegroundWindow", return_value=0x200), \
             patch("ginger_tracker.win32_input._same_window_family", return_value=True):
            hook._emit(RawInput(EventKind.BUTTON_DOWN, 11.0, button="left"), pt=(420, 420), click_hwnd=0x200)
        self.assertEqual(out_q.qsize(), 1)
        ev = out_q.get_nowait()
        self.assertTrue(ev.classified.counts)
        self.assertEqual(ev.hwnd, 0x200)


if __name__ == "__main__":
    unittest.main()
