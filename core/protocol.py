"""Encrypted binary & JSON LAN protocol for connect-control.

TCP framing:
    [4B uint32 length][12B AES-GCM nonce][ciphertext + 16B tag]
    Plaintext: [1B msg_type][payload bytes]

UDP mouse framing:
    [4B magic b"CCv1"][12B AES-GCM nonce][ciphertext + 16B tag]
    Plaintext: [4B uint32 seq][4B int32 x][4B int32 y][1B uint8 flags]

UDP audio framing:
    [4B magic b"CCa1"][12B AES-GCM nonce][ciphertext + 16B tag]
    Plaintext: [4B uint32 seq][4B uint32 sample_rate][1B uint8 channels][PCM int16le bytes]

Window frame payload (MSG_WINDOW_FRAME):
    [4B uint32 wid][2B uint16 width][2B uint16 height][1B uint8 fmt][image bytes]
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
from functools import lru_cache
from typing import Any, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

UDP_MAGIC = b"CCv1"
UDP_AUDIO_MAGIC = b"CCa1"
DISCOVERY_MAGIC = "CC_DISC_V1"
_KDF_SALT = b"connect-control-lan-aes256gcm-v1"
MAX_TCP_FRAME_BYTES = 24 * 1024 * 1024  # 24 MB safety cap

# TCP Message types
MSG_HELLO = 1
MSG_HELLO_ACK = 2
MSG_TOPOLOGY_UPDATE = 3
MSG_MOUSE_EVENT = 4
MSG_KEY_EVENT = 5
MSG_FOCUS_CHANGE = 6
MSG_CLIPBOARD_TEXT = 7
MSG_CLIPBOARD_IMAGE = 8
MSG_PING = 9
MSG_PONG = 10
MSG_WINDOW_START = 11
MSG_WINDOW_FRAME = 12
MSG_WINDOW_STOP = 13
MSG_WINDOW_MOVE = 14
MSG_WINDOW_DRAG = 15
MSG_WINDOW_INPUT = 16
MSG_WINDOW_MODE = 17
MSG_CLIPBOARD_FILE_META = 18
MSG_CLIPBOARD_FILE_CHUNK = 19
MSG_CLIPBOARD_FILE_DONE = 20

# Chunk size for encrypted LAN clipboard file transfers (keeps TCP responsive for input)
CLIPBOARD_FILE_CHUNK_BYTES = 256 * 1024
FILE_TRANSFER_ID_BYTES = 16

# Image format tags inside MSG_WINDOW_FRAME
FRAME_FMT_JPEG = 1
FRAME_FMT_PNG = 2

_UDP_MOUSE_STRUCT = struct.Struct("!IiiB")
_UDP_AUDIO_HEADER = struct.Struct("!IIB")
_WINDOW_FRAME_HEADER = struct.Struct("!IHHB")


def pack_file_chunk(transfer_id: str, data: bytes) -> bytes:
    """Pack a clipboard file chunk: [16B ASCII transfer_id][raw bytes]."""
    tid = transfer_id.encode("ascii")
    if len(tid) != FILE_TRANSFER_ID_BYTES:
        raise ValueError(f"transfer_id must be {FILE_TRANSFER_ID_BYTES} ASCII bytes")
    return tid + data


def unpack_file_chunk(body: bytes) -> Tuple[str, bytes]:
    """Unpack a clipboard file chunk into (transfer_id, raw bytes)."""
    if len(body) < FILE_TRANSFER_ID_BYTES:
        raise ValueError("File chunk payload too short")
    tid = body[:FILE_TRANSFER_ID_BYTES].decode("ascii")
    return tid, body[FILE_TRANSFER_ID_BYTES:]


def pack_window_frame(wid: int, width: int, height: int, fmt: int, image_bytes: bytes) -> bytes:
    header = _WINDOW_FRAME_HEADER.pack(
        int(wid) & 0xFFFFFFFF,
        max(1, min(65535, int(width))),
        max(1, min(65535, int(height))),
        int(fmt) & 0xFF,
    )
    return header + image_bytes


def unpack_window_frame(body: bytes) -> Tuple[int, int, int, int, bytes]:
    if len(body) <= _WINDOW_FRAME_HEADER.size:
        raise ValueError("Window frame payload too short")
    wid, width, height, fmt = _WINDOW_FRAME_HEADER.unpack_from(body, 0)
    return wid, width, height, fmt, body[_WINDOW_FRAME_HEADER.size :]


@lru_cache(maxsize=16)
def derive_key(pin: str) -> bytes:
    """Derive a 32-byte AES-256 key from the pairing PIN."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_KDF_SALT,
        iterations=60_000,
    )
    return kdf.derive(pin.strip().encode("utf-8"))


