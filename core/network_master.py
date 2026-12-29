"""Master Engine: LAN discovery broadcaster, encrypted TCP/UDP server, input hook controller, clipboard relay, interactive Extended Windows, and WASAPI Audio streaming."""

from __future__ import annotations

import atexit
import json
import os
import queue
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from cryptography.exceptions import InvalidTag

from core.config import (
    AppConfig,
    clamp_cast_fps,
    clamp_cast_quality,
    clamp_clipboard_max_file_mb,
    clamp_scroll_sensitivity,
    normalize_audio_mode,
)
from core.protocol import (
    CLIPBOARD_FILE_CHUNK_BYTES,
    DISCOVERY_MAGIC,
    FRAME_FMT_JPEG,
    MSG_CLIPBOARD_FILE_CHUNK,
    MSG_CLIPBOARD_FILE_DONE,
    MSG_CLIPBOARD_FILE_META,
    MSG_CLIPBOARD_IMAGE,
    MSG_CLIPBOARD_TEXT,
    MSG_FOCUS_CHANGE,
    MSG_HELLO,
    MSG_HELLO_ACK,
    MSG_KEY_EVENT,
    MSG_MOUSE_EVENT,
    MSG_PING,
    MSG_PONG,
    MSG_TOPOLOGY_UPDATE,
    MSG_WINDOW_DRAG,
    MSG_WINDOW_FRAME,
    MSG_WINDOW_INPUT,
    MSG_WINDOW_MODE,
    MSG_WINDOW_MOVE,
    MSG_WINDOW_START,
    MSG_WINDOW_STOP,
    PacketCipher,
    get_local_ip,
    pack_file_chunk,
    pack_window_frame,
    pin_fingerprint,
    recv_tcp_packet,
    unpack_file_chunk,
)
from core.topology import TopologyManager
from win32.audio import AUDIO_CHANNELS, AUDIO_SAMPLE_RATE, MasterAudioStreamer
from win32.clipboard import (
    ClipboardFileReceiver,
    ClipboardSync,
    collect_clipboard_files,
    sha256_hex,
)
from win32.display import DisplayWatcher, MonitorInfo, get_monitors, get_virtual_screen_rect
from win32.input_hook import MasterInputHook, is_d3d_fullscreen_active
from win32.window_cast import (
    HAS_PIL as WINDOW_CAST_HAS_PIL,
    ParkedWindowState,
    cancel_window_drag,
    capture_window_jpeg,
    clear_capture_cache,
    get_foreground_castable_window,
    get_window_at_point,
    get_window_pid,
    get_window_rect,
    inject_window_input,
    is_window_alive,
    is_window_in_movesize,
    is_window_valid_for_cast,
    park_window_offscreen,
    release_capture_cache,
    restore_parked_window,
)


@dataclass
class ClientSession:
    device_id: str
    name: str
    ip: str
    udp_port: int
    sock: socket.socket
    send_queue: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=512))
    udp_seq: int = 0
    audio_seq: int = 0
    last_pong: float = field(default_factory=time.monotonic)
    last_ping_sent: float = 0.0
    latency_ms: float = 0.0
    alive: bool = True
    replaced: bool = False

    def enqueue(self, frame: bytes) -> None:
        if not self.alive:
            return
        try:
            self.send_queue.put_nowait(frame)
        except queue.Full:
            pass

    def enqueue_media(self, frame: bytes, max_backlog: int = 2) -> bool:
        """Enqueue a live window frame only if the TCP send queue has low backlog (keeps latency & input lag tight)."""
        if not self.alive or self.send_queue.qsize() > max_backlog:
            return False
        try:
            self.send_queue.put_nowait(frame)
            return True
        except queue.Full:
            return False


@dataclass
class ActiveWindowCast:
    wid: int
    hwnd: int
    pid: int
    title: str
    target_device_id: str
    parked: ParkedWindowState
    width: int
    height: int
    last_checksum: int = 0
    grab_dx: int = 180
    grab_dy: int = 18
    last_input_hwnd: Optional[int] = None


