"""Master Engine: LAN discovery broadcaster, encrypted TCP/UDP server, input hook controller, and clipboard relay."""

from __future__ import annotations

import json
import queue
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidTag

from core.config import AppConfig, clamp_scroll_sensitivity
from core.protocol import (
    DISCOVERY_MAGIC,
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
    PacketCipher,
    get_local_ip,
    pin_fingerprint,
    recv_tcp_packet,
)
from core.topology import TopologyManager
from win32.clipboard import ClipboardSync, sha256_hex
from win32.display import DisplayWatcher, MonitorInfo, get_monitors
from win32.input_hook import MasterInputHook, get_cursor_pos


@dataclass
class ClientSession:
    device_id: str
    name: str
    ip: str
    udp_port: int
    sock: socket.socket
    send_queue: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=512))
    udp_seq: int = 0
    last_pong: float = field(default_factory=time.monotonic)
    last_ping_sent: float = 0.0
    latency_ms: float = 0.0
    alive: bool = True

    def enqueue(self, frame: bytes) -> None:
        if not self.alive:
            return
        try:
            self.send_queue.put_nowait(frame)
        except queue.Full:
            pass


class MasterController:
    """Runs the Master node: broadcasts presence, accepts Clients, routes mouse/keyboard/clipboard."""

    def __init__(
        self,
        config: AppConfig,
        on_log: Callable[[str], None],
        on_state_changed: Callable[[], None],
        on_cursor_update: Optional[Callable[[str, int, int], None]] = None,
    ) -> None:
        self.config = config
        self._on_log = on_log
        self._on_state_changed = on_state_changed
        self._on_cursor_update = on_cursor_update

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

        self._running = False
        self._tcp_server: Optional[socket.socket] = None
        self._udp_sender: Optional[socket.socket] = None
        self._threads: List[threading.Thread] = []

        self._hook = MasterInputHook(
            on_local_move=self._handle_local_move,
            on_remote_move=self._handle_remote_move,
            on_remote_mouse_event=self._handle_remote_mouse_event,
            on_remote_key_event=self._handle_remote_key_event,
            on_failsafe=self._handle_failsafe,
        )
        self._display_watcher = DisplayWatcher(self._handle_local_display_change)
        self._clipboard = ClipboardSync(
            on_local_text=self._handle_local_clipboard_text,
            on_local_image=self._handle_local_clipboard_image,
            enable_text=config.clipboard_text,
            enable_images=config.clipboard_images,
            max_bytes=config.clipboard_max_mb * 1024 * 1024,
        )

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def active_device_id(self) -> str:
        return self._active_device_id

    def update_clipboard_settings(self, text: bool, images: bool) -> None:
        self.config.clipboard_text = text
        self.config.clipboard_images = images
        self._clipboard.enable_text = text
        self._clipboard.enable_images = images
        self.config.save()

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

        self._hook.start()
        self._display_watcher.start()
        self._clipboard.start()

        for target, name in (
            (self._accept_loop, "MasterTCPAccept"),
            (self._discovery_broadcast_loop, "MasterDiscovery"),
            (self._heartbeat_loop, "MasterHeartbeat"),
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
        self._running = False
        self.force_return_to_master(reason="Master stopped")

        self._hook.stop()
        self._display_watcher.stop()
        self._clipboard.stop()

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

    def force_return_to_master(self, reason: str = "") -> None:
        """Immediately return cursor & keyboard control to Master and release remote keys."""
        self._reset_scroll_remainders()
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

            with self._sessions_lock:
                old = self._sessions.get(device_id)
                if old:
                    self._close_session(old, notify=False)
                self._sessions[device_id] = session

            saved_layout = self.config.get_layout(device_id)
            self.topology.upsert_client(device_id, name, monitors, ip, saved_layout=saved_layout)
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
            else:
                self._log(f"Client disconnected: {session.name} ({ip})")
        finally:
            if session is not None:
                self._close_session(session, notify=True)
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

        with self._sessions_lock:
            if self._sessions.get(session.device_id) is session:
                del self._sessions[session.device_id]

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

    def _heartbeat_loop(self) -> None:
        while self._running:
            time.sleep(1.0)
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
                self._on_cursor_update(self.config.device_id, x, y)
            return False

        target_id, tx, ty = transition
        self._switch_to_remote(target_id, tx, ty)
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
            if self._on_cursor_update:
                self._on_cursor_update(new_id, nx, ny)
            return

        # Switched device!
        self._reset_scroll_remainders()
        prev_id = self._active_device_id
        self._send_focus_change(prev_id, active=False)

        if new_id == self.config.device_id:
            self._active_device_id = self.config.device_id
            self._hook.exit_remote_mode(nx, ny)
            if self._on_cursor_update:
                self._on_cursor_update(self.config.device_id, nx, ny)
            self._on_state_changed()
        else:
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
