"""Pure-ctypes native Windows WASAPI Loopback (System + Per-Process) & winmm.waveOut low-latency audio streaming.

Zero third-party audio dependencies:
- Master capture:
  * All System Audio: IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole) + WASAPI Loopback
  * Extended Windows Only: ActivateAudioInterfaceAsync("VAD\\Process_Loopback") with
    PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE (Windows 10 build 20348+ / Windows 11)
- Client playback:
  * winmm.waveOut with 48 kHz, 16-bit signed stereo PCM, pooled WAVEHDR ring, live volume & mute.
"""

from __future__ import annotations

import array
import ctypes
from ctypes import wintypes
import queue
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Sequence, Set

ole32 = ctypes.windll.ole32
mmdevapi = ctypes.windll.mmdevapi
winmm = ctypes.windll.winmm

AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_BITS = 16
AUDIO_BLOCK_ALIGN = AUDIO_CHANNELS * (AUDIO_BITS // 8)  # 4 bytes per stereo frame
AUDIO_CHUNK_FRAMES = 240  # 5.0 ms at 48 kHz -> 960 bytes (fits cleanly in 1 Wi-Fi UDP MTU)
AUDIO_CHUNK_BYTES = AUDIO_CHUNK_FRAMES * AUDIO_BLOCK_ALIGN  # 960 bytes

COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 23

E_RENDER = 0
E_CONSOLE = 0

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002

AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0
VT_BLOB = 65

WAVE_FORMAT_PCM = 1
WAVE_MAPPER = 0xFFFFFFFF
WHDR_DONE = 0x00000001
WHDR_PREPARED = 0x00000002
MMSYSERR_NOERROR = 0


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, guid_str: Optional[str] = None) -> None:
        super().__init__()
        if guid_str:
            u = uuid.UUID(guid_str)
            self.Data1 = u.time_low
            self.Data2 = u.time_mid
            self.Data3 = u.time_hi_version
            tail = u.bytes[8:]
            for idx in range(8):
                self.Data4[idx] = tail[idx]


CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioClient = GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAudioCaptureClient = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
IID_IUnknown = GUID("{00000000-0000-0000-C000-000000000046}")
IID_IAgileObject = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
IID_IActivateAudioInterfaceCompletionHandler = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


class AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [
        ("TargetProcessId", wintypes.DWORD),
        ("ProcessLoopbackMode", wintypes.DWORD),
    ]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [
        ("ActivationType", wintypes.DWORD),
        ("ProcessLoopbackParams", AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS),
    ]


class BLOB(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("pBlobData", ctypes.c_void_p),
    ]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("blob", BLOB),
    ]


QI_FUNC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
ADDREF_FUNC = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
RELEASE_FUNC = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
ACTIVATE_COMPLETED_FUNC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)


class _CompletionHandlerVtbl(ctypes.Structure):
    _fields_ = [
        ("QueryInterface", QI_FUNC),
        ("AddRef", ADDREF_FUNC),
        ("Release", RELEASE_FUNC),
        ("ActivateCompleted", ACTIVATE_COMPLETED_FUNC),
    ]


class _CompletionHandlerObj(ctypes.Structure):
    _fields_ = [("lpVtbl", ctypes.POINTER(_CompletionHandlerVtbl))]


# Explicit 64-bit Win32/COM/winmm signatures
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = ctypes.c_long

mmdevapi.ActivateAudioInterfaceAsync.argtypes = [
    wintypes.LPCWSTR,
    ctypes.POINTER(GUID),
    ctypes.POINTER(PROPVARIANT),
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]
mmdevapi.ActivateAudioInterfaceAsync.restype = ctypes.c_long

winmm.waveOutOpen.argtypes = [
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.UINT,
    ctypes.POINTER(WAVEFORMATEX),
    ctypes.c_size_t,
    ctypes.c_size_t,
    wintypes.DWORD,
]
winmm.waveOutOpen.restype = wintypes.UINT
winmm.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveOutPrepareHeader.restype = wintypes.UINT
winmm.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveOutUnprepareHeader.restype = wintypes.UINT
winmm.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveOutWrite.restype = wintypes.UINT
winmm.waveOutReset.argtypes = [ctypes.c_void_p]
winmm.waveOutReset.restype = wintypes.UINT
winmm.waveOutClose.argtypes = [ctypes.c_void_p]
winmm.waveOutClose.restype = wintypes.UINT


