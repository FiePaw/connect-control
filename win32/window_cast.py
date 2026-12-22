"""Native Win32 window capture, off-screen parking, drag detection, PID lookup, and interactive input injection for Extended Windows (Option A).

Python 3.9+ compatible (uses only standard ctypes.wintypes types).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import zlib
from dataclasses import dataclass
from typing import Iterable, Optional, Set, Tuple

try:
    from PIL import Image

    HAS_PIL = True
except Exception:
    HAS_PIL = False

from win32.display import RECT, get_virtual_screen_rect
from win32.input_inject import (
    CC_INJECT_MAGIC,
    INPUT,
    INPUT_MOUSE,
    MOUSEEVENTF_LEFTUP,
    MOUSEINPUT,
)

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
try:
    dwmapi = ctypes.windll.dwmapi
except Exception:
    dwmapi = None

GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080

SW_RESTORE = 9
SW_SHOWMAXIMIZED = 3
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_CANCELMODE = 0x001F
WM_MOUSEACTIVATE = 0x0021
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_CUT = 0x0300
WM_COPY = 0x0301
WM_PASTE = 0x0302
WM_UNDO = 0x0304
EM_SETSEL = 0x00B1

WA_ACTIVE = 1
HTCLIENT = 1
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_SHIFT = 0x0004
MK_CONTROL = 0x0008
MK_MBUTTON = 0x0010

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
MAPVK_VK_TO_VSC = 0
SMTO_ABORTIFHUNG = 0x0002

PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
DIB_RGB_COLORS = 0
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
_CHROMIUM_CLASSES = (
    "Chrome_WidgetWin_1",
    "Chrome_WidgetWin_0",
    "EdgeWebView",
    "WebViewHost",
)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
GUI_INMOVESIZE = 0x00000002

_IGNORED_CLASSES: Set[str] = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "NotifyIconOverflowWindow",
    "Windows.UI.Core.CoreWindow",
    "MultitaskingViewFrame",
    "TaskListThumbnailWnd",
    "ForegroundStaging",
    "ApplicationManager_DesktopShellWindow",
    "tooltips_class32",
    "#32768",  # popup menu
}

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t)


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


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


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


# Explicit Win32 signatures for 64-bit safety
user32.WindowFromPoint.argtypes = [POINT]
user32.WindowFromPoint.restype = wintypes.HWND

user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL

user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int

user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
user32.GetGUIThreadInfo.restype = wintypes.BOOL

user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, ctypes.c_ssize_t]
user32.EnumChildWindows.restype = wintypes.BOOL

user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
user32.ScreenToClient.restype = wintypes.BOOL

user32.ChildWindowFromPointEx.argtypes = [wintypes.HWND, POINT, wintypes.UINT]
user32.ChildWindowFromPointEx.restype = wintypes.HWND

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
user32.PostMessageW.restype = wintypes.BOOL

user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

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

user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    ctypes.c_size_t,
    ctypes.c_ssize_t,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC

user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int

user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC

gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL

gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP

gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ

gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

gdi32.GetDIBits.argtypes = [
    wintypes.HDC,
    wintypes.HBITMAP,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    ctypes.POINTER(BITMAPINFO),
    wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int

gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
gdi32.BitBlt.restype = wintypes.BOOL

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

if dwmapi is not None:
    try:
        dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except Exception:
        pass


@dataclass
class ParkedWindowState:
    hwnd: int
    title: str
    orig_left: int
    orig_top: int
    orig_width: int
    orig_height: int
    was_maximized: bool
    parked_offscreen: bool
    parked_x: int
    parked_y: int


def get_window_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value.strip()


def get_window_class(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value[:n] if n > 0 else ""


def get_window_pid(hwnd: int) -> int:
    """Resolve the real owning process ID for hwnd (unwraps UWP ApplicationFrameWindow child PID when needed)."""
    if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    base_pid = int(pid.value)
    if base_pid <= 0:
        return 0

    if get_window_class(hwnd) == "ApplicationFrameWindow":
        found = [base_pid]

        def _enum_cb(child_hwnd, _lparam):
            cpid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
            if cpid.value and int(cpid.value) != base_pid:
                found[0] = int(cpid.value)
                return False
            return True

        cb = WNDENUMPROC(_enum_cb)
        user32.EnumChildWindows(wintypes.HWND(hwnd), cb, 0)
        return found[0]

    return base_pid


def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
        return None
    r = RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r)):
        return None
    return int(r.left), int(r.top), int(r.right), int(r.bottom)


def get_visible_frame_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """Return DWM visible bounds (excluding invisible Windows 10/11 drop shadow) with GetWindowRect fallback."""
    win_rect = get_window_rect(hwnd)
    if win_rect is None:
        return None
    if dwmapi is not None:
        try:
            r = RECT()
            res = dwmapi.DwmGetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
                ctypes.byref(r),
                ctypes.sizeof(r),
            )
            if res == 0 and r.right > r.left and r.bottom > r.top:
                return int(r.left), int(r.top), int(r.right), int(r.bottom)
        except Exception:
            pass
    return win_rect


def is_window_alive(hwnd: int) -> bool:
    return bool(hwnd and user32.IsWindow(wintypes.HWND(hwnd)))


def is_window_minimized(hwnd: int) -> bool:
    return bool(hwnd and user32.IsIconic(wintypes.HWND(hwnd)))


def is_window_valid_for_cast(hwnd: Optional[int], exclude_hwnds: Iterable[int] = ()) -> bool:
    """Return True if hwnd is a normal, visible, non-shell top-level application window."""
    if not hwnd:
        return False
    h = int(hwnd)
    if h in set(int(x) for x in exclude_hwnds if x):
        return False
    wh = wintypes.HWND(h)
    if not user32.IsWindow(wh) or not user32.IsWindowVisible(wh) or user32.IsIconic(wh):
        return False

    cls = get_window_class(h)
    if cls in _IGNORED_CLASSES or cls.startswith("ConnectControl"):
        return False

    ex_style = user32.GetWindowLongW(wh, GWL_EXSTYLE)
    if ex_style & WS_EX_TOOLWINDOW:
        return False

    rect = get_window_rect(h)
    if not rect:
        return False
    w = rect[2] - rect[0]
    h_px = rect[3] - rect[1]
    if w < 80 or h_px < 60:
        return False
    return True


def get_window_at_point(x: int, y: int, exclude_hwnds: Iterable[int] = ()) -> Optional[int]:
    """Resolve the top-level castable window at screen coordinates (x, y)."""
    hwnd = user32.WindowFromPoint(POINT(int(x), int(y)))
    if not hwnd:
        return None
    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    root_int = int(root)
    if is_window_valid_for_cast(root_int, exclude_hwnds=exclude_hwnds):
        return root_int
    return None


def get_foreground_castable_window(exclude_hwnds: Iterable[int] = ()) -> Optional[int]:
    fg = user32.GetForegroundWindow()
    if fg and is_window_valid_for_cast(int(fg), exclude_hwnds=exclude_hwnds):
        return int(fg)
    return None


def is_window_in_movesize(hwnd: int) -> bool:
    """Return True if hwnd's owning UI thread is currently inside Windows' modal move/size loop."""
    if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
        return False
    tid = user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
    if not tid:
        return False
    gti = GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return False
    return bool(gti.flags & GUI_INMOVESIZE) and (not gti.hwndMoveSize or int(gti.hwndMoveSize) == int(hwnd))


def cancel_window_drag(hwnd: int) -> None:
    """Cleanly terminate an active Windows modal titlebar drag on Master before parking the window."""
    if hwnd and user32.IsWindow(wintypes.HWND(hwnd)):
        res = ctypes.c_size_t(0)
        try:
            user32.SendMessageTimeoutW(
                wintypes.HWND(hwnd),
                WM_CANCELMODE,
                0,
                0,
                SMTO_ABORTIFHUNG,
                120,
                ctypes.byref(res),
            )
        except Exception:
            pass
    # Also inject a magic-tagged LBUTTONUP so Windows releases internal drag capture immediately
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.union.mi = MOUSEINPUT(
        dx=0,
        dy=0,
        mouseData=0,
        dwFlags=MOUSEEVENTF_LEFTUP,
        time=0,
        dwExtraInfo=CC_INJECT_MAGIC,
    )
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _make_xy_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def find_leaf_child_window(root_hwnd: int, screen_x: int, screen_y: int) -> Tuple[int, int, int]:
    """Walk visible child windows from root_hwnd down to the deepest leaf control at (screen_x, screen_y).

    Returns (target_hwnd, client_x, client_y).
    """
    cur = int(root_hwnd)
    for _ in range(16):
        pt = POINT(int(screen_x), int(screen_y))
        if not user32.ScreenToClient(wintypes.HWND(cur), ctypes.byref(pt)):
            break
        child = user32.ChildWindowFromPointEx(
            wintypes.HWND(cur), pt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED
        )
        if not child or int(child) == cur:
            break
        cur = int(child)
    pt = POINT(int(screen_x), int(screen_y))
    user32.ScreenToClient(wintypes.HWND(cur), ctypes.byref(pt))
    return cur, int(pt.x), int(pt.y)


def _mods_to_mk_flags(mods: int, extra_btn: int = 0) -> int:
    mk = extra_btn
    if mods & 0x1:  # Shift
        mk |= MK_SHIFT
    if mods & 0x2:  # Ctrl
        mk |= MK_CONTROL
    return mk


def inject_window_input(
    root_hwnd: int,
    event: dict,
    last_target_hwnd: Optional[int] = None,
) -> Optional[int]:
    """Inject interactive mouse, wheel, or keyboard input into a (potentially off-screen) Master window.

    Returns the resolved target child HWND so subsequent keyboard events go to the clicked control.
    """
    if not is_window_alive(root_hwnd):
        return last_target_hwnd

    kind = str(event.get("kind", ""))
    mods = int(event.get("mods", 0))

    if kind in ("move", "btn", "wheel"):
        vis = get_visible_frame_rect(root_hwnd)
        if not vis:
            return last_target_hwnd
        vl, vt, vr, vb = vis
        vw = max(1, vr - vl)
        vh = max(1, vb - vt)
        nx = max(0.0, min(1.0, float(event.get("nx", 0.5))))
        ny = max(0.0, min(1.0, float(event.get("ny", 0.5))))
        sx = vl + int(round(nx * (vw - 1)))
        sy = vt + int(round(ny * (vh - 1)))

        leaf, cx, cy = find_leaf_child_window(root_hwnd, sx, sy)
        leaf_wh = wintypes.HWND(leaf)

        if kind == "move":
            btn_mask = 0
            if event.get("lmb"):
                btn_mask |= MK_LBUTTON
            if event.get("rmb"):
                btn_mask |= MK_RBUTTON
            wparam = _mods_to_mk_flags(mods, btn_mask)
            user32.PostMessageW(leaf_wh, WM_MOUSEMOVE, wparam, _make_xy_lparam(cx, cy))
            return last_target_hwnd

        if kind == "btn":
            btn = str(event.get("btn", "left"))
            is_down = bool(event.get("down", False))
            is_dbl = bool(event.get("dbl", False))
            lp = _make_xy_lparam(cx, cy)

            if is_down:
                # Notify window/child of activation so background/off-screen controls accept clicks & focus
                user32.PostMessageW(wintypes.HWND(root_hwnd), WM_ACTIVATE, WA_ACTIVE, 0)
                if btn == "left":
                    down_msg = WM_LBUTTONDBLCLK if is_dbl else WM_LBUTTONDOWN
                    mk = MK_LBUTTON
                elif btn == "right":
                    down_msg = WM_RBUTTONDOWN
                    mk = MK_RBUTTON
                else:
                    down_msg = WM_MBUTTONDOWN
                    mk = MK_MBUTTON
                user32.PostMessageW(leaf_wh, WM_MOUSEACTIVATE, int(root_hwnd), (down_msg << 16) | HTCLIENT)
                user32.PostMessageW(leaf_wh, WM_MOUSEMOVE, _mods_to_mk_flags(mods), lp)
                user32.PostMessageW(leaf_wh, down_msg, _mods_to_mk_flags(mods, mk), lp)
                user32.PostMessageW(leaf_wh, WM_SETFOCUS, 0, 0)
                return leaf
            else:
                if btn == "left":
                    up_msg = WM_LBUTTONUP
                elif btn == "right":
                    up_msg = WM_RBUTTONUP
                else:
                    up_msg = WM_MBUTTONUP
                user32.PostMessageW(leaf_wh, up_msg, _mods_to_mk_flags(mods), lp)
                return leaf

        if kind == "wheel":
            delta = int(event.get("delta", 0))
            horiz = bool(event.get("horiz", False))
            if delta != 0:
                msg = WM_MOUSEHWHEEL if horiz else WM_MOUSEWHEEL
                mk = _mods_to_mk_flags(mods)
                wparam = ((delta & 0xFFFF) << 16) | (mk & 0xFFFF)
                # Win32 WM_MOUSEWHEEL lParam uses SCREEN coordinates (sx, sy)
                user32.PostMessageW(leaf_wh, msg, wparam, _make_xy_lparam(sx, sy))
            return leaf

    if kind == "key":
        target = last_target_hwnd if (last_target_hwnd and is_window_alive(last_target_hwnd)) else int(root_hwnd)
        target_wh = wintypes.HWND(target)
        vk = int(event.get("vk", 0))
        ch = str(event.get("char", ""))
        is_down = bool(event.get("down", True))
        ctrl_held = bool(mods & 0x2)
        alt_held = bool(mods & 0x4)

        # Common Ctrl edit commands work cleanly via standard Win32 edit messages even off-screen
        if is_down and ctrl_held and not alt_held and vk in (0x41, 0x43, 0x56, 0x58, 0x5A):
            if vk == 0x41:  # Ctrl+A
                user32.PostMessageW(target_wh, EM_SETSEL, 0, -1)
            elif vk == 0x43:  # Ctrl+C
                user32.PostMessageW(target_wh, WM_COPY, 0, 0)
            elif vk == 0x56:  # Ctrl+V
                user32.PostMessageW(target_wh, WM_PASTE, 0, 0)
            elif vk == 0x58:  # Ctrl+X
                user32.PostMessageW(target_wh, WM_CUT, 0, 0)
            elif vk == 0x5A:  # Ctrl+Z
                user32.PostMessageW(target_wh, WM_UNDO, 0, 0)

        is_printable = bool(ch and len(ch) == 1 and ord(ch) >= 32 and not ctrl_held and not alt_held)
        scan = int(user32.MapVirtualKeyW(vk & 0xFFFF, MAPVK_VK_TO_VSC)) & 0xFF if vk else 0
        if is_down:
            lp_down = 1 | (scan << 16)
            if is_printable:
                # Send WM_CHAR directly so TranslateMessage(WM_KEYDOWN) does not emit a duplicate character
                user32.PostMessageW(target_wh, WM_CHAR, ord(ch), lp_down)
            elif vk:
                user32.PostMessageW(target_wh, WM_KEYDOWN, vk, lp_down)
        else:
            if vk:
                lp_up = 1 | (scan << 16) | (1 << 30) | (1 << 31)
                user32.PostMessageW(target_wh, WM_KEYUP, vk, lp_up)
        return target

    return last_target_hwnd


def park_window_offscreen(hwnd: int, slot_index: int = 0) -> Optional[ParkedWindowState]:
    """Option A Extend: save original placement and park window cleanly outside Master's virtual desktop."""
    if not is_window_alive(hwnd):
        return None
    wh = wintypes.HWND(int(hwnd))
    title = get_window_title(hwnd) or f"Window {hwnd}"
    was_max = bool(user32.IsZoomed(wh))

    orig_rect = get_window_rect(hwnd)
    if not orig_rect:
        return None
    orig_l, orig_t, orig_r, orig_b = orig_rect
    orig_w = max(120, orig_r - orig_l)
    orig_h = max(80, orig_b - orig_t)

    # Maximized windows cannot be repositioned off-screen until un-maximized
    if was_max:
        user32.ShowWindow(wh, SW_RESTORE)
        restored = get_window_rect(hwnd)
        if restored:
            orig_l, orig_t, orig_r, orig_b = restored
            orig_w = max(120, orig_r - orig_l)
            orig_h = max(80, orig_b - orig_t)

    vx, vy, vw, _vh = get_virtual_screen_rect()
    park_x = vx + vw + 4000 + (int(slot_index) * 60)
    park_y = max(vy, orig_t)

    user32.SetWindowPos(
        wh,
        None,
        int(park_x),
        int(park_y),
        0,
        0,
        SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
    )

    after = get_window_rect(hwnd)
    parked_ok = bool(after and after[0] >= vx + vw + 1000)

    return ParkedWindowState(
        hwnd=int(hwnd),
        title=title,
        orig_left=orig_l,
        orig_top=orig_t,
        orig_width=orig_w,
        orig_height=orig_h,
        was_maximized=was_max,
        parked_offscreen=parked_ok,
        parked_x=after[0] if after else park_x,
        parked_y=after[1] if after else park_y,
    )


