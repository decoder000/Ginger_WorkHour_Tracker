import unittest

from ginger_tracker.debounce import Debouncer
from ginger_tracker.input_rules import (
    EventKind,
    Hotkey,
    InputClassifier,
    RawInput,
    VK_A,
    VK_D,
    VK_F4,
    VK_LCONTROL,
    VK_LMENU,
    VK_LWIN,
    VK_T,
    VK_TAB,
)


class DebounceTests(unittest.TestCase):
    def test_double_tap_within_window_rejected(self):
        d = Debouncer(1.5)
        self.assertTrue(d.try_accept(100.0))
        self.assertFalse(d.try_accept(100.2))
        self.assertFalse(d.try_accept(101.49))
        self.assertTrue(d.try_accept(101.5))

    def test_window_measured_from_last_accepted(self):
        d = Debouncer(1.5)
        d.try_accept(0.0)
        for t in (0.3, 0.6, 0.9, 1.2):  # key-repeat burst
            self.assertFalse(d.try_accept(t))
        self.assertTrue(d.try_accept(1.6))

    def test_reset_and_backwards_clock(self):
        d = Debouncer(1.5)
        d.try_accept(10.0)
        self.assertFalse(d.try_accept(9.5))
        d.reset()
        self.assertTrue(d.try_accept(10.1))


def ev(kind, t=0.0, **kw):
    return RawInput(kind, t, **kw)


class InputRuleTests(unittest.TestCase):
    def setUp(self):
        self.c = InputClassifier()

    def test_plain_hover_never_counts(self):
        r = self.c.classify(ev(EventKind.MOUSE_MOVE))
        self.assertFalse(r.counts)
        self.assertEqual(r.reason, "hover")

    def test_drag_counts_while_button_held(self):
        self.assertTrue(self.c.classify(ev(EventKind.BUTTON_DOWN, button="left")).counts)
        r = self.c.classify(ev(EventKind.MOUSE_MOVE))
        self.assertTrue(r.counts)
        self.assertEqual(r.reason, "drag")
        self.assertTrue(self.c.classify(ev(EventKind.BUTTON_UP, button="left")).counts)
        self.assertFalse(self.c.classify(ev(EventKind.MOUSE_MOVE)).counts)

    def test_middle_and_right_drag(self):
        for b in ("middle", "right", "x1"):
            self.c.classify(ev(EventKind.BUTTON_DOWN, button=b))
            self.assertTrue(self.c.classify(ev(EventKind.MOUSE_MOVE)).counts)
            self.c.classify(ev(EventKind.BUTTON_UP, button=b))
            self.assertFalse(self.c.classify(ev(EventKind.MOUSE_MOVE)).counts)

    def test_wheel_and_keys_count_release_does_not(self):
        self.assertTrue(self.c.classify(ev(EventKind.WHEEL)).counts)
        self.assertTrue(self.c.classify(ev(EventKind.KEY_DOWN, vk=0x45)).counts)
        self.assertFalse(self.c.classify(ev(EventKind.KEY_UP, vk=0x45)).counts)

    def test_injected_input_ignored(self):
        self.assertFalse(self.c.classify(ev(EventKind.KEY_DOWN, vk=0x45, injected=True)).counts)
        self.assertFalse(self.c.classify(ev(EventKind.BUTTON_DOWN, button="left", injected=True)).counts)
        self.assertFalse(self.c.classify(ev(EventKind.MOUSE_MOVE)).counts)

    def test_stuck_button_resynced_by_probe(self):
        c = InputClassifier(button_probe=lambda: set())
        c.classify(ev(EventKind.BUTTON_DOWN, button="left"))  # button-up gets lost
        self.assertFalse(c.classify(ev(EventKind.MOUSE_MOVE)).counts)

    def _press(self, vk):
        return self.c.classify(ev(EventKind.KEY_DOWN, vk=vk))

    def test_hotkeys(self):
        self._press(VK_LCONTROL)
        self.assertIs(self._press(VK_T).hotkey, Hotkey.TOPOLOGY_CHECK)
        self.c.classify(ev(EventKind.KEY_UP, vk=VK_T))
        self.assertIs(self._press(VK_A).hotkey, Hotkey.SUBMIT_MAP)
        self.c.classify(ev(EventKind.KEY_UP, vk=VK_A))
        self.assertIs(self._press(VK_D).hotkey, Hotkey.NEW_TASK)

    def test_hotkey_not_fired_on_auto_repeat_or_without_ctrl(self):
        self.assertIsNone(self._press(VK_A).hotkey)  # plain "a"
        self.c.classify(ev(EventKind.KEY_UP, vk=VK_A))
        self._press(VK_LCONTROL)
        self.assertIs(self._press(VK_A).hotkey, Hotkey.SUBMIT_MAP)
        repeat = self._press(VK_A)  # OS auto-repeat while held
        self.assertIsNone(repeat.hotkey)
        self.assertTrue(repeat.counts)

    def test_altgr_combination_ignored(self):
        self._press(VK_LCONTROL)
        self._press(VK_LMENU)
        self.assertIsNone(self._press(VK_A).hotkey)

    def test_physical_ctrl_probe_detects_held_ctrl_after_window_reset(self):
        c = InputClassifier(ctrl_probe=lambda: True, alt_probe=lambda: False)
        c.reset()  # e.g. focus switched between Ginger windows while Ctrl remained held
        self.assertIs(c.classify(ev(EventKind.KEY_DOWN, vk=VK_A)).hotkey, Hotkey.SUBMIT_MAP)

    def test_window_switch_and_system_keys_do_not_count_as_workspace_input(self):
        # Bare Alt, Alt+Tab, Alt+F4, and Win key must not start active worktime
        self.assertFalse(self._press(VK_LMENU).counts)
        self.assertFalse(self._press(VK_TAB).counts)
        self.assertFalse(self._press(VK_F4).counts)
        self.c.classify(ev(EventKind.KEY_UP, vk=VK_LMENU))
        self.assertFalse(self._press(VK_LWIN).counts)


if __name__ == "__main__":
    unittest.main()
