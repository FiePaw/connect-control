"""Unit & integration tests for connect-control core protocol, multi-monitor topology, Win32 structs, and loopback handshake."""

from __future__ import annotations

import ctypes
import io
import os
import socket
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import AppConfig
from core.protocol import (
    MSG_CLIPBOARD_TEXT,
    MSG_HELLO,
    PacketCipher,
    pin_fingerprint,
)
from core.topology import TopologyManager
from win32.clipboard import HAS_PIL, _dib_to_png_bytes, _png_bytes_to_dib
from win32.display import MonitorInfo, enable_dpi_awareness, get_monitors
from win32.input_inject import INPUT


@pytest.fixture(autouse=True)
def _isolate_default_config(tmp_path, monkeypatch):
    """Prevent tests from overwriting the user's real config.json."""
    import core.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "DEFAULT_CONFIG_PATH", tmp_path / "test_config.json")


def test_protocol_aes_gcm_roundtrip_and_wrong_pin():
    c1 = PacketCipher("123456")
    c2 = PacketCipher("123456")
    bad = PacketCipher("654321")

    frame = c1.encrypt_tcp_json(MSG_HELLO, {"name": "PC-B", "monitors": 2})
    # Strip 4-byte length prefix
    mtype, body = c2.decrypt_tcp_body(frame[4:])
    assert mtype == MSG_HELLO
    assert b"PC-B" in body

    with pytest.raises(Exception):
        bad.decrypt_tcp_body(frame[4:])

    udp = c1.encrypt_udp_mouse(seq=42, x=-1250, y=540, flags=1)
    assert c2.decrypt_udp_mouse(udp) == (42, -1250, 540, 1)

    with pytest.raises(Exception):
        bad.decrypt_udp_mouse(udp)

    assert pin_fingerprint("123456") == pin_fingerprint("123456")
    assert pin_fingerprint("123456") != pin_fingerprint("654321")


def test_topology_multimonitor_negative_coords_and_return():
    master_mons = [MonitorInfo(0, "DISPLAY1", 0, 0, 1920, 1080, 1920, 1080, True)]
    # Client has 2 displays: Monitor 1 on the left (-1920..0), Monitor 2 primary (0..1920)
    client_mons = [
        MonitorInfo(0, "DISPLAY2", -1920, 0, 0, 1080, 1920, 1080, False),
        MonitorInfo(1, "DISPLAY1", 0, 0, 1920, 1080, 1920, 1080, True),
    ]

    topo = TopologyManager("master", "MASTER-PC", master_mons)
    client = topo.upsert_client("client-a", "LAPTOP-DUAL", client_mons, "192.168.1.50")

    # Auto-placed cleanly to the right of Master
    assert client.canvas_x == 1920
    assert client.canvas_y == 0
    assert client.width == 3840

    # Master cursor hits right edge at (1919, 500) moving right -> enters Client's left monitor (-1920..0)
    res = topo.check_master_exit(1919, 500, dx=5, dy=0)
    assert res is not None
    dev_id, lx, ly = res
    assert dev_id == "client-a"
    assert -1920 <= lx < -1900
    assert ly == 500

    # Move seamlessly across Client's Monitor 1 (-1920..0) into Monitor 2 (0..1920)
    nid, nx, ny, switched = topo.step_remote_cursor("client-a", -10, 500, dx=30, dy=0)
    assert not switched
    assert nid == "client-a"
    assert nx == 20 and ny == 500

    # Push past Client's rightmost edge (1920) where no neighbor exists -> clamps inside Monitor 2
    nid, nx, ny, switched = topo.step_remote_cursor("client-a", 1915, 500, dx=40, dy=0)
    assert not switched
    assert nid == "client-a"
    assert nx == 1919

    # Move left past Client's leftmost edge (-1920) -> returns cleanly to Master!
    nid, nx, ny, switched = topo.step_remote_cursor("client-a", -1918, 500, dx=-10, dy=0)
    assert switched
    assert nid == "master"
    assert 1900 <= nx < 1920
    assert ny == 500


def test_topology_mixed_resolution_edge_fallback():
    # Master is 2560x1440; Client is 1366x768 placed to the right, top-aligned
    master_mons = [MonitorInfo(0, "DISPLAY1", 0, 0, 2560, 1440, 2560, 1440, True)]
    client_mons = [MonitorInfo(0, "DISPLAY1", 0, 0, 1366, 768, 1366, 768, True)]
    topo = TopologyManager("master", "MASTER-1440P", master_mons)
    topo.upsert_client("client-hd", "LAPTOP-768P", client_mons, "192.168.1.60")

    # Cross right at y=1200 (below Client's 768 bottom edge) -> should still transition cleanly to y=767
    res = topo.check_master_exit(2559, 1200, dx=6, dy=0)
    assert res is not None
    dev_id, lx, ly = res
    assert dev_id == "client-hd"
    assert 0 <= lx < 20
    assert ly == 767


def test_win32_displays_and_input_struct_size():
    enable_dpi_awareness()
    mons = get_monitors()
    assert len(mons) >= 1
    assert all(m.width > 0 and m.height > 0 for m in mons)
    # On 64-bit Windows, Win32 INPUT struct MUST be 40 bytes
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(INPUT) == 40


