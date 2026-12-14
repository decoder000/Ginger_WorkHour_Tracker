import time
import unittest

from ginger_tracker.input_rules import Classified, Hotkey
from ginger_tracker.state_machine import TimerState

from .helpers import DAY, TrackerEnv

KEY = Classified(True, "key_press")
CLICK = Classified(True, "button_press")
DRAG = Classified(True, "drag")
WHEEL = Classified(True, "wheel")
HOVER = Classified(False, "hover")


def hk(h: Hotkey) -> Classified:
    return Classified(True, "key_press", h)


class EdgeCaseHardeningTests(unittest.TestCase):
    def setUp(self):
        self.env = TrackerEnv()
        self.t = self.env.tracker
        self.clock = self.env.clock

    def tearDown(self):
        self.env.cleanup()

    def test_five_concurrent_windows_and_unfocused_mid_task_switch(self):
        wins = [(f"hwnd:{0x500 + i:x}", f"W{i}") for i in range(1, 6)]
        self.t.start(focused=True, window_key=wins[0][0], window_label=wins[0][1])

        # Open a task in all 5 concurrent Ginger 2025 windows at 10 s intervals
        for wk, wl in wins:
            self.t.on_input(hk(Hotkey.NEW_TASK), True, wk, wl)
            self.clock.advance(10)

        # Work in W3, mark topology check, then switch away to unfocused browser mid-task
        w3_k, w3_l = wins[2]
        self.t.on_input(DRAG, True, w3_k, w3_l)
        self.clock.advance(25)
        self.t.on_input(hk(Hotkey.TOPOLOGY_CHECK), True, w3_k, w3_l)
        self.clock.advance(15)

        # Lose focus to an external app (e.g. browser) for 90 s
        self.t.tick(focused=False)
        self.assertIs(self.t.state, TimerState.UNFOCUSED)
        # Keys, clicks, and Ctrl+A in the unfocused window must do nothing
        self.clock.advance(30)
        self.t.on_input(KEY, False)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), False)
        self.clock.advance(60)
        self.t.tick(focused=False)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 0)

        # Return focus to W3: hovering alone must keep state IDLE, not ACTIVE
        self.t.tick(focused=True, window_key=w3_k, window_label=w3_l)
        self.assertIs(self.t.state, TimerState.IDLE)
        self.clock.advance(12)
        self.t.on_input(HOVER, True, w3_k, w3_l)
        self.assertIs(self.t.state, TimerState.IDLE)

        # Perform counting action (wheel + click) and submit W3
        self.t.on_input(WHEEL, True, w3_k, w3_l)
        self.assertIs(self.t.state, TimerState.ACTIVE)
        self.clock.advance(18)
        self.t.on_input(CLICK, True, w3_k, w3_l)
        res = self.t.submit_map(window_key=w3_k, window_label=w3_l)
        self.assertTrue(res.accepted)
        self.assertTrue(res.submission.topology_checked)
        self.assertEqual(res.submission.window_label, "W3")
        # W3 task started at +20 s, submitted at +50+40+90+12+18 = +210 s -> 190 s cycle
        self.assertAlmostEqual(res.submission.cycle_seconds, 190.0)

        # The other 4 Ginger windows still hold their open tasks untouched
        for i, (wk, _) in enumerate(wins):
            if i == 2:
                self.assertIsNone(self.t.open_task_for(wk))
            else:
                self.assertIsNotNone(self.t.open_task_for(wk))

        m = self.t.day_metrics(DAY)
        # 90 s unfocused + 12 s pre-action hover after refocus (never credited as Active)
        self.assertAlmostEqual(m.unfocused_s, 102.0)
        self.assertAlmostEqual(m.idle_s, 0.0)
        self.assertAlmostEqual(m.active_s, 108.0)

    def test_auto_download_toggle_on_vs_off_and_double_ctrl_a_debounce(self):
        w1, l1 = "hwnd:701", "W1"
        notices: list[str] = []
        self.t.notify = notices.append
        self.t.start(focused=True, window_key=w1, window_label=l1)

        # Auto-DL initially OFF: Ctrl+A submits, rapid 2nd Ctrl+A is debounced, no auto task starts
        self.t.on_input(hk(Hotkey.NEW_TASK), True, w1, l1)
        self.clock.advance(45)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), True, w1, l1)
        self.clock.advance(0.25)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), True, w1, l1)  # accidental double-tap
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        self.assertTrue(any("debounce" in msg.lower() for msg in notices))
        self.clock.advance(5.0)
        self.t.tick(True, w1, l1)
        self.assertIsNone(self.t.open_task_for(w1))

        # Toggle Auto-DL ON: Ctrl+D starts task, Ctrl+A submits and auto-starts next task after 1.5 s
        self.t.set_auto_download(True)
        self.t.on_input(hk(Hotkey.NEW_TASK), True, w1, l1)
        self.clock.advance(30)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), True, w1, l1)
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 2)
        self.clock.advance(1.6)
        self.t.tick(True, w1, l1)
        self.assertIsNotNone(self.t.open_task_for(w1))
        self.assertEqual(self.t.open_task_for(w1).source, "auto")

        # Submit again, then toggle Auto-DL OFF during the 1.5 s delay -> cancels pending auto-start
        self.clock.advance(20)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), True, w1, l1)
        self.assertIsNotNone(self.t.pending_auto_start)
        self.t.set_auto_download(False)
        self.clock.advance(3.0)
        self.t.tick(True, w1, l1)
        self.assertIsNone(self.t.open_task_for(w1))

    def test_mid_shift_restart_preserves_multiwindow_tasks_counts_and_undo(self):
        w1, l1 = "hwnd:801", "W1"
        w2, l2 = "hwnd:802", "W2"
        self.t.start(focused=True, window_key=w1, window_label=w1)

        # Morning work: submit 1 map in W1, leave W2 open mid-task with topology checked
        self.t.on_input(hk(Hotkey.NEW_TASK), True, w1, l1)
        self.clock.advance(60)
        self.t.on_input(hk(Hotkey.TOPOLOGY_CHECK), True, w1, l1)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), True, w1, l1)

        self.t.on_input(hk(Hotkey.NEW_TASK), True, w2, l2)
        self.clock.advance(40)
        self.t.on_input(hk(Hotkey.TOPOLOGY_CHECK), True, w2, l2)
        self.t.flush()

        # Simulate mid-shift app restart (crash + reopen + new session)
        self.clock.advance(15)
        self.env.reopen()
        t2 = self.env.tracker
        t2.start(focused=True, window_key=w2, window_label=l2)

        # Previous active time (100 s), submitted map (1), and W2's open task all survived
        m_after = t2.day_metrics(DAY)
        self.assertAlmostEqual(m_after.active_s, 100.0)
        self.assertEqual(m_after.net_maps, 1)
        w2_open = t2.open_task_for(w2)
        self.assertIsNotNone(w2_open)
        self.assertTrue(w2_open.topology_checked)

        # Even Undo Last across the restart works and reopens W1's submitted task
        undone = t2.undo_last_submission()
        self.assertIsNotNone(undone)
        self.assertEqual(t2.day_metrics(DAY).net_maps, 0)
        self.assertIsNotNone(t2.open_task_for(w1))

    def test_long_shift_coalescing_cache_and_bounded_memory(self):
        self.t.start(focused=True, window_key="hwnd:900", window_label="W1")
        t0 = time.perf_counter()
        # Simulate 10,000 counting actions + periodic focus toggles across a long shift
        for i in range(1, 10_001):
            self.clock.advance(1.0)
            if i % 500 == 0:
                self.t.sm.set_focus(False, self.clock.t)
                self.clock.advance(2.0)
                self.t.sm.set_focus(True, self.clock.t)
            else:
                self.t.sm.activity(self.clock.t)
            if i % 250 == 0:
                # Pending credits between flushes coalesce into <= 3 items instead of 250!
                self.assertLessEqual(len(self.t.sm.pending_credits), 3)
                self.t.flush()
                # Repeated day_metrics reads hit the write_gen cache without extra DB work
                _ = self.t.day_metrics(DAY)
                _ = self.t.day_metrics(DAY)
        elapsed_wall = time.perf_counter() - t0
        self.assertLessEqual(len(self.t.sm.transitions), 128)
        self.assertLess(elapsed_wall, 2.0)

    def test_test_mode_and_mock_sandbox_never_pollute_live_shift_db(self):
        from ginger_tracker.app import TrackerApp

        self.t.start(focused=True, window_key="hwnd:a01", window_label="W1")
        self.t.on_input(KEY, True, "hwnd:a01", "W1")
        self.clock.advance(120)
        self.t.on_input(hk(Hotkey.SUBMIT_MAP), True, "hwnd:a01", "W1")
        self.t.flush()
        self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)

        app = TrackerApp(self.t, self.env.paths, use_hooks=False)
        try:
            app.set_test_mode(True)
            self.assertTrue(app.test_mode)
            # Spawn 3 mock Ginger 2025 sandbox windows
            for _ in range(3):
                self.assertIsNotNone(app.sandbox.spawn("Ginger 2025"))
            self.assertEqual(app.sandbox.count, 3)

            # Submit 4 practice maps inside Test Mode
            for i in range(4):
                self.clock.advance(3.0)
                app.tracker.on_input(hk(Hotkey.TOPOLOGY_CHECK), True, "hwnd:mock1", "W1")
                app.tracker.on_input(hk(Hotkey.SUBMIT_MAP), True, "hwnd:mock1", "W1")
            self.assertEqual(app.tracker.day_metrics(DAY).net_maps, 4)

            # Exit Test Mode: mock windows close and real shift DB still has strictly 1 map
            app.set_test_mode(False)
            self.assertFalse(app.test_mode)
            self.assertEqual(app.sandbox.count, 0)
            self.assertEqual(self.t.day_metrics(DAY).net_maps, 1)
        finally:
            app.on_close()


if __name__ == "__main__":
    unittest.main()
