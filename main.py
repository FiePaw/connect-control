"""Entry point for connect-control (Windows LAN Mouse, Keyboard, Clipboard, Extended Windows & Audio sharing)."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import sys

# MUST enable Per-Monitor DPI Awareness V2 BEFORE creating any Tk windows or querying monitors
from win32.display import enable_dpi_awareness

enable_dpi_awareness()

from core.config import AppConfig
from ui.main_window import ConnectControlApp

_MUTEX_NAME = "Local\\ConnectControlSingleInstanceMutex"
_ERROR_ALREADY_EXISTS = 183
_SW_RESTORE = 9


def _acquire_single_instance_mutex() -> int | None:
    """Create a per-user named mutex. Returns handle if primary instance, or None if already running."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if not handle:
        return 0  # Allow startup if OS refused mutex creation
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def _focus_existing_window() -> None:
    """Bring the already-running Connect Control window to the foreground if found."""
    try:
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL

        hwnd = user32.FindWindowW(None, "Connect Control — Multi-Monitor LAN Input & Clipboard")
        if hwnd:
            user32.ShowWindow(hwnd, _SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Connect Control — Windows Multi-Monitor LAN Input, Extended Windows & Audio"
    )
    parser.add_argument("--mode", choices=("master", "client"), help="Override startup mode")
    parser.add_argument("--pin", type=str, help="Override 6-digit pairing PIN")
    parser.add_argument("--host", type=str, help="Manual Master IP (Client mode)")
    parser.add_argument("--autostart", action="store_true", help="Automatically start Master/Client on launch")
    parser.add_argument(
        "--allow-multiple",
        action="store_true",
        help="Allow launching multiple Connect Control instances on the same PC",
    )
    return parser.parse_args(argv)


def main() -> int:
    if sys.platform != "win32":
        print("connect-control is built specifically for Windows (Win32 API).")
        return 1

    args = parse_args(sys.argv[1:])

    mutex_handle = None
    if not args.allow_multiple:
        mutex_handle = _acquire_single_instance_mutex()
        if mutex_handle is None:
            _focus_existing_window()
            return 0

    config = AppConfig.load()

    changed = False
    if args.mode:
        config.mode = args.mode
        changed = True
    if args.pin:
        config.pin = args.pin.strip()
        changed = True
    if args.host is not None:
        config.manual_host = args.host.strip()
        changed = True
    if changed:
        config.save()

    try:
        app = ConnectControlApp(config=config, autostart=args.autostart)
        app.run()
    finally:
        if mutex_handle:
            try:
                kernel32 = ctypes.windll.kernel32
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                kernel32.CloseHandle(wintypes.HANDLE(mutex_handle))
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