def test_clipboard_png_dib_roundtrip():
    if not HAS_PIL:
        pytest.skip("Pillow not installed")
    from PIL import Image

    img = Image.new("RGB", (32, 24), color=(16, 185, 129))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    dib = _png_bytes_to_dib(buf.getvalue())
    assert dib is not None and len(dib) > 40

    png_back = _dib_to_png_bytes(dib)
    assert png_back is not None
    img_back = Image.open(io.BytesIO(png_back))
    assert img_back.size == (32, 24)
    assert img_back.getpixel((5, 5))[:3] == (16, 185, 129)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_loopback_master_client_handshake_and_topology():
    from core.network_client import ClientController
    from core.network_master import MasterController

    tcp_port = _free_port()
    udp_port = _free_port()
    disc_port = _free_port()

    m_cfg = AppConfig(
        device_id="test-master",
        device_name="TEST-MASTER",
        mode="master",
        pin="778899",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
    )
    c_cfg = AppConfig(
        device_id="test-client",
        device_name="TEST-CLIENT-2MON",
        mode="client",
        pin="778899",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        manual_host="127.0.0.1",
    )

    logs: list[str] = []
    master = MasterController(m_cfg, on_log=logs.append, on_state_changed=lambda: None)
    client = ClientController(
        c_cfg,
        on_log=logs.append,
        on_state_changed=lambda: None,
        on_masters_updated=lambda _m: None,
    )
    # Simulate a 2-monitor client
    client.monitors = [
        MonitorInfo(0, "DISPLAY1", 0, 0, 1920, 1080, 1920, 1080, True),
        MonitorInfo(1, "DISPLAY2", 1920, 0, 3840, 1080, 1920, 1080, False),
    ]

    try:
        master.start()
        # Keep client.monitors as our simulated 2-monitor list after start
        orig_get_monitors = get_monitors
        import core.network_client as nc_mod
        nc_mod.get_monitors = lambda: [
            MonitorInfo(0, "DISPLAY1", 0, 0, 1920, 1080, 1920, 1080, True),
            MonitorInfo(1, "DISPLAY2", 1920, 0, 3840, 1080, 1920, 1080, False),
        ]
        try:
            client.start(manual_host="127.0.0.1")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if client.is_connected and master.topology.get_device("test-client") is not None:
                    break
                time.sleep(0.1)

            assert client.is_connected, f"Client failed to connect. Logs: {logs}"
            node = master.topology.get_device("test-client")
            assert node is not None
            assert len(node.monitors) == 2
            assert node.width == 3840
        finally:
            nc_mod.get_monitors = orig_get_monitors
    finally:
        client.stop()
        master.stop()


def test_touchpad_injected_wheel_captured_and_own_magic_ignored():
    from win32.input_hook import (
        MSLLHOOKSTRUCT,
        MasterInputHook,
        POINT,
        WM_MOUSEHWHEEL,
        WM_MOUSEWHEEL,
    )
    from win32.input_inject import CC_INJECT_MAGIC

    received = []
    hook = MasterInputHook(
        on_local_move=lambda *a: False,
        on_remote_move=lambda *a: None,
        on_remote_mouse_event=received.append,
        on_remote_key_event=lambda *a: None,
        on_failsafe=lambda: None,
    )
    hook._running = True
    hook._remote_active = True

    # Simulate Precision Touchpad vertical fine scroll (-24) with LLMHF_INJECTED (flags=1), dwExtraInfo=0
    st_v = MSLLHOOKSTRUCT(
        pt=POINT(500, 500),
        mouseData=(((-24) & 0xFFFF) << 16),
        flags=0x00000001,
        time=0,
        dwExtraInfo=0,
    )
    res_v = hook._mouse_proc(0, WM_MOUSEWHEEL, ctypes.addressof(st_v))
    assert res_v == 1  # Suppressed on Master!

    # Simulate Precision Touchpad horizontal scroll (+30) with LLMHF_INJECTED
    st_h = MSLLHOOKSTRUCT(
        pt=POINT(500, 500),
        mouseData=((30 & 0xFFFF) << 16),
        flags=0x00000001,
        time=0,
        dwExtraInfo=0,
    )
    res_h = hook._mouse_proc(0, WM_MOUSEHWHEEL, ctypes.addressof(st_h))
    assert res_h == 1

    # Verify queued events
    k1, d1 = hook._event_queue.get_nowait()
    k2, d2 = hook._event_queue.get_nowait()
    assert k1 == "rmouse" and d1 == {"kind": "wheel", "delta": -24, "horiz": False}
    assert k2 == "rmouse" and d2 == {"kind": "wheel", "delta": 30, "horiz": True}

    # Verify our own SendInput magic tag is passed through (not re-captured)
    st_own = MSLLHOOKSTRUCT(
        pt=POINT(500, 500),
        mouseData=((120 & 0xFFFF) << 16),
        flags=0x00000001,
        time=0,
        dwExtraInfo=CC_INJECT_MAGIC,
    )
    hook._mouse_proc(0, WM_MOUSEWHEEL, ctypes.addressof(st_own))
    assert hook._event_queue.empty()


