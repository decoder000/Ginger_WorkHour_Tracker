"""Input classification rules (pure, platform-independent).

Decides which raw input events count as *active work* and which keystrokes
are workflow hotkeys. The Windows hook layer feeds raw events in; nothing
here touches the OS, so the rules are unit-testable.

Counting actions
    * physical key presses (key-down, including held-key auto-repeat)
    * mouse button presses and releases (clicks)
    * mouse movement while any mouse button is held (drag: panning the map,
      moving/editing polygon vertices)
    * mouse wheel (vertical and horizontal)

Never counted
    * plain cursor movement / hovering with no button held
    * key releases
    * synthetic (injected) input from other software
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable

# Virtual-key codes (subset).
VK_TAB = 0x09
VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12
VK_CAPITAL = 0x14
VK_ESCAPE = 0x1B
VK_SNAPSHOT = 0x2C
VK_LWIN, VK_RWIN = 0x5B, 0x5C
VK_F4 = 0x73
VK_NUMLOCK, VK_SCROLL = 0x90, 0x91
VK_LSHIFT, VK_RSHIFT = 0xA0, 0xA1
VK_LCONTROL, VK_RCONTROL = 0xA2, 0xA3
VK_LMENU, VK_RMENU = 0xA4, 0xA5
VK_A, VK_D, VK_T = 0x41, 0x44, 0x54

CTRL_KEYS = frozenset({VK_CONTROL, VK_LCONTROL, VK_RCONTROL})
ALT_KEYS = frozenset({VK_MENU, VK_LMENU, VK_RMENU})
NON_WORKSPACE_SYSTEM_KEYS = frozenset(
    {VK_LWIN, VK_RWIN, VK_CAPITAL, VK_NUMLOCK, VK_SCROLL, VK_SNAPSHOT}
)
WINDOW_SWITCH_KEYS = frozenset({VK_TAB, VK_ESCAPE})


class EventKind(str, Enum):
    KEY_DOWN = "key_down"
    KEY_UP = "key_up"
    MOUSE_MOVE = "mouse_move"
    BUTTON_DOWN = "button_down"
    BUTTON_UP = "button_up"
    WHEEL = "wheel"


class Hotkey(str, Enum):
    TOPOLOGY_CHECK = "topology_check"  # Ctrl+T
    SUBMIT_MAP = "submit_map"          # Ctrl+A
    NEW_TASK = "new_task"              # Ctrl+D


HOTKEY_MAP = {VK_T: Hotkey.TOPOLOGY_CHECK, VK_A: Hotkey.SUBMIT_MAP, VK_D: Hotkey.NEW_TASK}


@dataclass(frozen=True)
class RawInput:
    kind: EventKind
    ts: float
    vk: int = 0
    button: str | None = None  # "left", "right", "middle", "x1", "x2"
    injected: bool = False


@dataclass(frozen=True)
class Classified:
    counts: bool
    reason: str
    hotkey: Hotkey | None = None


class InputClassifier:
    """Stateful classifier: tracks held keys and held mouse buttons.

    ``button_probe`` (optional) returns the set of mouse buttons that are
    physically down right now. It is consulted when a move arrives while we
    believe a button is held, so a lost button-up event can never turn
    plain hovering into "dragging" indefinitely.
    """

    def __init__(self, button_probe: Callable[[], Iterable[str]] | None = None,
                 ctrl_probe: Callable[[], bool] | None = None,
                 alt_probe: Callable[[], bool] | None = None) -> None:
        self.keys_down: set[int] = set()
        self.buttons_down: set[str] = set()
        self._button_probe = button_probe
        self._ctrl_probe = ctrl_probe
        self._alt_probe = alt_probe

    @property
    def ctrl_down(self) -> bool:
        if self._ctrl_probe is not None:
            return bool(self._ctrl_probe())
        return bool(self.keys_down & CTRL_KEYS)

    @property
    def alt_down(self) -> bool:
        if self._alt_probe is not None:
            return bool(self._alt_probe())
        return bool(self.keys_down & ALT_KEYS)

    def classify(self, ev: RawInput) -> Classified:
        if ev.injected:
            return Classified(False, "injected")

        k = ev.kind
        if k is EventKind.KEY_DOWN:
            is_repeat = ev.vk in self.keys_down
            self.keys_down.add(ev.vk)
            if ev.vk in ALT_KEYS:
                return Classified(False, "modifier_only")
            if ev.vk in NON_WORKSPACE_SYSTEM_KEYS:
                return Classified(False, "system_key")
            if ev.vk in WINDOW_SWITCH_KEYS or (self.alt_down and ev.vk == VK_F4):
                return Classified(False, "window_switch")
            hotkey = None
            if (not is_repeat and ev.vk in HOTKEY_MAP and self.ctrl_down
                    and not self.alt_down):  # Ctrl+Alt is AltGr on many layouts
                hotkey = HOTKEY_MAP[ev.vk]
            return Classified(True, "key_repeat" if is_repeat else "key_press", hotkey)

        if k is EventKind.KEY_UP:
            self.keys_down.discard(ev.vk)
            return Classified(False, "key_release")

        if k is EventKind.BUTTON_DOWN:
            if ev.button:
                self.buttons_down.add(ev.button)
            return Classified(True, "button_press")

        if k is EventKind.BUTTON_UP:
            was_down = (ev.button is None) or (ev.button in self.buttons_down)
            if ev.button:
                self.buttons_down.discard(ev.button)
            if not was_down:
                return Classified(False, "unmatched_button_release")
            return Classified(True, "button_release")

        if k is EventKind.WHEEL:
            return Classified(True, "wheel")

        if k is EventKind.MOUSE_MOVE:
            if self.buttons_down and self._button_probe is not None:
                self.buttons_down = set(self._button_probe())
            if self.buttons_down:
                return Classified(True, "drag")
            return Classified(False, "hover")

        return Classified(False, "unknown")

    def reset(self) -> None:
        """Forget held keys/buttons (e.g. after focus changes or resume
        from sleep, when key-up events may have been missed)."""
        self.keys_down.clear()
        self.buttons_down.clear()