class MasterController:
    """Runs the Master node: broadcasts presence, accepts Clients, routes input/clipboard/extended windows/audio."""

    def __init__(
        self,
        config: AppConfig,
        on_log: Callable[[str], None],
        on_state_changed: Callable[[], None],
        on_cursor_update: Optional[Callable[[str, int, int], None]] = None,
        own_hwnd: Optional[int] = None,
    ) -> None:
        self.config = config
        self._on_log = on_log
        self._on_state_changed = on_state_changed
        self._on_cursor_update = on_cursor_update
        self._own_hwnd: Optional[int] = int(own_hwnd) if own_hwnd else None

        self._cipher = PacketCipher(config.pin)
        self.local_ip = get_local_ip()
        monitors = get_monitors()
        self.topology = TopologyManager(
            master_id=config.device_id,
            master_name=config.device_name,
            master_monitors=monitors,
            master_ip=self.local_ip,
        )

        self._sessions_lock = threading.RLock()
        self._sessions: Dict[str, ClientSession] = {}

        # Active focus state
        self._active_device_id: str = config.device_id
        self._remote_x: int = 0
        self._remote_y: int = 0

        # Fractional scroll accumulators so fine touchpad deltas stay accurate at any sensitivity
        self._scroll_lock = threading.Lock()
        self._scroll_rem_v: float = 0.0
        self._scroll_rem_h: float = 0.0

        # Option-A Extended Window Casting state
        self._cast_lock = threading.RLock()
        self._cast_windows: Dict[int, ActiveWindowCast] = {}
        self._next_wid: int = 1
        self._cast_wakeup = threading.Event()
        self._cast_boost_until: float = 0.0
        # Local drag candidate captured on WM_LBUTTONDOWN: (hwnd, orig_rect, down_x, down_y)
        self._drag_candidate: Optional[Tuple[int, Tuple[int, int, int, int], int, int]] = None
        # Active window being carried from Master -> Client while physical LMB is still held
        self._carrying_cast_wid: Optional[int] = None
        self._carrying_grab_dx: int = 180
        self._carrying_grab_dy: int = 18
        self._last_window_move_ts: float = 0.0
        # Active viewer window being dragged on Client (sent via MSG_WINDOW_DRAG) for drag-back recall
        self._client_dragging_wid: Optional[int] = None

        self._running = False
        self._tcp_server: Optional[socket.socket] = None
        self._udp_sender: Optional[socket.socket] = None
        self._threads: List[threading.Thread] = []

        self._last_local_cursor_ui_ts: float = 0.0
        self._hook = MasterInputHook(
            on_local_move=self._handle_local_move,
            on_remote_move=self._handle_remote_move,
            on_remote_mouse_event=self._handle_remote_mouse_event,
            on_remote_key_event=self._handle_remote_key_event,
            on_failsafe=self._handle_failsafe,
            on_local_lbutton_down=self._handle_local_lbutton_down,
            on_local_lbutton_up=self._handle_local_lbutton_up,
            on_hotkey_cast_window=self._handle_hotkey_cast_window,
            on_hotkey_recall_windows=self._handle_hotkey_recall_windows,
            on_hotkey_toggle_lock=self._handle_hotkey_toggle_lock,
            game_cursor_lock_guard=config.game_cursor_lock_guard,
        )
        self._display_watcher = DisplayWatcher(self._handle_local_display_change)
        self._clipboard = ClipboardSync(
            on_local_text=self._handle_local_clipboard_text,
            on_local_image=self._handle_local_clipboard_image,
            on_local_files=self._handle_local_clipboard_files,
            enable_text=config.clipboard_text,
            enable_images=config.clipboard_images,
            enable_files=config.clipboard_files,
            max_bytes=config.clipboard_max_mb * 1024 * 1024,
            max_file_bytes=clamp_clipboard_max_file_mb(config.clipboard_max_file_mb) * 1024 * 1024,
        )
        self._file_receiver = ClipboardFileReceiver(
            max_bytes=clamp_clipboard_max_file_mb(config.clipboard_max_file_mb) * 1024 * 1024,
        )
        self._audio = MasterAudioStreamer(
            on_audio_chunk=self._handle_audio_chunk,
            on_log=self._log,
        )
        atexit.register(self._atexit_restore_windows)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def active_device_id(self) -> str:
        return self._active_device_id

    def set_own_hwnd(self, hwnd: Optional[int]) -> None:
        self._own_hwnd = int(hwnd) if hwnd else None

    def _excluded_hwnds(self) -> Tuple[int, ...]:
        vals = []
        if self._own_hwnd:
            vals.append(self._own_hwnd)
        if self._hook.shield_hwnd:
            vals.append(int(self._hook.shield_hwnd))
        with self._cast_lock:
            for c in self._cast_windows.values():
                vals.append(c.hwnd)
        return tuple(vals)

    def update_clipboard_settings(self, text: bool, images: bool, files: Optional[bool] = None) -> None:
        self.config.clipboard_text = text
        self.config.clipboard_images = images
        self._clipboard.enable_text = text
        self._clipboard.enable_images = images
        if files is not None:
            self.config.clipboard_files = bool(files)
            self._clipboard.enable_files = bool(files)
        self.config.save()

    def update_window_cast_settings(
        self, enabled: bool, allow_control: Optional[bool] = None
    ) -> None:
        self.config.window_cast_enabled = bool(enabled)
        if allow_control is not None:
            self.config.window_cast_allow_control = bool(allow_control)
        self.config.save()

        if not self.config.window_cast_enabled:
            self.recall_all_windows(reason="Window casting disabled")
        elif allow_control is not None:
            frame = self._cipher.encrypt_tcp_json(
                MSG_WINDOW_MODE,
                {"allow_control": bool(self.config.window_cast_allow_control)},
            )
            with self._sessions_lock:
                for sess in self._sessions.values():
                    if sess.alive:
                        sess.enqueue(frame)

    def update_audio_mode(self, mode: str) -> None:
        clean = normalize_audio_mode(mode)
        self.config.audio_mode = clean
        self.config.save()
        self._audio.set_mode(clean)
        self._sync_audio_targets()
        self._on_state_changed()

    def get_audio_status(self) -> str:
        return self._audio.get_status_summary()

    def update_game_cursor_lock_guard(self, enabled: bool) -> None:
        self.config.game_cursor_lock_guard = bool(enabled)
        self._hook.set_game_cursor_lock_guard(bool(enabled))
        self.config.save()
        self._on_state_changed()

    def toggle_manual_lock_master(self) -> bool:
        locked = self._hook.toggle_manual_lock_master()
        if locked and self._active_device_id != self.config.device_id:
            self.force_return_to_master("Manual Lock-to-Master enabled")
        self._on_state_changed()
        return locked

    def get_cursor_lock_status(self) -> Tuple[bool, str]:
        return self._hook.is_cursor_locked(fresh=False)

    def _sync_virtual_rect(self) -> None:
        vx, vy, vw, vh = get_virtual_screen_rect()
        self._hook.set_virtual_rect(vx, vy, vx + vw, vy + vh)

    def _sync_audio_targets(self) -> None:
        with self._sessions_lock:
            alive_ids = {cid for cid, s in self._sessions.items() if s.alive}
        client_pids: Dict[str, Set[int]] = {}
        with self._cast_lock:
            for cast in self._cast_windows.values():
                if cast.target_device_id in alive_ids and cast.pid > 0:
                    client_pids.setdefault(cast.target_device_id, set()).add(cast.pid)
        self._audio.set_targets(bool(alive_ids), client_pids)

    def update_pin(self, pin: str) -> None:
        """Apply a new Pairing PIN live without restarting Master."""
        clean = pin.strip()
        if len(clean) < 4:
            return
        self.config.pin = clean
        self._cipher = PacketCipher(clean)
        # Disconnect any sessions authenticated with the previous PIN
        with self._sessions_lock:
            old_sessions = list(self._sessions.values())
        for sess in old_sessions:
            self._close_session(sess, notify=False)
        if old_sessions:
            self._on_state_changed()

    def update_scroll_settings(self, sensitivity: float, reverse: bool, persist: bool = True) -> None:
        """Apply touchpad/mouse scroll sensitivity and reverse direction live without restarting."""
        clamped = clamp_scroll_sensitivity(sensitivity)
        with self._scroll_lock:
            self.config.scroll_sensitivity = clamped
            self.config.scroll_reverse = bool(reverse)
            self._scroll_rem_v = 0.0
            self._scroll_rem_h = 0.0
        if persist:
            self.config.save()

    def _reset_scroll_remainders(self) -> None:
        with self._scroll_lock:
            self._scroll_rem_v = 0.0
            self._scroll_rem_h = 0.0

    def transform_scroll_delta(self, delta: int, horiz: bool = False) -> int:
        """Scale and optionally invert wheel delta while preserving fractional remainder."""
        if delta == 0:
            return 0
        with self._scroll_lock:
            sens = clamp_scroll_sensitivity(self.config.scroll_sensitivity)
            signed = -int(delta) if self.config.scroll_reverse else int(delta)
            scaled = signed * sens
            rem = self._scroll_rem_h if horiz else self._scroll_rem_v
            # Reset remainder on scroll direction reversal for instant response
            if (rem > 0 and scaled < 0) or (rem < 0 and scaled > 0):
                rem = 0.0
            total = scaled + rem
            out = int(total)  # truncates toward zero
            new_rem = total - out
            if horiz:
                self._scroll_rem_h = new_rem
            else:
                self._scroll_rem_v = new_rem
            return out

    def refresh_local_displays(self) -> List[MonitorInfo]:
        monitors = get_monitors()
        self.local_ip = get_local_ip()
        self.topology.update_master_monitors(monitors, name=self.config.device_name, ip=self.local_ip)
        self._sync_virtual_rect()
        self._on_state_changed()
        return monitors

    def start(self) -> None:
        if self._running:
            return
        self._cipher = PacketCipher(self.config.pin)
        self.local_ip = get_local_ip()
        self.refresh_local_displays()
        self._reset_scroll_remainders()

        self._tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp_server.bind(("0.0.0.0", self.config.tcp_port))
        self._tcp_server.listen(16)
        self._tcp_server.settimeout(0.5)

        self._udp_sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        self._running = True
        self._active_device_id = self.config.device_id
        self._cast_wakeup.clear()

        self._hook.start()
        self._display_watcher.start()
        self._clipboard.start()
        self._audio.start(self.config.audio_mode)
        self._sync_audio_targets()

        for target, name in (
            (self._accept_loop, "MasterTCPAccept"),
            (self._discovery_broadcast_loop, "MasterDiscovery"),
            (self._heartbeat_loop, "MasterHeartbeat"),
            (self._window_cast_loop, "MasterWindowCast"),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

        self._log(
            f"Master started on {self.local_ip}:{self.config.tcp_port} "
            f"({len(self.topology.get_device(self.config.device_id).monitors)} display(s), PIN active)"
        )
        self._on_state_changed()

    def stop(self) -> None:
        if not self._running:
            return
        self.recall_all_windows(reason="Master stopped")
        self._running = False
        self._cast_wakeup.set()
        self._audio.stop()
        self.force_return_to_master(reason="Master stopped")

        self._hook.stop()
        self._display_watcher.stop()
        self._clipboard.stop()
        self._file_receiver.clear()
        clear_capture_cache()

        if self._tcp_server:
            try:
                self._tcp_server.close()
            except Exception:
                pass
            self._tcp_server = None

        if self._udp_sender:
            try:
                self._udp_sender.close()
            except Exception:
                pass
            self._udp_sender = None

        with self._sessions_lock:
            for sess in list(self._sessions.values()):
                self._close_session(sess, notify=False)
            self._sessions.clear()

        self._threads.clear()
        self._log("Master stopped.")
        self._on_state_changed()

    def _atexit_restore_windows(self) -> None:
        """Safety net: guarantee parked windows are always restored if the process exits unexpectedly."""
        with self._cast_lock:
            items = list(self._cast_windows.values())
            self._cast_windows.clear()
        for item in items:
            try:
                restore_parked_window(item.parked, bring_to_front=False)
            except Exception:
                pass

    def force_return_to_master(self, reason: str = "") -> None:
        """Immediately return cursor & keyboard control to Master and release remote keys."""
        self._reset_scroll_remainders()
        self._carrying_cast_wid = None
        self._client_dragging_wid = None
        prev_id = self._active_device_id
        if prev_id != self.config.device_id:
            self._send_focus_change(prev_id, active=False)
            self._active_device_id = self.config.device_id
            master = self.topology.get_device(self.config.device_id)
            cx, cy = master.primary_center() if master else (960, 540)
            self._hook.exit_remote_mode(cx, cy)
            if reason:
                self._log(f"Control returned to Master ({reason})")
            if self._on_cursor_update:
                self._on_cursor_update(self.config.device_id, cx, cy)
            self._on_state_changed()

    def jump_to_device(self, device_id: str) -> None:
        """Manually switch focus to Master or a connected Client from UI."""
        if not self._running:
            return
        if device_id == self.config.device_id:
            self.force_return_to_master("Manual switch")
            return
        dev = self.topology.get_device(device_id)
        if not dev:
            return
        cx, cy = dev.primary_center()
        self._switch_to_remote(device_id, cx, cy)

    # ---------------- Extended Window Casting (Option A: Interactive or View-Only on Client) ----------------

    def get_cast_windows_snapshot(self) -> List[dict]:
        """Thread-safe list of currently extended windows for Master GUI rendering."""
        out: List[dict] = []
        with self._cast_lock:
            casts = list(self._cast_windows.values())
        for item in casts:
            dev = self.topology.get_device(item.target_device_id)
            target_name = dev.name if dev else item.target_device_id
            out.append(
                {
                    "wid": item.wid,
                    "hwnd": item.hwnd,
                    "pid": item.pid,
                    "title": item.title,
                    "target_device_id": item.target_device_id,
                    "target_name": target_name,
                    "parked_offscreen": item.parked.parked_offscreen,
                }
            )
        return out

    def _first_connected_client_id(self) -> Optional[str]:
        with self._sessions_lock:
            for dev_id, sess in self._sessions.items():
                if sess.alive:
                    return dev_id
        return None

    def _handle_local_lbutton_down(self, x: int, y: int) -> None:
        if not self.config.window_cast_enabled or not self._running:
            self._drag_candidate = None
            return
        hwnd = get_window_at_point(x, y, exclude_hwnds=self._excluded_hwnds())
        if hwnd:
            rect = get_window_rect(hwnd)
            if rect:
                self._drag_candidate = (hwnd, rect, int(x), int(y))
                return
        self._drag_candidate = None

    def _handle_local_lbutton_up(self, _x: int, _y: int) -> None:
        self._drag_candidate = None

    def _detect_dragged_window_fast(self, cur_x: int, cur_y: int) -> Optional[Tuple[int, int, int]]:
        """Fast check whether the user is actively dragging a castable window on Master.

        Returns (hwnd, grab_dx, grab_dy) or None.
        """
        if not self.config.window_cast_enabled or not WINDOW_CAST_HAS_PIL:
            return None
        excluded = self._excluded_hwnds()

        cand = self._drag_candidate
        if cand is not None:
            hwnd, orig_rect, down_x, down_y = cand
            if is_window_valid_for_cast(hwnd, exclude_hwnds=excluded):
                now_rect = get_window_rect(hwnd)
                if now_rect:
                    ol, ot, or_, ob = orig_rect
                    nl, nt, nr, nb = now_rect
                    same_size = abs((nr - nl) - (or_ - ol)) <= 4 and abs((nb - nt) - (ob - ot)) <= 4
                    moved = (abs(nl - ol) >= 4 or abs(nt - ot) >= 4) and same_size
                    if moved or is_window_in_movesize(hwnd):
                        w = max(200, nr - nl)
                        grab_dx = max(40, min(w - 40, down_x - ol))
                        grab_dy = max(12, min(48, down_y - ot))
                        return hwnd, grab_dx, grab_dy

        # Fallback: fast flick before _handle_local_lbutton_down finished resolving
        fg = get_foreground_castable_window(exclude_hwnds=excluded)
        if fg and is_window_in_movesize(fg):
            rect = get_window_rect(fg)
            if rect:
                w = max(200, rect[2] - rect[0])
                grab_dx = max(40, min(w - 40, cur_x - rect[0]))
                grab_dy = max(12, min(48, cur_y - rect[1]))
                return fg, grab_dx, grab_dy

        return None

    def _begin_drag_cast_async(
        self,
        hwnd: int,
        target_id: str,
        entry_x: int,
        entry_y: int,
        grab_dx: int,
        grab_dy: int,
    ) -> None:
        """Cancel Master's native modal drag, park the window off-screen, and open Client's live viewer."""
        cancel_window_drag(hwnd)
        # Brief pause lets DefWindowProc finish WM_EXITSIZEMOVE before we reposition off-screen
        time.sleep(0.025)
        cast = self.cast_window_to_client(
            hwnd=hwnd,
            target_device_id=target_id,
            client_x=int(entry_x) - int(grab_dx),
            client_y=int(entry_y) - int(grab_dy),
            dragging=True,
            grab_dx=grab_dx,
            grab_dy=grab_dy,
        )
        if cast is not None and self._hook.is_lmb_down and self._active_device_id == target_id:
            self._carrying_cast_wid = cast.wid
            self._carrying_grab_dx = grab_dx
            self._carrying_grab_dy = grab_dy

    def _handle_hotkey_cast_window(self) -> None:
        if not self._running or not self.config.window_cast_enabled:
            return
        self.cast_active_window_to_client()

    def _handle_hotkey_recall_windows(self) -> None:
        if not self._running:
            return
        self.recall_all_windows(reason="Hotkey Ctrl+Alt+Shift+W")

    def _handle_hotkey_toggle_lock(self) -> None:
        if not self._running:
            return
        locked = self.toggle_manual_lock_master()
        self._log(
            "Manual Lock-to-Master ON (cursor locked to Master)"
            if locked
            else "Manual Lock-to-Master OFF (edge switching resumed)"
        )

    def cast_active_window_to_client(self, target_device_id: Optional[str] = None) -> Optional[ActiveWindowCast]:
        """Extend Master's active foreground window to a connected Client (Option A)."""
        if not self._running:
            return None
        if not WINDOW_CAST_HAS_PIL:
            self._log("Cannot extend window: Pillow is not installed.")
            return None

        target_id = target_device_id or self._first_connected_client_id()
        if not target_id:
            self._log("No connected Client available to receive extended window.")
            return None

        hwnd = get_foreground_castable_window(exclude_hwnds=self._excluded_hwnds())
        if not hwnd:
            self._log("Select an application window first (Connect Control / Desktop cannot be extended).")
            return None

        dev = self.topology.get_device(target_id)
        cx, cy = dev.primary_center() if dev else (960, 540)
        rect = get_window_rect(hwnd)
        w = (rect[2] - rect[0]) if rect else 1000
        h = (rect[3] - rect[1]) if rect else 700
        return self.cast_window_to_client(
            hwnd=hwnd,
            target_device_id=target_id,
            client_x=cx - (w // 2),
            client_y=cy - (h // 2),
            dragging=False,
        )

    def cast_window_to_client(
        self,
        hwnd: int,
        target_device_id: str,
        client_x: Optional[int] = None,
        client_y: Optional[int] = None,
        dragging: bool = False,
        grab_dx: int = 180,
        grab_dy: int = 18,
    ) -> Optional[ActiveWindowCast]:
        """Park hwnd off-screen on Master (Option A) and stream it live to target_device_id."""
        if not WINDOW_CAST_HAS_PIL or not is_window_alive(hwnd):
            return None

        with self._sessions_lock:
            sess = self._sessions.get(target_device_id)
        if not sess or not sess.alive:
            return None

        with self._cast_lock:
            for existing in self._cast_windows.values():
                if existing.hwnd == int(hwnd):
                    return existing
            slot_idx = len(self._cast_windows)

        pid = get_window_pid(hwnd)
        parked = park_window_offscreen(hwnd, slot_index=slot_idx)
        if parked is None:
            return None

        # Capture first frame immediately so the Client viewer opens populated right away
        quality = clamp_cast_quality(self.config.window_cast_quality)
        frame_res, checksum = capture_window_jpeg(hwnd, last_checksum=0, quality=quality)
        width = frame_res[0] if frame_res else parked.orig_width
        height = frame_res[1] if frame_res else parked.orig_height

        # Clamp initial viewer coordinates within Client's monitor bounds
        dev = self.topology.get_device(target_device_id)
        if client_x is None or client_y is None:
            cx, cy = dev.primary_center() if dev else (960, 540)
            vx = cx - (width // 2)
            vy = cy - (height // 2)
        else:
            vx, vy = int(client_x), int(client_y)
        if dev and dev.monitors:
            min_x, min_y, max_x, max_y = dev.local_bounds
            vx = max(min_x - 80, min(max_x - 160, vx))
            vy = max(min_y, min(max_y - 80, vy))

        with self._cast_lock:
            wid = self._next_wid
            self._next_wid += 1
            cast = ActiveWindowCast(
                wid=wid,
                hwnd=int(hwnd),
                pid=pid,
                title=parked.title,
                target_device_id=target_device_id,
                parked=parked,
                width=width,
                height=height,
                last_checksum=checksum,
                grab_dx=int(grab_dx),
                grab_dy=int(grab_dy),
            )
            self._cast_windows[wid] = cast

        start_frame = self._cipher.encrypt_tcp_json(
            MSG_WINDOW_START,
            {
                "wid": wid,
                "title": cast.title,
                "width": width,
                "height": height,
                "x": int(vx),
                "y": int(vy),
                "dragging": bool(dragging),
                "allow_control": bool(self.config.window_cast_allow_control),
            },
        )
        sess.enqueue(start_frame)

        if frame_res is not None:
            fw, fh, jpeg_bytes = frame_res
            payload = pack_window_frame(wid, fw, fh, FRAME_FMT_JPEG, jpeg_bytes)
            sess.enqueue(self._cipher.encrypt_tcp_frame(MSG_WINDOW_FRAME, payload))

        self._cast_wakeup.set()
        self._sync_audio_targets()
        mode_note = "parked off Master" if parked.parked_offscreen else "mirrored (elevated window)"
        ctrl_note = "interactive" if self.config.window_cast_allow_control else "view-only"
        self._log(f"Extended '{cast.title}' -> {sess.name} ({width}x{height}, {ctrl_note}, {mode_note})")
        self._on_state_changed()
        return cast

    def recall_window(
        self,
        wid: int,
        reason: str = "",
        notify_client: bool = True,
        target_x: Optional[int] = None,
        target_y: Optional[int] = None,
    ) -> bool:
        """Stop streaming wid, close Client viewer, and restore the real window onto Master."""
        with self._cast_lock:
            cast = self._cast_windows.pop(int(wid), None)
            if self._carrying_cast_wid == int(wid):
                self._carrying_cast_wid = None
            if self._client_dragging_wid == int(wid):
                self._client_dragging_wid = None
        if cast is None:
            return False

        self._sync_audio_targets()
        release_capture_cache(cast.hwnd)

        if notify_client:
            with self._sessions_lock:
                sess = self._sessions.get(cast.target_device_id)
            if sess and sess.alive:
                sess.enqueue(
                    self._cipher.encrypt_tcp_json(
                        MSG_WINDOW_STOP,
                        {"wid": cast.wid, "reason": reason or "Recalled to Master"},
                    )
                )

        restored = restore_parked_window(
            cast.parked,
            target_x=target_x,
            target_y=target_y,
            bring_to_front=True,
        )
        suffix = f" ({reason})" if reason else ""
        if restored:
            self._log(f"Returned '{cast.title}' to Master{suffix}")
        else:
            self._log(f"Stopped extending '{cast.title}'{suffix}")
        self._on_state_changed()
        return True

    def recall_all_windows(self, reason: str = "", target_device_id: Optional[str] = None) -> int:
        """Recall all extended windows (or only those targeting a specific Client)."""
        with self._cast_lock:
            wids = [
                wid
                for wid, c in self._cast_windows.items()
                if target_device_id is None or c.target_device_id == target_device_id
            ]
        count = 0
        for wid in wids:
            if self.recall_window(wid, reason=reason, notify_client=(target_device_id is None)):
                count += 1
        return count

    def _window_cast_loop(self) -> None:
        """Background live capture & streaming loop for all active extended windows."""
        while self._running:
            with self._cast_lock:
                casts = list(self._cast_windows.values())
            if not casts:
                self._cast_wakeup.clear()
                self._cast_wakeup.wait(timeout=0.5)
                continue

            fps = clamp_cast_fps(self.config.window_cast_fps)
            quality = clamp_cast_quality(self.config.window_cast_quality)
            interval = 1.0 / float(fps)
            t0 = time.monotonic()

            dead_wids: List[Tuple[int, str]] = []
            for item in casts:
                if not self._running:
                    break
                if not is_window_alive(item.hwnd):
                    dead_wids.append((item.wid, "Window closed on Master"))
                    continue
                with self._sessions_lock:
                    sess = self._sessions.get(item.target_device_id)
                if not sess or not sess.alive:
                    dead_wids.append((item.wid, "Client disconnected"))
                    continue
                # Backpressure guard: keep queue tight so Wi-Fi jitter never builds stale frame lag
                if sess.send_queue.qsize() > 2:
                    continue

                frame_res, checksum = capture_window_jpeg(
                    item.hwnd,
                    last_checksum=item.last_checksum,
                    quality=quality,
                )
                if frame_res is not None:
                    fw, fh, jpeg_bytes = frame_res
                    payload = pack_window_frame(item.wid, fw, fh, FRAME_FMT_JPEG, jpeg_bytes)
                    if sess.enqueue_media(self._cipher.encrypt_tcp_frame(MSG_WINDOW_FRAME, payload)):
                        item.last_checksum = checksum
                        item.width = fw
                        item.height = fh

            for wid, reason in dead_wids:
                self.recall_window(wid, reason=reason, notify_client=(reason != "Client disconnected"))

            elapsed = time.monotonic() - t0
            target_interval = 0.016 if time.monotonic() < self._cast_boost_until else interval
            sleep_for = max(0.002, min(interval, target_interval) - elapsed)
            self._cast_wakeup.clear()
            self._cast_wakeup.wait(timeout=sleep_for)

    # ---------------- Audio Output Streaming (UDP AES-256-GCM) ----------------

    def _handle_audio_chunk(self, target_device_id: Optional[str], pcm: bytes) -> None:
        if not self._running or not self._udp_sender or not pcm:
            return
        with self._sessions_lock:
            if target_device_id is None:
                targets = [s for s in self._sessions.values() if s.alive]
            else:
                sess = self._sessions.get(target_device_id)
                targets = [sess] if (sess and sess.alive) else []

        for sess in targets:
            self._send_udp_audio(sess, pcm)

    def _send_udp_audio(self, sess: ClientSession, pcm: bytes) -> None:
        if not self._udp_sender or not sess.alive:
            return
        sess.audio_seq += 1
        pkt = self._cipher.encrypt_udp_audio(sess.audio_seq, AUDIO_SAMPLE_RATE, AUDIO_CHANNELS, pcm)
        try:
            self._udp_sender.sendto(pkt, (sess.ip, sess.udp_port))
        except Exception:
            pass

    # ---------------- Discovery & Networking ----------------

    def _discovery_broadcast_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            while self._running:
                try:
                    master_dev = self.topology.get_device(self.config.device_id)
                    mon_count = len(master_dev.monitors) if master_dev else 1
                    payload = json.dumps(
                        {
                            "magic": DISCOVERY_MAGIC,
                            "role": "master",
                            "device_id": self.config.device_id,
                            "name": self.config.device_name,
                            "ip": self.local_ip,
                            "tcp_port": self.config.tcp_port,
                            "udp_port": self.config.udp_port,
                            "monitor_count": mon_count,
                            "pin_hash": pin_fingerprint(self.config.pin),
                        }
                    ).encode("utf-8")
                    sock.sendto(payload, ("255.255.255.255", self.config.discovery_port))
                except Exception:
                    pass
                time.sleep(1.8)
        finally:
            sock.close()

    def _accept_loop(self) -> None:
        while self._running and self._tcp_server:
            try:
                conn, addr = self._tcp_server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(
                target=self._handle_client_connection,
                args=(conn, addr[0]),
                name=f"Client-{addr[0]}",
                daemon=True,
            ).start()

    def _handle_client_connection(self, conn: socket.socket, ip: str) -> None:
        conn.settimeout(5.0)
        session: Optional[ClientSession] = None
        try:
            msg_type, payload = recv_tcp_packet(conn, self._cipher)
            if msg_type != MSG_HELLO:
                raise ValueError("Expected MSG_HELLO")
            hello = json.loads(payload.decode("utf-8"))
            device_id = str(hello["device_id"])
            name = str(hello.get("name", ip))
            udp_port = int(hello.get("udp_port", self.config.udp_port))
            monitors = [MonitorInfo.from_dict(m) for m in hello.get("monitors", [])]
            if not monitors:
                monitors = [MonitorInfo(0, "DISPLAY1", 0, 0, 1920, 1080, 1920, 1080, True)]

            # Reject self-connection with identical ID unless testing with different ID
            if device_id == self.config.device_id:
                device_id = f"{device_id}@{ip}"

            # Send HELLO_ACK
            ack = self._cipher.encrypt_tcp_json(
                MSG_HELLO_ACK,
                {
                    "ok": True,
                    "master_id": self.config.device_id,
                    "master_name": self.config.device_name,
                },
            )
            conn.sendall(ack)
            conn.settimeout(None)

            session = ClientSession(
                device_id=device_id,
                name=name,
                ip=ip,
                udp_port=udp_port,
                sock=conn,
            )

            replaced_prev = False
            with self._sessions_lock:
                old = self._sessions.get(device_id)
                if old:
                    old.replaced = True
                    replaced_prev = True
                    self._close_session(old, notify=False)
                self._sessions[device_id] = session

            saved_layout = self.config.get_layout(device_id)
            self.topology.upsert_client(device_id, name, monitors, ip, saved_layout=saved_layout)
            self._sync_audio_targets()
            if replaced_prev:
                self._log(
                    f"Client reconnected (replaced duplicate session): {name} ({ip}) — "
                    f"ensure only one ConnectControl runs on that PC"
                )
            else:
                self._log(f"Client connected: {name} ({ip}) — {len(monitors)} display(s) detected")
            self._on_state_changed()

            # Start dedicated TCP writer thread for this client
            threading.Thread(
                target=self._session_writer_loop,
                args=(session,),
                name=f"Writer-{name}",
                daemon=True,
            ).start()

            # Reader loop
            while self._running and session.alive:
                mtype, body = recv_tcp_packet(conn, self._cipher)
                self._handle_client_message(session, mtype, body)

        except Exception as exc:
            if session is None:
                if isinstance(exc, InvalidTag):
                    reason = "PIN mismatch (AES-256-GCM auth failed)"
                else:
                    reason = str(exc) or type(exc).__name__
                self._log(f"Rejected/failed client {ip}: {reason}")
            elif not session.replaced:
                self._log(f"Client disconnected: {session.name} ({ip})")
        finally:
            if session is not None:
                self._close_session(session, notify=(not session.replaced))
            else:
                try:
                    conn.close()
                except Exception:
                    pass

    def _session_writer_loop(self, session: ClientSession) -> None:
        while self._running and session.alive:
            try:
                frame = session.send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if frame is None:
                break
            try:
                session.sock.sendall(frame)
            except Exception:
                session.alive = False
                break

    def _close_session(self, session: ClientSession, notify: bool = True) -> None:
        if not session.alive:
            return
        session.alive = False
        try:
            session.send_queue.put_nowait(None)
        except Exception:
            pass
        try:
            session.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            session.sock.close()
        except Exception:
            pass

        is_current = False
        with self._sessions_lock:
            if self._sessions.get(session.device_id) is session:
                del self._sessions[session.device_id]
                is_current = True

        # If replaced by a newer session from the same device_id, leave the new session's topology intact
        if session.replaced and not is_current:
            return

        # Restore any Master windows that were extended to this disconnected Client
        self.recall_all_windows(reason=f"{session.name} disconnected", target_device_id=session.device_id)
        self._sync_audio_targets()

        if not session.replaced:
            self.topology.remove_client(session.device_id)

            if self._active_device_id == session.device_id:
                self.force_return_to_master(f"{session.name} disconnected")

        if notify:
            self._on_state_changed()

    def _handle_client_message(self, session: ClientSession, mtype: int, body: bytes) -> None:
        if mtype == MSG_PONG:
            now = time.monotonic()
            session.last_pong = now
            if session.last_ping_sent > 0:
                rtt = (now - session.last_ping_sent) * 1000.0
                session.latency_ms = round(rtt, 1)
                dev = self.topology.get_device(session.device_id)
                if dev:
                    dev.latency_ms = session.latency_ms
        elif mtype == MSG_TOPOLOGY_UPDATE:
            data = json.loads(body.decode("utf-8"))
            monitors = [MonitorInfo.from_dict(m) for m in data.get("monitors", [])]
            if monitors:
                self.topology.upsert_client(session.device_id, session.name, monitors, session.ip)
                self._log(f"{session.name} updated displays: {len(monitors)} monitor(s)")
                self._on_state_changed()
        elif mtype == MSG_WINDOW_STOP:
            data = json.loads(body.decode("utf-8"))
            wid = int(data.get("wid", 0))
            reason = str(data.get("reason", f"Closed on {session.name}"))
            if wid:
                self.recall_window(wid, reason=reason, notify_client=False)
        elif mtype == MSG_WINDOW_DRAG:
            data = json.loads(body.decode("utf-8"))
            wid = int(data.get("wid", 0))
            dragging = bool(data.get("dragging", False))
            if dragging and wid:
                self._client_dragging_wid = wid
            elif not dragging and self._client_dragging_wid == wid:
                self._client_dragging_wid = None
        elif mtype == MSG_WINDOW_INPUT:
            if not self.config.window_cast_allow_control:
                return
            ev = json.loads(body.decode("utf-8"))
            wid = int(ev.get("wid", 0))
            with self._cast_lock:
                cast = self._cast_windows.get(wid)
            if cast is None or cast.target_device_id != session.device_id:
                return
            cast.last_input_hwnd = inject_window_input(cast.hwnd, ev, cast.last_input_hwnd)
            # Burst-poll briefly after interactive input so clicks/scrolls/typing feel immediate
            if ev.get("kind") != "move":
                self._cast_boost_until = time.monotonic() + 0.35
                self._cast_wakeup.set()
        elif mtype == MSG_CLIPBOARD_TEXT:
            if self.config.clipboard_text:
                text = body.decode("utf-8", errors="replace")
                digest = sha256_hex(body)
                if self._clipboard.apply_remote_text(text, digest):
                    self._log(f"Clipboard text synced from {session.name} ({len(text)} chars)")
                # Relay to other clients
                self._broadcast_clipboard(MSG_CLIPBOARD_TEXT, body, exclude_id=session.device_id)
        elif mtype == MSG_CLIPBOARD_IMAGE:
            if self.config.clipboard_images:
                digest = sha256_hex(body)
                if self._clipboard.apply_remote_image(body, digest):
                    self._log(f"Clipboard image synced from {session.name} ({len(body) // 1024} KB)")
                self._broadcast_clipboard(MSG_CLIPBOARD_IMAGE, body, exclude_id=session.device_id)
        elif mtype == MSG_CLIPBOARD_FILE_META:
            if self.config.clipboard_files:
                meta = json.loads(body.decode("utf-8"))
                self._file_receiver.handle_meta(meta)
        elif mtype == MSG_CLIPBOARD_FILE_CHUNK:
            if self.config.clipboard_files:
                tid, chunk = unpack_file_chunk(body)
                self._file_receiver.handle_chunk(tid, chunk)
        elif mtype == MSG_CLIPBOARD_FILE_DONE:
            if self.config.clipboard_files:
                data = json.loads(body.decode("utf-8"))
                tid = str(data.get("transfer_id", ""))
                res = self._file_receiver.handle_done(tid)
                if res is not None:
                    top_paths, digest = res
                    if self._clipboard.apply_remote_files(top_paths, digest):
                        self._log(f"Clipboard files received from {session.name} ({len(top_paths)} item(s))")
                    self._start_file_broadcast(top_paths, exclude_id=session.device_id, digest_override=digest)

    def _heartbeat_loop(self) -> None:
        while self._running:
            time.sleep(1.0)
            if self.config.game_cursor_lock_guard:
                try:
                    self._hook.set_d3d_fullscreen(is_d3d_fullscreen_active())
                except Exception:
                    pass
            now = time.monotonic()
            ping_frame = self._cipher.encrypt_tcp_json(MSG_PING, {"t": int(now * 1000)})
            dead: List[ClientSession] = []
            with self._sessions_lock:
                for sess in list(self._sessions.values()):
                    if now - sess.last_pong > 3.5:
                        dead.append(sess)
                        continue
                    sess.last_ping_sent = now
                    sess.enqueue(ping_frame)

            for sess in dead:
                self._log(f"Heartbeat timeout for {sess.name} ({sess.ip})")
                self._close_session(sess, notify=True)
            if self._sessions:
                self._on_state_changed()

    # ---------------- Input Hook & Cursor Routing ----------------

    def _handle_local_move(self, x: int, y: int, dx: int, dy: int) -> bool:
        """Called synchronously inside WH_MOUSE_LL when Master is LOCAL. Must be ultra-fast."""
        transition = self.topology.check_master_exit(x, y, dx, dy)
        if transition is None:
            if self._on_cursor_update:
                now = time.monotonic()
                if (now - self._last_local_cursor_ui_ts) >= 0.033:
                    self._last_local_cursor_ui_ts = now
                    self._on_cursor_update(self.config.device_id, x, y)
            return False

        # Fresh check right at the boundary prevents game mouse-lock (Minecraft/Roblox) from leaking to Client
        locked, _ = self._hook.is_cursor_locked(fresh=True)
        if locked:
            return False

        target_id, tx, ty = transition

        # Check if user is dragging a Master window across the edge into a Client!
        drag_hit = None
        if self._hook.is_lmb_down and self.config.window_cast_enabled:
            drag_hit = self._detect_dragged_window_fast(x, y)

        self._drag_candidate = None
        self._switch_to_remote(target_id, tx, ty)

        if drag_hit is not None:
            hwnd, grab_dx, grab_dy = drag_hit
            threading.Thread(
                target=self._begin_drag_cast_async,
                args=(hwnd, target_id, tx, ty, grab_dx, grab_dy),
                name="BeginDragCast",
                daemon=True,
            ).start()

        return True

    def _switch_to_remote(self, target_id: str, entry_x: int, entry_y: int) -> None:
        self._reset_scroll_remainders()
        prev_id = self._active_device_id
        if prev_id != self.config.device_id and prev_id != target_id:
            self._send_focus_change(prev_id, active=False)

        self._active_device_id = target_id
        self._remote_x = int(entry_x)
        self._remote_y = int(entry_y)

        master = self.topology.get_device(self.config.device_id)
        px, py = master.primary_center() if master else (960, 540)
        self._hook.enter_remote_mode(px, py)

        self._send_focus_change(target_id, active=True, x=entry_x, y=entry_y)
        self._send_udp_mouse(target_id, entry_x, entry_y)

        if self._on_cursor_update:
            self._on_cursor_update(target_id, entry_x, entry_y)
        self._on_state_changed()

    def _handle_remote_move(self, dx: int, dy: int) -> None:
        if self._active_device_id == self.config.device_id:
            return
        new_id, nx, ny, switched = self.topology.step_remote_cursor(
            self._active_device_id, self._remote_x, self._remote_y, dx, dy
        )
        if not switched:
            self._remote_x = nx
            self._remote_y = ny
            self._send_udp_mouse(new_id, nx, ny)
            # If user is carrying an extended window across from Master, move the Client viewer smoothly with cursor
            carry_wid = self._carrying_cast_wid
            if carry_wid is not None:
                now = time.monotonic()
                if now - self._last_window_move_ts >= 0.016:
                    self._last_window_move_ts = now
                    with self._sessions_lock:
                        sess = self._sessions.get(new_id)
                    if sess and sess.alive:
                        sess.enqueue(
                            self._cipher.encrypt_tcp_json(
                                MSG_WINDOW_MOVE,
                                {
                                    "wid": carry_wid,
                                    "x": int(nx) - self._carrying_grab_dx,
                                    "y": int(ny) - self._carrying_grab_dy,
                                },
                            )
                        )
            if self._on_cursor_update:
                self._on_cursor_update(new_id, nx, ny)
            return

        # Switched device!
        self._reset_scroll_remainders()
        prev_id = self._active_device_id
        self._send_focus_change(prev_id, active=False)

        if new_id == self.config.device_id:
            # If user dragged a viewer window back across the edge into Master, recall it right at the entry point!
            recall_wid = self._carrying_cast_wid or self._client_dragging_wid
            self._carrying_cast_wid = None
            self._client_dragging_wid = None

            self._active_device_id = self.config.device_id
            self._hook.exit_remote_mode(nx, ny)

            if recall_wid is not None:
                with self._cast_lock:
                    cast = self._cast_windows.get(recall_wid)
                w = cast.parked.orig_width if cast else 800
                self.recall_window(
                    recall_wid,
                    reason="Dragged back to Master",
                    notify_client=True,
                    target_x=int(nx) - (w // 2),
                    target_y=max(0, int(ny) - 20),
                )

            if self._on_cursor_update:
                self._on_cursor_update(self.config.device_id, nx, ny)
            self._on_state_changed()
        else:
            self._carrying_cast_wid = None
            self._client_dragging_wid = None
            self._active_device_id = new_id
            self._remote_x = nx
            self._remote_y = ny
            self._send_focus_change(new_id, active=True, x=nx, y=ny)
            self._send_udp_mouse(new_id, nx, ny)
            if self._on_cursor_update:
                self._on_cursor_update(new_id, nx, ny)
            self._on_state_changed()

    def _handle_remote_mouse_event(self, ev: dict) -> None:
        target = self._active_device_id
        if target == self.config.device_id:
            return
        # Dropping a carried Master window on Client: finalize position & swallow stray LMB-up
        if (
            self._carrying_cast_wid is not None
            and ev.get("kind") == "btn"
            and ev.get("btn") == "left"
            and not ev.get("down")
        ):
            wid = self._carrying_cast_wid
            self._carrying_cast_wid = None
            with self._sessions_lock:
                sess = self._sessions.get(target)
            if sess and sess.alive:
                sess.enqueue(
                    self._cipher.encrypt_tcp_json(
                        MSG_WINDOW_MOVE,
                        {
                            "wid": wid,
                            "x": int(self._remote_x) - self._carrying_grab_dx,
                            "y": int(self._remote_y) - self._carrying_grab_dy,
                            "final": True,
                        },
                    )
                )
            return

        payload = dict(ev)
        if payload.get("kind") == "wheel":
            adjusted = self.transform_scroll_delta(
                int(payload.get("delta", 0)),
                horiz=bool(payload.get("horiz", False)),
            )
            if adjusted == 0:
                return
            payload["delta"] = adjusted
        payload["x"] = self._remote_x
        payload["y"] = self._remote_y
        with self._sessions_lock:
            sess = self._sessions.get(target)
        if sess:
            sess.enqueue(self._cipher.encrypt_tcp_json(MSG_MOUSE_EVENT, payload))

    def _handle_remote_key_event(self, ev: dict) -> None:
        target = self._active_device_id
        if target == self.config.device_id:
            return
        with self._sessions_lock:
            sess = self._sessions.get(target)
        if sess:
            sess.enqueue(self._cipher.encrypt_tcp_json(MSG_KEY_EVENT, ev))

    def _handle_failsafe(self) -> None:
        self.force_return_to_master("Failsafe hotkey Ctrl+Alt+Esc")

    def _send_udp_mouse(self, device_id: str, x: int, y: int) -> None:
        if not self._udp_sender:
            return
        with self._sessions_lock:
            sess = self._sessions.get(device_id)
        if not sess or not sess.alive:
            return
        sess.udp_seq += 1
        pkt = self._cipher.encrypt_udp_mouse(sess.udp_seq, x, y)
        try:
            self._udp_sender.sendto(pkt, (sess.ip, sess.udp_port))
        except Exception:
            pass

    def _send_focus_change(self, device_id: str, active: bool, x: int = 0, y: int = 0) -> None:
        with self._sessions_lock:
            sess = self._sessions.get(device_id)
        if sess and sess.alive:
            frame = self._cipher.encrypt_tcp_json(
                MSG_FOCUS_CHANGE,
                {"active": active, "x": int(x), "y": int(y)},
            )
            sess.enqueue(frame)

    # ---------------- Clipboard & Displays ----------------

    def _handle_local_display_change(self, monitors: List[MonitorInfo]) -> None:
        self.topology.update_master_monitors(monitors)
        self._log(f"Master displays updated: {len(monitors)} monitor(s)")
        self._on_state_changed()

    def _handle_local_clipboard_text(self, text: str, digest: str) -> None:
        if not self._running or not self.config.clipboard_text:
            return
        raw = text.encode("utf-8")
        if self._broadcast_clipboard(MSG_CLIPBOARD_TEXT, raw):
            self._log(f"Shared clipboard text to clients ({len(text)} chars)")

    def _handle_local_clipboard_image(self, png_bytes: bytes, digest: str) -> None:
        if not self._running or not self.config.clipboard_images:
            return
        if self._broadcast_clipboard(MSG_CLIPBOARD_IMAGE, png_bytes):
            self._log(f"Shared clipboard image to clients ({len(png_bytes) // 1024} KB)")

    def _handle_local_clipboard_files(self, paths: List[str], digest: str) -> None:
        if not self._running or not self.config.clipboard_files or not paths:
            return
        self._start_file_broadcast(paths, exclude_id=None, digest_override=digest)

    def _enqueue_to_sessions_paced(self, targets: List[ClientSession], frame: bytes) -> None:
        for sess in targets:
            if not self._running or not sess.alive:
                continue
            while self._running and sess.alive and sess.send_queue.qsize() >= 32:
                time.sleep(0.005)
            sess.enqueue(frame)

    def _start_file_broadcast(
        self,
        paths: List[str],
        exclude_id: Optional[str] = None,
        digest_override: Optional[str] = None,
    ) -> None:
        with self._sessions_lock:
            targets = [s for dev_id, s in self._sessions.items() if dev_id != exclude_id and s.alive]
        if not targets:
            return
        threading.Thread(
            target=self._send_files_to_sessions,
            args=(list(paths), targets, digest_override),
            name="MasterClipFileSend",
            daemon=True,
        ).start()

    def _send_files_to_sessions(
        self,
        paths: List[str],
        targets: List[ClientSession],
        digest_override: Optional[str] = None,
    ) -> None:
        max_bytes = clamp_clipboard_max_file_mb(self.config.clipboard_max_file_mb) * 1024 * 1024
        manifest = collect_clipboard_files(paths, max_bytes=max_bytes)
        if manifest is None:
            self._log("Skipped clipboard file sync (empty or exceeds size limit).")
            return
        entries, sources, total_size, digest = manifest
        if digest_override:
            digest = digest_override
        tid = os.urandom(8).hex()
        cipher = self._cipher

        meta_frame = cipher.encrypt_tcp_json(
            MSG_CLIPBOARD_FILE_META,
            {
                "transfer_id": tid,
                "digest": digest,
                "total_size": total_size,
                "entries": entries,
            },
        )
        self._enqueue_to_sessions_paced(targets, meta_frame)

        try:
            for _rel, src_path in sources:
                if not self._running:
                    return
                with open(src_path, "rb") as fh:
                    while self._running:
                        chunk = fh.read(CLIPBOARD_FILE_CHUNK_BYTES)
                        if not chunk:
                            break
                        frame = cipher.encrypt_tcp_frame(
                            MSG_CLIPBOARD_FILE_CHUNK,
                            pack_file_chunk(tid, chunk),
                        )
                        self._enqueue_to_sessions_paced(targets, frame)
        except OSError as exc:
            self._log(f"Clipboard file read error: {exc}")
            return

        done_frame = cipher.encrypt_tcp_json(
            MSG_CLIPBOARD_FILE_DONE,
            {"transfer_id": tid, "digest": digest},
        )
        self._enqueue_to_sessions_paced(targets, done_frame)
        self._log(
            f"Shared clipboard files to {len(targets)} client(s) "
            f"({len(entries)} item(s), {max(1, total_size // 1024)} KB)"
        )

    def _broadcast_clipboard(self, msg_type: int, payload: bytes, exclude_id: Optional[str] = None) -> bool:
        frame = self._cipher.encrypt_tcp_frame(msg_type, payload)
        sent_any = False
        with self._sessions_lock:
            for dev_id, sess in self._sessions.items():
                if dev_id == exclude_id or not sess.alive:
                    continue
                sess.enqueue(frame)
                sent_any = True
        return sent_any

    def _log(self, msg: str) -> None:
        self._on_log(msg)
