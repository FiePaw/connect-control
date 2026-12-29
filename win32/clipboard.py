"""Event-driven Windows Shared Clipboard (CF_UNICODETEXT + CF_DIB images + CF_HDROP files) with anti-loop hashing."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import io
import os
from pathlib import Path
import shutil
import struct
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

try:
    from PIL import Image
    HAS_PIL = True
except Exception:
    HAS_PIL = False

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15

GMEM_MOVEABLE = 0x0002
GMEM_ZEROINIT = 0x0040
WM_CLIPBOARDUPDATE = 0x031D
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
HWND_MESSAGE = wintypes.HWND(-3)

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class DROPFILES(ctypes.Structure):
    _fields_ = [
        ("pFiles", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("fNC", wintypes.BOOL),
        ("fWide", wintypes.BOOL),
    ]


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

shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
shell32.DragQueryFileW.restype = wintypes.UINT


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


FILE_CLIP_STAGING_ROOT = Path(tempfile.gettempdir()) / "connect_control_clip"
_STALE_STAGING_SECONDS = 2 * 60 * 60  # 2 hours
_MAX_STAGED_TRANSFERS = 5


def build_hdrop_bytes(paths: Sequence[str]) -> bytes:
    """Build raw Windows CF_HDROP payload (DROPFILES header + double-null UTF-16LE paths)."""
    clean = [str(Path(p).resolve()) for p in paths if p]
    if not clean:
        return b""
    hdr = DROPFILES(pFiles=ctypes.sizeof(DROPFILES), pt=wintypes.POINT(0, 0), fNC=False, fWide=True)
    file_list = ("\x00".join(clean) + "\x00\x00").encode("utf-16-le")
    return bytes(hdr) + file_list


def parse_hdrop_paths(hdrop_handle: int) -> List[str]:
    """Read file/folder paths from a Windows CF_HDROP clipboard handle."""
    if not hdrop_handle:
        return []
    count = int(shell32.DragQueryFileW(wintypes.HANDLE(hdrop_handle), 0xFFFFFFFF, None, 0))
    paths: List[str] = []
    for i in range(count):
        length = int(shell32.DragQueryFileW(wintypes.HANDLE(hdrop_handle), i, None, 0))
        if length <= 0:
            continue
        buf = ctypes.create_unicode_buffer(length + 1)
        if shell32.DragQueryFileW(wintypes.HANDLE(hdrop_handle), i, buf, length + 1) > 0:
            if buf.value:
                paths.append(buf.value)
    return paths


def sanitize_rel_path(rel: str) -> Optional[str]:
    """Normalize a relative archive/clipboard path and reject traversal/absolute paths."""
    raw = str(rel or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/"):
        return None
    if len(raw) >= 2 and raw[1] == ":":
        return None
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    # Reject trailing/embedded Windows-reserved control characters
    if any(ord(ch) < 32 or ch in '<>:"|?*' for part in parts for ch in part):
        return None
    return "/".join(parts)


def collect_clipboard_files(
    paths: Sequence[str], max_bytes: int
) -> Optional[Tuple[List[dict], List[Tuple[str, Path]], int, str]]:
    """Expand copied files/folders into a safe transfer manifest.

    Returns (entries, file_sources, total_size, digest) or None if empty or exceeds max_bytes.
    entries: [{"rel": str, "size": int, "is_dir": bool}, ...]
    file_sources: [(rel, absolute_path), ...] in exact streaming order.
    """
    entries: List[dict] = []
    sources: List[Tuple[str, Path]] = []
    total_size = 0
    hasher = hashlib.sha256()

    seen_names: set[str] = set()
    for raw in sorted(set(str(p) for p in paths if p)):
        p = Path(raw)
        if not p.exists():
            continue
        top_name = sanitize_rel_path(p.name)
        if not top_name or top_name.lower() in seen_names:
            continue
        seen_names.add(top_name.lower())

        if p.is_dir():
            entries.append({"rel": top_name, "size": 0, "is_dir": True})
            hasher.update(f"D:{top_name}\n".encode("utf-8"))
            for child in sorted(p.rglob("*")):
                rel_sub = child.relative_to(p).as_posix()
                rel = sanitize_rel_path(f"{top_name}/{rel_sub}")
                if not rel:
                    continue
                if child.is_dir():
                    entries.append({"rel": rel, "size": 0, "is_dir": True})
                    hasher.update(f"D:{rel}\n".encode("utf-8"))
                elif child.is_file():
                    try:
                        st = child.stat()
                        size = int(st.st_size)
                    except OSError:
                        continue
                    total_size += size
                    if total_size > max_bytes:
                        return None
                    entries.append({"rel": rel, "size": size, "is_dir": False})
                    sources.append((rel, child))
                    hasher.update(f"F:{rel}:{size}:{int(st.st_mtime_ns)}\n".encode("utf-8"))
        elif p.is_file():
            try:
                st = p.stat()
                size = int(st.st_size)
            except OSError:
                continue
            total_size += size
            if total_size > max_bytes:
                return None
            entries.append({"rel": top_name, "size": size, "is_dir": False})
            sources.append((top_name, p))
            hasher.update(f"F:{top_name}:{size}:{int(st.st_mtime_ns)}\n".encode("utf-8"))

    if not entries:
        return None
    return entries, sources, total_size, hasher.hexdigest()


def cleanup_old_staged_transfers(root: Path = FILE_CLIP_STAGING_ROOT) -> None:
    """Prune expired or excess clipboard file staging folders in %TEMP%."""
    if not root.exists():
        return
    try:
        now = time.time()
        dirs = [d for d in root.iterdir() if d.is_dir()]
        dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        for idx, d in enumerate(dirs):
            try:
                age = now - d.stat().st_mtime
                if idx >= _MAX_STAGED_TRANSFERS or age > _STALE_STAGING_SECONDS:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass


class _IncomingFileTransfer:
    def __init__(self, transfer_id: str, base_dir: Path, entries: List[dict], total_size: int, digest: str) -> None:
        self.transfer_id = transfer_id
        self.base_dir = base_dir
        self.digest = digest
        self.total_size = total_size
        self.bytes_received = 0
        self.top_levels: List[str] = []
        self._files: List[Tuple[Path, int]] = []
        self._file_idx = 0
        self._file_written = 0
        self._fh = None
        self.failed = False

        base_resolved = base_dir.resolve()
        seen_top: set[str] = set()
        for item in entries:
            rel = sanitize_rel_path(str(item.get("rel", "")))
            if not rel:
                self.failed = True
                break
            dest = (base_dir / rel).resolve()
            try:
                dest.relative_to(base_resolved)
            except ValueError:
                self.failed = True
                break
            top = rel.split("/", 1)[0]
            if top not in seen_top:
                seen_top.add(top)
                self.top_levels.append(str((base_dir / top).resolve()))

            if item.get("is_dir"):
                dest.mkdir(parents=True, exist_ok=True)
            else:
                size = max(0, int(item.get("size", 0)))
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._files.append((dest, size))
                if size == 0:
                    dest.touch()

        if not self.failed:
            self._advance_file()

    def _close_handle(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None

    def _advance_file(self) -> None:
        self._close_handle()
        while self._file_idx < len(self._files):
            path, size = self._files[self._file_idx]
            if size == 0:
                self._file_idx += 1
                self._file_written = 0
                continue
            self._fh = open(path, "wb")
            self._file_written = 0
            return

    def write_chunk(self, data: bytes) -> bool:
        if self.failed or not data:
            return not self.failed
        if self.bytes_received + len(data) > self.total_size:
            self.abort()
            return False
        pos = 0
        end = len(data)
        try:
            while pos < end and self._file_idx < len(self._files):
                if self._fh is None:
                    self._advance_file()
                    if self._fh is None:
                        break
                _, target_size = self._files[self._file_idx]
                remaining = target_size - self._file_written
                take = min(remaining, end - pos)
                self._fh.write(data[pos : pos + take])
                pos += take
                self._file_written += take
                self.bytes_received += take
                if self._file_written >= target_size:
                    self._file_idx += 1
                    self._advance_file()
            return True
        except Exception:
            self.abort()
            return False

    def finalize(self) -> Optional[Tuple[List[str], str]]:
        self._close_handle()
        if self.failed or self.bytes_received != self.total_size:
            self.abort()
            return None
        return self.top_levels, self.digest

    def abort(self) -> None:
        self.failed = True
        self._close_handle()
        shutil.rmtree(self.base_dir, ignore_errors=True)


class ClipboardFileReceiver:
    """Reassembles chunked encrypted clipboard files safely into %TEMP% staging folders."""

    def __init__(self, max_bytes: int = 50 * 1024 * 1024, staging_root: Path = FILE_CLIP_STAGING_ROOT) -> None:
        self.max_bytes = max_bytes
        self._staging_root = staging_root
        self._lock = threading.Lock()
        self._active: Dict[str, _IncomingFileTransfer] = {}

    def handle_meta(self, meta: dict) -> bool:
        tid = str(meta.get("transfer_id", "")).strip()
        if len(tid) != 16 or not all(ch in "0123456789abcdefABCDEF" for ch in tid):
            return False
        total_size = int(meta.get("total_size", -1))
        if total_size < 0 or total_size > self.max_bytes:
            return False
        entries = meta.get("entries")
        if not isinstance(entries, list) or not entries:
            return False
        digest = str(meta.get("digest", ""))

        cleanup_old_staged_transfers(self._staging_root)
        base_dir = self._staging_root / tid
        if base_dir.exists():
            shutil.rmtree(base_dir, ignore_errors=True)
        base_dir.mkdir(parents=True, exist_ok=True)

        xfer = _IncomingFileTransfer(tid, base_dir, entries, total_size, digest)
        if xfer.failed:
            xfer.abort()
            return False
        with self._lock:
            old = self._active.pop(tid, None)
            if old is not None:
                old.abort()
            self._active[tid] = xfer
        return True

    def handle_chunk(self, transfer_id: str, data: bytes) -> bool:
        with self._lock:
            xfer = self._active.get(transfer_id)
        if xfer is None:
            return False
        ok = xfer.write_chunk(data)
        if not ok:
            with self._lock:
                self._active.pop(transfer_id, None)
        return ok

    def handle_done(self, transfer_id: str) -> Optional[Tuple[List[str], str]]:
        with self._lock:
            xfer = self._active.pop(transfer_id, None)
        if xfer is None:
            return None
        return xfer.finalize()

    def clear(self) -> None:
        with self._lock:
            active = list(self._active.values())
            self._active.clear()
        for xfer in active:
            xfer.abort()


class ClipboardSync:
    """Monitors the Windows clipboard via WM_CLIPBOARDUPDATE and applies remote clipboard updates."""

    def __init__(
        self,
        on_local_text: Callable[[str, str], None],
        on_local_image: Callable[[bytes, str], None],
        on_local_files: Optional[Callable[[List[str], str], None]] = None,
        enable_text: bool = True,
        enable_images: bool = True,
        enable_files: bool = True,
        max_bytes: int = 10 * 1024 * 1024,
        max_file_bytes: int = 50 * 1024 * 1024,
    ) -> None:
        self._on_local_text = on_local_text
        self._on_local_image = on_local_image
        self._on_local_files = on_local_files
        self.enable_text = enable_text
        self.enable_images = enable_images
        self.enable_files = enable_files
        self.max_bytes = max_bytes
        self.max_file_bytes = max_file_bytes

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

    def apply_remote_files(self, paths: Sequence[str], content_hash: str | None = None) -> bool:
        """Write remote file/folder paths to the local Windows clipboard as CF_HDROP."""
        if not self.enable_files or not paths:
            return False
        payload = build_hdrop_bytes(paths)
        if not payload:
            return False
        digest = content_hash or sha256_hex(payload)
        with self._lock:
            if digest == self._last_hash:
                return False
            self._last_hash = digest
            self._suppress_until = time.monotonic() + 1.0

        if not _open_clipboard_retry():
            return False
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(payload))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, payload, len(payload))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_HDROP, hmem):
                kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            user32.CloseClipboard()

    def _read_clipboard_and_notify(self) -> None:
        if time.monotonic() < self._suppress_until:
            return
        if not self.enable_text and not self.enable_images and not self.enable_files:
            return
        if not _open_clipboard_retry():
            return
        files_val: Optional[List[str]] = None
        text_val: Optional[str] = None
        dib_val: Optional[bytes] = None
        try:
            if self.enable_files and self._on_local_files and user32.IsClipboardFormatAvailable(CF_HDROP):
                handle = user32.GetClipboardData(CF_HDROP)
                if handle:
                    parsed = parse_hdrop_paths(handle)
                    if parsed:
                        files_val = parsed
            elif self.enable_text and user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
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

        if files_val is not None and self._on_local_files:
            manifest = collect_clipboard_files(files_val, max_bytes=self.max_file_bytes)
            if manifest is not None:
                _entries, _sources, _total, digest = manifest
                with self._lock:
                    if digest == self._last_hash:
                        return
                    self._last_hash = digest
                self._on_local_files(files_val, digest)
        elif text_val is not None:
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
