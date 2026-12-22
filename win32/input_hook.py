"""Low-level Win32 input hooks (WH_MOUSE_LL + WH_KEYBOARD_LL), Game Cursor-Lock Guard, and Capture Shield for Master mode.

Design goals:
- Compatible with Python 3.9+ (avoids Python 3.14-only ctypes.wintypes attributes like HCURSOR).
- Hook callbacks NEVER perform blocking I/O or lock contention (prevents Windows hook timeout).
- Ignores ONLY our own injected events (dwExtraInfo == CC_INJECT_MAGIC), NOT Windows Precision Touchpad
  scroll/tap events (which Windows marks with LLMHF_INJECTED).
- Automatic Game / 3D Cursor-Lock Guard on Master:
  Detects when a foreground app (Minecraft, Roblox, FPS/3D games, Blender, VM/RDP) locks the mouse via:
    1. Hidden cursor (GetCursorInfo: CURSOR_SHOWING == 0 or hCursor == NULL)
    2. Cursor confinement (GetClipCursor smaller than Master's virtual desktop)
    3. Repeated interior SetCursorPos recentering/warping
    4. Exclusive Direct3D fullscreen (SHQueryUserNotificationState == QUNS_RUNNING_D3D_FULL_SCREEN, polled async)
  While locked, Master bypasses edge-exit transitions, drag-cast probes, and Ctrl+Alt+W to keep
  gameplay smooth and prevent accidental focus-steal to Client.
- In REMOTE mode:
  1. Re-installs WH_KEYBOARD_LL / WH_MOUSE_LL at the head of Windows' LIFO hook chain so multi-key
     (3+ key) shortcuts are intercepted BEFORE any background utility/overlay hooks.
  2. Activates an invisible topmost Capture Shield (alpha=1/255, WS_EX_TOOLWINDOW) under the parked
     Master cursor and saves Master's previous foreground window.
- Built-in hotkeys:
  - Ctrl + Alt + Esc: Emergency failsafe (returns mouse & keyboard control to Master immediately).
  - Ctrl + Alt + L: Toggle Manual Lock-to-Master (prevents cursor from leaving Master).
  - Ctrl + Alt + W: Send active Master window to Client (disabled while game cursor-lock is active).
  - Ctrl + Alt + Shift + W: Recall all extended windows back to Master.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import queue
import threading
import time
from typing import Callable, Optional, Set, Tuple

from win32.display import RECT, get_virtual_screen_rect
from win32.input_inject import CC_INJECT_MAGIC

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32
try:
    shell32 = ctypes.windll.shell32
except Exception:
    shell32 = None

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_SETCURSOR = 0x0020
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_SYSCHAR = 0x0106
WM_HOTKEY = 0x0312

WM_APP_ENTER_REMOTE = 0x8001
WM_APP_EXIT_REMOTE = 0x8002

# Mouse messages
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEHWHEEL = 0x020E

# Cursor lock & fullscreen constants
CURSOR_SHOWING = 0x00000001
QUNS_RUNNING_D3D_FULL_SCREEN = 3
GUI_INMOVESIZE = 0x00000002

# Capture shield window styles (invisible topmost tool window, hidden from taskbar & Alt+Tab)
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002

HWND_TOPMOST = wintypes.HWND(-1)
SWP_SHOWWINDOW = 0x0040
SW_HIDE = 0
BLACK_BRUSH = 4

# Virtual keys for failsafe, lock, & window-cast hotkeys
VK_ESCAPE = 0x1B
VK_L = 0x4C
VK_W = 0x57
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", POINT),
    ]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", RECT),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK

user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL

user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT

user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None

user32.SetLayeredWindowAttributes.argtypes = [
    wintypes.HWND,
    wintypes.COLORREF,
    wintypes.BYTE,
    wintypes.DWORD,
]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL

user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

# Use wintypes.HANDLE instead of wintypes.HCURSOR (HCURSOR was only added in Python 3.14)
user32.SetCursor.argtypes = [wintypes.HANDLE]
user32.SetCursor.restype = wintypes.HANDLE

user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL

user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL

user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = wintypes.BOOL

user32.GetClipCursor.argtypes = [ctypes.POINTER(RECT)]
user32.GetClipCursor.restype = wintypes.BOOL

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND

user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
user32.GetGUIThreadInfo.restype = wintypes.BOOL

user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.SetFocus.argtypes = [wintypes.HWND]
user32.SetFocus.restype = wintypes.HWND

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsHungAppWindow.argtypes = [wintypes.HWND]
user32.IsHungAppWindow.restype = wintypes.BOOL

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL

gdi32.GetStockObject.argtypes = [ctypes.c_int]
gdi32.GetStockObject.restype = wintypes.HGDIOBJ

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

if shell32 is not None:
    try:
        shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
        shell32.SHQueryUserNotificationState.restype = ctypes.c_long
    except Exception:
        shell32 = None


def get_cursor_pos() -> Tuple[int, int]:
    pt = POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 0, 0


def set_cursor_pos(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))


def get_cursor_info() -> Tuple[bool, int, int]:
    """Return (ok, flags, hcursor_int) via Win32 GetCursorInfo."""
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if user32.GetCursorInfo(ctypes.byref(ci)):
        return True, int(ci.flags), int(ci.hCursor or 0)
    return False, CURSOR_SHOWING, 1


def get_clip_cursor_rect() -> Optional[Tuple[int, int, int, int]]:
    """Return current Windows ClipCursor rectangle (left, top, right, bottom) or None."""
    r = RECT()
    if user32.GetClipCursor(ctypes.byref(r)):
        return int(r.left), int(r.top), int(r.right), int(r.bottom)
    return None


def is_d3d_fullscreen_active() -> bool:
    """Return True if an exclusive Direct3D fullscreen game/app is running (poll off-hook!)."""
    if shell32 is None:
        return False
    try:
        state = ctypes.c_int(0)
        if shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return int(state.value) == QUNS_RUNNING_D3D_FULL_SCREEN
    except Exception:
        pass
    return False


def is_cursor_confined_or_hidden(
    virtual_rect: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[bool, str]:
    """Fast (~25us) native check whether an application on Master has hidden or clipped the cursor.

    Returns (is_locked, reason).
    """
    ok, flags, hcursor = get_cursor_info()
    if ok and ((flags & CURSOR_SHOWING) == 0 or hcursor == 0):
        return True, "hidden_cursor"

    clip = get_clip_cursor_rect()
    if clip is not None:
        cl, ct, cr, cb = clip
        if (cr - cl) > 0 and (cb - ct) > 0:
            if virtual_rect is None:
                vx, vy, vw, vh = get_virtual_screen_rect()
                vr_l, vr_t, vr_r, vr_b = vx, vy, vx + vw, vy + vh
            else:
                vr_l, vr_t, vr_r, vr_b = virtual_rect
            if (
                cl > vr_l + 1
                or ct > vr_t + 1
                or cr < vr_r - 1
                or cb < vr_b - 1
            ):
                return True, "clip_cursor"

    return False, ""


def _extract_signed_hiword(val: int) -> int:
    raw = (int(val) >> 16) & 0xFFFF
    return raw - 65536 if raw >= 32768 else raw


def _force_foreground(hwnd: int) -> None:
    """Safely move Windows foreground focus to hwnd, using AttachThreadInput fallback when needed."""
    if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
        return
    fg = user32.GetForegroundWindow()
    if fg == hwnd:
        return

    attached = False
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = 0
    try:
        if fg and not user32.IsHungAppWindow(fg):
            fg_tid = user32.GetWindowThreadProcessId(fg, None)
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        user32.SetForegroundWindow(wintypes.HWND(hwnd))
        user32.SetFocus(wintypes.HWND(hwnd))
    except Exception:
        pass
    finally:
        if attached and fg_tid:
            try:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass


class MasterInputHook:
    """Manages WH_MOUSE_LL, WH_KEYBOARD_LL, Game Cursor-Lock Guard, and Capture Shield on a dedicated thread."""

    SHIELD_SIZE = 120
    _LOCK_POLL_INTERVAL = 0.05   # Refresh hidden/clip check at most every 50ms during interior motion
    _WARP_WINDOW_SEC = 0.30      # 2+ interior SetCursorPos warps within 300ms triggers warp-lock
    _WARP_LATCH_SEC = 0.45       # Hold warp-lock for 450ms after last detected game recenter

    def __init__(
        self,
        on_local_move: Callable[[int, int, int, int], bool],
        on_remote_move: Callable[[int, int], None],
        on_remote_mouse_event: Callable[[dict], None],
        on_remote_key_event: Callable[[dict], None],
        on_failsafe: Callable[[], None],
        on_local_lbutton_down: Optional[Callable[[int, int], None]] = None,
        on_local_lbutton_up: Optional[Callable[[int, int], None]] = None,
        on_hotkey_cast_window: Optional[Callable[[], None]] = None,
        on_hotkey_recall_windows: Optional[Callable[[], None]] = None,
        on_hotkey_toggle_lock: Optional[Callable[[], None]] = None,
        game_cursor_lock_guard: bool = True,
    ) -> None:
        self._on_local_move = on_local_move
        self._on_remote_move = on_remote_move
        self._on_remote_mouse_event = on_remote_mouse_event
        self._on_remote_key_event = on_remote_key_event
        self._on_failsafe = on_failsafe
        self._on_local_lbutton_down = on_local_lbutton_down
        self._on_local_lbutton_up = on_local_lbutton_up
        self._on_hotkey_cast_window = on_hotkey_cast_window
        self._on_hotkey_recall_windows = on_hotkey_recall_windows
        self._on_hotkey_toggle_lock = on_hotkey_toggle_lock

        self._remote_active = False
        self._park_x = 960
        self._park_y = 540
        self._last_local_x: Optional[int] = None
        self._last_local_y: Optional[int] = None
        self._physical_lmb_down = False

        # Game / 3D Cursor-Lock Guard state
        self._game_cursor_lock_guard = bool(game_cursor_lock_guard)
        self._manual_lock_master = False
        self._d3d_fullscreen_active = False
        self._virtual_rect: Optional[Tuple[int, int, int, int]] = None
        self._cached_os_locked = False
        self._cached_os_reason = ""
        self._last_lock_check_ts = 0.0
        self._last_warp_ts = 0.0
        self._warp_lock_until = 0.0
        self._ignore_next_warp = False
        self._dragging_window = False

        # Track held modifier VKs explicitly so multi-key state never desyncs
        self._held_ctrl_vks: Set[int] = set()
        self._held_alt_vks: Set[int] = set()
        self._held_shift_vks: Set[int] = set()

        self._hook_thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._hook_tid: Optional[int] = None
        self._shield_hwnd: Optional[int] = None
        self._prev_foreground_hwnd: Optional[int] = None
        self._h_mouse = None
        self._h_kbd = None
        self._ready_event = threading.Event()
        self._running = False
        self._event_queue: queue.SimpleQueue = queue.SimpleQueue()

        self._mouse_proc_ref = None
        self._kbd_proc_ref = None
        self._wndproc_ref = None
        self._shield_class = f"ConnectControlShield_{id(self)}"

    @property
    def is_remote_active(self) -> bool:
        return self._remote_active

    @property
    def is_lmb_down(self) -> bool:
        return self._physical_lmb_down

    @property
    def shield_hwnd(self) -> Optional[int]:
        return self._shield_hwnd

    @property
    def manual_lock_master(self) -> bool:
        return self._manual_lock_master

    @property
    def game_cursor_lock_guard(self) -> bool:
        return self._game_cursor_lock_guard

    def set_game_cursor_lock_guard(self, enabled: bool) -> None:
        self._game_cursor_lock_guard = bool(enabled)
        if not self._game_cursor_lock_guard:
            self._cached_os_locked = False
            self._cached_os_reason = ""
            self._warp_lock_until = 0.0

    def set_manual_lock_master(self, locked: bool) -> None:
        self._manual_lock_master = bool(locked)

    def toggle_manual_lock_master(self) -> bool:
        self._manual_lock_master = not self._manual_lock_master
        return self._manual_lock_master

    def set_d3d_fullscreen(self, active: bool) -> None:
        self._d3d_fullscreen_active = bool(active)

    def set_virtual_rect(self, left: int, top: int, right: int, bottom: int) -> None:
        self._virtual_rect = (int(left), int(top), int(right), int(bottom))

    @staticmethod
    def _is_foreground_in_movesize() -> bool:
        """Return True when user is dragging/resizing a window titlebar or border on Master."""
        try:
            fg = user32.GetForegroundWindow()
            if not fg:
                return False
            tid = user32.GetWindowThreadProcessId(fg, None)
            if not tid:
                return False
            gti = GUITHREADINFO()
            gti.cbSize = ctypes.sizeof(GUITHREADINFO)
            if not user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
                return False
            return bool(gti.flags & GUI_INMOVESIZE)
        except Exception:
            return False

    def _record_interior_warp(self, prev_x: int, prev_y: int, cur_x: int, cur_y: int, now: float) -> bool:
        """Detect external SetCursorPos recentering used by games (Minecraft/Roblox/3D engines)."""
        if self._dragging_window or self._physical_lmb_down:
            return False
        vr = self._virtual_rect
        if vr is None:
            return False
        vl, vt, vr_r, vr_b = vr
        margin = 20
        prev_inside = (vl + margin) < prev_x < (vr_r - margin) and (vt + margin) < prev_y < (vr_b - margin)
        cur_inside = (vl + margin) < cur_x < (vr_r - margin) and (vt + margin) < cur_y < (vr_b - margin)
        if prev_inside and cur_inside and (abs(cur_x - prev_x) + abs(cur_y - prev_y)) >= 6:
            if (now - self._last_warp_ts) <= self._WARP_WINDOW_SEC:
                self._warp_lock_until = now + self._WARP_LATCH_SEC
                self._last_warp_ts = now
                return True
            self._last_warp_ts = now
        return False

    def is_cursor_locked(self, fresh: bool = False) -> Tuple[bool, str]:
        """Return (is_locked, reason) indicating whether Master should stay locked and ignore edge switches."""
        if self._manual_lock_master:
            return True, "manual_lock"
        if not self._game_cursor_lock_guard:
            return False, ""
        if self._d3d_fullscreen_active:
            return True, "d3d_fullscreen"
        now = time.monotonic()
        if now < self._warp_lock_until:
            return True, "cursor_warp"
        if fresh or (now - self._last_lock_check_ts) >= self._LOCK_POLL_INTERVAL:
            locked, reason = is_cursor_confined_or_hidden(self._virtual_rect)
            self._cached_os_locked = locked
            self._cached_os_reason = reason
            self._last_lock_check_ts = now
        return self._cached_os_locked, self._cached_os_reason

    def set_park_position(self, x: int, y: int) -> None:
        self._park_x = int(x)
        self._park_y = int(y)

    def enter_remote_mode(self, park_x: int, park_y: int) -> None:
        """Suppress local input, elevate hook priority, isolate Master focus via Capture Shield, and park cursor."""
        self._park_x = int(park_x)
        self._park_y = int(park_y)
        self._held_ctrl_vks.clear()
        self._held_alt_vks.clear()
        self._held_shift_vks.clear()
        self._remote_active = True
        set_cursor_pos(self._park_x, self._park_y)
        if self._shield_hwnd:
            user32.PostMessageW(wintypes.HWND(self._shield_hwnd), WM_APP_ENTER_REMOTE, 0, 0)

    def exit_remote_mode(self, restore_x: int, restore_y: int) -> None:
        """Return input control to Master, hide Capture Shield, restore Master focus, and place cursor at re-entry edge."""
        self._remote_active = False
        self._held_ctrl_vks.clear()
        self._held_alt_vks.clear()
        self._held_shift_vks.clear()
        self._last_local_x = int(restore_x)
        self._last_local_y = int(restore_y)
        self._ignore_next_warp = True
        self._warp_lock_until = 0.0
        self._last_lock_check_ts = 0.0
        if self._shield_hwnd:
            user32.PostMessageW(wintypes.HWND(self._shield_hwnd), WM_APP_EXIT_REMOTE, 0, 0)
        set_cursor_pos(int(restore_x), int(restore_y))

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._physical_lmb_down = False
        self._cached_os_locked = False
        self._cached_os_reason = ""
        self._last_lock_check_ts = 0.0
        self._warp_lock_until = 0.0
        self._ignore_next_warp = True
        self._ready_event.clear()
        self._last_local_x, self._last_local_y = get_cursor_pos()

        if self._virtual_rect is None:
            vx, vy, vw, vh = get_virtual_screen_rect()
            self._virtual_rect = (vx, vy, vx + vw, vy + vh)

        self._worker_thread = threading.Thread(target=self._worker_loop, name="HookWorker", daemon=True)
        self._worker_thread.start()

        self._hook_thread = threading.Thread(target=self._hook_loop, name="Win32Hooks", daemon=True)
        self._hook_thread.start()
        self._ready_event.wait(timeout=1.5)

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._remote_active = False
        self._physical_lmb_down = False
        self._held_ctrl_vks.clear()
        self._held_alt_vks.clear()
        self._held_shift_vks.clear()
        if self._shield_hwnd:
            try:
                user32.PostMessageW(wintypes.HWND(self._shield_hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._hook_tid:
            try:
                user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        self._event_queue.put(("stop", None))
        if self._hook_thread and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=1.5)
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=1.5)
        self._hook_tid = None
        self._shield_hwnd = None

    def _worker_loop(self) -> None:
        while self._running:
            try:
                kind, data = self._event_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if kind == "stop":
                break
            try:
                if kind == "rmove":
                    # Coalesce queued mouse deltas for minimal Wi-Fi latency
                    dx, dy = data
                    while True:
                        try:
                            nxt_kind, nxt_data = self._event_queue.get_nowait()
                        except queue.Empty:
                            break
                        if nxt_kind == "rmove":
                            dx += nxt_data[0]
                            dy += nxt_data[1]
                        else:
                            if dx != 0 or dy != 0:
                                self._on_remote_move(dx, dy)
                                dx, dy = 0, 0
                            self._dispatch_non_move(nxt_kind, nxt_data)
                            if not self._running:
                                break
                    if dx != 0 or dy != 0:
                        self._on_remote_move(dx, dy)
                elif kind == "rmouse" and data.get("kind") == "wheel":
                    # Coalesce rapid Precision Touchpad smooth-scroll deltas of the same axis
                    horiz = bool(data.get("horiz", False))
                    total_delta = int(data.get("delta", 0))
                    pending_other = None
                    while True:
                        try:
                            nxt_kind, nxt_data = self._event_queue.get_nowait()
                        except queue.Empty:
                            break
                        if (
                            nxt_kind == "rmouse"
                            and nxt_data.get("kind") == "wheel"
                            and bool(nxt_data.get("horiz", False)) == horiz
                        ):
                            total_delta += int(nxt_data.get("delta", 0))
                        else:
                            pending_other = (nxt_kind, nxt_data)
                            break
                    if total_delta != 0:
                        self._on_remote_mouse_event(
                            {"kind": "wheel", "delta": total_delta, "horiz": horiz}
                        )
                    if pending_other is not None:
                        pk, pd = pending_other
                        if pk == "rmove":
                            self._on_remote_move(pd[0], pd[1])
                        elif pk != "stop":
                            self._dispatch_non_move(pk, pd)
                else:
                    self._dispatch_non_move(kind, data)
            except Exception:
                pass

    def _dispatch_non_move(self, kind: str, data) -> None:
        if kind == "rmouse":
            self._on_remote_mouse_event(data)
        elif kind == "rkey":
            self._on_remote_key_event(data)
        elif kind == "failsafe":
            self._on_failsafe()
        elif kind == "local_lbtn":
            is_down, x, y = data
            if is_down and self._on_local_lbutton_down:
                self._on_local_lbutton_down(x, y)
            elif not is_down and self._on_local_lbutton_up:
                self._on_local_lbutton_up(x, y)
        elif kind == "hotkey_cast":
            if self._on_hotkey_cast_window:
                self._on_hotkey_cast_window()
        elif kind == "hotkey_recall":
            if self._on_hotkey_recall_windows:
                self._on_hotkey_recall_windows()
        elif kind == "hotkey_toggle_lock":
            if self._on_hotkey_toggle_lock:
                self._on_hotkey_toggle_lock()

    def _reinstall_hooks_top(self) -> None:
        """Re-install low-level hooks at the head of Windows' LIFO hook chain (zero-gap swap)."""
        try:
            if self._kbd_proc_ref is not None:
                new_kbd = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc_ref, None, 0)
                if new_kbd:
                    if self._h_kbd:
                        user32.UnhookWindowsHookEx(self._h_kbd)
                    self._h_kbd = new_kbd
            if self._mouse_proc_ref is not None:
                new_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, None, 0)
                if new_mouse:
                    if self._h_mouse:
                        user32.UnhookWindowsHookEx(self._h_mouse)
                    self._h_mouse = new_mouse
        except Exception:
            pass

    def _create_capture_shield(self, hinst: int) -> Optional[int]:
        """Create a hidden topmost layered Win32 window (alpha=1) to isolate Master focus & touchpad DirectManipulation."""
        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_APP_ENTER_REMOTE:
                fg = user32.GetForegroundWindow()
                if fg and fg != hwnd:
                    self._prev_foreground_hwnd = int(fg)
                self._reinstall_hooks_top()
                half = self.SHIELD_SIZE // 2
                user32.SetWindowPos(
                    hwnd,
                    HWND_TOPMOST,
                    int(self._park_x) - half,
                    int(self._park_y) - half,
                    self.SHIELD_SIZE,
                    self.SHIELD_SIZE,
                    SWP_SHOWWINDOW,
                )
                _force_foreground(int(hwnd))
                set_cursor_pos(self._park_x, self._park_y)
                return 0
            elif msg == WM_APP_EXIT_REMOTE:
                user32.ShowWindow(hwnd, SW_HIDE)
                prev = self._prev_foreground_hwnd
                self._prev_foreground_hwnd = None
                if prev and prev != int(hwnd) and user32.IsWindow(wintypes.HWND(prev)):
                    _force_foreground(prev)
                return 0
            elif msg == WM_SETCURSOR:
                if self._remote_active:
                    user32.SetCursor(None)
                    return 1
            elif msg in (WM_KEYDOWN, WM_KEYUP, WM_CHAR, WM_SYSKEYDOWN, WM_SYSKEYUP, WM_SYSCHAR, WM_HOTKEY):
                # Swallow any stray key/hotkey message targeting the shield window
                if self._remote_active:
                    return 0
            elif msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                # Fallback net if a touchpad driver sends WM_MOUSEWHEEL directly to the window bypassing WH_MOUSE_LL
                if self._remote_active:
                    delta = _extract_signed_hiword(wparam)
                    if delta != 0:
                        self._event_queue.put(
                            (
                                "rmouse",
                                {
                                    "kind": "wheel",
                                    "delta": delta,
                                    "horiz": msg == WM_MOUSEHWHEEL,
                                },
                            )
                        )
                    return 0
            elif msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wndproc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hbrBackground = gdi32.GetStockObject(BLACK_BRUSH)
        wc.lpszClassName = self._shield_class

        if not user32.RegisterClassExW(ctypes.byref(wc)):
            return None

        # Topmost layered toolwindow (hidden from taskbar & Alt+Tab, takes foreground focus in Remote mode)
        ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED
        hwnd = user32.CreateWindowExW(
            ex_style,
            self._shield_class,
            "CCCaptureShield",
            WS_POPUP,
            0,
            0,
            self.SHIELD_SIZE,
            self.SHIELD_SIZE,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            user32.UnregisterClassW(self._shield_class, hinst)
            return None

        # Alpha = 1/255: completely invisible to the eye, yet solid for Windows hit-testing & focus isolation
        user32.SetLayeredWindowAttributes(hwnd, 0, 1, LWA_ALPHA)
        user32.ShowWindow(hwnd, SW_HIDE)
        return hwnd

    def _hook_loop(self) -> None:
        self._hook_tid = kernel32.GetCurrentThreadId()
        hinst = kernel32.GetModuleHandleW(None)
        self._shield_hwnd = self._create_capture_shield(hinst)

        self._mouse_proc_ref = HOOKPROC(self._mouse_proc)
        self._kbd_proc_ref = HOOKPROC(self._kbd_proc)

        self._h_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, None, 0)
        self._h_kbd = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc_ref, None, 0)
        self._ready_event.set()

        msg = wintypes.MSG()
        while self._running:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._h_mouse:
            user32.UnhookWindowsHookEx(self._h_mouse)
            self._h_mouse = None
        if self._h_kbd:
            user32.UnhookWindowsHookEx(self._h_kbd)
            self._h_kbd = None
        if self._shield_hwnd:
            try:
                user32.DestroyWindow(wintypes.HWND(self._shield_hwnd))
            except Exception:
                pass
            self._shield_hwnd = None
        try:
            user32.UnregisterClassW(self._shield_class, hinst)
        except Exception:
            pass

    def _mouse_proc(self, nCode: int, wParam: int, lParam: int) -> int:
        try:
            if nCode >= 0 and self._running:
                info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                # Ignore ONLY our own SendInput injections (NOT Precision Touchpad events which set LLMHF_INJECTED)
                if info.dwExtraInfo == CC_INJECT_MAGIC:
                    return user32.CallNextHookEx(None, nCode, wParam, lParam)

                x, y = int(info.pt.x), int(info.pt.y)

                # Track physical LMB state & window move/size drag across Local & Remote modes
                if wParam == WM_LBUTTONDOWN:
                    self._physical_lmb_down = True
                    if not self._remote_active and self._hook_tid is not None:
                        self._dragging_window = self._is_foreground_in_movesize()
                elif wParam == WM_LBUTTONUP:
                    self._physical_lmb_down = False
                    self._dragging_window = False

                if not self._remote_active:
                    if wParam == WM_LBUTTONDOWN:
                        locked, _ = self.is_cursor_locked(fresh=False)
                        if not locked:
                            self._event_queue.put(("local_lbtn", (True, x, y)))
                    elif wParam == WM_LBUTTONUP:
                        locked, _ = self.is_cursor_locked(fresh=False)
                        if not locked:
                            self._event_queue.put(("local_lbtn", (False, x, y)))
                    elif wParam == WM_MOUSEMOVE:
                        now = time.monotonic()
                        if self._hook_tid is not None:
                            # Live Windows hook: use true OS cursor position prior to this move
                            # so SetCursorPos recentering & edge clamping never corrupt dx/dy.
                            cur_x, cur_y = get_cursor_pos()
                            if self._physical_lmb_down and not self._dragging_window:
                                self._dragging_window = self._is_foreground_in_movesize()
                            if self._ignore_next_warp:
                                self._ignore_next_warp = False
                            elif (
                                self._game_cursor_lock_guard
                                and not self._physical_lmb_down
                                and not self._dragging_window
                                and self._last_local_x is not None
                                and self._last_local_y is not None
                            ):
                                self._record_interior_warp(
                                    self._last_local_x, self._last_local_y, cur_x, cur_y, now
                                )
                            dx = x - cur_x
                            dy = y - cur_y
                        else:
                            lx = self._last_local_x if self._last_local_x is not None else x
                            ly = self._last_local_y if self._last_local_y is not None else y
                            dx = x - lx
                            dy = y - ly

                        self._last_local_x = x
                        self._last_local_y = y

                        # Fast bypass during games/mouse-lock: keep 1000Hz gaming polling zero-overhead
                        locked, _ = self.is_cursor_locked(fresh=False)
                        if locked:
                            return user32.CallNextHookEx(None, nCode, wParam, lParam)

                        if dx != 0 or dy != 0:
                            if self._on_local_move(x, y, dx, dy):
                                return 1  # Switched to remote! Suppress local move.
                    return user32.CallNextHookEx(None, nCode, wParam, lParam)

                # --- REMOTE MODE ACTIVE: suppress locally & forward ---
                if wParam == WM_MOUSEMOVE:
                    dx = x - self._park_x
                    dy = y - self._park_y
                    if dx != 0 or dy != 0:
                        self._event_queue.put(("rmove", (dx, dy)))
                    return 1

                ev = self._decode_mouse_event(wParam, info.mouseData)
                if ev is not None:
                    self._event_queue.put(("rmouse", ev))
                    return 1
        except Exception:
            if self._remote_active:
                return 1

        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    @staticmethod
    def _decode_mouse_event(wParam: int, mouse_data: int) -> Optional[dict]:
        if wParam == WM_LBUTTONDOWN:
            return {"kind": "btn", "btn": "left", "down": True}
        if wParam == WM_LBUTTONUP:
            return {"kind": "btn", "btn": "left", "down": False}
        if wParam == WM_RBUTTONDOWN:
            return {"kind": "btn", "btn": "right", "down": True}
        if wParam == WM_RBUTTONUP:
            return {"kind": "btn", "btn": "right", "down": False}
        if wParam == WM_MBUTTONDOWN:
            return {"kind": "btn", "btn": "middle", "down": True}
        if wParam == WM_MBUTTONUP:
            return {"kind": "btn", "btn": "middle", "down": False}
        if wParam == WM_XBUTTONDOWN or wParam == WM_XBUTTONUP:
            xbtn = (mouse_data >> 16) & 0xFFFF
            return {
                "kind": "btn",
                "btn": "x1" if xbtn == 1 else "x2",
                "down": wParam == WM_XBUTTONDOWN,
            }
        if wParam == WM_MOUSEWHEEL or wParam == WM_MOUSEHWHEEL:
            delta = _extract_signed_hiword(mouse_data)
            return {
                "kind": "wheel",
                "delta": int(delta),
                "horiz": wParam == WM_MOUSEHWHEEL,
            }
        return None

    def _kbd_proc(self, nCode: int, wParam: int, lParam: int) -> int:
        try:
            if nCode >= 0 and self._running:
                info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if info.dwExtraInfo == CC_INJECT_MAGIC:
                    return user32.CallNextHookEx(None, nCode, wParam, lParam)

                vk = int(info.vkCode)
                scan = int(info.scanCode)
                flags = int(info.flags)
                is_up = wParam in (WM_KEYUP, WM_SYSKEYUP)

                if vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL):
                    if is_up:
                        self._held_ctrl_vks.discard(vk)
                    else:
                        self._held_ctrl_vks.add(vk)
                elif vk in (VK_MENU, VK_LMENU, VK_RMENU):
                    if is_up:
                        self._held_alt_vks.discard(vk)
                    else:
                        self._held_alt_vks.add(vk)
                elif vk in (VK_SHIFT, VK_LSHIFT, VK_RSHIFT):
                    if is_up:
                        self._held_shift_vks.discard(vk)
                    else:
                        self._held_shift_vks.add(vk)

                # Emergency Failsafe: Ctrl + Alt + Esc -> immediately force back to Master
                if not is_up and vk == VK_ESCAPE and self._held_ctrl_vks and self._held_alt_vks:
                    if self._remote_active:
                        self._remote_active = False
                        self._held_ctrl_vks.clear()
                        self._held_alt_vks.clear()
                        self._held_shift_vks.clear()
                        if self._shield_hwnd:
                            user32.PostMessageW(wintypes.HWND(self._shield_hwnd), WM_APP_EXIT_REMOTE, 0, 0)
                        self._event_queue.put(("failsafe", None))
                        return 1

                # Manual Lock-to-Master toggle: Ctrl + Alt + L
                if not is_up and vk == VK_L and self._held_ctrl_vks and self._held_alt_vks and not self._held_shift_vks:
                    if self._on_hotkey_toggle_lock:
                        self._event_queue.put(("hotkey_toggle_lock", None))
                        return 1

                # Window Cast Hotkeys:
                # - Ctrl + Alt + Shift + W -> Recall all extended windows back to Master
                # - Ctrl + Alt + W (when in local Master mode and NOT inside a mouse-locked game) -> Send active Master window to Client
                if not is_up and vk == VK_W and self._held_ctrl_vks and self._held_alt_vks:
                    if self._held_shift_vks and self._on_hotkey_recall_windows:
                        self._event_queue.put(("hotkey_recall", None))
                        return 1
                    if not self._held_shift_vks and not self._remote_active and self._on_hotkey_cast_window:
                        locked, _ = self.is_cursor_locked(fresh=True)
                        if not locked:
                            self._event_queue.put(("hotkey_cast", None))
                            return 1

                if self._remote_active:
                    self._event_queue.put(
                        (
                            "rkey",
                            {
                                "vk": vk,
                                "scan": scan,
                                "flags": flags,
                                "up": is_up,
                            },
                        )
                    )
                    return 1
        except Exception:
            if self._remote_active:
                return 1

        return user32.CallNextHookEx(None, nCode, wParam, lParam)