def pin_fingerprint(pin: str) -> str:
    """Short non-reversible hash for discovery LAN matching."""
    return hashlib.sha256(f"{pin.strip()}:cc-verify-v1".encode("utf-8")).hexdigest()[:12]


class PacketCipher:
    """Lightweight AES-256-GCM packet encryptor/decryptor."""

    def __init__(self, pin: str) -> None:
        self._pin = pin
        self._aesgcm = AESGCM(derive_key(pin))

    def encrypt_tcp_frame(self, msg_type: int, payload: bytes) -> bytes:
        nonce = os.urandom(12)
        plaintext = bytes((msg_type,)) + payload
        ct = self._aesgcm.encrypt(nonce, plaintext, None)
        body = nonce + ct
        return struct.pack("!I", len(body)) + body

    def encrypt_tcp_json(self, msg_type: int, obj: dict[str, Any]) -> bytes:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return self.encrypt_tcp_frame(msg_type, raw)

    def decrypt_tcp_body(self, body: bytes) -> Tuple[int, bytes]:
        if len(body) < 12 + 16 + 1:
            raise ValueError("Encrypted TCP body too short")
        nonce = body[:12]
        ct = body[12:]
        plaintext = self._aesgcm.decrypt(nonce, ct, None)
        return plaintext[0], plaintext[1:]

    def encrypt_udp_mouse(self, seq: int, x: int, y: int, flags: int = 0) -> bytes:
        nonce = os.urandom(12)
        plaintext = _UDP_MOUSE_STRUCT.pack(seq & 0xFFFFFFFF, int(x), int(y), flags & 0xFF)
        ct = self._aesgcm.encrypt(nonce, plaintext, UDP_MAGIC)
        return UDP_MAGIC + nonce + ct

    def decrypt_udp_mouse(self, packet: bytes) -> Tuple[int, int, int, int]:
        if len(packet) < 4 + 12 + 16 + _UDP_MOUSE_STRUCT.size or not packet.startswith(UDP_MAGIC):
            raise ValueError("Invalid UDP mouse packet")
        nonce = packet[4:16]
        ct = packet[16:]
        plaintext = self._aesgcm.decrypt(nonce, ct, UDP_MAGIC)
        return _UDP_MOUSE_STRUCT.unpack(plaintext)

    def encrypt_udp_audio(self, seq: int, sample_rate: int, channels: int, pcm: bytes) -> bytes:
        nonce = os.urandom(12)
        header = _UDP_AUDIO_HEADER.pack(
            int(seq) & 0xFFFFFFFF,
            int(sample_rate) & 0xFFFFFFFF,
            int(channels) & 0xFF,
        )
        ct = self._aesgcm.encrypt(nonce, header + pcm, UDP_AUDIO_MAGIC)
        return UDP_AUDIO_MAGIC + nonce + ct

    def decrypt_udp_audio(self, packet: bytes) -> Tuple[int, int, int, bytes]:
        if len(packet) <= 4 + 12 + 16 + _UDP_AUDIO_HEADER.size or not packet.startswith(UDP_AUDIO_MAGIC):
            raise ValueError("Invalid UDP audio packet")
        nonce = packet[4:16]
        ct = packet[16:]
        plaintext = self._aesgcm.decrypt(nonce, ct, UDP_AUDIO_MAGIC)
        seq, sample_rate, channels = _UDP_AUDIO_HEADER.unpack_from(plaintext, 0)
        return seq, sample_rate, channels, plaintext[_UDP_AUDIO_HEADER.size :]


def recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from a TCP socket, raising ConnectionError on EOF."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Socket closed by peer")
        buf.extend(chunk)
    return bytes(buf)


def recv_tcp_packet(sock: socket.socket, cipher: PacketCipher) -> Tuple[int, bytes]:
    """Receive and decrypt one length-prefixed TCP frame."""
    header = recv_exact(sock, 4)
    (length,) = struct.unpack("!I", header)
    if length <= 0 or length > MAX_TCP_FRAME_BYTES:
        raise ValueError(f"Invalid TCP frame size: {length}")
    body = recv_exact(sock, length)
    return cipher.decrypt_tcp_body(body)


def send_tcp_json(sock: socket.socket, cipher: PacketCipher, msg_type: int, obj: dict[str, Any]) -> None:
    sock.sendall(cipher.encrypt_tcp_json(msg_type, obj))


def send_tcp_binary(sock: socket.socket, cipher: PacketCipher, msg_type: int, data: bytes) -> None:
    sock.sendall(cipher.encrypt_tcp_frame(msg_type, data))


def get_local_ip() -> str:
    """Best-effort LAN IPv4 address (no internet traffic sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
    finally:
        s.close()
    return ip