def restore_parked_window(
    state: ParkedWindowState,
    target_x: Optional[int] = None,
    target_y: Optional[int] = None,
    bring_to_front: bool = True,
) -> bool:
    """Bring a parked window safely back onto Master's visible desktop."""
    if not is_window_alive(state.hwnd):
        return False
    wh = wintypes.HWND(state.hwnd)
    vx, vy, vw, vh = get_virtual_screen_rect()

    if target_x is not None and target_y is not None:
        rx = max(vx, min(vx + vw - min(state.orig_width, 200), int(target_x)))
        ry = max(vy, min(vy + vh - 80, int(target_y)))
        should_max = False
    else:
        rx = max(vx, min(vx + vw - 120, state.orig_left))
        ry = max(vy, min(vy + vh - 80, state.orig_top))
        should_max = state.was_maximized

    if user32.IsIconic(wh):
        user32.ShowWindow(wh, SW_RESTORE)

    flags = SWP_NOSIZE | SWP_NOZORDER | SWP_SHOWWINDOW
    if not bring_to_front:
        flags |= SWP_NOACTIVATE

    user32.SetWindowPos(wh, None, int(rx), int(ry), 0, 0, flags)
    if should_max:
        user32.ShowWindow(wh, SW_SHOWMAXIMIZED)
    if bring_to_front:
        try:
            user32.SetForegroundWindow(wh)
        except Exception:
            pass
    return True