def test_capture_shield_blocks_hit_test_in_remote_mode():
    import os
    from ctypes import wintypes
    from win32.input_hook import MasterInputHook, POINT, get_cursor_pos, set_cursor_pos

    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes = [POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    orig_x, orig_y = get_cursor_pos()
    hook = MasterInputHook(
        on_local_move=lambda *a: False,
        on_remote_move=lambda *a: None,
        on_remote_mouse_event=lambda *a: None,
        on_remote_key_event=lambda *a: None,
        on_failsafe=lambda: None,
    )
    try:
        hook.start()
        assert hook.shield_hwnd is not None
        assert not user32.IsWindowVisible(hook.shield_hwnd)

        hook.enter_remote_mode(400, 400)
        time.sleep(0.08)
        assert bool(user32.IsWindowVisible(hook.shield_hwnd)) is True
        if not os.environ.get("CI"):
            hit = user32.WindowFromPoint(POINT(400, 400))
            assert hit == hook.shield_hwnd

        hook.exit_remote_mode(orig_x, orig_y)
        time.sleep(0.08)
        assert not user32.IsWindowVisible(hook.shield_hwnd)
        if not os.environ.get("CI"):
            hit_after = user32.WindowFromPoint(POINT(400, 400))
            assert hit_after != hook.shield_hwnd
    finally:
        hook.stop()
        set_cursor_pos(orig_x, orig_y)


def test_scroll_config_clamping_and_persistence(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg = AppConfig(scroll_sensitivity=9.5, scroll_reverse=True)
    cfg.save(cfg_path)

    loaded = AppConfig.load(cfg_path)
    assert loaded.scroll_sensitivity == 4.0
    assert loaded.scroll_reverse is True

    cfg2 = AppConfig(scroll_sensitivity=0.01, scroll_reverse=False)
    cfg2.save(cfg_path)
    loaded2 = AppConfig.load(cfg_path)
    assert loaded2.scroll_sensitivity == 0.2
    assert loaded2.scroll_reverse is False


def test_master_scroll_sensitivity_reverse_and_fractional_accumulation():
    import json
    from core.network_master import ClientSession, MasterController
    from core.protocol import MSG_MOUSE_EVENT

    cfg = AppConfig(
        device_id="scroll-master",
        device_name="SCROLL-MASTER",
        pin="112233",
        scroll_sensitivity=1.0,
        scroll_reverse=False,
    )
    master = MasterController(cfg, on_log=lambda _m: None, on_state_changed=lambda: None)

    # Standard 1.0x
    assert master.transform_scroll_delta(-120, horiz=False) == -120
    assert master.transform_scroll_delta(24, horiz=True) == 24

    # High sensitivity 2.5x + Reverse / Natural scroll
    master.update_scroll_settings(2.5, reverse=True, persist=False)
    assert master.transform_scroll_delta(-20, horiz=False) == 50
    assert master.transform_scroll_delta(12, horiz=True) == -30

    # Low sensitivity 0.4x fractional accumulation on fine touchpad deltas
    master.update_scroll_settings(0.4, reverse=False, persist=False)
    # 2 * 0.4 = 0.8 -> emits 0 (rem=0.8), next 2 * 0.4 = 0.8 -> 1.6 -> emits 1 (rem=0.6)
    assert master.transform_scroll_delta(2, horiz=False) == 0
    assert master.transform_scroll_delta(2, horiz=False) == 1

    # Sign flip resets remainder cleanly
    assert master.transform_scroll_delta(-5, horiz=False) == -2

    # End-to-end _handle_remote_mouse_event sends transformed delta over encrypted TCP queue
    master.update_scroll_settings(1.5, reverse=True, persist=False)
    dummy_sess = ClientSession(
        device_id="client-1",
        name="C1",
        ip="127.0.0.1",
        udp_port=54547,
        sock=None,  # type: ignore[arg-type]
    )
    master._sessions["client-1"] = dummy_sess
    master._active_device_id = "client-1"
    master._remote_x = 300
    master._remote_y = 400

    master._handle_remote_mouse_event({"kind": "wheel", "delta": -40, "horiz": False})
    frame = dummy_sess.send_queue.get_nowait()
    mtype, body = master._cipher.decrypt_tcp_body(frame[4:])
    assert mtype == MSG_MOUSE_EVENT
    ev = json.loads(body.decode("utf-8"))
    assert ev["kind"] == "wheel"
    assert ev["delta"] == 60
    assert ev["x"] == 300 and ev["y"] == 400


def test_no_python314_only_wintypes_hcursor():
    import ast
    win32_dir = ROOT / "win32"
    for py_file in win32_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "HCURSOR":
                pytest.fail(f"Found Python 3.14-only HCURSOR attribute in {py_file.name}")


def test_multikey_3_and_4_key_shortcuts_suppressed_and_forwarded():
    from win32.input_hook import (
        KBDLLHOOKSTRUCT,
        MasterInputHook,
        WM_KEYDOWN,
        WM_KEYUP,
        WM_SYSKEYDOWN,
    )

    failsafe_hits = []
    hook = MasterInputHook(
        on_local_move=lambda *a: False,
        on_remote_move=lambda *a: None,
        on_remote_mouse_event=lambda *a: None,
        on_remote_key_event=lambda *a: None,
        on_failsafe=lambda: failsafe_hits.append(True),
    )
    hook._running = True

    # Simulate stale Alt down from local mode before entering remote mode
    st_alt = KBDLLHOOKSTRUCT(vkCode=0xA4, scanCode=0x38, flags=0, time=0, dwExtraInfo=0)
    hook._kbd_proc(0, WM_SYSKEYDOWN, ctypes.addressof(st_alt))
    assert 0xA4 in hook._held_alt_vks

    # Entering remote mode clears stale local modifier state
    hook.enter_remote_mode(500, 500)
    assert not hook._held_alt_vks and not hook._held_ctrl_vks

    # 3-key shortcut: Ctrl + Shift + Esc (Task Manager) must be suppressed on Master & sent to Client (NOT failsafe!)
    seq_3key = [
        (WM_KEYDOWN, 0xA2, 0x1D, 0),   # LCtrl down
        (WM_KEYDOWN, 0xA0, 0x2A, 0),   # LShift down
        (WM_KEYDOWN, 0x1B, 0x01, 0),   # Esc down
        (WM_KEYUP, 0x1B, 0x01, 0x80),  # Esc up
        (WM_KEYUP, 0xA0, 0x2A, 0x80),  # LShift up
        (WM_KEYUP, 0xA2, 0x1D, 0x80),  # LCtrl up
    ]
    for wparam, vk, scan, flags in seq_3key:
        st = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=scan, flags=flags, time=0, dwExtraInfo=0)
        assert hook._kbd_proc(0, wparam, ctypes.addressof(st)) == 1

    assert hook.is_remote_active is True
    assert len(failsafe_hits) == 0

    queued = []
    while not hook._event_queue.empty():
        queued.append(hook._event_queue.get_nowait())
    assert len(queued) == 6
    assert [ev[1]["vk"] for ev in queued] == [0xA2, 0xA0, 0x1B, 0x1B, 0xA0, 0xA2]

    # 4-key shortcut: Win + Ctrl + Shift + S must also be suppressed & forwarded
    seq_4key = [
        (WM_KEYDOWN, 0x5B, 0x5B, 1),   # LWin down
        (WM_KEYDOWN, 0xA2, 0x1D, 0),   # LCtrl down
        (WM_KEYDOWN, 0xA0, 0x2A, 0),   # LShift down
        (WM_KEYDOWN, 0x53, 0x1F, 0),   # S down
        (WM_KEYUP, 0x53, 0x1F, 0x80),
        (WM_KEYUP, 0xA0, 0x2A, 0x80),
        (WM_KEYUP, 0xA2, 0x1D, 0x80),
        (WM_KEYUP, 0x5B, 0x5B, 0x81),
    ]
    for wparam, vk, scan, flags in seq_4key:
        st = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=scan, flags=flags, time=0, dwExtraInfo=0)
        assert hook._kbd_proc(0, wparam, ctypes.addressof(st)) == 1

    queued4 = []
    while not hook._event_queue.empty():
        queued4.append(hook._event_queue.get_nowait())
    assert len(queued4) == 8
    assert [ev[1]["vk"] for ev in queued4] == [0x5B, 0xA2, 0xA0, 0x53, 0x53, 0xA0, 0xA2, 0x5B]

    # Actual Ctrl + Alt + Esc triggers failsafe and suppresses Esc
    for wparam, vk in ((WM_KEYDOWN, 0xA2), (WM_SYSKEYDOWN, 0xA4)):
        st = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=0, time=0, dwExtraInfo=0)
        assert hook._kbd_proc(0, wparam, ctypes.addressof(st)) == 1
    st_esc = KBDLLHOOKSTRUCT(vkCode=0x1B, scanCode=0x01, flags=0, time=0, dwExtraInfo=0)
    assert hook._kbd_proc(0, WM_KEYDOWN, ctypes.addressof(st_esc)) == 1
    assert hook.is_remote_active is False
    kinds = []
    while not hook._event_queue.empty():
        kinds.append(hook._event_queue.get_nowait()[0])
    assert "failsafe" in kinds


