"""Client Engine: LAN Master discovery, encrypted TCP/UDP receiver, input injection, clipboard sync, interactive window viewer relay, and low-latency audio playback."""

from __future__ import annotations

import json
import os
import queue
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Set

from cryptography.exceptions import InvalidTag

from core.config import AppConfig, clamp_audio_volume, clamp_clipboard_max_file_mb
from core.protocol import (
    CLIPBOARD_FILE_CHUNK_BYTES,
    DISCOVERY_MAGIC,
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
    UDP_AUDIO_MAGIC,
    UDP_MAGIC,
    get_local_ip,
    pack_file_chunk,
    pin_fingerprint,
    recv_tcp_packet,
    unpack_file_chunk,
    unpack_window_frame,
)
from win32.audio import ClientAudioPlayer
from win32.clipboard import (
    ClipboardFileReceiver,
    ClipboardSync,
    collect_clipboard_files,
    sha256_hex,
)
from win32.display import DisplayWatcher, MonitorInfo, get_monitors
from win32.input_inject import ClientInputInjector


@dataclass
class DiscoveredMaster:
    device_id: str
    name: str
    ip: str
    tcp_port: int
    monitor_count: int
    pin_match: bool
    last_seen: float
    pin_hash: str = ""


class ClientController:
    """Connects to a Master on LAN, reports local displays, injects input, relays extended windows, and plays Master audio."""

    def __init__(
        self,
        config: AppConfig,
        on_log: Callable[[str], None],
        on_state_changed: Callable[[], None],
        on_masters_updated: Callable[[List[DiscoveredMaster]], None],
        on_window_start: Optional[Callable[[dict], None]] = None,
        on_window_frame: Optional[Callable[[int, int, int, int, bytes], None]] = None,
        on_window_move: Optional[Callable[[int, int, int], None]] = None,
        on_window_stop: Optional[Callable[[int, str], None]] = None,
        on_window_mode: Optional[Callable[[bool], None]] = None,
        on_audio_packet: Optional[Callable[[bytes], None]] = None,
    ) -> None:
        self.config = config
        self._on_log = on_log
        self._on_state_changed = on_state_changed
        self._on_masters_updated = on_masters_updated
        self._on_window_start = on_window_start
        self._on_window_frame = on_window_frame
        self._on_window_move = on_window_move
        self._on_window_stop = on_window_stop
        self._on_window_mode = on_window_mode
        self._on_audio_packet = on_audio_packet

        self._cipher = PacketCipher(config.pin)
        self.local_ip = get_local_ip()
        self.monitors: List[MonitorInfo] = get_monitors()

        self._injector = ClientInputInjector()
        self._display_watcher = DisplayWatcher(self._handle_display_change)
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
        self._audio_player = ClientAudioPlayer(
            enabled=config.client_audio_enabled,
            volume=config.client_audio_volume,
        )

        self._running = False
        self._connected = False
        self._focused = False
        self._master_name = ""
        self._master_ip = ""
        self._target_host: Optional[str] = None
        self._target_port: int = config.tcp_port

        self._sock: Optional[socket.socket] = None
        self._udp_sock: Optional[socket.socket] = None
        self._udp_port: int = config.udp_port
        self._last_udp_seq: int = 0
        self._last_audio_seq: int = 0
        self._send_queue: queue.Queue = queue.Queue(maxsize=256)
        self._reconnect_event = threading.Event()

        self._active_wids_lock = threading.Lock()
        self._active_wids: Set[int] = set()

        self._discovered_lock = threading.Lock()
        self._discovered: Dict[str, DiscoveredMaster] = {}

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_focused(self) -> bool:
        return self._focused

    @property
    def master_info(self) -> str:
        if self._connected:
            return f"{self._master_name} ({self._master_ip})"
        return ""

    def update_clipboard_settings(self, text: bool, images: bool, files: Optional[bool] = None) -> None:
        self.config.clipboard_text = text
        self.config.clipboard_images = images
        self._clipboard.enable_text = text
        self._clipboard.enable_images = images
        if files is not None:
            self.config.clipboard_files = bool(files)
            self._clipboard.enable_files = bool(files)
        self.config.save()

    def update_audio_settings(self, enabled: bool, volume: int, persist: bool = True) -> None:
        vol = clamp_audio_volume(volume)
        self.config.client_audio_enabled = bool(enabled)
        self.config.client_audio_volume = vol
        self._audio_player.set_settings(bool(enabled), vol)
        if persist:
            self.config.save()

    def update_pin(self, pin: str) -> None:
        """Apply a new Pairing PIN live without stopping/restarting the Client."""
        clean = pin.strip()
        if len(clean) < 4:
            return
        self.config.pin = clean
        self._cipher = PacketCipher(clean)
        my_pin_hash = pin_fingerprint(clean)
        with self._discovered_lock:
            for item in self._discovered.values():
                if item.pin_hash:
                    item.pin_match = item.pin_hash == my_pin_hash
            self._prune_and_notify_masters()
        # Wake up retry loop and reset active socket so handshake uses the new PIN immediately
        self._reconnect_event.set()
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass

    def refresh_local_displays(self) -> List[MonitorInfo]:
        self.monitors = get_monitors()
        self.local_ip = get_local_ip()
        if self._connected:
            self._send_topology_update()
        self._on_state_changed()
        return self.monitors

    def set_target_master(self, host: str, port: Optional[int] = None) -> None:
        self._target_host = host.strip() if host else None
        self._target_port = port or self.config.tcp_port
        # Ensure latest configured PIN cipher is active before reconnecting
        self._cipher = PacketCipher(self.config.pin)
        self._reconnect_event.set()
        # Force reconnect if currently connected to a different host
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass

    def notify_window_closed(self, wid: int, reason: str = "Closed on Client") -> None:
        """Tell Master that the Client viewer for wid was closed/returned so Master restores its real window."""
        with self._active_wids_lock:
            self._active_wids.discard(int(wid))
        if self._connected:
            frame = self._cipher.encrypt_tcp_json(
                MSG_WINDOW_STOP,
                {"wid": int(wid), "reason": reason},
            )
            self._enqueue_send(frame)

    def notify_window_drag(self, wid: int, dragging: bool) -> None:
        """Tell Master when the user starts/stops dragging a Client viewer header bar (enables drag-back recall)."""
        if self._connected:
            frame = self._cipher.encrypt_tcp_json(
                MSG_WINDOW_DRAG,
                {"wid": int(wid), "dragging": bool(dragging)},
            )
            self._enqueue_send(frame)

    def send_window_input(self, wid: int, event: dict) -> None:
        """Forward interactive mouse, scroll, or keyboard input inside a Client viewer back to Master."""
        if not self._connected:
            return
        payload = dict(event)
        payload["wid"] = int(wid)
        frame = self._cipher.encrypt_tcp_json(MSG_WINDOW_INPUT, payload)
        self._enqueue_send(frame)

    def _close_all_remote_viewers(self, reason: str) -> None:
        with self._active_wids_lock:
            wids = list(self._active_wids)
            self._active_wids.clear()
        if self._on_window_stop:
            for wid in wids:
                self._on_window_stop(wid, reason)

    def start(self, manual_host: str = "") -> None:
        if self._running:
            return
        self._cipher = PacketCipher(self.config.pin)
        self.local_ip = get_local_ip()
        self.monitors = get_monitors()
        self._target_host = manual_host.strip() or (self.config.manual_host.strip() or None)
        self._target_port = self.config.tcp_port
        self._reconnect_event.clear()

        # Bind UDP receiver socket (prefer configured port, fallback to ephemeral if port busy on same PC)
        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._udp_sock.bind(("0.0.0.0", self.config.udp_port))
            self._udp_port = self.config.udp_port
        except OSError:
            self._udp_sock.bind(("0.0.0.0", 0))
            self._udp_port = self._udp_sock.getsockname()[1]
        self._udp_sock.settimeout(0.5)

        self._running = True
        self._display_watcher.start()
        self._clipboard.start()
        self._audio_player.set_settings(
            self.config.client_audio_enabled,
            self.config.client_audio_volume,
        )
        self._audio_player.start()

        threading.Thread(target=self._discovery_listen_loop, name="ClientDiscovery", daemon=True).start()
        threading.Thread(target=self._udp_mouse_loop, name="ClientUDPReceiver", daemon=True).start()
        threading.Thread(target=self._connection_loop, name="ClientTCP", daemon=True).start()

        self._log(
            f"Client started ({len(self.monitors)} display(s) detected, UDP port {self._udp_port}). "
            f"Listening for Master on LAN..."
        )
        self._on_state_changed()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._connected = False
        self._focused = False
        self._reconnect_event.set()
        self._close_all_remote_viewers("Client stopped")
        self._audio_player.stop()
        self._injector.release_all_keys()
        self._display_watcher.stop()
        self._clipboard.stop()
        self._file_receiver.clear()

        if self._sock:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

        if self._udp_sock:
            try:
                self._udp_sock.close()
            except Exception:
                pass
            self._udp_sock = None

        self._log("Client stopped.")
        self._on_state_changed()

    # ---------------- Discovery ----------------

    def _discovery_listen_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", self.config.discovery_port))
        except OSError as exc:
            self._log(f"Discovery port {self.config.discovery_port} busy ({exc}); manual IP still works.")
            sock.close()
            return
        sock.settimeout(1.0)

        try:
            while self._running:
                try:
                    data, addr = sock.recvfrom(4096)
                    msg = json.loads(data.decode("utf-8"))
                    if msg.get("magic") != DISCOVERY_MAGIC or msg.get("role") != "master":
                        continue
                    dev_id = str(msg.get("device_id", addr[0]))
                    remote_pin_hash = str(msg.get("pin_hash", ""))
                    my_pin_hash = pin_fingerprint(self.config.pin)
                    item = DiscoveredMaster(
                        device_id=dev_id,
                        name=str(msg.get("name", addr[0])),
                        ip=str(addr[0]),
                        tcp_port=int(msg.get("tcp_port", self.config.tcp_port)),
                        monitor_count=int(msg.get("monitor_count", 1)),
                        pin_match=(remote_pin_hash == my_pin_hash),
                        last_seen=time.monotonic(),
                        pin_hash=remote_pin_hash,
                    )
                    with self._discovered_lock:
                        self._discovered[dev_id] = item
                        self._prune_and_notify_masters()
                except socket.timeout:
                    with self._discovered_lock:
                        self._prune_and_notify_masters()
                except Exception:
                    continue
        finally:
            sock.close()

    def _prune_and_notify_masters(self) -> None:
        now = time.monotonic()
        stale = [k for k, v in self._discovered.items() if now - v.last_seen > 8.0]
        for k in stale:
            del self._discovered[k]
        self._on_masters_updated(list(self._discovered.values()))

    # ---------------- TCP Connection & Control ----------------

    def _resolve_target(self) -> Optional[tuple[str, int]]:
        if self._target_host:
            return (self._target_host, self._target_port)
        if self.config.auto_connect:
            with self._discovered_lock:
                # Prefer a discovered Master with matching PIN
                for m in self._discovered.values():
                    if m.pin_match:
                        return (m.ip, m.tcp_port)
        return None

    def _connection_loop(self) -> None:
        while self._running:
            self._reconnect_event.clear()
            target = self._resolve_target()
            if not target:
                self._reconnect_event.wait(timeout=0.8)
                continue

            host, port = target
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(4.0)
            cipher = self._cipher
            try:
                sock.connect((host, port))
                self._sock = sock
                self._last_udp_seq = 0
                self._last_audio_seq = 0

                # Send encrypted HELLO with full multi-monitor topology
                hello = cipher.encrypt_tcp_json(
                    MSG_HELLO,
                    {
                        "device_id": self.config.device_id,
                        "name": self.config.device_name,
                        "udp_port": self._udp_port,
                        "monitors": [m.to_dict() for m in self.monitors],
                    },
                )
                sock.sendall(hello)

                mtype, ack_raw = recv_tcp_packet(sock, cipher)
                if mtype != MSG_HELLO_ACK:
                    raise ValueError("Invalid handshake reply")
                ack = json.loads(ack_raw.decode("utf-8"))
                if not ack.get("ok"):
                    raise ValueError("Master rejected connection")

                sock.settimeout(None)
                self._connected = True
                self._master_name = str(ack.get("master_name", host))
                self._master_ip = host
                self._drain_send_queue()

                writer = threading.Thread(target=self._writer_loop, args=(sock,), name="ClientTCPWriter", daemon=True)
                writer.start()

                self._log(
                    f"Connected to Master {self._master_name} ({host}:{port}) — "
                    f"reported {len(self.monitors)} display(s)"
                )
                self._on_state_changed()

                while self._running and self._connected:
                    msg_type, body = recv_tcp_packet(sock, cipher)
                    self._handle_master_message(msg_type, body)

            except Exception as exc:
                if not self._running:
                    pass
                elif self._connected:
                    reason = str(exc) or type(exc).__name__
                    self._log(f"Disconnected from Master ({reason}). Reconnecting...")
                else:
                    if isinstance(exc, InvalidTag) or isinstance(exc, ConnectionError):
                        reason = "PIN mismatch or rejected by Master"
                    else:
                        reason = str(exc) or type(exc).__name__
                    self._log(f"Unable to connect to {host}:{port} ({reason}). Retrying...")
            finally:
                was_connected = self._connected
                self._connected = False
                self._focused = False
                self._close_all_remote_viewers("Disconnected from Master")
                self._injector.release_all_keys()
                self._enqueue_send(None)
                try:
                    sock.close()
                except Exception:
                    pass
                self._sock = None
                if was_connected:
                    self._on_state_changed()

            if self._running:
                self._reconnect_event.wait(timeout=2.0)

    def _drain_send_queue(self) -> None:
        while not self._send_queue.empty():
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                break

    def _enqueue_send(self, frame: Optional[bytes]) -> None:
        try:
            self._send_queue.put_nowait(frame)
        except queue.Full:
            pass

    def _writer_loop(self, sock: socket.socket) -> None:
        while self._running and self._connected:
            try:
                frame = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if frame is None:
                break
            try:
                sock.sendall(frame)
            except Exception:
                self._connected = False
                break

    def _handle_master_message(self, mtype: int, body: bytes) -> None:
        if mtype == MSG_MOUSE_EVENT:
            ev = json.loads(body.decode("utf-8"))
            kind = ev.get("kind")
            if kind == "btn":
                self._injector.send_mouse_button(
                    ev["btn"], bool(ev["down"]), x=ev.get("x"), y=ev.get("y")
                )
            elif kind == "wheel":
                self._injector.send_mouse_wheel(int(ev["delta"]), horizontal=bool(ev.get("horiz", False)))
        elif mtype == MSG_KEY_EVENT:
            ev = json.loads(body.decode("utf-8"))
            self._injector.send_key(
                int(ev["vk"]), int(ev["scan"]), int(ev["flags"]), bool(ev["up"])
            )
        elif mtype == MSG_FOCUS_CHANGE:
            ev = json.loads(body.decode("utf-8"))
            active = bool(ev.get("active", False))
            self._focused = active
            if active:
                self._injector.move_mouse_absolute(int(ev.get("x", 0)), int(ev.get("y", 0)))
            else:
                # Stuck-Key Guard whenever focus leaves this Client
                self._injector.release_all_keys()
            self._on_state_changed()
        elif mtype == MSG_PING:
            self._enqueue_send(self._cipher.encrypt_tcp_frame(MSG_PONG, body))
        elif mtype == MSG_WINDOW_START:
            info = json.loads(body.decode("utf-8"))
            wid = int(info["wid"])
            with self._active_wids_lock:
                self._active_wids.add(wid)
            mode_txt = "Interactive" if info.get("allow_control", True) else "View-Only"
            self._log(f"Extended Master window: '{info.get('title', 'Window')}' ({mode_txt})")
            if self._on_window_start:
                self._on_window_start(info)
        elif mtype == MSG_WINDOW_FRAME:
            wid, w, h, fmt, img_bytes = unpack_window_frame(body)
            if self._on_window_frame:
                self._on_window_frame(wid, w, h, fmt, img_bytes)
        elif mtype == MSG_WINDOW_MOVE:
            ev = json.loads(body.decode("utf-8"))
            if self._on_window_move:
                self._on_window_move(int(ev["wid"]), int(ev["x"]), int(ev["y"]))
        elif mtype == MSG_WINDOW_MODE:
            ev = json.loads(body.decode("utf-8"))
            allow_ctrl = bool(ev.get("allow_control", True))
            if self._on_window_mode:
                self._on_window_mode(allow_ctrl)
        elif mtype == MSG_WINDOW_STOP:
            ev = json.loads(body.decode("utf-8"))
            wid = int(ev.get("wid", 0))
            reason = str(ev.get("reason", "Stopped by Master"))
            with self._active_wids_lock:
                self._active_wids.discard(wid)
            if self._on_window_stop:
                self._on_window_stop(wid, reason)
        elif mtype == MSG_CLIPBOARD_TEXT:
            if self.config.clipboard_text:
                text = body.decode("utf-8", errors="replace")
                if self._clipboard.apply_remote_text(text, sha256_hex(body)):
                    self._log(f"Clipboard text received from Master ({len(text)} chars)")
        elif mtype == MSG_CLIPBOARD_IMAGE:
            if self.config.clipboard_images:
                if self._clipboard.apply_remote_image(body, sha256_hex(body)):
                    self._log(f"Clipboard image received from Master ({len(body) // 1024} KB)")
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
                        self._log(f"Clipboard files received from Master ({len(top_paths)} item(s))")

    # ---------------- UDP Mouse & Audio Receiver ----------------

    def _udp_mouse_loop(self) -> None:
        while self._running and self._udp_sock:
            try:
                data, _addr = self._udp_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                if data.startswith(UDP_MAGIC):
                    seq, x, y, _flags = self._cipher.decrypt_udp_mouse(data)
                    # Drop stale out-of-order Wi-Fi packets (handles uint32 wraparound cleanly)
                    diff = (seq - self._last_udp_seq) & 0xFFFFFFFF
                    if seq != 0 and (self._last_udp_seq == 0 or (0 < diff < 0x80000000)):
                        self._last_udp_seq = seq
                        self._injector.move_mouse_absolute(x, y)
                elif data.startswith(UDP_AUDIO_MAGIC):
                    seq, _sr, _ch, pcm = self._cipher.decrypt_udp_audio(data)
                    diff = (seq - self._last_audio_seq) & 0xFFFFFFFF
                    if seq != 0 and (self._last_audio_seq == 0 or (0 < diff < 0x80000000)):
                        self._last_audio_seq = seq
                        if self._on_audio_packet:
                            self._on_audio_packet(pcm)
                        self._audio_player.enqueue_pcm(pcm)
            except Exception:
                continue

    # ---------------- Displays & Clipboard ----------------

    def _handle_display_change(self, monitors: List[MonitorInfo]) -> None:
        self.monitors = monitors
        self._log(f"Display configuration changed: {len(monitors)} monitor(s)")
        self._send_topology_update()
        self._on_state_changed()

    def _send_topology_update(self) -> None:
        if not self._connected:
            return
        frame = self._cipher.encrypt_tcp_json(
            MSG_TOPOLOGY_UPDATE,
            {"monitors": [m.to_dict() for m in self.monitors]},
        )
        self._enqueue_send(frame)

    def _handle_local_clipboard_text(self, text: str, digest: str) -> None:
        if not self._connected or not self.config.clipboard_text:
            return
        raw = text.encode("utf-8")
        self._enqueue_send(self._cipher.encrypt_tcp_frame(MSG_CLIPBOARD_TEXT, raw))
        self._log(f"Sent clipboard text to Master ({len(text)} chars)")

    def _handle_local_clipboard_image(self, png_bytes: bytes, digest: str) -> None:
        if not self._connected or not self.config.clipboard_images:
            return
        self._enqueue_send(self._cipher.encrypt_tcp_frame(MSG_CLIPBOARD_IMAGE, png_bytes))
        self._log(f"Sent clipboard image to Master ({len(png_bytes) // 1024} KB)")

    def _handle_local_clipboard_files(self, paths: List[str], digest: str) -> None:
        if not self._connected or not self.config.clipboard_files or not paths:
            return
        threading.Thread(
            target=self._send_files_to_master,
            args=(list(paths), digest),
            name="ClientClipFileSend",
            daemon=True,
        ).start()

    def _enqueue_send_paced(self, frame: bytes) -> None:
        while self._running and self._connected and self._send_queue.qsize() >= 32:
            time.sleep(0.005)
        if self._running and self._connected:
            self._enqueue_send(frame)

    def _send_files_to_master(self, paths: List[str], digest_override: str) -> None:
        max_bytes = clamp_clipboard_max_file_mb(self.config.clipboard_max_file_mb) * 1024 * 1024
        manifest = collect_clipboard_files(paths, max_bytes=max_bytes)
        if manifest is None:
            self._log("Skipped clipboard file sync (empty or exceeds size limit).")
            return
        entries, sources, total_size, digest = manifest
        digest = digest_override or digest
        tid = os.urandom(8).hex()
        cipher = self._cipher

        self._enqueue_send_paced(
            cipher.encrypt_tcp_json(
                MSG_CLIPBOARD_FILE_META,
                {
                    "transfer_id": tid,
                    "digest": digest,
                    "total_size": total_size,
                    "entries": entries,
                },
            )
        )
        try:
            for _rel, src_path in sources:
                if not self._running or not self._connected:
                    return
                with open(src_path, "rb") as fh:
                    while self._running and self._connected:
                        chunk = fh.read(CLIPBOARD_FILE_CHUNK_BYTES)
                        if not chunk:
                            break
                        self._enqueue_send_paced(
                            cipher.encrypt_tcp_frame(
                                MSG_CLIPBOARD_FILE_CHUNK,
                                pack_file_chunk(tid, chunk),
                            )
                        )
        except OSError as exc:
            self._log(f"Clipboard file read error: {exc}")
            return

        self._enqueue_send_paced(
            cipher.encrypt_tcp_json(
                MSG_CLIPBOARD_FILE_DONE,
                {"transfer_id": tid, "digest": digest},
            )
        )
        self._log(
            f"Sent clipboard files to Master ({len(entries)} item(s), {max(1, total_size // 1024)} KB)"
        )

    def _log(self, msg: str) -> None:
        self._on_log(msg)