def capture_window_jpeg(
    hwnd: int,
    last_checksum: int = 0,
    max_dim: int = 1920,
    quality: int = 80,
) -> Tuple[Optional[Tuple[int, int, bytes]], int]:
    """Capture a live window frame as JPEG bytes.

    Returns ((width, height, jpeg_bytes), checksum).
    If the window pixels are identical to last_checksum, returns (None, last_checksum)
    without spending CPU on JPEG compression or Wi-Fi bandwidth.
    """
    if not HAS_PIL or not is_window_alive(hwnd) or is_window_minimized(hwnd):
        return None, last_checksum

    win_rect = get_window_rect(hwnd)
    if not win_rect:
        return None, last_checksum
    wl, wt, wr, wb = win_rect
    w = wr - wl
    h = wb - wt
    if w <= 1 or h <= 1 or w > 8192 or h > 8192:
        return None, last_checksum

    wh = wintypes.HWND(int(hwnd))
    hdc_win = user32.GetWindowDC(wh)
    if not hdc_win:
        return None, last_checksum

    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        if not hdc_mem:
            return None, last_checksum
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        if not hbmp:
            return None, last_checksum
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)

        cls_name = get_window_class(int(hwnd))
        is_chromium = cls_name in _CHROMIUM_CLASSES
        # For Chrome/Brave/Edge (DirectComposition), try PrintWindow(PW_RENDERFULLCONTENT) first,
        # and if it returns a blank/black/stale buffer, fall back to BitBlt from the window DC.
        if is_chromium:
            ok = bool(user32.PrintWindow(wh, hdc_mem, PW_RENDERFULLCONTENT))
        else:
            ok = bool(user32.PrintWindow(wh, hdc_mem, PW_RENDERFULLCONTENT))
            if not ok:
                ok = bool(user32.PrintWindow(wh, hdc_mem, 0))

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS) if ok else 0
        raw_bytes = buf.raw if lines > 0 else b""

        # Detect flat/black/empty frames common in off-screen or GPU-composited Chromium windows
        def _is_flat_or_empty(data: bytes) -> bool:
            if not data or len(data) < 64:
                return True
            sample = data[::32]
            first = sample[0]
            if all(b == first for b in sample) and first < 16:
                return True
            # Check if nearly all pixels are black (R,G,B < 6)
            non_dark = 0
            for i in range(0, len(sample) - 3, 4):
                if sample[i] > 6 or sample[i + 1] > 6 or sample[i + 2] > 6:
                    non_dark += 1
                    if non_dark >= 4:
                        return False
            return True

        if not ok or lines <= 0 or _is_flat_or_empty(raw_bytes):
            # Fallback 1: BitBlt from window DC (captures DWM/GPU surface when visible on desktop)
            if gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_win, 0, 0, SRCCOPY | CAPTUREBLT):
                lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
                if lines > 0:
                    raw_bytes = buf.raw
                    ok = True
        if not ok or lines <= 0:
            # Fallback 2: legacy PrintWindow(0)
            if user32.PrintWindow(wh, hdc_mem, 0):
                lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
                if lines > 0:
                    raw_bytes = buf.raw
                    ok = True
        if not ok or lines <= 0 or not raw_bytes:
            return None, last_checksum

        # Fast C-level checksum on raw BGRA bytes to skip identical idle frames
        checksum = zlib.adler32(raw_bytes) ^ (w << 16) ^ h
        if checksum == last_checksum and last_checksum != 0:
            return None, last_checksum

        img = Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "BGRX", 0, 1)

        # Trim invisible Windows 10/11 DWM drop-shadow borders if available
        vis_rect = get_visible_frame_rect(hwnd)
        if vis_rect:
            vl, vt, vr, vb = vis_rect
            cl = max(0, vl - wl)
            ct = max(0, vt - wt)
            cr = min(w, vr - wl)
            cb = min(h, vb - wt)
            if (cr - cl) >= 40 and (cb - ct) >= 40 and (cl > 0 or ct > 0 or cr < w or cb < h):
                img = img.crop((cl, ct, cr, cb))

        out_w, out_h = img.size
        if max_dim > 0 and max(out_w, out_h) > max_dim:
            scale = max_dim / float(max(out_w, out_h))
            new_w = max(1, int(round(out_w * scale)))
            new_h = max(1, int(round(out_h * scale)))
            img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)
            out_w, out_h = img.size

        out = io.BytesIO()
        img.save(out, format="JPEG", quality=int(quality), optimize=False)
        return (out_w, out_h, out.getvalue()), checksum
    except Exception:
        return None, last_checksum
    finally:
        if old_obj and hdc_mem:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(wh, hdc_win)