def test_rshift_injector_clears_extended_flag():
    from win32.input_inject import ClientInputInjector, KEYEVENTF_EXTENDEDKEY, LLKHF_EXTENDED

    sent = []
    inj = ClientInputInjector()
    inj._send = sent.append  # type: ignore[method-assign]

    # VK_RSHIFT (0xA1) with LLKHF_EXTENDED must NOT emit KEYEVENTF_EXTENDEDKEY
    inj.send_key(0xA1, 0x36, LLKHF_EXTENDED, is_up=False)
    assert len(sent) == 1
    assert (sent[0].union.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) == 0

    # VK_LWIN (0x5B) with LLKHF_EXTENDED MUST emit KEYEVENTF_EXTENDEDKEY
    inj.send_key(0x5B, 0x5B, LLKHF_EXTENDED, is_up=False)
    assert len(sent) == 2
    assert (sent[1].union.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) == KEYEVENTF_EXTENDEDKEY


def test_live_pin_update_reconnects_without_restart_and_clear_mismatch_log():
    from core.network_client import ClientController, DiscoveredMaster
    from core.network_master import MasterController

    tcp_port = _free_port()
    udp_port = _free_port()
    disc_port = _free_port()

    m_cfg = AppConfig(
        device_id="live-pin-master",
        device_name="LIVE-PIN-MASTER",
        mode="master",
        pin="501298",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
    )
    c_cfg = AppConfig(
        device_id="live-pin-client",
        device_name="LIVE-PIN-CLIENT",
        mode="client",
        pin="719800",  # Intentionally mismatched first
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        manual_host="127.0.0.1",
    )

    m_logs: list[str] = []
    c_logs: list[str] = []
    discovered_snapshots: list[list[DiscoveredMaster]] = []

    master = MasterController(m_cfg, on_log=m_logs.append, on_state_changed=lambda: None)
    client = ClientController(
        c_cfg,
        on_log=c_logs.append,
        on_state_changed=lambda: None,
        on_masters_updated=discovered_snapshots.append,
    )

    try:
        master.start()
        client.start(manual_host="127.0.0.1")

        # Seed a discovered master entry with Master's real pin_hash to verify live PIN DIFF -> PIN OK flip
        with client._discovered_lock:
            client._discovered["live-pin-master"] = DiscoveredMaster(
                device_id="live-pin-master",
                name="LIVE-PIN-MASTER",
                ip="127.0.0.1",
                tcp_port=tcp_port,
                monitor_count=1,
                pin_match=False,
                last_seen=time.monotonic(),
                pin_hash=pin_fingerprint("501298"),
            )

        # Wait until at least one PIN mismatch rejection is logged on Master
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if any("PIN mismatch" in line for line in m_logs):
                break
            time.sleep(0.05)

        assert not client.is_connected
        assert any("AES-256-GCM auth failed" in line for line in m_logs), f"Unexpected master logs: {m_logs}"
        assert all("()" not in line for line in m_logs), f"Found empty exception parens in logs: {m_logs}"

        # Now update PIN live WITHOUT restarting Client!
        client.update_pin("501298")
        assert discovered_snapshots and any(m.pin_match for m in discovered_snapshots[-1])

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if client.is_connected and master.topology.get_device("live-pin-client") is not None:
                break
            time.sleep(0.05)

        assert client.is_connected, f"Client failed to connect after live PIN update. Logs: {c_logs}"
        assert master.topology.get_device("live-pin-client") is not None

        # Also test Master live PIN update disconnects old session and accepts new PIN
        master.update_pin("994411")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if master.topology.get_device("live-pin-client") is None:
                break
            time.sleep(0.05)
        assert master.topology.get_device("live-pin-client") is None

        client.update_pin("994411")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if client.is_connected and master.topology.get_device("live-pin-client") is not None:
                break
            time.sleep(0.05)
        assert client.is_connected
    finally:
        client.stop()
        master.stop()


def test_window_frame_pack_unpack_and_config(tmp_path):
    from core.protocol import FRAME_FMT_JPEG, pack_window_frame, unpack_window_frame

    raw_jpg = b"\xff\xd8\xff\xe0TESTJPEGDATA\xff\xd9"
    packed = pack_window_frame(wid=7, width=1280, height=720, fmt=FRAME_FMT_JPEG, image_bytes=raw_jpg)
    wid, w, h, fmt, data = unpack_window_frame(packed)
    assert (wid, w, h, fmt, data) == (7, 1280, 720, FRAME_FMT_JPEG, raw_jpg)

    cfg_path = tmp_path / "cast_config.json"
    cfg = AppConfig(window_cast_enabled=True, window_cast_fps=120, window_cast_quality=10)
    cfg.save(cfg_path)
    loaded = AppConfig.load(cfg_path)
    assert loaded.window_cast_enabled is True
    assert loaded.window_cast_fps == 30
    assert loaded.window_cast_quality == 40


