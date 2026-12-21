"""Client-side View-Only Window Viewer for Option-A Extended Master Windows."""

from __future__ import annotations

import io
import tkinter as tk
from typing import Callable, Dict, Optional

try:
    from PIL import Image, ImageTk

    HAS_PIL_TK = True
except Exception:
    HAS_PIL_TK = False

from win32.display import apply_dark_titlebar

BG_VIEWPORT = "#141619"
BG_HEADER = "#1B1E23"
BG_BADGE = "#22262E"
BORDER_SUBTLE = "#2E333E"
TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"
ACCENT_GREEN = "#10B981"
BTN_BG = "#2B303A"
BTN_HOVER = "#374151"


class RemoteWindowViewer:
    """View-only Toplevel window on Client displaying a live Master window stream."""

    HEADER_HEIGHT = 30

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
    ) -> None:
        self.wid = int(wid)
        self.title_text = title or f"Master Window #{wid}"
        self._on_user_close = on_user_close
        self._on_drag_state = on_drag_state
        self._closed = False

        self._last_pil_image: Optional["Image.Image"] = None
        self._photo_ref: Optional["ImageTk.PhotoImage"] = None
        self._canvas_img_id: Optional[int] = None

        self._drag_active = False
        self._drag_off_x = 0
        self._drag_off_y = 0

        self.win = tk.Toplevel(parent)
        self.win.title(f"{self.title_text} — View Only (Master)")
        self.win.configure(bg=BG_VIEWPORT)
        self.win.minsize(280, 180)

        init_w = max(320, min(1920, int(width)))
        init_h = max(200, min(1080, int(height))) + self.HEADER_HEIGHT
        self.win.geometry(f"{init_w}x{init_h}+{int(x)}+{int(y)}")

        self.win.update_idletasks()
        try:
            hwnd = int(self.win.wm_frame(), 16)
            apply_dark_titlebar(hwnd)
        except Exception:
            pass

        # Slim draggable status bar (drag across edge back to Master to recall!)
        header = tk.Frame(self.win, bg=BG_HEADER, height=self.HEADER_HEIGHT)
        header.pack(side="top", fill="x")
        header.pack_propagate(False)

        dot = tk.Label(header, text="●", bg=BG_HEADER, fg=ACCENT_GREEN, font=("Segoe UI", 9))
        dot.pack(side="left", padx=(10, 5))

        lbl_title = tk.Label(
            header,
            text=self.title_text,
            bg=BG_HEADER,
            fg=TEXT_PRIMARY,
            font=("Segoe UI Semibold", 9),
            anchor="w",
        )
        lbl_title.pack(side="left", fill="x", expand=True)

        badge = tk.Label(
            header,
            text="VIEW ONLY • MASTER",
            bg=BG_BADGE,
            fg=TEXT_SECONDARY,
            font=("Segoe UI Semibold", 7),
            padx=7,
            pady=2,
        )
        badge.pack(side="left", padx=(6, 8))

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

        # Strictly view-only viewport canvas (no input is forwarded to Master's window)
        self._canvas = tk.Canvas(
            self.win,
            bg=BG_VIEWPORT,
            highlightthickness=0,
            bd=0,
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

        # Allow smooth header-bar dragging (notifies Master for seamless drag-back-to-Master recall)
        for drag_widget in (header, dot, lbl_title, badge):
            drag_widget.configure(cursor="fleur")
            drag_widget.bind("<ButtonPress-1>", self._on_header_drag_start)
            drag_widget.bind("<B1-Motion>", self._on_header_drag_motion)
            drag_widget.bind("<ButtonRelease-1>", self._on_header_drag_end)

        self.win.protocol("WM_DELETE_WINDOW", self._handle_wm_close)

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
            self.win.geometry(f"+{int(x)}+{int(y)}")
        except Exception:
            pass

    def update_frame(self, image_bytes: bytes) -> None:
        if self._closed or not HAS_PIL_TK:
            return
        try:
            img = Image.open(io.BytesIO(image_bytes))
            img.load()
            self._last_pil_image = img
            self._render_current_image()
        except Exception:
            pass

    def _on_canvas_resize(self, _event=None) -> None:
        if self._closed:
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
        self._photo_ref = None
        try:
            self.win.destroy()
        except Exception:
            pass


class WindowViewerManager:
    """Manages all active View-Only Master window viewers on the Client's Tk main thread."""

    def __init__(
        self,
        parent: tk.Tk,
        on_user_close: Callable[[int, str], None],
        on_drag_state: Callable[[int, bool], None],
    ) -> None:
        self._parent = parent
        self._on_user_close = on_user_close
        self._on_drag_state = on_drag_state
        self._viewers: Dict[int, RemoteWindowViewer] = {}

    @property
    def active_count(self) -> int:
        return len(self._viewers)

    def open_or_update(self, info: dict) -> None:
        wid = int(info["wid"])
        existing = self._viewers.get(wid)
        if existing is not None:
            existing.move_to(int(info.get("x", 100)), int(info.get("y", 100)))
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
