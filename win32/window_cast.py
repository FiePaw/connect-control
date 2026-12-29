"""Native Win32 window capture, un-occluded invisible parking, drag detection, PID lookup, and interactive input injection for Extended Windows (Option A).

Python 3.9+ compatible (uses only standard ctypes.wintypes types).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import threading
import zlib
from dataclasses import dataclass
from typing import Dict, Iterable, Optional, Set, Tuple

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
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002

HWND_TOPMOST = wintypes.HWND(-1)
HWND_NOTOPMOST = wintypes.HWND(-2)

SW_RESTORE = 9
SW_SHOWMAXIMIZED = 3
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

SPI_GETWORKAREA = 0x0030

WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_CANCELMODE = 0x001F
WM_MOUSEACTIVATE = 0x0021
WM_NCACTIVATE = 0x0086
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
CWP_SKIPTRANSPARENT = 0x0004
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
_EXTENDED_VKS: Set[int] = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}
_NON_INPUT_CHILD_CLASSES: Set[str] = {
    "Intermediate D3D Window",
    "InputNonClientPointerSource",
    "InputSiteWindowClass",
}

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

user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long

user32.SetLayeredWindowAttributes.argtypes = [
    wintypes.HWND,
    wintypes.COLORREF,
    wintypes.BYTE,
    wintypes.DWORD,
]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL

user32.GetLayeredWindowAttributes.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.COLORREF),
    ctypes.POINTER(wintypes.BYTE),
    ctypes.POINTER(wintypes.DWORD),
]
user32.GetLayeredWindowAttributes.restype = wintypes.BOOL

user32.SystemParametersInfoW.argtypes = [
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    wintypes.UINT,
]
user32.SystemParametersInfoW.restype = wintypes.BOOL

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
    orig_ex_style: int = 0
    was_topmost: bool = False
    layered_parked: bool = False
    orig_layered_attrs: Optional[Tuple[int, int, int]] = None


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


def is_chromium_window(hwnd: int) -> bool:
    return get_window_class(hwnd) in _CHROMIUM_CLASSES


def get_primary_work_area() -> Tuple[int, int, int, int]:
    """Return primary monitor work area (left, top, right, bottom) excluding taskbar."""
    r = RECT()
    if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0):
        if r.right > r.left and r.bottom > r.top:
            return int(r.left), int(r.top), int(r.right), int(r.bottom)
    vx, vy, vw, vh = get_virtual_screen_rect()
    return vx, vy, vx + vw, vy + vh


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
    """Walk visible child windows from root_hwnd down to the deepest real input control at (screen_x, screen_y).

    For Chromium-based browsers (Chrome/Brave/Edge), returns root_hwnd directly so clicks and keys
    never get swallowed by the transparent 'Intermediate D3D Window' compositor overlay.
    Returns (target_hwnd, client_x, client_y).
    """
    if is_chromium_window(root_hwnd):
        pt = POINT(int(screen_x), int(screen_y))
        user32.ScreenToClient(wintypes.HWND(int(root_hwnd)), ctypes.byref(pt))
        return int(root_hwnd), int(pt.x), int(pt.y)

    cur = int(root_hwnd)
    for _ in range(16):
        pt = POINT(int(screen_x), int(screen_y))
        if not user32.ScreenToClient(wintypes.HWND(cur), ctypes.byref(pt)):
            break
        child = user32.ChildWindowFromPointEx(
            wintypes.HWND(cur),
            pt,
            CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT,
        )
        if not child or int(child) == cur:
            break
        child_int = int(child)
        if get_window_class(child_int) in _NON_INPUT_CHILD_CLASSES:
            break
        cur = child_int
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
    """Inject interactive mouse, wheel, or keyboard input into a parked/extended Master window.

    Returns the resolved target child HWND so subsequent keyboard events go to the clicked control.
    """
    if not is_window_alive(root_hwnd):
        return last_target_hwnd

    kind = str(event.get("kind", ""))
    mods = int(event.get("mods", 0))
    chromium = is_chromium_window(root_hwnd)
    root_wh = wintypes.HWND(int(root_hwnd))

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
                # Notify window/child of activation so unfocused/parked controls accept clicks & focus
                user32.PostMessageW(root_wh, WM_NCACTIVATE, 1, 0)
                user32.PostMessageW(root_wh, WM_ACTIVATE, WA_ACTIVE, 0)
                if btn == "left":
                    down_msg = WM_LBUTTONDBLCLK if is_dbl else WM_LBUTTONDOWN
                    mk = MK_LBUTTON
                elif btn == "right":
                    down_msg = WM_RBUTTONDOWN
                    mk = MK_RBUTTON
                else:
                    down_msg = WM_MBUTTONDOWN
                    mk = MK_MBUTTON
                if chromium:
                    user32.PostMessageW(root_wh, WM_SETFOCUS, 0, 0)
                    user32.PostMessageW(root_wh, WM_MOUSEACTIVATE, int(root_hwnd), (down_msg << 16) | HTCLIENT)
                    user32.PostMessageW(root_wh, WM_MOUSEMOVE, _mods_to_mk_flags(mods), lp)
                    user32.PostMessageW(root_wh, down_msg, _mods_to_mk_flags(mods, mk), lp)
                    return int(root_hwnd)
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
                lparam = _make_xy_lparam(sx, sy)
                if chromium:
                    # Chromium's WM_MOUSEWHEEL handler performs WindowFromPoint, which skips
                    # WS_EX_TRANSPARENT windows. Temporarily lift WS_EX_TRANSPARENT during
                    # a short synchronous SendMessageTimeoutW so scrolling always registers.
                    cur_ex = int(user32.GetWindowLongW(root_wh, GWL_EXSTYLE))
                    lifted = bool(cur_ex & WS_EX_TRANSPARENT)
                    res = ctypes.c_size_t(0)
                    try:
                        if lifted:
                            user32.SetWindowLongW(root_wh, GWL_EXSTYLE, cur_ex & ~WS_EX_TRANSPARENT)
                        user32.SendMessageTimeoutW(
                            root_wh,
                            msg,
                            wparam,
                            lparam,
                            SMTO_ABORTIFHUNG,
                            60,
                            ctypes.byref(res),
                        )
                    except Exception:
                        user32.PostMessageW(root_wh, msg, wparam, lparam)
                    finally:
                        if lifted:
                            user32.SetWindowLongW(root_wh, GWL_EXSTYLE, cur_ex)
                    return int(root_hwnd)
                user32.PostMessageW(leaf_wh, msg, wparam, lparam)
            return leaf

    if kind == "key":
        if chromium:
            target = int(root_hwnd)
        else:
            target = last_target_hwnd if (last_target_hwnd and is_window_alive(last_target_hwnd)) else int(root_hwnd)
        target_wh = wintypes.HWND(target)
        vk = int(event.get("vk", 0))
        ch = str(event.get("char", ""))
        is_down = bool(event.get("down", True))
        ctrl_held = bool(mods & 0x2)
        alt_held = bool(mods & 0x4)

        # Common Ctrl edit commands work cleanly via standard Win32 edit messages even while parked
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
        ext_bit = (1 << 24) if vk in _EXTENDED_VKS else 0
        if is_down:
            lp_down = 1 | (scan << 16) | ext_bit
            if is_printable:
                # Send WM_CHAR directly so TranslateMessage(WM_KEYDOWN) does not emit a duplicate character
                user32.PostMessageW(target_wh, WM_CHAR, ord(ch), lp_down)
            elif vk:
                user32.PostMessageW(target_wh, WM_KEYDOWN, vk, lp_down)
        else:
            if vk:
                lp_up = 1 | (scan << 16) | ext_bit | (1 << 30) | (1 << 31)
                user32.PostMessageW(target_wh, WM_KEYUP, vk, lp_up)
        return target

    return last_target_hwnd


def park_window_offscreen(hwnd: int, slot_index: int = 0) -> Optional[ParkedWindowState]:
    """Option A Extend: park window invisibly on Master without triggering Chromium/DWM occlusion.

    Strategy:
    - Apply WS_EX_LAYERED (alpha=1/255) + WS_EX_TRANSPARENT (click-through) without WS_EX_NOACTIVATE,
      and keep a 36px topmost strip inside Master's primary work area above the taskbar.
      This makes the window completely invisible and untouchable on Master while preventing DWM and
      Chromium's NativeWindowOcclusionTrackerWin from freezing GPU/rAF rendering.
    - If applying layered attributes fails (e.g. restricted window), fall back to traditional off-screen
      repositioning outside the virtual desktop.
    """
    if not is_window_alive(hwnd):
        return None
    wh = wintypes.HWND(int(hwnd))
    title = get_window_title(hwnd) or f"Window {hwnd}"
    was_max = bool(user32.IsZoomed(wh))
    orig_ex_style = int(user32.GetWindowLongW(wh, GWL_EXSTYLE))
    was_topmost = bool(orig_ex_style & WS_EX_TOPMOST)

    orig_rect = get_window_rect(hwnd)
    if not orig_rect:
        return None
    orig_l, orig_t, orig_r, orig_b = orig_rect
    orig_w = max(120, orig_r - orig_l)
    orig_h = max(80, orig_b - orig_t)

    # Maximized windows cannot be repositioned until un-maximized
    if was_max:
        user32.ShowWindow(wh, SW_RESTORE)
        restored = get_window_rect(hwnd)
        if restored:
            orig_l, orig_t, orig_r, orig_b = restored
            orig_w = max(120, orig_r - orig_l)
            orig_h = max(80, orig_b - orig_t)

    wa_l, wa_t, wa_r, wa_b = get_primary_work_area()
    vx, vy, vw, _vh = get_virtual_screen_rect()
    anchor_right = vx + vw if (vx + vw) > wa_r else wa_r
    layered_ok = False
    orig_layered_attrs: Optional[Tuple[int, int, int]] = None

    if orig_ex_style & WS_EX_LAYERED:
        cr_key = wintypes.COLORREF(0)
        b_alpha = wintypes.BYTE(255)
        dw_flags = wintypes.DWORD(0)
        if user32.GetLayeredWindowAttributes(
            wh, ctypes.byref(cr_key), ctypes.byref(b_alpha), ctypes.byref(dw_flags)
        ):
            orig_layered_attrs = (int(cr_key.value), int(b_alpha.value), int(dw_flags.value))

    # Try un-occluded invisible click-through parking first
    new_ex = orig_ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT
    user32.SetWindowLongW(wh, GWL_EXSTYLE, new_ex)
    if user32.SetLayeredWindowAttributes(wh, 0, 1, LWA_ALPHA):
        layered_ok = True
        park_x = anchor_right - 36
        max_y = max(wa_t + 20, wa_b - 120)
        park_y = max(wa_t + 20, min(max_y, wa_t + 60 + (int(slot_index) * 36)))
        user32.SetWindowPos(
            wh,
            HWND_TOPMOST,
            int(park_x),
            int(park_y),
            0,
            0,
            SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        after = get_window_rect(hwnd)
        parked_ok = bool(after and after[0] >= anchor_right - 120)
    else:
        # Restore style and fall back to pure off-screen parking
        user32.SetWindowLongW(wh, GWL_EXSTYLE, orig_ex_style)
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
        orig_ex_style=orig_ex_style,
        was_topmost=was_topmost,
        layered_parked=layered_ok,
        orig_layered_attrs=orig_layered_attrs,
    )


def restore_parked_window(
    state: ParkedWindowState,
    target_x: Optional[int] = None,
    target_y: Optional[int] = None,
    bring_to_front: bool = True,
) -> bool:
    """Bring a parked window safely back onto Master's visible desktop with original opacity & Z-order."""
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

    if state.layered_parked:
        try:
            if state.orig_layered_attrs is not None:
                cr_key, b_alpha, dw_flags = state.orig_layered_attrs
                user32.SetLayeredWindowAttributes(wh, cr_key, b_alpha, dw_flags)
            elif not (state.orig_ex_style & WS_EX_LAYERED):
                user32.SetLayeredWindowAttributes(wh, 0, 255, LWA_ALPHA)
        except Exception:
            pass
        user32.SetWindowLongW(wh, GWL_EXSTYLE, int(state.orig_ex_style))

    flags = SWP_NOSIZE | SWP_SHOWWINDOW | SWP_FRAMECHANGED
    if not bring_to_front:
        flags |= SWP_NOACTIVATE

    z_insert = HWND_TOPMOST if state.was_topmost else HWND_NOTOPMOST
    if not state.layered_parked:
        flags |= SWP_NOZORDER
        z_insert = None

    user32.SetWindowPos(wh, z_insert, int(rx), int(ry), 0, 0, flags)
    if should_max:
        user32.ShowWindow(wh, SW_SHOWMAXIMIZED)
    if bring_to_front:
        try:
            user32.SetForegroundWindow(wh)
        except Exception:
            pass
    return True


