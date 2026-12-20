"""Native Win32 SendInput injector for Client mode with multi-monitor virtual desktop & Stuck-Key Guard."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Set, Tuple

from win32.display import get_virtual_screen_rect

user32 = ctypes.windll.user32
ULONG_PTR = ctypes.c_size_t

# Unique tag placed in dwExtraInfo so Master hooks ignore ONLY our own injected events,
# while still capturing Windows Precision Touchpad events (which set LLMHF_INJECTED).
CC_INJECT_MAGIC = 0x4343544C  # "CCTL"

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

LLKHF_EXTENDED = 0x0001

# Modifier keys checked during Stuck-Key Guard release
_MODIFIER_VKS = (
    0xA2,  # VK_LCONTROL
    0xA3,  # VK_RCONTROL
    0xA4,  # VK_LMENU (LAlt)
    0xA5,  # VK_RMENU (RAlt)
    0xA0,  # VK_LSHIFT
    0xA1,  # VK_RSHIFT
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short


class ClientInputInjector:
    """Injects mouse & keyboard events on a Windows Client across any number of monitors."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held_keys: Set[Tuple[int, int, bool]] = set()
        self._held_buttons: Set[str] = set()

    @staticmethod
    def _send(inp: INPUT) -> None:
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def move_mouse_absolute(self, x: int, y: int) -> None:
        """Move cursor to exact virtual-desktop coordinates (works across negative/multi-monitor)."""
        vx, vy, vw, vh = get_virtual_screen_rect()
        cx = max(vx, min(vx + vw - 1, int(x)))
        cy = max(vy, min(vy + vh - 1, int(y)))

        norm_x = int(((cx - vx) * 65536) // vw) + (65536 // (2 * vw))
        norm_y = int(((cy - vy) * 65536) // vh) + (65536 // (2 * vh))
        norm_x = max(0, min(65535, norm_x))
        norm_y = max(0, min(65535, norm_y))

        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = MOUSEINPUT(
            dx=norm_x,
            dy=norm_y,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=CC_INJECT_MAGIC,
        )
        self._send(inp)

    def send_mouse_button(self, button: str, is_down: bool, x: int | None = None, y: int | None = None) -> None:
        if x is not None and y is not None:
            self.move_mouse_absolute(x, y)

        mouse_data = 0
        if button == "left":
            flag = MOUSEEVENTF_LEFTDOWN if is_down else MOUSEEVENTF_LEFTUP
        elif button == "right":
            flag = MOUSEEVENTF_RIGHTDOWN if is_down else MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            flag = MOUSEEVENTF_MIDDLEDOWN if is_down else MOUSEEVENTF_MIDDLEUP
        elif button == "x1":
            flag = MOUSEEVENTF_XDOWN if is_down else MOUSEEVENTF_XUP
            mouse_data = XBUTTON1
        elif button == "x2":
            flag = MOUSEEVENTF_XDOWN if is_down else MOUSEEVENTF_XUP
            mouse_data = XBUTTON2
        else:
            return

        with self._lock:
            if is_down:
                self._held_buttons.add(button)
            else:
                self._held_buttons.discard(button)

        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=mouse_data,
            dwFlags=flag,
            time=0,
            dwExtraInfo=CC_INJECT_MAGIC,
        )
        self._send(inp)

    def send_mouse_wheel(self, delta: int, horizontal: bool = False) -> None:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=ctypes.c_uint32(int(delta)).value,
            dwFlags=MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL,
            time=0,
            dwExtraInfo=CC_INJECT_MAGIC,
        )
        self._send(inp)

    def send_key(self, vk: int, scan: int, hook_flags: int, is_up: bool) -> None:
        # VK_RSHIFT (0xA1) sets LLKHF_EXTENDED in hooks but is NOT an E0-extended scancode in SendInput
        is_ext = bool(hook_flags & LLKHF_EXTENDED) and int(vk) != 0xA1
        flags = 0
        if is_ext:
            flags |= KEYEVENTF_EXTENDEDKEY
        if is_up:
            flags |= KEYEVENTF_KEYUP

        with self._lock:
            key_sig = (int(vk), int(scan), is_ext)
            if is_up:
                self._held_keys.discard(key_sig)
            else:
                self._held_keys.add(key_sig)

        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = KEYBDINPUT(
            wVk=int(vk) & 0xFFFF,
            wScan=int(scan) & 0xFFFF,
            dwFlags=flags,
            time=0,
            dwExtraInfo=CC_INJECT_MAGIC,
        )
        self._send(inp)

    def release_all_keys(self) -> None:
        """Stuck-Key Guard: release every held key, modifier, and mouse button cleanly."""
        with self._lock:
            keys_to_release = list(self._held_keys)
            self._held_keys.clear()
            buttons_to_release = list(self._held_buttons)
            self._held_buttons.clear()

        for vk, scan, is_ext in keys_to_release:
            flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if is_ext else 0)
            inp = INPUT()
            inp.type = INPUT_KEYBOARD
            inp.union.ki = KEYBDINPUT(
                wVk=vk & 0xFFFF,
                wScan=scan & 0xFFFF,
                dwFlags=flags,
                time=0,
                dwExtraInfo=CC_INJECT_MAGIC,
            )
            self._send(inp)

        # Also release any OS-level depressed modifier keys
        for vk in _MODIFIER_VKS:
            if user32.GetAsyncKeyState(vk) & 0x8000:
                inp = INPUT()
                inp.type = INPUT_KEYBOARD
                inp.union.ki = KEYBDINPUT(
                    wVk=vk,
                    wScan=0,
                    dwFlags=KEYEVENTF_KEYUP,
                    time=0,
                    dwExtraInfo=CC_INJECT_MAGIC,
                )
                self._send(inp)

        for btn in buttons_to_release:
            self.send_mouse_button(btn, is_down=False)