def test_window_cast_hotkeys_in_input_hook():
    from win32.input_hook import (
        KBDLLHOOKSTRUCT,
        MasterInputHook,
        WM_KEYDOWN,
        WM_KEYUP,
        WM_SYSKEYDOWN,
    )

    cast_hits = []
    recall_hits = []
    hook = MasterInputHook(
        on_local_move=lambda *a: False,
        on_remote_move=lambda *a: None,
        on_remote_mouse_event=lambda *a: None,
        on_remote_key_event=lambda *a: None,
        on_failsafe=lambda: None,
        on_hotkey_cast_window=lambda: cast_hits.append(True),
        on_hotkey_recall_windows=lambda: recall_hits.append(True),
        game_cursor_lock_guard=False,
    )
    hook._running = True

    # Local mode: Ctrl + Alt + W triggers hotkey_cast and suppresses W
    for wparam, vk in ((WM_KEYDOWN, 0xA2), (WM_SYSKEYDOWN, 0xA4)):
        st = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=0, time=0, dwExtraInfo=0)
        hook._kbd_proc(0, wparam, ctypes.addressof(st))
    st_w = KBDLLHOOKSTRUCT(vkCode=0x57, scanCode=0x11, flags=0, time=0, dwExtraInfo=0)
    assert hook._kbd_proc(0, WM_KEYDOWN, ctypes.addressof(st_w)) == 1
    assert hook._event_queue.get_nowait()[0] == "hotkey_cast"

    # Ctrl + Alt + Shift + W triggers hotkey_recall
    st_shift = KBDLLHOOKSTRUCT(vkCode=0xA0, scanCode=0x2A, flags=0, time=0, dwExtraInfo=0)
    hook._kbd_proc(0, WM_KEYDOWN, ctypes.addressof(st_shift))
    assert hook._kbd_proc(0, WM_KEYDOWN, ctypes.addressof(st_w)) == 1
    assert hook._event_queue.get_nowait()[0] == "hotkey_recall"

    # Release modifiers
    for vk in (0xA0, 0xA4, 0xA2):
        st = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=0x80, time=0, dwExtraInfo=0)
        hook._kbd_proc(0, WM_KEYUP, ctypes.addressof(st))


def test_window_cast_park_capture_and_restore():
    if not HAS_PIL:
        pytest.skip("Pillow not installed")
    import tkinter as tk
    from PIL import Image
    from win32.window_cast import (
        capture_window_jpeg,
        get_window_rect,
        park_window_offscreen,
        restore_parked_window,
    )

    root = tk.Tk()
    try:
        root.title("CastUnitTestWindow")
        root.geometry("320x200+120+120")
        lbl = tk.Label(root, text="LIVE", bg="#10b981", fg="white", font=("Segoe UI", 20, "bold"))
        lbl.pack(fill="both", expand=True)
        root.update()
        hwnd = int(root.wm_frame(), 16)

        parked = park_window_offscreen(hwnd, slot_index=0)
        assert parked is not None
        assert parked.parked_offscreen is True
        assert parked.orig_left <= 130 and parked.orig_top <= 130

        # Capture off-screen frame
        res1, cs1 = capture_window_jpeg(hwnd, last_checksum=0, quality=80)
        assert res1 is not None and cs1 != 0
        w1, h1, jpg1 = res1
        img1 = Image.open(io.BytesIO(jpg1))
        assert img1.size == (w1, h1)

        # Second capture must return a valid checksum and not crash (DWM/Tk idle redraw may vary)
        res_idle, cs_idle = capture_window_jpeg(hwnd, last_checksum=cs1, quality=80)
        assert cs_idle != 0
        if res_idle is not None:
            assert len(res_idle[2]) > 0

        # Update window content while parked off-screen -> must capture new frame
        lbl.configure(text="UPDATED", bg="#2563eb")
        root.update()
        res2, cs2 = capture_window_jpeg(hwnd, last_checksum=cs1, quality=80)
        assert res2 is not None and cs2 != cs1

        # Restore back to Master's original coordinates
        assert restore_parked_window(parked, bring_to_front=False) is True
        root.update()
        rect_back = get_window_rect(hwnd)
        assert rect_back is not None
        assert rect_back[0] < 1000
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_loopback_window_cast_stream_and_client_recall():
    if not HAS_PIL:
        pytest.skip("Pillow not installed")
    try:
        import tkinter as tk
        _probe = tk.Tk()
        _probe.destroy()
    except Exception as exc:
        pytest.skip(f"Tkinter unavailable in runner environment: {exc}")
    import tkinter as tk
    from core.network_client import ClientController
    from core.network_master import MasterController

    tcp_port = _free_port()
    udp_port = _free_port()
    disc_port = _free_port()

    m_cfg = AppConfig(
        device_id="cast-master",
        device_name="CAST-MASTER",
        mode="master",
        pin="445566",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        window_cast_enabled=True,
        window_cast_fps=15,
    )
    c_cfg = AppConfig(
        device_id="cast-client",
        device_name="CAST-CLIENT",
        mode="client",
        pin="445566",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        manual_host="127.0.0.1",
    )

    started_events: list[dict] = []
    frames_received: list[tuple[int, int, int, int, bytes]] = []
    stopped_events: list[tuple[int, str]] = []

    master = MasterController(m_cfg, on_log=lambda _m: None, on_state_changed=lambda: None)
    client = ClientController(
        c_cfg,
        on_log=lambda _m: None,
        on_state_changed=lambda: None,
        on_masters_updated=lambda _m: None,
        on_window_start=started_events.append,
        on_window_frame=lambda wid, w, h, fmt, b: frames_received.append((wid, w, h, fmt, b)),
        on_window_stop=lambda wid, reason: stopped_events.append((wid, reason)),
    )

    root = tk.Tk()
    try:
        root.title("LoopbackCastApp")
        root.geometry("300x180+150+150")
        tk.Label(root, text="EXTEND TEST", bg="#22262e", fg="#10b981").pack(fill="both", expand=True)
        root.update()
        hwnd = int(root.wm_frame(), 16)

        master.start()
        client.start(manual_host="127.0.0.1")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if client.is_connected and master.topology.get_device("cast-client") is not None:
                break
            time.sleep(0.05)
        assert client.is_connected

        cast = master.cast_window_to_client(hwnd, "cast-client")
        assert cast is not None
        assert len(master.get_cast_windows_snapshot()) == 1

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if started_events and frames_received:
                break
            time.sleep(0.05)

        assert len(started_events) == 1
        assert started_events[0]["wid"] == cast.wid
        assert started_events[0]["title"] == "LoopbackCastApp"
        assert len(frames_received) >= 1
        assert frames_received[0][0] == cast.wid
        assert frames_received[0][4].startswith(b"\xff\xd8")  # Valid JPEG header

        # Client closes viewer -> Master recalls & restores window automatically
        client.notify_window_closed(cast.wid, reason="Viewer closed on Client")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if len(master.get_cast_windows_snapshot()) == 0:
                break
            time.sleep(0.05)
        assert len(master.get_cast_windows_snapshot()) == 0
    finally:
        client.stop()
        master.stop()
        try:
            root.destroy()
        except Exception:
            pass