def _is_frame_flat_or_empty(data) -> bool:
    """Return True if a BGRX raw frame buffer is empty or nearly solid black across all RGB channels."""
    if not data:
        return True
    mv = memoryview(data).cast("B")
    nbytes = len(mv)
    if nbytes < 64:
        return True
    total_pixels = nbytes // 4
    step_bytes = max(4, (total_pixels // 1024) * 4)
    first_b, first_g, first_r = mv[0], mv[1], mv[2]
    all_same_dark = (first_b < 16 and first_g < 16 and first_r < 16)
    non_dark = 0
    for i in range(0, nbytes - 3, step_bytes):
        b, g, r = mv[i], mv[i + 1], mv[i + 2]
        if all_same_dark and (b != first_b or g != first_g or r != first_r):
            all_same_dark = False
        if b > 6 or g > 6 or r > 6:
            non_dark += 1
            if non_dark >= 4:
                return False
    return True if (all_same_dark or non_dark < 4) else False


@dataclass
class _CaptureCacheEntry:
    hwnd: int
    w: int
    h: int
    hdc_mem: int
    hbmp: int
    old_obj: int
    buf: ctypes.Array
    bmi: BITMAPINFO


_capture_cache_lock = threading.Lock()
_capture_cache: Dict[int, _CaptureCacheEntry] = {}


def _dispose_capture_entry(entry: _CaptureCacheEntry) -> None:
    try:
        if entry.old_obj and entry.hdc_mem:
            gdi32.SelectObject(wintypes.HDC(entry.hdc_mem), wintypes.HGDIOBJ(entry.old_obj))
        if entry.hbmp:
            gdi32.DeleteObject(wintypes.HGDIOBJ(entry.hbmp))
        if entry.hdc_mem:
            gdi32.DeleteDC(wintypes.HDC(entry.hdc_mem))
    except Exception:
        pass


def release_capture_cache(hwnd: int) -> None:
    """Release cached GDI resources for a specific window handle."""
    with _capture_cache_lock:
        entry = _capture_cache.pop(int(hwnd), None)
    if entry is not None:
        _dispose_capture_entry(entry)


def clear_capture_cache() -> None:
    """Release all cached GDI capture resources."""
    with _capture_cache_lock:
        entries = list(_capture_cache.values())
        _capture_cache.clear()
    for entry in entries:
        _dispose_capture_entry(entry)


def _get_capture_entry(hwnd: int, hdc_win, w: int, h: int) -> Optional[_CaptureCacheEntry]:
    h_int = int(hwnd)
    with _capture_cache_lock:
        entry = _capture_cache.get(h_int)
        if entry is not None and entry.w == w and entry.h == h:
            return entry
        if entry is not None:
            _capture_cache.pop(h_int, None)
            _dispose_capture_entry(entry)

    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    if not hdc_mem:
        return None
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    if not hbmp:
        gdi32.DeleteDC(hdc_mem)
        return None
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0  # BI_RGB

    entry = _CaptureCacheEntry(
        hwnd=h_int,
        w=w,
        h=h,
        hdc_mem=int(hdc_mem),
        hbmp=int(hbmp),
        old_obj=int(old_obj or 0),
        buf=ctypes.create_string_buffer(w * h * 4),
        bmi=bmi,
    )
    with _capture_cache_lock:
        prev = _capture_cache.get(h_int)
        _capture_cache[h_int] = entry
    if prev is not None:
        _dispose_capture_entry(prev)
    return entry


def capture_window_jpeg(
    hwnd: int,
    last_checksum: int = 0,
    max_dim: int = 1920,
    quality: int = 80,
) -> Tuple[Optional[Tuple[int, int, bytes]], int]:
    """Capture a live window frame as JPEG bytes using cached GDI resources.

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

    try:
        entry = _get_capture_entry(int(hwnd), hdc_win, w, h)
        if entry is None:
            return None, last_checksum
        hdc_mem = wintypes.HDC(entry.hdc_mem)
        hbmp = wintypes.HBITMAP(entry.hbmp)
        buf = entry.buf
        bmi = entry.bmi

        def _read_dib_ok() -> bool:
            return gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS) > 0

        # Primary: PrintWindow(PW_RENDERFULLCONTENT) works for both GDI and DirectComposition (Chromium/Electron)
        has_frame = False
        if user32.PrintWindow(wh, hdc_mem, PW_RENDERFULLCONTENT):
            has_frame = _read_dib_ok()

        is_empty = (not has_frame) or _is_frame_flat_or_empty(buf)
        saved_bytes: Optional[bytes] = None
        if is_empty:
            if has_frame:
                saved_bytes = buf.raw
            # Fallback 1: legacy PrintWindow(0) for classic Win32 windows
            if user32.PrintWindow(wh, hdc_mem, 0) and _read_dib_ok():
                if not _is_frame_flat_or_empty(buf):
                    has_frame = True
                    is_empty = False
                    saved_bytes = None
                elif saved_bytes is None:
                    saved_bytes = buf.raw
                    has_frame = True

        if is_empty:
            # Fallback 2: BitBlt from window DC only if it produces a non-empty frame
            # (never overwrite a valid dark PrintWindow frame with a black WS_EX_NOREDIRECTIONBITMAP read)
            if gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_win, 0, 0, SRCCOPY | CAPTUREBLT) and _read_dib_ok():
                if not _is_frame_flat_or_empty(buf):
                    has_frame = True
                    is_empty = False
                    saved_bytes = None
                elif saved_bytes is None:
                    saved_bytes = buf.raw
                    has_frame = True

        if not has_frame:
            return None, last_checksum

        pixel_src = saved_bytes if saved_bytes is not None else buf

        # Zero-copy C-level checksum directly on ctypes buffer to skip identical idle frames fast
        checksum = zlib.adler32(pixel_src) ^ (w << 16) ^ h
        if checksum == last_checksum and last_checksum != 0:
            return None, last_checksum

        img = Image.frombuffer("RGB", (w, h), pixel_src, "raw", "BGRX", 0, 1)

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
        img.save(out, format="JPEG", quality=int(quality), optimize=False, subsampling=2)
        return (out_w, out_h, out.getvalue()), checksum
    except Exception:
        return None, last_checksum
    finally:
        user32.ReleaseDC(wh, hdc_win)
