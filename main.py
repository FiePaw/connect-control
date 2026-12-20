"""Entry point for connect-control (Windows LAN Mouse, Keyboard & Clipboard sharing)."""

from __future__ import annotations

import argparse
import sys

# MUST enable Per-Monitor DPI Awareness V2 BEFORE creating any Tk windows or querying monitors
from win32.display import enable_dpi_awareness

enable_dpi_awareness()

from core.config import AppConfig
from ui.main_window import ConnectControlApp


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Connect Control — Windows Multi-Monitor LAN Input & Clipboard")
    parser.add_argument("--mode", choices=("master", "client"), help="Override startup mode")
    parser.add_argument("--pin", type=str, help="Override 6-digit pairing PIN")
    parser.add_argument("--host", type=str, help="Manual Master IP (Client mode)")
    parser.add_argument("--autostart", action="store_true", help="Automatically start Master/Client on launch")
    return parser.parse_args(argv)


def main() -> int:
    if sys.platform != "win32":
        print("connect-control is built specifically for Windows (Win32 API).")
        return 1

    args = parse_args(sys.argv[1:])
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

    app = ConnectControlApp(config=config, autostart=args.autostart)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