def _make_pcm_format(sample_rate: int = AUDIO_SAMPLE_RATE, channels: int = AUDIO_CHANNELS) -> WAVEFORMATEX:
    block_align = channels * (AUDIO_BITS // 8)
    return WAVEFORMATEX(
        wFormatTag=WAVE_FORMAT_PCM,
        nChannels=channels,
        nSamplesPerSec=sample_rate,
        nAvgBytesPerSec=sample_rate * block_align,
        nBlockAlign=block_align,
        wBitsPerSample=AUDIO_BITS,
        cbSize=0,
    )


def _vtable_call(ptr: ctypes.c_void_p, index: int, restype, argtypes: list, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)
    return fn(ptr, *args)


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and ptr.value:
        try:
            _vtable_call(ptr, 2, wintypes.ULONG, [])
        except Exception:
            pass


def is_pcm_silent(pcm: bytes, threshold: int = 12) -> bool:
    """Fast check whether a 16-bit PCM chunk is effectively silent (saves LAN Wi-Fi bandwidth)."""
    if not pcm:
        return True
    if not any(pcm):
        return True
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    # Sample every 4th value for ultra-low CPU overhead
    for idx in range(0, len(samples), 4):
        v = samples[idx]
        if v > threshold or v < -threshold:
            return False
    return True


def mix_pcm_int16(chunks: Sequence[bytes]) -> bytes:
    """Mix one or more equal-length 16-bit signed PCM chunks with saturation clamping."""
    valid = [c for c in chunks if c]
    if not valid:
        return b""
    if len(valid) == 1:
        return valid[0]

    min_len = min(len(c) for c in valid)
    min_len -= min_len % 2
    if min_len <= 0:
        return b""

    acc = [0] * (min_len // 2)
    for chunk in valid:
        arr = array.array("h")
        arr.frombytes(chunk[:min_len])
        for i, s in enumerate(arr):
            acc[i] += s

    out = array.array("h", (max(-32768, min(32767, v)) for v in acc))
    return out.tobytes()


def scale_pcm_int16(pcm: bytes, volume_pct: int) -> bytes:
    """Scale 16-bit signed PCM audio by volume percentage (0..100)."""
    vol = max(0, min(100, int(volume_pct)))
    if vol >= 100 or not pcm:
        return pcm
    if vol == 0:
        return b"\x00" * len(pcm)
    usable = len(pcm) - (len(pcm) % 2)
    arr = array.array("h")
    arr.frombytes(pcm[:usable])
    scale = vol / 100.0
    scaled = array.array("h", (max(-32768, min(32767, int(s * scale))) for s in arr))
    return scaled.tobytes()


def _activate_process_loopback_client(pid: int, timeout: float = 2.0) -> Optional[ctypes.c_void_p]:
    """Activate an IAudioClient capturing ONLY the specified process tree (Windows 10 20348+ / Windows 11)."""
    done_evt = threading.Event()
    holder: Dict[str, int] = {}
    ref_cnt = [1]

    valid_iids = (
        bytes(IID_IUnknown),
        bytes(IID_IActivateAudioInterfaceCompletionHandler),
        bytes(IID_IAgileObject),
    )

    def _qi(this, riid, ppv):
        if bytes(riid.contents) in valid_iids:
            ppv[0] = this
            ref_cnt[0] += 1
            return 0
        ppv[0] = 0
        return ctypes.c_long(0x80004002).value  # E_NOINTERFACE

    def _addref(_this):
        ref_cnt[0] += 1
        return ref_cnt[0]

    def _release(_this):
        ref_cnt[0] -= 1
        return ref_cnt[0]

    def _completed(_this, op_ptr):
        hr_act = ctypes.c_long(0)
        unk_ptr = ctypes.c_void_p()
        hr_get = _vtable_call(
            ctypes.c_void_p(op_ptr),
            3,
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(hr_act),
            ctypes.byref(unk_ptr),
        )
        holder["hr_get"] = hr_get
        holder["hr_act"] = hr_act.value
        holder["ptr"] = int(unk_ptr.value or 0)
        done_evt.set()
        return 0

    qi_cb = QI_FUNC(_qi)
    ar_cb = ADDREF_FUNC(_addref)
    rel_cb = RELEASE_FUNC(_release)
    comp_cb = ACTIVATE_COMPLETED_FUNC(_completed)
    vtbl = _CompletionHandlerVtbl(qi_cb, ar_cb, rel_cb, comp_cb)
    handler_obj = _CompletionHandlerObj(ctypes.pointer(vtbl))

    act_params = AUDIOCLIENT_ACTIVATION_PARAMS()
    act_params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
    act_params.ProcessLoopbackParams.TargetProcessId = int(pid)
    act_params.ProcessLoopbackParams.ProcessLoopbackMode = PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE

    prop = PROPVARIANT()
    prop.vt = VT_BLOB
    prop.blob.cbSize = ctypes.sizeof(act_params)
    prop.blob.pBlobData = ctypes.addressof(act_params)

    async_op = ctypes.c_void_p()
    hr = mmdevapi.ActivateAudioInterfaceAsync(
        "VAD\\Process_Loopback",
        ctypes.byref(IID_IAudioClient),
        ctypes.byref(prop),
        ctypes.byref(handler_obj),
        ctypes.byref(async_op),
    )
    if hr < 0:
        return None

    try:
        if not done_evt.wait(timeout=timeout):
            return None
        if holder.get("hr_get", -1) < 0 or holder.get("hr_act", -1) < 0:
            return None
        raw_ptr = holder.get("ptr", 0)
        return ctypes.c_void_p(raw_ptr) if raw_ptr else None
    finally:
        _com_release(async_op)


def _activate_system_loopback_client() -> Optional[ctypes.c_void_p]:
    """Activate an IAudioClient for Master's default audio output device (system loopback)."""
    enum_ptr = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(CLSID_MMDeviceEnumerator),
        None,
        CLSCTX_ALL,
        ctypes.byref(IID_IMMDeviceEnumerator),
        ctypes.byref(enum_ptr),
    )
    if hr < 0 or not enum_ptr.value:
        return None

    dev_ptr = ctypes.c_void_p()
    ac_ptr = ctypes.c_void_p()
    try:
        hr = _vtable_call(
            enum_ptr,
            4,
            ctypes.c_long,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
            E_RENDER,
            E_CONSOLE,
            ctypes.byref(dev_ptr),
        )
        if hr < 0 or not dev_ptr.value:
            return None

        hr = _vtable_call(
            dev_ptr,
            3,
            ctypes.c_long,
            [ctypes.POINTER(GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioClient),
            CLSCTX_ALL,
            None,
            ctypes.byref(ac_ptr),
        )
        if hr < 0 or not ac_ptr.value:
            return None
        return ac_ptr
    finally:
        _com_release(dev_ptr)
        _com_release(enum_ptr)


class WasapiLoopbackStream:
    """Single WASAPI Loopback capture instance (either System-wide when pid=None, or Process-Tree when pid>0)."""

    def __init__(self, pid: Optional[int] = None) -> None:
        self.pid = pid
        self._ac_ptr: Optional[ctypes.c_void_p] = None
        self._cap_ptr: Optional[ctypes.c_void_p] = None
        self._buf = bytearray()
        self._started = False

    def open(self) -> bool:
        if self._started:
            return True
        ac_ptr = (
            _activate_process_loopback_client(self.pid)
            if self.pid is not None
            else _activate_system_loopback_client()
        )
        if not ac_ptr or not ac_ptr.value:
            return False

        wfx = _make_pcm_format(AUDIO_SAMPLE_RATE, AUDIO_CHANNELS)
        flags = (
            AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        )
        # 40ms buffer duration in 100-ns units
        hr = _vtable_call(
            ac_ptr,
            3,
            ctypes.c_long,
            [
                ctypes.c_int,
                wintypes.DWORD,
                ctypes.c_longlong,
                ctypes.c_longlong,
                ctypes.POINTER(WAVEFORMATEX),
                ctypes.c_void_p,
            ],
            AUDCLNT_SHAREMODE_SHARED,
            flags,
            400_000,
            0,
            ctypes.byref(wfx),
            None,
        )
        if hr < 0:
            _com_release(ac_ptr)
            return False

        cap_ptr = ctypes.c_void_p()
        hr = _vtable_call(
            ac_ptr,
            14,
            ctypes.c_long,
            [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioCaptureClient),
            ctypes.byref(cap_ptr),
        )
        if hr < 0 or not cap_ptr.value:
            _com_release(ac_ptr)
            return False

        hr = _vtable_call(ac_ptr, 10, ctypes.c_long, [])  # IAudioClient::Start
        if hr < 0:
            _com_release(cap_ptr)
            _com_release(ac_ptr)
            return False

        self._ac_ptr = ac_ptr
        self._cap_ptr = cap_ptr
        self._started = True
        return True

    def poll_chunks(self) -> List[bytes]:
        """Drain available WASAPI packets and return fixed AUDIO_CHUNK_BYTES (5ms) PCM blocks."""
        if not self._started or not self._cap_ptr:
            return []
        chunks: List[bytes] = []
        pkt_frames = wintypes.UINT(0)
        for _ in range(32):
            hr = _vtable_call(
                self._cap_ptr,
                5,
                ctypes.c_long,
                [ctypes.POINTER(wintypes.UINT)],
                ctypes.byref(pkt_frames),
            )
            if hr < 0 or pkt_frames.value == 0:
                break

            data_ptr = ctypes.c_void_p()
            num_frames = wintypes.UINT(0)
            flags = wintypes.DWORD(0)
            hr = _vtable_call(
                self._cap_ptr,
                3,
                ctypes.c_long,
                [
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(wintypes.UINT),
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ],
                ctypes.byref(data_ptr),
                ctypes.byref(num_frames),
                ctypes.byref(flags),
                None,
                None,
            )
            if hr < 0:
                break

            nbytes = int(num_frames.value) * AUDIO_BLOCK_ALIGN
            try:
                if nbytes > 0:
                    if (flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                        self._buf.extend(b"\x00" * nbytes)
                    else:
                        self._buf.extend(ctypes.string_at(data_ptr.value, nbytes))
            finally:
                _vtable_call(self._cap_ptr, 4, ctypes.c_long, [wintypes.UINT], num_frames.value)

        # Keep latency bounded: if buffer somehow grew > 40ms, drop oldest excess
        max_buf = AUDIO_CHUNK_BYTES * 8
        if len(self._buf) > max_buf:
            del self._buf[: len(self._buf) - max_buf]

        while len(self._buf) >= AUDIO_CHUNK_BYTES:
            chunks.append(bytes(self._buf[:AUDIO_CHUNK_BYTES]))
            del self._buf[:AUDIO_CHUNK_BYTES]
        return chunks

    def close(self) -> None:
        if self._ac_ptr and self._started:
            try:
                _vtable_call(self._ac_ptr, 11, ctypes.c_long, [])  # IAudioClient::Stop
            except Exception:
                pass
        _com_release(self._cap_ptr)
        _com_release(self._ac_ptr)
        self._cap_ptr = None
        self._ac_ptr = None
        self._buf.clear()
        self._started = False


class MasterAudioStreamer:
    """Manages Master->Client audio capture for 'off', 'all', and 'extended_windows' modes."""

    def __init__(
        self,
        on_audio_chunk: Callable[[Optional[str], bytes], None],
        on_log: Callable[[str], None],
    ) -> None:
        self._on_audio_chunk = on_audio_chunk
        self._on_log = on_log

        self._lock = threading.RLock()
        self._mode: str = "off"
        self._has_clients: bool = False
        self._client_pids: Dict[str, Set[int]] = {}
        self._running = False
        self._wakeup = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._process_loopback_warned = False

    def start(self, mode: str) -> None:
        with self._lock:
            self._mode = mode
            if self._running:
                self._wakeup.set()
                return
            self._running = True
            self._wakeup.clear()
        self._thread = threading.Thread(target=self._loop, name="MasterAudio", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._wakeup.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self._mode = mode
            self._wakeup.set()

    def set_targets(self, has_clients: bool, client_pids: Dict[str, Set[int]]) -> None:
        with self._lock:
            self._has_clients = bool(has_clients)
            self._client_pids = {cid: set(pids) for cid, pids in client_pids.items() if pids}
            self._wakeup.set()

    def get_status_summary(self) -> str:
        with self._lock:
            if not self._running or self._mode == "off":
                return "Off"
            if not self._has_clients:
                return "Waiting for Client"
            if self._mode == "all":
                return "Streaming All Audio"
            unique_pids = {p for pids in self._client_pids.values() for p in pids}
            if not unique_pids:
                return "Idle (no extended window)"
            return f"Streaming {len(unique_pids)} app(s)"

    def _loop(self) -> None:
        hr_co = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        com_inited = hr_co >= 0

        sys_stream: Optional[WasapiLoopbackStream] = None
        pid_streams: Dict[int, WasapiLoopbackStream] = {}
        failed_pids: Dict[int, float] = {}
        sys_retry_at: float = 0.0

        try:
            while True:
                with self._lock:
                    if not self._running:
                        break
                    mode = self._mode
                    has_clients = self._has_clients
                    client_pids = {cid: set(pids) for cid, pids in self._client_pids.items()}

                # Mode OFF or no Clients connected -> close all streams & sleep cleanly
                if mode == "off" or not has_clients:
                    if sys_stream is not None:
                        sys_stream.close()
                        sys_stream = None
                    if pid_streams:
                        for st in pid_streams.values():
                            st.close()
                        pid_streams.clear()
                    self._wakeup.clear()
                    self._wakeup.wait(timeout=0.35)
                    continue

                if mode == "all":
                    if pid_streams:
                        for st in pid_streams.values():
                            st.close()
                        pid_streams.clear()

                    now = time.monotonic()
                    if sys_stream is None and now >= sys_retry_at:
                        cand = WasapiLoopbackStream(pid=None)
                        if cand.open():
                            sys_stream = cand
                        else:
                            sys_retry_at = now + 2.0

                    if sys_stream is not None:
                        for chunk in sys_stream.poll_chunks():
                            if not is_pcm_silent(chunk):
                                self._on_audio_chunk(None, chunk)
                    time.sleep(0.005)
                    continue

                # Mode == "extended_windows"
                if sys_stream is not None:
                    sys_stream.close()
                    sys_stream = None

                needed_pids: Set[int] = {p for pids in client_pids.values() for p in pids if p > 0}
                if not needed_pids:
                    if pid_streams:
                        for st in pid_streams.values():
                            st.close()
                        pid_streams.clear()
                    self._wakeup.clear()
                    self._wakeup.wait(timeout=0.25)
                    continue

                # Close streams for PIDs no longer extended
                for old_pid in list(pid_streams.keys()):
                    if old_pid not in needed_pids:
                        pid_streams.pop(old_pid).close()

                # Open streams for newly extended PIDs
                now = time.monotonic()
                for pid in needed_pids:
                    if pid in pid_streams:
                        continue
                    if now < failed_pids.get(pid, 0.0):
                        continue
                    cand = WasapiLoopbackStream(pid=pid)
                    if cand.open():
                        pid_streams[pid] = cand
                        failed_pids.pop(pid, None)
                    else:
                        failed_pids[pid] = now + 3.0
                        if not self._process_loopback_warned:
                            self._process_loopback_warned = True
                            self._on_log(
                                "Per-window audio capture unavailable for this process/OS build; "
                                "use 'All Master Audio' mode if needed."
                            )

                # Poll chunks per PID
                pid_chunks: Dict[int, List[bytes]] = {}
                for pid, st in list(pid_streams.items()):
                    c_list = st.poll_chunks()
                    if c_list:
                        pid_chunks[pid] = c_list

                # Mix & emit per target Client
                for cid, pids in client_pids.items():
                    active_lists = [pid_chunks[p] for p in pids if p in pid_chunks]
                    if not active_lists:
                        continue
                    max_steps = max(len(lst) for lst in active_lists)
                    for step in range(max_steps):
                        step_inputs = [lst[step] for lst in active_lists if step < len(lst)]
                        mixed = mix_pcm_int16(step_inputs)
                        if mixed and not is_pcm_silent(mixed):
                            self._on_audio_chunk(cid, mixed)

                time.sleep(0.005)
        finally:
            if sys_stream is not None:
                sys_stream.close()
            for st in pid_streams.values():
                st.close()
            pid_streams.clear()
            if com_inited:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass


class _WaveSlot:
    """One prepared winmm WAVEHDR buffer slot."""

    def __init__(self, max_bytes: int) -> None:
        self.buf = ctypes.create_string_buffer(max_bytes)
        self.hdr = WAVEHDR()
        self.hdr.lpData = ctypes.addressof(self.buf)
        self.hdr.dwBufferLength = 0
        self.hdr.dwFlags = 0
        self.in_flight = False


class ClientAudioPlayer:
    """Low-latency winmm.waveOut player for 48 kHz 16-bit stereo PCM audio received over LAN UDP."""

    BATCH_BYTES = AUDIO_CHUNK_BYTES * 4  # 20ms (3840 bytes) per waveOutWrite for smooth, glitch-free playback
    NUM_SLOTS = 24

    def __init__(self, enabled: bool = True, volume: int = 100) -> None:
        self._enabled = bool(enabled)
        self._volume = max(0, min(100, int(volume)))
        self._queue: queue.Queue[Optional[bytes]] = queue.Queue(maxsize=48)
        self._running = False
        self._thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self._running

    def set_settings(self, enabled: bool, volume: int) -> None:
        self._enabled = bool(enabled)
        self._volume = max(0, min(100, int(volume)))
        if not self._enabled:
            self._drain_queue()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._drain_queue()
        self._thread = threading.Thread(target=self._play_loop, name="ClientAudioOut", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._drain_queue()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def enqueue_pcm(self, pcm: bytes) -> None:
        if not self._running or not self._enabled or not pcm or self._volume <= 0:
            return
        try:
            self._queue.put_nowait(pcm)
        except queue.Full:
            # Drop oldest packet to prevent latency buildup on Wi-Fi jitter
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(pcm)
            except Exception:
                pass

    def _drain_queue(self) -> None:
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _play_loop(self) -> None:
        hwo: Optional[ctypes.c_void_p] = None
        slots = [_WaveSlot(self.BATCH_BYTES * 2) for _ in range(self.NUM_SLOTS)]
        acc = bytearray()
        last_audio_ts = 0.0

        def _ensure_open() -> bool:
            nonlocal hwo
            if hwo is not None and hwo.value:
                return True
            handle = ctypes.c_void_p()
            wfx = _make_pcm_format(AUDIO_SAMPLE_RATE, AUDIO_CHANNELS)
            res = winmm.waveOutOpen(ctypes.byref(handle), WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0)
            if res != MMSYSERR_NOERROR or not handle.value:
                return False
            hwo = handle
            return True

        def _reclaim_done() -> None:
            if hwo is None or not hwo.value:
                return
            for slot in slots:
                if slot.in_flight and (slot.hdr.dwFlags & WHDR_DONE):
                    winmm.waveOutUnprepareHeader(hwo, ctypes.byref(slot.hdr), ctypes.sizeof(WAVEHDR))
                    slot.hdr.dwFlags = 0
                    slot.in_flight = False

        def _submit(data: bytes) -> None:
            if not data or not _ensure_open() or hwo is None:
                return
            _reclaim_done()
            free_slot = None
            for slot in slots:
                if not slot.in_flight:
                    free_slot = slot
                    break
            if free_slot is None:
                return
            scaled = scale_pcm_int16(data, self._volume)
            n = min(len(scaled), len(free_slot.buf))
            ctypes.memmove(free_slot.buf, scaled, n)
            free_slot.hdr.lpData = ctypes.addressof(free_slot.buf)
            free_slot.hdr.dwBufferLength = n
            free_slot.hdr.dwFlags = 0
            if winmm.waveOutPrepareHeader(hwo, ctypes.byref(free_slot.hdr), ctypes.sizeof(WAVEHDR)) != MMSYSERR_NOERROR:
                return
            if winmm.waveOutWrite(hwo, ctypes.byref(free_slot.hdr), ctypes.sizeof(WAVEHDR)) == MMSYSERR_NOERROR:
                free_slot.in_flight = True
            else:
                winmm.waveOutUnprepareHeader(hwo, ctypes.byref(free_slot.hdr), ctypes.sizeof(WAVEHDR))

        def _close_device() -> None:
            nonlocal hwo
            if hwo is None or not hwo.value:
                return
            try:
                winmm.waveOutReset(hwo)
                for slot in slots:
                    if slot.in_flight or (slot.hdr.dwFlags & WHDR_PREPARED):
                        winmm.waveOutUnprepareHeader(hwo, ctypes.byref(slot.hdr), ctypes.sizeof(WAVEHDR))
                    slot.in_flight = False
                    slot.hdr.dwFlags = 0
                winmm.waveOutClose(hwo)
            except Exception:
                pass
            hwo = None

        try:
            while self._running:
                try:
                    chunk = self._queue.get(timeout=0.025)
                except queue.Empty:
                    _reclaim_done()
                    # Flush any remaining partial buffer when stream pauses
                    if acc:
                        _submit(bytes(acc))
                        acc.clear()
                    # Release audio device after 5s of complete silence so PC sleep/audio switching stays clean
                    if hwo is not None and last_audio_ts > 0 and (time.monotonic() - last_audio_ts) > 5.0:
                        if all(not s.in_flight for s in slots):
                            _close_device()
                    continue

                if chunk is None:
                    break
                if not self._enabled or self._volume <= 0:
                    acc.clear()
                    continue

                last_audio_ts = time.monotonic()
                acc.extend(chunk)
                while len(acc) >= self.BATCH_BYTES:
                    _submit(bytes(acc[: self.BATCH_BYTES]))
                    del acc[: self.BATCH_BYTES]
        finally:
            _close_device()
