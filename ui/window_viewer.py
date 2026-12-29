"""Client-side Interactive & View-Only Window Viewer for Option-A Extended Master Windows."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import time
import tkinter as tk
from typing import Callable, Dict, Optional, Tuple

try:
    from PIL import Image, ImageTk

    HAS_PIL_TK = True
except Exception:
    HAS_PIL_TK = False

from win32.display import apply_dark_titlebar

BG_VIEWPORT = "#141619"
BG_HEADER = "#1B1E23"
BG_BADGE = "#22262E"
BG_CTRL_ON = "#065F46"
FG_CTRL_ON = "#D1FAE5"
BORDER_SUBTLE = "#2E333E"
TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"
ACCENT_GREEN = "#10B981"
ACCENT_AMBER = "#F59E0B"
BTN_BG = "#2B303A"
BTN_HOVER = "#374151"

_KEYSYM_TO_VK = {
    "BackSpace": 0x08,
    "Tab": 0x09,
    "Return": 0x0D,
    "Escape": 0x1B,
    "space": 0x20,
    "Prior": 0x21,
    "Next": 0x22,
    "End": 0x23,
    "Home": 0x24,
    "Left": 0x25,
    "Up": 0x26,
    "Right": 0x27,
    "Down": 0x28,
    "Insert": 0x2D,
    "Delete": 0x2E,
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
}


def _tk_state_to_mods(state: int) -> int:
    mods = 0
    if state & 0x0001:  # Shift
        mods |= 0x1
    if state & 0x0004:  # Control
        mods |= 0x2
    if state & 0x20000 or state & 0x0008:  # Alt
        mods |= 0x4
    return mods


class RemoteWindowViewer:
    """Interactive / View-Only Toplevel window on Client displaying a live Master window stream."""

    HEADER_HEIGHT = 32

    def __init__(
        self,
        parent: tk.Tk,
        wid: int,
        title: str,
        width: int,
        height: int,
        x: int,
        y: int,
        on_user_close: Callable[[int, str], None],
        on_drag_state: Callable[[int, bool], None],
        on_window_input: Optional[Callable[[int, dict], None]] = None,
        allow_control: bool = True,
    ) -> None:
        self.wid = int(wid)
        self.title_text = title or f"Master Window #{wid}"
        self._on_user_close = on_user_close
        self._on_drag_state = on_drag_state
        self._on_window_input = on_window_input
        self._closed = False

        self._master_allows_control = bool(allow_control)
        self._user_control_enabled = bool(allow_control)

        self._last_pil_image: Optional["Image.Image"] = None
        self._last_jpeg_bytes: Optional[bytes] = None
        self._photo_ref: Optional["ImageTk.PhotoImage"] = None
        self._canvas_img_id: Optional[int] = None
        self._img_rect: Tuple[int, int, int, int] = (0, 0, max(1, int(width)), max(1, int(height)))
        self._last_move_ts: float = 0.0

        self._drag_active = False
        self._drag_off_x = 0
        self._drag_off_y = 0

        self.win = tk.Toplevel(parent)
        self.win.configure(bg=BG_VIEWPORT)
        self.win.minsize(280, 180)

        init_w = max(320, min(1920, int(width)))
        init_h = max(200, min(1080, int(height))) + self.HEADER_HEIGHT
        self.win.geometry(f"{init_w}x{init_h}{int(x):+d}{int(y):+d}")

        self._hwnd: int = 0
        self.win.update_idletasks()
        try:
            self._hwnd = int(self.win.wm_frame(), 16)
            apply_dark_titlebar(self._hwnd)
        except Exception:
            self._hwnd = 0

        # Slim draggable status bar (drag across edge back to Master to recall!)
        header = tk.Frame(self.win, bg=BG_HEADER, height=self.HEADER_HEIGHT)
        header.pack(side="top", fill="x")
        header.pack_propagate(False)

        self._dot = tk.Label(header, text="●", bg=BG_HEADER, fg=ACCENT_GREEN, font=("Segoe UI", 9))
        self._dot.pack(side="left", padx=(10, 5))

        lbl_title = tk.Label(
            header,
            text=self.title_text,
            bg=BG_HEADER,
            fg=TEXT_PRIMARY,
            font=("Segoe UI Semibold", 9),
            anchor="w",
        )
        lbl_title.pack(side="left", fill="x", expand=True)

        self._btn_mode = tk.Button(
            header,
            text="",
            bd=0,
            padx=8,
            pady=2,
            font=("Segoe UI Semibold", 7),
            cursor="hand2",
            command=self._toggle_local_control,
        )
        self._btn_mode.pack(side="left", padx=(6, 6))

        btn_return = tk.Button(
            header,
            text="↩ Return to Master",
            bg=BTN_BG,
            fg=TEXT_PRIMARY,
            activebackground=BTN_HOVER,
            activeforeground=TEXT_PRIMARY,
            bd=0,
            padx=9,
            pady=2,
            font=("Segoe UI", 8),
            cursor="hand2",
            command=self._handle_return_click,
        )
        btn_return.pack(side="right", padx=(0, 8))

        tk.Frame(self.win, bg=BORDER_SUBTLE, height=1).pack(side="top", fill="x")

        # Live viewport canvas (forwards input when Control is ON, strictly view-only when OFF)
        self._canvas = tk.Canvas(
            self.win,
            bg=BG_VIEWPORT,
            highlightthickness=0,
            bd=0,
            takefocus=1,
        )
        self._canvas.pack(side="top", fill="both", expand=True)
        self._placeholder_id = self._canvas.create_text(
            init_w // 2,
            max(80, (init_h - self.HEADER_HEIGHT) // 2),
            text="Receiving live stream from Master...",
            fill=TEXT_SECONDARY,
            font=("Segoe UI", 10),
        )
        self._canvas.bind("<Configure>", self._on_canvas_resize)

        # Interactive viewport input bindings
        self._canvas.bind("<Motion>", self._on_viewport_motion)
        self._canvas.bind("<B1-Motion>", self._on_viewport_motion)
        self._canvas.bind("<B2-Motion>", self._on_viewport_motion)
        self._canvas.bind("<B3-Motion>", self._on_viewport_motion)
        self._canvas.bind("<ButtonPress-1>", lambda e: self._on_viewport_button(e, "left", True, False))
        self._canvas.bind("<Double-Button-1>", lambda e: self._on_viewport_button(e, "left", True, True))
        self._canvas.bind("<ButtonRelease-1>", lambda e: self._on_viewport_button(e, "left", False, False))
        self._canvas.bind("<ButtonPress-2>", lambda e: self._on_viewport_button(e, "middle", True, False))
        self._canvas.bind("<ButtonRelease-2>", lambda e: self._on_viewport_button(e, "middle", False, False))
        self._canvas.bind("<ButtonPress-3>", lambda e: self._on_viewport_button(e, "right", True, False))
        self._canvas.bind("<ButtonRelease-3>", lambda e: self._on_viewport_button(e, "right", False, False))
        self._canvas.bind("<MouseWheel>", lambda e: self._on_viewport_wheel(e, False))
        self._canvas.bind("<Shift-MouseWheel>", lambda e: self._on_viewport_wheel(e, True))
        self._canvas.bind("<KeyPress>", lambda e: self._on_viewport_key(e, True))
        self._canvas.bind("<KeyRelease>", lambda e: self._on_viewport_key(e, False))

        # Allow smooth header-bar dragging (notifies Master for seamless drag-back-to-Master recall)
        for drag_widget in (header, self._dot, lbl_title):
            drag_widget.configure(cursor="fleur")
            drag_widget.bind("<ButtonPress-1>", self._on_header_drag_start)
            drag_widget.bind("<B1-Motion>", self._on_header_drag_motion)
            drag_widget.bind("<ButtonRelease-1>", self._on_header_drag_end)

        self.win.protocol("WM_DELETE_WINDOW", self._handle_wm_close)
        self._refresh_mode_badge()
        self.bring_to_front()

    def bring_to_front(self) -> None:
        """Pop the viewer above all Client windows immediately without leaving it permanently topmost."""
        if self._closed:
            return
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.attributes("-topmost", True)
            if self._hwnd:
                user32 = ctypes.windll.user32
                user32.SetWindowPos.argtypes = [
                    wintypes.HWND, wintypes.HWND,
                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                    wintypes.UINT,
                ]
                user32.SetWindowPos.restype = wintypes.BOOL
                user32.SetForegroundWindow.argtypes = [wintypes.HWND]
                user32.SetForegroundWindow.restype = wintypes.BOOL
                # HWND_TOPMOST = -1, SWP_NOMOVE|SWP_NOSIZE|SWP_SHOWWINDOW = 0x0043
                user32.SetWindowPos(
                    wintypes.HWND(self._hwnd), wintypes.HWND(-1),
                    0, 0, 0, 0, 0x0043,
                )
                user32.SetForegroundWindow(wintypes.HWND(self._hwnd))
            if self.is_control_active:
                self._canvas.focus_set()
            self.win.after(250, self._release_topmost)
        except Exception:
            pass

    def _release_topmost(self) -> None:
        if self._closed:
            return
        try:
            self.win.attributes("-topmost", False)
            if self._hwnd:
                user32 = ctypes.windll.user32
                # HWND_NOTOPMOST = -2, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE = 0x0013
                user32.SetWindowPos(
                    wintypes.HWND(self._hwnd), wintypes.HWND(-2),
                    0, 0, 0, 0, 0x0013,
                )
        except Exception:
            pass

    @property
    def is_control_active(self) -> bool:
        return bool(self._master_allows_control and self._user_control_enabled and self._on_window_input)

    def set_master_control_allowed(self, allowed: bool) -> None:
        self._master_allows_control = bool(allowed)
        if self._master_allows_control and not self._user_control_enabled:
            # Keep user's explicit View-Only choice if they toggled it off locally
            pass
        self._refresh_mode_badge()

    def _toggle_local_control(self) -> None:
        if not self._master_allows_control:
            return
        self._user_control_enabled = not self._user_control_enabled
        self._refresh_mode_badge()

    def _refresh_mode_badge(self) -> None:
        if self._closed:
            return
        if not self._master_allows_control:
            self.win.title(f"{self.title_text} — View Only (Master)")
            self._dot.configure(fg=ACCENT_AMBER)
            self._btn_mode.configure(
                text="VIEW ONLY (LOCKED)",
                bg=BG_BADGE,
                fg=TEXT_SECONDARY,
                activebackground=BG_BADGE,
                activeforeground=TEXT_SECONDARY,
                state="disabled",
                cursor="arrow",
            )
            self._canvas.configure(cursor="arrow")
        elif self._user_control_enabled:
            self.win.title(f"{self.title_text} — Interactive (Master)")
            self._dot.configure(fg=ACCENT_GREEN)
            self._btn_mode.configure(
                text="CONTROL: ON",
                bg=BG_CTRL_ON,
                fg=FG_CTRL_ON,
                activebackground=ACCENT_GREEN,
                activeforeground="#FFFFFF",
                state="normal",
                cursor="hand2",
            )
            self._canvas.configure(cursor="arrow")
        else:
            self.win.title(f"{self.title_text} — View Only (Master)")
            self._dot.configure(fg=TEXT_SECONDARY)
            self._btn_mode.configure(
                text="VIEW ONLY",
                bg=BG_BADGE,
                fg=TEXT_SECONDARY,
                activebackground=BTN_HOVER,
                activeforeground=TEXT_PRIMARY,
                state="normal",
                cursor="hand2",
            )
            self._canvas.configure(cursor="arrow")

    # ---------------- Interactive Viewport Input Forwarding ----------------

    def _canvas_to_norm(self, ex: int, ey: int) -> Optional[Tuple[float, float]]:
        x0, y0, w, h = self._img_rect
        if w <= 1 or h <= 1:
            return None
        if ex < x0 or ex > x0 + w or ey < y0 or ey > y0 + h:
            return None
        nx = max(0.0, min(1.0, (ex - x0) / float(w)))
        ny = max(0.0, min(1.0, (ey - y0) / float(h)))
        return nx, ny

    def _on_viewport_motion(self, event) -> None:
        if not self.is_control_active or self._closed:
            return
        now = time.monotonic()
        if now - self._last_move_ts < 0.016:
            return
        pos = self._canvas_to_norm(event.x, event.y)
        if pos is None:
            return
        self._last_move_ts = now
        state = int(getattr(event, "state", 0))
        self._on_window_input(
            self.wid,
            {
                "kind": "move",
                "nx": round(pos[0], 5),
                "ny": round(pos[1], 5),
                "mods": _tk_state_to_mods(state),
                "lmb": bool(state & 0x0100),
                "rmb": bool(state & 0x0400),
            },
        )

    def _on_viewport_button(self, event, btn: str, is_down: bool, is_dbl: bool) -> None:
        if not self.is_control_active or self._closed:
            return
        if is_down:
            self._canvas.focus_set()
        pos = self._canvas_to_norm(event.x, event.y)
        if pos is None:
            return
        state = int(getattr(event, "state", 0))
        self._on_window_input(
            self.wid,
            {
                "kind": "btn",
                "btn": btn,
                "down": is_down,
                "dbl": is_dbl,
                "nx": round(pos[0], 5),
                "ny": round(pos[1], 5),
                "mods": _tk_state_to_mods(state),
            },
        )

    def _on_viewport_wheel(self, event, horiz: bool) -> None:
        if not self.is_control_active or self._closed:
            return
        pos = self._canvas_to_norm(event.x, event.y)
        if pos is None:
            return
        delta = int(getattr(event, "delta", 0))
        if delta == 0:
            return
        state = int(getattr(event, "state", 0))
        self._on_window_input(
            self.wid,
            {
                "kind": "wheel",
                "delta": delta,
                "horiz": horiz,
                "nx": round(pos[0], 5),
                "ny": round(pos[1], 5),
                "mods": _tk_state_to_mods(state),
            },
        )

    def _on_viewport_key(self, event, is_down: bool) -> None:
        if not self.is_control_active or self._closed:
            return
        keysym = str(getattr(event, "keysym", ""))
        vk = _KEYSYM_TO_VK.get(keysym, int(getattr(event, "keycode", 0)))
        ch = str(getattr(event, "char", ""))
        state = int(getattr(event, "state", 0))
        if not vk and not ch:
            return
        self._on_window_input(
            self.wid,
            {
                "kind": "key",
                "vk": int(vk),
                "char": ch if is_down else "",
                "down": is_down,
                "mods": _tk_state_to_mods(state),
            },
        )

    # ---------------- Header Drag & Window Lifecycle ----------------

    def _on_header_drag_start(self, event) -> None:
        if self._closed:
            return
        self._drag_active = True
        self._drag_off_x = event.x_root - self.win.winfo_x()
        self._drag_off_y = event.y_root - self.win.winfo_y()
        self._on_drag_state(self.wid, True)

    def _on_header_drag_motion(self, event) -> None:
        if not self._drag_active or self._closed:
            return
        nx = event.x_root - self._drag_off_x
        ny = event.y_root - self._drag_off_y
        self.move_to(nx, ny)

    def _on_header_drag_end(self, _event) -> None:
        if not self._drag_active or self._closed:
            return
        self._drag_active = False
        self._on_drag_state(self.wid, False)

    def _handle_return_click(self) -> None:
        self._close_and_notify("Returned from Client")

    def _handle_wm_close(self) -> None:
        self._close_and_notify("Viewer closed on Client")

    def _close_and_notify(self, reason: str) -> None:
        if self._closed:
            return
        if self._drag_active:
            self._drag_active = False
            self._on_drag_state(self.wid, False)
        self.destroy_local()
        self._on_user_close(self.wid, reason)

    def move_to(self, x: int, y: int) -> None:
        if self._closed:
            return
        try:
            self.win.geometry(f"{int(x):+d}{int(y):+d}")
        except Exception:
            pass

    def update_frame(self, image_bytes: bytes) -> None:
        if self._closed or not HAS_PIL_TK:
            return
        try:
            self._last_jpeg_bytes = image_bytes
            img = Image.open(io.BytesIO(image_bytes))
            cw = self._canvas.winfo_width()
            ch = self._canvas.winfo_height()
            if cw > 64 and ch > 64:
                # Hint libjpeg to decode at a reduced resolution in C when downscaling
                img.draft("RGB", (cw, ch))
            img.load()
            self._last_pil_image = img
            self._render_current_image()
        except Exception:
            pass

    def _on_canvas_resize(self, _event=None) -> None:
        if self._closed:
            return
        if self._last_jpeg_bytes is not None and self._last_pil_image is not None:
            cw = self._canvas.winfo_width()
            ch = self._canvas.winfo_height()
            sw, sh = self._last_pil_image.size
            if cw > sw + 16 or ch > sh + 16:
                self.update_frame(self._last_jpeg_bytes)
                return
        if self._last_pil_image is not None:
            self._render_current_image()
        elif self._placeholder_id is not None:
            cw = max(1, self._canvas.winfo_width())
            ch = max(1, self._canvas.winfo_height())
            self._canvas.coords(self._placeholder_id, cw // 2, ch // 2)

    def _render_current_image(self) -> None:
        if self._closed or self._last_pil_image is None or not HAS_PIL_TK:
            return
        cw = self._canvas.winfo_width()
        ch = self._canvas.winfo_height()
        if cw <= 4 or ch <= 4:
            return

        src = self._last_pil_image
        sw, sh = src.size
        if sw <= 0 or sh <= 0:
            return

        # Fit preserving aspect ratio (no upscaling distortion if exact 1:1 match)
        if sw == cw and sh == ch:
            rendered = src
            tw, th = sw, sh
        else:
            scale = min(cw / float(sw), ch / float(sh))
            tw = max(1, int(round(sw * scale)))
            th = max(1, int(round(sh * scale)))
            if tw == sw and th == sh:
                rendered = src
            else:
                rendered = src.resize((tw, th), Image.Resampling.BILINEAR)

        photo = ImageTk.PhotoImage(rendered)
        self._photo_ref = photo  # Keep strong reference to prevent GC flicker

        if self._placeholder_id is not None:
            self._canvas.delete(self._placeholder_id)
            self._placeholder_id = None

        cx, cy = cw // 2, ch // 2
        self._img_rect = (cx - tw // 2, cy - th // 2, tw, th)
        if self._canvas_img_id is None:
            self._canvas_img_id = self._canvas.create_image(cx, cy, image=photo, anchor="center")
        else:
            self._canvas.itemconfigure(self._canvas_img_id, image=photo)
            self._canvas.coords(self._canvas_img_id, cx, cy)

    def destroy_local(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._last_pil_image = None
        self._last_jpeg_bytes = None
        self._photo_ref = None
        try:
            self.win.destroy()
        except Exception:
            pass


class WindowViewerManager:
    """Manages all active Interactive / View-Only Master window viewers on the Client's Tk main thread."""

    def __init__(
        self,
        parent: tk.Tk,
        on_user_close: Callable[[int, str], None],
        on_drag_state: Callable[[int, bool], None],
        on_window_input: Optional[Callable[[int, dict], None]] = None,
    ) -> None:
        self._parent = parent
        self._on_user_close = on_user_close
        self._on_drag_state = on_drag_state
        self._on_window_input = on_window_input
        self._master_allow_control: bool = True
        self._viewers: Dict[int, RemoteWindowViewer] = {}

    @property
    def active_count(self) -> int:
        return len(self._viewers)

    def set_master_control_allowed(self, allowed: bool) -> None:
        self._master_allow_control = bool(allowed)
        for viewer in self._viewers.values():
            viewer.set_master_control_allowed(self._master_allow_control)

    def open_or_update(self, info: dict) -> None:
        wid = int(info["wid"])
        allow_ctrl = bool(info.get("allow_control", self._master_allow_control))
        self._master_allow_control = allow_ctrl
        existing = self._viewers.get(wid)
        if existing is not None:
            existing.move_to(int(info.get("x", 100)), int(info.get("y", 100)))
            existing.set_master_control_allowed(allow_ctrl)
            existing.bring_to_front()
            return
        viewer = RemoteWindowViewer(
            parent=self._parent,
            wid=wid,
            title=str(info.get("title", f"Master Window #{wid}")),
            width=int(info.get("width", 960)),
            height=int(info.get("height", 600)),
            x=int(info.get("x", 100)),
            y=int(info.get("y", 100)),
            on_user_close=self._handle_viewer_closed,
            on_drag_state=self._on_drag_state,
            on_window_input=self._on_window_input,
            allow_control=allow_ctrl,
        )
        self._viewers[wid] = viewer

    def _handle_viewer_closed(self, wid: int, reason: str) -> None:
        self._viewers.pop(int(wid), None)
        self._on_user_close(int(wid), reason)

    def push_frame(self, wid: int, image_bytes: bytes) -> None:
        viewer = self._viewers.get(int(wid))
        if viewer is not None:
            viewer.update_frame(image_bytes)

    def move_window(self, wid: int, x: int, y: int) -> None:
        viewer = self._viewers.get(int(wid))
        if viewer is not None:
            viewer.move_to(x, y)

    def close_window(self, wid: int) -> None:
        viewer = self._viewers.pop(int(wid), None)
        if viewer is not None:
            viewer.destroy_local()

    def close_all(self) -> None:
        for viewer in list(self._viewers.values()):
            viewer.destroy_local()
        self._viewers.clear()