def test_all_win32_calls_have_64bit_signatures():
    import ast

    win32_dir = ROOT / "win32"
    dlls = {"user32", "kernel32", "gdi32", "shcore", "dwmapi", "ole32", "mmdevapi", "winmm", "shell32"}
    missing: list[str] = []

    for py_file in sorted(win32_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        called: set[str] = set()
        argtyped: set[str] = set()
        restyped: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id in dlls:
                    called.add(f"{node.func.value.id}.{node.func.attr}")
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and target.attr in ("argtypes", "restype"):
                        if isinstance(target.value, ast.Attribute) and isinstance(target.value.value, ast.Name):
                            if target.value.value.id in dlls:
                                key = f"{target.value.value.id}.{target.value.attr}"
                                if target.attr == "argtypes":
                                    argtyped.add(key)
                                else:
                                    restyped.add(key)

        for fn in sorted(called - argtyped):
            missing.append(f"{py_file.name}: missing argtypes for {fn}")
        for fn in sorted(called - restyped):
            missing.append(f"{py_file.name}: missing restype for {fn}")

    assert not missing, "Missing 64-bit Win32 ctypes signatures:\n" + "\n".join(missing)


def test_udp_audio_protocol_and_pcm_dsp(tmp_path):
    import array
    from core.config import AUDIO_MODE_ALL, AUDIO_MODE_EXTENDED, AUDIO_MODE_OFF
    from core.protocol import PacketCipher
    from win32.audio import is_pcm_silent, mix_pcm_int16, scale_pcm_int16

    # 1. Config persistence & clamping for audio + interactive window control
    cfg_path = tmp_path / "audio_cfg.json"
    cfg = AppConfig(
        window_cast_allow_control=False,
        audio_mode=AUDIO_MODE_EXTENDED,
        client_audio_enabled=True,
        client_audio_volume=150,
    )
    cfg.save(cfg_path)
    loaded = AppConfig.load(cfg_path)
    assert loaded.window_cast_allow_control is False
    assert loaded.audio_mode == AUDIO_MODE_EXTENDED
    assert loaded.client_audio_volume == 100

    cfg_bad = AppConfig(audio_mode="invalid_mode", client_audio_volume=-20)
    cfg_bad.save(cfg_path)
    loaded_bad = AppConfig.load(cfg_path)
    assert loaded_bad.audio_mode == AUDIO_MODE_OFF
    assert loaded_bad.client_audio_volume == 0

    # 2. PCM silence detection, mixing with saturation, and volume scaling
    silent = b"\x00" * 960
    assert is_pcm_silent(silent) is True

    a = array.array("h", [20000, -20000, 1000, -1000]).tobytes()
    b = array.array("h", [20000, -20000, 500, -500]).tobytes()
    assert is_pcm_silent(a) is False

    mixed_bytes = mix_pcm_int16([a, b])
    mixed = array.array("h")
    mixed.frombytes(mixed_bytes)
    assert list(mixed) == [32767, -32768, 1500, -1500]

    half_bytes = scale_pcm_int16(a, 50)
    half = array.array("h")
    half.frombytes(half_bytes)
    assert list(half) == [10000, -10000, 500, -500]
    assert scale_pcm_int16(a, 0) == b"\x00" * len(a)

    # 3. Encrypted UDP audio packet roundtrip & wrong-PIN rejection
    c1 = PacketCipher("123456")
    c2 = PacketCipher("999999")
    pkt = c1.encrypt_udp_audio(seq=42, sample_rate=48000, channels=2, pcm=a)
    seq, sr, ch, pcm_out = c1.decrypt_udp_audio(pkt)
    assert (seq, sr, ch, pcm_out) == (42, 48000, 2, a)
    with pytest.raises(Exception):
        c2.decrypt_udp_audio(pkt)


def test_offscreen_window_input_injection_and_pid():
    from ctypes import wintypes
    from win32.window_cast import get_window_pid, get_window_title, inject_window_input

    user32 = ctypes.windll.user32
    hwnd = user32.CreateWindowExW(
        0,
        "EDIT",
        "",
        0x10000000 | 0x00C00000,  # WS_VISIBLE | WS_CAPTION
        12000,
        120,
        320,
        120,
        None,
        None,
        None,
        None,
    )
    assert hwnd
    try:
        assert get_window_pid(hwnd) == os.getpid()

        # Click inside and type "OK!" into the off-screen EDIT window
        target = inject_window_input(
            hwnd,
            {"kind": "btn", "btn": "left", "down": True, "nx": 0.5, "ny": 0.5, "mods": 0},
        )
        inject_window_input(
            hwnd,
            {"kind": "btn", "btn": "left", "down": False, "nx": 0.5, "ny": 0.5, "mods": 0},
            target,
        )
        for ch in "OK!":
            inject_window_input(
                hwnd,
                {"kind": "key", "vk": ord(ch.upper()), "char": ch, "down": True, "mods": 0},
                target,
            )

        # Pump messages for this thread's EDIT control
        msg = wintypes.MSG()
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if get_window_title(hwnd) == "OK!":
                break
            time.sleep(0.01)

        assert get_window_title(hwnd) == "OK!"
    finally:
        user32.DestroyWindow(hwnd)


def test_loopback_interactive_window_control_mode_and_udp_audio():
    if not HAS_PIL:
        pytest.skip("Pillow not installed")
    import array
    from ctypes import wintypes
    from core.network_client import ClientController
    from core.network_master import MasterController
    from win32.window_cast import get_window_title

    tcp_port = _free_port()
    udp_port = _free_port()
    disc_port = _free_port()

    m_cfg = AppConfig(
        device_id="inter-master",
        device_name="INTER-MASTER",
        mode="master",
        pin="667788",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        window_cast_enabled=True,
        window_cast_allow_control=True,
        audio_mode="off",
    )
    c_cfg = AppConfig(
        device_id="inter-client",
        device_name="INTER-CLIENT",
        mode="client",
        pin="667788",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        manual_host="127.0.0.1",
        client_audio_enabled=False,  # Avoid emitting sound on test runner speakers while verifying UDP receipt
    )

    mode_updates: list[bool] = []
    audio_received: list[bytes] = []

    master = MasterController(m_cfg, on_log=lambda _m: None, on_state_changed=lambda: None)
    client = ClientController(
        c_cfg,
        on_log=lambda _m: None,
        on_state_changed=lambda: None,
        on_masters_updated=lambda _m: None,
        on_window_mode=mode_updates.append,
        on_audio_packet=audio_received.append,
    )

    user32 = ctypes.windll.user32
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL

    hwnd = user32.CreateWindowExW(
        0,
        "EDIT",
        "",
        0x10000000 | 0x00C00000,
        160,
        160,
        320,
        120,
        None,
        None,
        None,
        None,
    )
    assert hwnd
    try:
        master.start()
        client.start(manual_host="127.0.0.1")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if client.is_connected and master.topology.get_device("inter-client") is not None:
                break
            time.sleep(0.05)
        assert client.is_connected

        cast = master.cast_window_to_client(hwnd, "inter-client")
        assert cast is not None
        assert cast.pid == os.getpid()

        # 1. Interactive input from Client -> Master injects into parked EDIT window
        client.send_window_input(cast.wid, {"kind": "key", "vk": 0x48, "char": "H", "down": True, "mods": 0})
        client.send_window_input(cast.wid, {"kind": "key", "vk": 0x49, "char": "i", "down": True, "mods": 0})

        msg = wintypes.MSG()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if get_window_title(hwnd) == "Hi":
                break
            time.sleep(0.02)
        assert get_window_title(hwnd) == "Hi"

        # 2. Live control lock notification Master -> Client
        master.update_window_cast_settings(True, allow_control=False)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if mode_updates and mode_updates[-1] is False:
                break
            time.sleep(0.02)
        assert mode_updates and mode_updates[-1] is False

        # 3. Encrypted UDP audio packet streaming Master -> Client
        pcm_sample = array.array("h", [1200, -1200] * 240).tobytes()
        master._handle_audio_chunk("inter-client", pcm_sample)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if audio_received:
                break
            time.sleep(0.02)
        assert len(audio_received) == 1
        assert audio_received[0] == pcm_sample
    finally:
        client.stop()
        master.stop()
        user32.DestroyWindow(hwnd)


def test_game_cursor_lock_guard_config_and_hook_logic(tmp_path):
    from win32.input_hook import KBDLLHOOKSTRUCT, MasterInputHook, WM_KEYDOWN, WM_SYSKEYDOWN

    # 1. Config persistence
    cfg_path = tmp_path / "lock_cfg.json"
    cfg = AppConfig(game_cursor_lock_guard=False)
    cfg.save(cfg_path)
    loaded = AppConfig.load(cfg_path)
    assert loaded.game_cursor_lock_guard is False

    # 2. Manual Lock-to-Master toggle via Ctrl + Alt + L
    lock_toggles = []
    cast_hits = []
    hook = MasterInputHook(
        on_local_move=lambda *a: False,
        on_remote_move=lambda *a: None,
        on_remote_mouse_event=lambda *a: None,
        on_remote_key_event=lambda *a: None,
        on_failsafe=lambda: None,
        on_hotkey_cast_window=lambda: cast_hits.append(True),
        on_hotkey_toggle_lock=lambda: lock_toggles.append(True),
        game_cursor_lock_guard=True,
    )
    hook._running = True
    hook.set_virtual_rect(0, 0, 1920, 1080)

    # Press Ctrl + Alt + L (keep struct references alive so GC does not reuse memory)
    st_ctrl = KBDLLHOOKSTRUCT(vkCode=0xA2, scanCode=0, flags=0, time=0, dwExtraInfo=0)
    st_alt = KBDLLHOOKSTRUCT(vkCode=0xA4, scanCode=0, flags=0, time=0, dwExtraInfo=0)
    st_l = KBDLLHOOKSTRUCT(vkCode=0x4C, scanCode=0x26, flags=0, time=0, dwExtraInfo=0)
    hook._kbd_proc(0, WM_KEYDOWN, ctypes.addressof(st_ctrl))
    hook._kbd_proc(0, WM_SYSKEYDOWN, ctypes.addressof(st_alt))
    res_l = hook._kbd_proc(0, WM_KEYDOWN, ctypes.addressof(st_l))
    assert res_l == 1
    assert hook._event_queue.get_nowait()[0] == "hotkey_toggle_lock"

    assert hook.manual_lock_master is False
    assert hook.toggle_manual_lock_master() is True
    assert hook.is_cursor_locked(fresh=False) == (True, "manual_lock")
    assert hook.toggle_manual_lock_master() is False

    # 3. D3D fullscreen lock bypass
    hook.set_d3d_fullscreen(True)
    assert hook.is_cursor_locked(fresh=False) == (True, "d3d_fullscreen")
    hook.set_d3d_fullscreen(False)

    # 4. Interior SetCursorPos warp detection (2 warps within 300ms triggers cursor_warp lock)
    t0 = 100.0
    assert hook._record_interior_warp(960, 540, 1000, 560, t0) is False
    assert hook._record_interior_warp(960, 540, 990, 550, t0 + 0.05) is True


def test_is_frame_flat_or_empty_checks_all_rgb_channels():
    from win32.window_cast import _is_frame_flat_or_empty

    # Solid pure red (B=0, G=0, R=255) must NOT be misclassified as black/empty
    red_bgrx = b"\x00\x00\xff\xff" * 2048
    assert _is_frame_flat_or_empty(red_bgrx) is False

    # Solid pure green (B=0, G=255, R=0) must NOT be misclassified as black/empty
    green_bgrx = b"\x00\xff\x00\xff" * 2048
    assert _is_frame_flat_or_empty(green_bgrx) is False

    # Pure black frame MUST be classified as empty/flat
    black_bgrx = b"\x00\x00\x00\xff" * 2048
    assert _is_frame_flat_or_empty(black_bgrx) is True
    assert _is_frame_flat_or_empty(b"") is True


def test_clipboard_files_protocol_manifest_and_receiver(tmp_path):
    from core.config import clamp_clipboard_max_file_mb
    from core.protocol import pack_file_chunk, unpack_file_chunk
    from win32.clipboard import (
        ClipboardFileReceiver,
        DROPFILES,
        build_hdrop_bytes,
        collect_clipboard_files,
        sanitize_rel_path,
    )

    # 1. Config persistence & clamping
    cfg_path = tmp_path / "fcfg.json"
    cfg = AppConfig(clipboard_files=False, clipboard_max_file_mb=9999)
    cfg.save(cfg_path)
    loaded = AppConfig.load(cfg_path)
    assert loaded.clipboard_files is False
    assert loaded.clipboard_max_file_mb == 500
    assert clamp_clipboard_max_file_mb(0) == 1

    # 2. Chunk pack/unpack
    raw_chunk = b"hello-file-bytes" * 10
    packed = pack_file_chunk("0123456789abcdef", raw_chunk)
    assert unpack_file_chunk(packed) == ("0123456789abcdef", raw_chunk)
    with pytest.raises(ValueError):
        pack_file_chunk("short", raw_chunk)

    # 3. Path traversal rejection
    assert sanitize_rel_path("folder/sub/file.txt") == "folder/sub/file.txt"
    assert sanitize_rel_path("folder\\a.txt") == "folder/a.txt"
    assert sanitize_rel_path("../evil.txt") is None
    assert sanitize_rel_path("a/../../evil.txt") is None
    assert sanitize_rel_path("/etc/passwd") is None
    assert sanitize_rel_path("C:\\Windows\\system32\\cmd.exe") is None
    assert sanitize_rel_path("bad<name>.txt") is None

    # 4. DROPFILES / CF_HDROP binary format
    f1 = tmp_path / "alpha.txt"
    f1.write_bytes(b"ALPHA" * 100)
    sub_dir = tmp_path / "bundle"
    (sub_dir / "nested").mkdir(parents=True)
    f2 = sub_dir / "nested" / "beta.bin"
    payload_b = bytes(range(256)) * 50
    f2.write_bytes(payload_b)
    empty_file = sub_dir / "empty.txt"
    empty_file.write_bytes(b"")

    hdrop = build_hdrop_bytes([str(f1), str(sub_dir)])
    hdr = DROPFILES.from_buffer_copy(hdrop[: ctypes.sizeof(DROPFILES)])
    assert hdr.pFiles == ctypes.sizeof(DROPFILES) == 20
    assert hdr.fWide == 1
    decoded_tail = hdrop[hdr.pFiles :].decode("utf-16-le")
    assert decoded_tail.endswith("\x00\x00")
    parsed_list = [x for x in decoded_tail[:-2].split("\x00") if x]
    assert len(parsed_list) == 2

    # 5. Collect manifest + size limit enforcement
    assert collect_clipboard_files([str(f1), str(sub_dir)], max_bytes=100) is None
    manifest = collect_clipboard_files([str(f1), str(sub_dir)], max_bytes=1024 * 1024)
    assert manifest is not None
    entries, sources, total_size, digest = manifest
    assert total_size == 500 + len(payload_b)
    assert len(sources) == 3  # alpha.txt, empty.txt, beta.bin

    # 6. Receiver reassembly across arbitrary small chunk boundaries
    recv_root = tmp_path / "staging"
    receiver = ClipboardFileReceiver(max_bytes=1024 * 1024, staging_root=recv_root)
    tid = "a1b2c3d4e5f60718"
    assert receiver.handle_meta(
        {"transfer_id": tid, "digest": digest, "total_size": total_size, "entries": entries}
    )
    stream = bytearray()
    for _rel, src in sources:
        stream.extend(src.read_bytes())
    step = 777
    for off in range(0, len(stream), step):
        assert receiver.handle_chunk(tid, bytes(stream[off : off + step])) is True
    done = receiver.handle_done(tid)
    assert done is not None
    top_levels, done_digest = done
    assert done_digest == digest
    assert len(top_levels) == 2
    assert (recv_root / tid / "alpha.txt").read_bytes() == b"ALPHA" * 100
    assert (recv_root / tid / "bundle" / "nested" / "beta.bin").read_bytes() == payload_b
    assert (recv_root / tid / "bundle" / "empty.txt").read_bytes() == b""

    # Reject traversal entry in meta
    assert (
        receiver.handle_meta(
            {
                "transfer_id": "deadbeef00112233",
                "digest": "x",
                "total_size": 1,
                "entries": [{"rel": "../escape.txt", "size": 1, "is_dir": False}],
            }
        )
        is False
    )


def test_loopback_clipboard_file_transfer_master_to_client(tmp_path):
    from core.network_client import ClientController
    from core.network_master import MasterController

    tcp_port = _free_port()
    udp_port = _free_port()
    disc_port = _free_port()

    m_cfg = AppConfig(
        device_id="file-master",
        device_name="FILE-MASTER",
        mode="master",
        pin="334455",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        clipboard_files=True,
        clipboard_max_file_mb=10,
    )
    c_cfg = AppConfig(
        device_id="file-client",
        device_name="FILE-CLIENT",
        mode="client",
        pin="334455",
        discovery_port=disc_port,
        tcp_port=tcp_port,
        udp_port=udp_port,
        manual_host="127.0.0.1",
        clipboard_files=True,
        clipboard_max_file_mb=10,
    )

    received_files: list[tuple[list[str], str | None]] = []
    master = MasterController(m_cfg, on_log=lambda _m: None, on_state_changed=lambda: None)
    client = ClientController(
        c_cfg,
        on_log=lambda _m: None,
        on_state_changed=lambda: None,
        on_masters_updated=lambda _m: None,
    )
    # Stub clipboard write so test never mutates the user's real OS clipboard
    client._clipboard.apply_remote_files = (  # type: ignore[method-assign]
        lambda paths, digest=None: received_files.append((list(paths), digest)) or True
    )

    src_dir = tmp_path / "share_folder"
    src_dir.mkdir()
    src_file = src_dir / "notes.txt"
    src_file.write_bytes(b"Connect Control LAN file copy-paste!\n" * 40)

    try:
        master.start()
        client.start(manual_host="127.0.0.1")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if client.is_connected and master.topology.get_device("file-client") is not None:
                break
            time.sleep(0.05)
        assert client.is_connected

        master._handle_local_clipboard_files([str(src_dir)], "test-digest-01")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if received_files:
                break
            time.sleep(0.05)

        assert len(received_files) == 1
        top_paths, digest = received_files[0]
        assert digest == "test-digest-01"
        assert len(top_paths) == 1
        staged_folder = Path(top_paths[0])
        assert staged_folder.name == "share_folder"
        assert (staged_folder / "notes.txt").read_bytes() == src_file.read_bytes()
    finally:
        client.stop()
        master.stop()
