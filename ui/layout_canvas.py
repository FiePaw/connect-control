"""Interactive multi-monitor drag-and-snap virtual topology canvas."""

from __future__ import annotations

import tkinter as tk
from typing import Callable, Dict, List, Optional, Tuple

from core.topology import DeviceNode

# Warm Charcoal dark theme tokens
BG_CANVAS = "#141619"
GRID_DOT = "#252932"
TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"
TEXT_MUTED = "#6B7280"

MASTER_FILL = "#1C2636"
MASTER_BORDER = "#3B82F6"
MASTER_ACTIVE_BORDER = "#10B981"

CLIENT_FILL = "#24262E"
CLIENT_BORDER = "#525866"
CLIENT_ACTIVE_BORDER = "#10B981"
CLIENT_DRAG_BORDER = "#F59E0B"

SNAP_LINE_COLOR = "#38BDF8"
CURSOR_GLOW = "#10B981"
CURSOR_CORE = "#FFFFFF"


class LayoutCanvas(tk.Canvas):
    """Visualizes all devices and their individual physical monitors with drag & magnetic edge snapping."""

    SNAP_THRESHOLD_PX = 20  # screen pixels

    def __init__(
        self,
        parent: tk.Widget,
        on_device_moved: Callable[[str, int, int], None],
        on_device_double_click: Optional[Callable[[str], None]] = None,
        **kwargs,
    ) -> None:
        super().__init__(
            parent,
            bg=BG_CANVAS,
            highlightthickness=0,
            bd=0,
            **kwargs,
        )
        self._on_device_moved = on_device_moved
        self._on_device_double_click = on_device_double_click

        self._devices: List[DeviceNode] = []
        self._active_device_id: str = ""
        self._cursor_pos: Optional[Tuple[str, int, int]] = None  # (device_id, local_x, local_y)
        self._interactive_drag: bool = True

        # World-to-screen transform
        self._scale: float = 0.14
        self._offset_x: float = 120.0
        self._offset_y: float = 140.0
        self._needs_auto_fit: bool = True

        # Drag state
        self._dragging_id: Optional[str] = None
        self._drag_start_mouse: Tuple[float, float] = (0.0, 0.0)
        self._drag_start_world: Tuple[int, int] = (0, 0)
        self._snap_guides: List[Tuple[str, float]] = []  # ("v"|"h", world_coord)

        # Pan state (middle or right mouse button)
        self._panning: bool = False
        self._pan_start: Tuple[float, float] = (0.0, 0.0)
        self._pan_offset_start: Tuple[float, float] = (0.0, 0.0)

        # Hitboxes for click testing: list of (x1, y1, x2, y2, device_id)
        self._device_hitboxes: List[Tuple[float, float, float, float, str]] = []

        self.bind("<Configure>", self._on_resize)
        self.bind("<ButtonPress-1>", self._on_left_down)
        self.bind("<B1-Motion>", self._on_left_drag)
        self.bind("<ButtonRelease-1>", self._on_left_up)
        self.bind("<Double-Button-1>", self._on_double_click)
        self.bind("<ButtonPress-3>", self._on_pan_down)
        self.bind("<B3-Motion>", self._on_pan_drag)
        self.bind("<ButtonRelease-3>", self._on_pan_up)
        self.bind("<MouseWheel>", self._on_mouse_wheel)

    def set_interactive(self, enabled: bool) -> None:
        self._interactive_drag = enabled

    def set_devices(self, devices: List[DeviceNode], active_device_id: str, auto_fit: bool = False) -> None:
        self._devices = devices
        self._active_device_id = active_device_id
        if auto_fit or self._needs_auto_fit:
            self.fit_view()
        else:
            self.redraw()

    def update_cursor(self, device_id: str, local_x: int, local_y: int) -> None:
        self._cursor_pos = (device_id, local_x, local_y)
        self._draw_cursor_only()

    def fit_view(self) -> None:
        w = max(self.winfo_width(), 400)
        h = max(self.winfo_height(), 280)
        if not self._devices:
            self._scale = 0.14
            self._offset_x = w * 0.5
            self._offset_y = h * 0.5
            self.redraw()
            return

        min_x = min(d.global_bounds[0] for d in self._devices)
        min_y = min(d.global_bounds[1] for d in self._devices)
        max_x = max(d.global_bounds[2] for d in self._devices)
        max_y = max(d.global_bounds[3] for d in self._devices)

        world_w = max(1, max_x - min_x)
        world_h = max(1, max_y - min_y)

        pad_x = 120
        pad_y = 120
        avail_w = max(120, w - pad_x)
        avail_h = max(100, h - pad_y)

        self._scale = max(0.04, min(0.28, min(avail_w / world_w, avail_h / world_h)))
        center_wx = (min_x + max_x) / 2.0
        center_wy = (min_y + max_y) / 2.0
        self._offset_x = (w / 2.0) - center_wx * self._scale
        self._offset_y = (h / 2.0) - center_wy * self._scale
        self._needs_auto_fit = False
        self.redraw()

    def _w2s(self, wx: float, wy: float) -> Tuple[float, float]:
        return (self._offset_x + wx * self._scale, self._offset_y + wy * self._scale)

    def _s2w(self, sx: float, sy: float) -> Tuple[float, float]:
        return ((sx - self._offset_x) / self._scale, (sy - self._offset_y) / self._scale)

    def _on_resize(self, _event) -> None:
        if self._needs_auto_fit:
            self.fit_view()
        else:
            self.redraw()

    def _on_mouse_wheel(self, event) -> None:
        factor = 1.12 if event.delta > 0 else 0.89
        new_scale = max(0.035, min(0.45, self._scale * factor))
        wx, wy = self._s2w(event.x, event.y)
        self._scale = new_scale
        self._offset_x = event.x - wx * self._scale
        self._offset_y = event.y - wy * self._scale
        self.redraw()

    def _on_pan_down(self, event) -> None:
        self._panning = True
        self._pan_start = (event.x, event.y)
        self._pan_offset_start = (self._offset_x, self._offset_y)
        self.configure(cursor="fleur")

    def _on_pan_drag(self, event) -> None:
        if not self._panning:
            return
        self._offset_x = self._pan_offset_start[0] + (event.x - self._pan_start[0])
        self._offset_y = self._pan_offset_start[1] + (event.y - self._pan_start[1])
        self.redraw()

    def _on_pan_up(self, _event) -> None:
        self._panning = False
        self.configure(cursor="")

    def _hit_device(self, sx: float, sy: float) -> Optional[DeviceNode]:
        for x1, y1, x2, y2, dev_id in reversed(self._device_hitboxes):
            if x1 <= sx <= x2 and y1 <= sy <= y2:
                for d in self._devices:
                    if d.device_id == dev_id:
                        return d
        return None

    def _on_left_down(self, event) -> None:
        if not self._interactive_drag:
            return
        dev = self._hit_device(event.x, event.y)
        if dev and not dev.is_master:
            self._dragging_id = dev.device_id
            self._drag_start_mouse = (event.x, event.y)
            self._drag_start_world = (dev.canvas_x, dev.canvas_y)
            self._snap_guides = []
            self.configure(cursor="hand2")
            self.redraw()

    def _on_left_drag(self, event) -> None:
        if not self._dragging_id:
            return
        dev = next((d for d in self._devices if d.device_id == self._dragging_id), None)
        if not dev:
            return

        dx_world = (event.x - self._drag_start_mouse[0]) / self._scale
        dy_world = (event.y - self._drag_start_mouse[1]) / self._scale
        raw_x = int(round(self._drag_start_world[0] + dx_world))
        raw_y = int(round(self._drag_start_world[1] + dy_world))

        snapped_x, snapped_y, guides = self._compute_magnetic_snap(dev, raw_x, raw_y)
        dev.canvas_x = snapped_x
        dev.canvas_y = snapped_y
        self._snap_guides = guides
        self.redraw()

    def _on_left_up(self, _event) -> None:
        if not self._dragging_id:
            return
        dev_id = self._dragging_id
        dev = next((d for d in self._devices if d.device_id == dev_id), None)
        self._dragging_id = None
        self._snap_guides = []
        self.configure(cursor="")
        if dev:
            self._on_device_moved(dev.device_id, dev.canvas_x, dev.canvas_y)
        self.redraw()

    def _on_double_click(self, event) -> None:
        if not self._on_device_double_click:
            return
        dev = self._hit_device(event.x, event.y)
        if dev:
            self._on_device_double_click(dev.device_id)

    def _compute_magnetic_snap(
        self, moving: DeviceNode, raw_x: int, raw_y: int
    ) -> Tuple[int, int, List[Tuple[str, float]]]:
        """Snap dragged client cleanly to Master or other clients' edges & alignments."""
        tol_world = self.SNAP_THRESHOLD_PX / max(0.01, self._scale)
        mw, mh = moving.width, moving.height

        best_dx: Optional[float] = None
        best_dy: Optional[float] = None
        snap_x = raw_x
        snap_y = raw_y
        guide_x: Optional[float] = None
        guide_y: Optional[float] = None

        for other in self._devices:
            if other.device_id == moving.device_id:
                continue
            ol, ot, or_, ob = other.global_bounds

            # Horizontal snap candidates (touching left/right or aligning left/right)
            x_candidates = [
                (or_, or_),            # moving.left -> other.right
                (ol - mw, ol),         # moving.right -> other.left
                (ol, ol),              # moving.left -> other.left
                (or_ - mw, or_),       # moving.right -> other.right
            ]
            for cand_x, line_x in x_candidates:
                dist = abs(raw_x - cand_x)
                if dist <= tol_world and (best_dx is None or dist < best_dx):
                    best_dx = dist
                    snap_x = int(cand_x)
                    guide_x = float(line_x)

            # Vertical snap candidates (touching top/bottom or aligning top/bottom)
            y_candidates = [
                (ob, ob),              # moving.top -> other.bottom
                (ot - mh, ot),         # moving.bottom -> other.top
                (ot, ot),              # moving.top -> other.top
                (ob - mh, ob),         # moving.bottom -> other.bottom
            ]
            for cand_y, line_y in y_candidates:
                dist = abs(raw_y - cand_y)
                if dist <= tol_world and (best_dy is None or dist < best_dy):
                    best_dy = dist
                    snap_y = int(cand_y)
                    guide_y = float(line_y)

        guides: List[Tuple[str, float]] = []
        if guide_x is not None:
            guides.append(("v", guide_x))
        if guide_y is not None:
            guides.append(("h", guide_y))
        return snap_x, snap_y, guides

    # ---------------- Rendering ----------------

    def redraw(self) -> None:
        self.delete("all")
        self._device_hitboxes.clear()

        w = max(self.winfo_width(), 10)
        h = max(self.winfo_height(), 10)

        self._draw_dot_grid(w, h)
        self._draw_snap_guides(w, h)

        for dev in self._devices:
            self._draw_device(dev)

        self._draw_cursor_only()

        # Subtle bottom-left helper hint
        hint = (
            "Drag client screens to arrange (snaps to edges) • Right-drag to pan • Scroll to zoom"
            if self._interactive_drag
            else "Local Display Topology • Right-drag to pan • Scroll to zoom"
        )
        self.create_text(
            14,
            h - 14,
            text=hint,
            fill=TEXT_MUTED,
            anchor="sw",
            font=("Segoe UI", 9),
        )

    def _draw_dot_grid(self, w: int, h: int) -> None:
        step = max(22, int(round(320 * self._scale)))
        ox = int(self._offset_x) % step
        oy = int(self._offset_y) % step
        for x in range(ox, w, step):
            for y in range(oy, h, step):
                self.create_rectangle(x, y, x + 1, y + 1, fill=GRID_DOT, outline="")

    def _draw_snap_guides(self, w: int, h: int) -> None:
        for axis, world_val in self._snap_guides:
            if axis == "v":
                sx, _ = self._w2s(world_val, 0)
                self.create_line(sx, 0, sx, h, fill=SNAP_LINE_COLOR, dash=(5, 4), width=1)
            else:
                _, sy = self._w2s(0, world_val)
                self.create_line(0, sy, w, sy, fill=SNAP_LINE_COLOR, dash=(5, 4), width=1)

    def _draw_device(self, dev: DeviceNode) -> None:
        is_active = dev.device_id == self._active_device_id
        is_dragging = dev.device_id == self._dragging_id

        gl, gt, gr, gb = dev.global_bounds
        bx1, by1 = self._w2s(gl, gt)
        bx2, by2 = self._w2s(gr, gb)

        # Outer subtle device group halo when active or dragging
        if is_active or is_dragging:
            halo_color = CLIENT_DRAG_BORDER if is_dragging else MASTER_ACTIVE_BORDER
            self.create_rectangle(
                bx1 - 4,
                by1 - 4,
                bx2 + 4,
                by2 + 4,
                outline=halo_color,
                width=2,
                dash=(4, 2) if is_dragging else (),
            )

        # Device label pill above group
        role_tag = "MASTER" if dev.is_master else "CLIENT"
        mon_n = len(dev.monitors)
        disp_str = f"{mon_n} Display" if mon_n == 1 else f"{mon_n} Displays"
        lat_str = f" • {dev.latency_ms:.0f}ms" if (not dev.is_master and dev.latency_ms > 0) else ""
        header = f"{dev.name}  [{role_tag}] • {disp_str}{lat_str}"

        header_color = MASTER_ACTIVE_BORDER if is_active else (MASTER_BORDER if dev.is_master else TEXT_SECONDARY)
        self.create_text(
            bx1,
            by1 - 10,
            text=header,
            fill=header_color,
            anchor="sw",
            font=("Segoe UI Semibold", 9),
        )

        # Draw each physical monitor inside the device
        fill = MASTER_FILL if dev.is_master else CLIENT_FILL
        if is_dragging:
            border = CLIENT_DRAG_BORDER
        elif is_active:
            border = MASTER_ACTIVE_BORDER if dev.is_master else CLIENT_ACTIVE_BORDER
        else:
            border = MASTER_BORDER if dev.is_master else CLIENT_BORDER

        for ml, mt, mr, mb, mon in dev.global_monitor_rects():
            sx1, sy1 = self._w2s(ml, mt)
            sx2, sy2 = self._w2s(mr, mb)
            # Small 1.5px visual inset between adjacent physical monitors on same device
            inset = 1.5 if len(dev.monitors) > 1 else 0
            x1, y1, x2, y2 = sx1 + inset, sy1 + inset, sx2 - inset, sy2 - inset

            self.create_rectangle(
                x1,
                y1,
                x2,
                y2,
                fill=fill,
                outline=border,
                width=2 if is_active else 1.5,
            )

            self._device_hitboxes.append((x1, y1, x2, y2, dev.device_id))

            box_w = x2 - x1
            box_h = y2 - y1
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0

            if box_w >= 54 and box_h >= 38:
                star = " ★" if mon.is_primary else ""
                self.create_text(
                    cx,
                    cy - 9,
                    text=f"Display {mon.index + 1}{star}",
                    fill=TEXT_PRIMARY,
                    font=("Segoe UI Semibold", 10 if box_w >= 110 else 8),
                )
                sub = f"{mon.width}×{mon.height}"
                if mon.scale_pct != 100 and box_w >= 105:
                    sub += f" ({mon.scale_pct}%)"
                self.create_text(
                    cx,
                    cy + 10,
                    text=sub,
                    fill=TEXT_SECONDARY,
                    font=("Segoe UI", 8),
                )
            elif box_w >= 22 and box_h >= 20:
                self.create_text(
                    cx,
                    cy,
                    text=f"{mon.index + 1}",
                    fill=TEXT_PRIMARY,
                    font=("Segoe UI Semibold", 8),
                )

    def _draw_cursor_only(self) -> None:
        self.delete("live_cursor")
        if not self._cursor_pos:
            return
        dev_id, lx, ly = self._cursor_pos
        dev = next((d for d in self._devices if d.device_id == dev_id), None)
        if not dev:
            return
        gx, gy = dev.local_to_global(lx, ly)
        sx, sy = self._w2s(gx, gy)
        self.create_oval(
            sx - 7, sy - 7, sx + 7, sy + 7,
            fill="", outline=CURSOR_GLOW, width=2, tags="live_cursor"
        )
        self.create_oval(
            sx - 3, sy - 3, sx + 3, sy + 3,
            fill=CURSOR_CORE, outline="", tags="live_cursor"
        )
