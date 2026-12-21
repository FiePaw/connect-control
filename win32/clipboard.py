"""Event-driven Windows Shared Clipboard (CF_UNICODETEXT + CF_DIB images) with anti-loop hashing."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import io
import struct
import threading
import time
from typing import Callable, Optional

try:
    from PIL import Image
    HAS_PIL = True
except Exception:
    HAS_PIL = False

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

CF_DIB = 8
CF_UNICODETEXT = 13

GMEM_MOVEABLE = 0x0002
WM_CLIPBOARDUPDATE = 0x031D
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
HWND_MESSAGE = wintypes.HWND(-3)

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


# Explicit Win32 signatures for 64-bit safety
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
user32.AddClipboardFormatListener.argtypes = [wintypes.HWND]
user32.AddClipboardFormatListener.restype = wintypes.BOOL
user32.RemoveClipboardFormatListener.argtypes = [wintypes.HWND]
user32.RemoveClipboardFormatListener.restype = wintypes.BOOL
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _open_clipboard_retry(retries: int = 8, delay: float = 0.025) -> bool:
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay)
    return False


def _dib_to_png_bytes(dib_bytes: bytes) -> Optional[bytes]:
    """Wrap raw Windows CF_DIB bytes in a 14-byte BITMAPFILEHEADER and encode as PNG."""
    if not HAS_PIL or len(dib_bytes) < 40:
        return None
    try:
        header_size, _w, _h, _planes, bit_count, compression, _img_size, _xppm, _yppm, clr_used = struct.unpack_from(
            "<IiiHHIIiiI", dib_bytes, 0
        )
        color_table_size = 0
        if clr_used > 0:
            color_table_size = clr_used * 4
        elif bit_count <= 8:
            color_table_size = (1 << bit_count) * 4
        elif compression == 3 and header_size == 40:  # BI_BITFIELDS
            color_table_size = 12

        pixel_offset = 14 + header_size + color_table_size
        file_size = 14 + len(dib_bytes)
        bmp_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, pixel_offset)
        img = Image.open(io.BytesIO(bmp_header + dib_bytes))
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=False)
        return out.getvalue()
    except Exception:
        return None


def _png_bytes_to_dib(png_bytes: bytes) -> Optional[bytes]:
    """Decode PNG bytes and convert to raw Windows CF_DIB bytes (BMP minus 14-byte file header)."""
    if not HAS_PIL:
        return None
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="BMP")
        bmp = buf.getvalue()
        if len(bmp) <= 14:
            return None
        return bmp[14:]
    except Exception:
        return None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ClipboardSync:
    """Monitors the Windows clipboard via WM_CLIPBOARDUPDATE and applies remote clipboard updates."""

    def __init__(
        self,
        on_local_text: Callable[[str, str], None],
        on_local_image: Callable[[bytes, str], None],
        enable_text: bool = True,
        enable_images: bool = True,
        max_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        self._on_local_text = on_local_text
        self._on_local_image = on_local_image
        self.enable_text = enable_text
        self.enable_images = enable_images
        self.max_bytes = max_bytes

        self._lock = threading.Lock()
        self._last_hash: str = ""
        self._suppress_until: float = 0.0

        self._hwnd: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._wndproc_ref = None
        self._class_name = f"ConnectControlClip_{id(self)}"

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="ClipboardSync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._hwnd:
            try:
                user32.PostMessageW(wintypes.HWND(self._hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def apply_remote_text(self, text: str, content_hash: str | None = None) -> bool:
        """Write remote text to the local Windows clipboard without re-broadcasting."""
        if not self.enable_text:
            return False
        raw_utf8 = text.encode("utf-8")
        digest = content_hash or sha256_hex(raw_utf8)
        with self._lock:
            if digest == self._last_hash:
                return False
            self._last_hash = digest
            self._suppress_until = time.monotonic() + 0.6

        utf16 = (text + "\x00").encode("utf-16-le")
        if not _open_clipboard_retry():
            return False
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(utf16))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, utf16, len(utf16))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            user32.CloseClipboard()

    def apply_remote_image(self, png_bytes: bytes, content_hash: str | None = None) -> bool:
        """Write remote PNG image to the local Windows clipboard as CF_DIB."""
        if not self.enable_images or not HAS_PIL:
            return False
        if len(png_bytes) > self.max_bytes:
            return False
        digest = content_hash or sha256_hex(png_bytes)
        with self._lock:
            if digest == self._last_hash:
                return False
            self._last_hash = digest
            self._suppress_until = time.monotonic() + 0.8

        dib = _png_bytes_to_dib(png_bytes)
        if not dib:
            return False
        if not _open_clipboard_retry():
            return False
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, dib, len(dib))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_DIB, hmem):
                kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            user32.CloseClipboard()

    def _read_clipboard_and_notify(self) -> None:
        if time.monotonic() < self._suppress_until:
            return
        if not self.enable_text and not self.enable_images:
            return
        if not _open_clipboard_retry():
            return
        text_val: Optional[str] = None
        dib_val: Optional[bytes] = None
        try:
            if self.enable_text and user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if handle:
                    ptr = kernel32.GlobalLock(handle)
                    if ptr:
                        try:
                            text_val = ctypes.wstring_at(ptr)
                        finally:
                            kernel32.GlobalUnlock(handle)
            elif self.enable_images and HAS_PIL and user32.IsClipboardFormatAvailable(CF_DIB):
                handle = user32.GetClipboardData(CF_DIB)
                if handle:
                    size = kernel32.GlobalSize(handle)
                    if 40 <= size <= self.max_bytes * 4:
                        ptr = kernel32.GlobalLock(handle)
                        if ptr:
                            try:
                                dib_val = ctypes.string_at(ptr, size)
                            finally:
                                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

        if text_val is not None:
            raw = text_val.encode("utf-8")
            if 0 < len(raw) <= self.max_bytes:
                digest = sha256_hex(raw)
                with self._lock:
                    if digest == self._last_hash:
                        return
                    self._last_hash = digest
                self._on_local_text(text_val, digest)
        elif dib_val is not None:
            png = _dib_to_png_bytes(dib_val)
            if png and len(png) <= self.max_bytes:
                digest = sha256_hex(png)
                with self._lock:
                    if digest == self._last_hash:
                        return
                    self._last_hash = digest
                self._on_local_image(png, digest)

    def _run(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_CLIPBOARDUPDATE:
                # Offload reading/encoding so message loop stays instant
                threading.Thread(target=self._read_clipboard_and_notify, daemon=True).start()
                return 0
            elif msg == WM_CLOSE:
                user32.RemoveClipboardFormatListener(hwnd)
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
        wc.lpszClassName = self._class_name

        if not user32.RegisterClassExW(ctypes.byref(wc)):
            return

        hwnd = user32.CreateWindowExW(
            0, self._class_name, "CCClipListener", 0, 0, 0, 0, 0, HWND_MESSAGE, None, hinst, None
        )
        if not hwnd:
            user32.UnregisterClassW(self._class_name, hinst)
            return

        self._hwnd = hwnd
        user32.AddClipboardFormatListener(hwnd)

        msg = wintypes.MSG()
        while not self._stop_event.is_set():
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        self._hwnd = None
        try:
            user32.UnregisterClassW(self._class_name, hinst)
        except Exception:
            pass
