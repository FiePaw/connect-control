"""Persistent JSON configuration for connect-control."""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_DISCOVERY_PORT = 54545
DEFAULT_TCP_PORT = 54546
DEFAULT_UDP_PORT = 54547

MIN_SCROLL_SENSITIVITY = 0.2
MAX_SCROLL_SENSITIVITY = 4.0

MIN_CAST_FPS = 5
MAX_CAST_FPS = 30
MIN_CAST_QUALITY = 40
MAX_CAST_QUALITY = 95
MIN_CLIPBOARD_FILE_MB = 1
MAX_CLIPBOARD_FILE_MB = 500

AUDIO_MODE_OFF = "off"
AUDIO_MODE_EXTENDED = "extended_windows"
AUDIO_MODE_ALL = "all"
VALID_AUDIO_MODES = (AUDIO_MODE_OFF, AUDIO_MODE_EXTENDED, AUDIO_MODE_ALL)


def clamp_scroll_sensitivity(value: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 1.0
    return round(max(MIN_SCROLL_SENSITIVITY, min(MAX_SCROLL_SENSITIVITY, v)), 2)


def clamp_cast_fps(value: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 30
    return max(MIN_CAST_FPS, min(MAX_CAST_FPS, v))


def clamp_cast_quality(value: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 80
    return max(MIN_CAST_QUALITY, min(MAX_CAST_QUALITY, v))


def normalize_audio_mode(value: str) -> str:
    val = str(value or AUDIO_MODE_OFF).strip().lower()
    if val in VALID_AUDIO_MODES:
        return val
    return AUDIO_MODE_OFF


def clamp_audio_volume(value: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 100
    return max(0, min(100, v))


def clamp_clipboard_max_file_mb(value: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 50
    return max(MIN_CLIPBOARD_FILE_MB, min(MAX_CLIPBOARD_FILE_MB, v))


def _generate_pin() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _default_device_id() -> str:
    # Stable machine-derived ID using MAC node + hostname
    host = socket.gethostname()
    node = uuid.getnode()
    return f"{host}-{node:012x}"


@dataclass
class AppConfig:
    device_id: str = field(default_factory=_default_device_id)
    device_name: str = field(default_factory=socket.gethostname)
    mode: str = "master"  # "master" or "client"
    pin: str = field(default_factory=_generate_pin)
    discovery_port: int = DEFAULT_DISCOVERY_PORT
    tcp_port: int = DEFAULT_TCP_PORT
    udp_port: int = DEFAULT_UDP_PORT
    manual_host: str = ""
    auto_connect: bool = True
    clipboard_text: bool = True
    clipboard_images: bool = True
    clipboard_files: bool = True
    clipboard_max_mb: int = 10
    clipboard_max_file_mb: int = 50
    scroll_sensitivity: float = 1.0
    scroll_reverse: bool = False
    game_cursor_lock_guard: bool = True
    window_cast_enabled: bool = True
    window_cast_allow_control: bool = True
    window_cast_fps: int = 30
    window_cast_quality: int = 80
    audio_mode: str = AUDIO_MODE_OFF  # "off", "extended_windows", "all"
    client_audio_enabled: bool = True
    client_audio_volume: int = 100
    # Maps device_id -> {"x": int, "y": int} offset on global virtual canvas
    layouts: Dict[str, Dict[str, int]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        target = path if path is not None else DEFAULT_CONFIG_PATH
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
                filtered = {k: v for k, v in raw.items() if k in valid_keys}
                cfg = cls(**filtered)
                if not cfg.pin or len(str(cfg.pin)) < 4:
                    cfg.pin = _generate_pin()
                cfg.clipboard_files = bool(cfg.clipboard_files)
                cfg.clipboard_max_file_mb = clamp_clipboard_max_file_mb(cfg.clipboard_max_file_mb)
                cfg.scroll_sensitivity = clamp_scroll_sensitivity(cfg.scroll_sensitivity)
                cfg.scroll_reverse = bool(cfg.scroll_reverse)
                cfg.game_cursor_lock_guard = bool(cfg.game_cursor_lock_guard)
                cfg.window_cast_enabled = bool(cfg.window_cast_enabled)
                cfg.window_cast_allow_control = bool(cfg.window_cast_allow_control)
                cfg.window_cast_fps = clamp_cast_fps(cfg.window_cast_fps)
                cfg.window_cast_quality = clamp_cast_quality(cfg.window_cast_quality)
                cfg.audio_mode = normalize_audio_mode(cfg.audio_mode)
                cfg.client_audio_enabled = bool(cfg.client_audio_enabled)
                cfg.client_audio_volume = clamp_audio_volume(cfg.client_audio_volume)
                return cfg
            except Exception:
                pass
        cfg = cls()
        cfg.save(target)
        return cfg

    def save(self, path: Path | None = None) -> None:
        target = path if path is not None else DEFAULT_CONFIG_PATH
        try:
            self.clipboard_files = bool(self.clipboard_files)
            self.clipboard_max_file_mb = clamp_clipboard_max_file_mb(self.clipboard_max_file_mb)
            self.scroll_sensitivity = clamp_scroll_sensitivity(self.scroll_sensitivity)
            self.scroll_reverse = bool(self.scroll_reverse)
            self.game_cursor_lock_guard = bool(self.game_cursor_lock_guard)
            self.window_cast_enabled = bool(self.window_cast_enabled)
            self.window_cast_allow_control = bool(self.window_cast_allow_control)
            self.window_cast_fps = clamp_cast_fps(self.window_cast_fps)
            self.window_cast_quality = clamp_cast_quality(self.window_cast_quality)
            self.audio_mode = normalize_audio_mode(self.audio_mode)
            self.client_audio_enabled = bool(self.client_audio_enabled)
            self.client_audio_volume = clamp_audio_volume(self.client_audio_volume)
            tmp = target.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
            os.replace(tmp, target)
        except Exception:
            pass

    def regenerate_pin(self) -> str:
        self.pin = _generate_pin()
        self.save()
        return self.pin

    def set_layout(self, device_id: str, x: int, y: int) -> None:
        self.layouts[device_id] = {"x": int(x), "y": int(y)}
        self.save()

    def get_layout(self, device_id: str) -> tuple[int, int] | None:
        entry = self.layouts.get(device_id)
        if entry and "x" in entry and "y" in entry:
            return int(entry["x"]), int(entry["y"])
        return None
