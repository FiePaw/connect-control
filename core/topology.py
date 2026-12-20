"""Unified multi-monitor virtual canvas & seamless edge-transition solver."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from win32.display import MonitorInfo


@dataclass
class DeviceNode:
    device_id: str
    name: str
    monitors: List[MonitorInfo]
    is_master: bool = False
    canvas_x: int = 0
    canvas_y: int = 0
    ip: str = "127.0.0.1"
    latency_ms: float = 0.0
    connected: bool = True

    @property
    def local_bounds(self) -> Tuple[int, int, int, int]:
        if not self.monitors:
            return (0, 0, 1920, 1080)
        min_x = min(m.left for m in self.monitors)
        min_y = min(m.top for m in self.monitors)
        max_x = max(m.right for m in self.monitors)
        max_y = max(m.bottom for m in self.monitors)
        return (min_x, min_y, max_x, max_y)

    @property
    def width(self) -> int:
        min_x, _, max_x, _ = self.local_bounds
        return max(1, max_x - min_x)

    @property
    def height(self) -> int:
        _, min_y, _, max_y = self.local_bounds
        return max(1, max_y - min_y)

    @property
    def global_bounds(self) -> Tuple[int, int, int, int]:
        return (
            self.canvas_x,
            self.canvas_y,
            self.canvas_x + self.width,
            self.canvas_y + self.height,
        )

    def local_to_global(self, lx: int, ly: int) -> Tuple[int, int]:
        min_x, min_y, _, _ = self.local_bounds
        return (self.canvas_x + (lx - min_x), self.canvas_y + (ly - min_y))

    def global_to_local(self, gx: int, gy: int) -> Tuple[int, int]:
        min_x, min_y, _, _ = self.local_bounds
        return (min_x + (gx - self.canvas_x), min_y + (gy - self.canvas_y))

    def global_monitor_rects(self) -> List[Tuple[int, int, int, int, MonitorInfo]]:
        min_x, min_y, _, _ = self.local_bounds
        rects = []
        for m in self.monitors:
            rects.append(
                (
                    self.canvas_x + (m.left - min_x),
                    self.canvas_y + (m.top - min_y),
                    self.canvas_x + (m.right - min_x),
                    self.canvas_y + (m.bottom - min_y),
                    m,
                )
            )
        return rects

    def contains_local(self, lx: int, ly: int) -> bool:
        for m in self.monitors:
            if m.left <= lx < m.right and m.top <= ly < m.bottom:
                return True
        return False

    def contains_global(self, gx: int, gy: int) -> bool:
        lx, ly = self.global_to_local(gx, gy)
        return self.contains_local(lx, ly)

    def clamp_local(self, lx: int, ly: int) -> Tuple[int, int]:
        """Clamp (lx, ly) to the closest valid pixel inside any of this device's monitors."""
        if not self.monitors:
            return (0, 0)
        if self.contains_local(lx, ly):
            return (lx, ly)

        best_pt = (self.monitors[0].left, self.monitors[0].top)
        best_dist_sq = float("inf")
        for m in self.monitors:
            cx = max(m.left, min(m.right - 1, lx))
            cy = max(m.top, min(m.bottom - 1, ly))
            d2 = (cx - lx) ** 2 + (cy - ly) ** 2
            if d2 < best_dist_sq:
                best_dist_sq = d2
                best_pt = (cx, cy)
        return best_pt

    def primary_center(self) -> Tuple[int, int]:
        for m in self.monitors:
            if m.is_primary:
                return ((m.left + m.right) // 2, (m.top + m.bottom) // 2)
        if self.monitors:
            m = self.monitors[0]
            return ((m.left + m.right) // 2, (m.top + m.bottom) // 2)
        return (960, 540)


class TopologyManager:
    """Tracks Master + all Clients on a shared virtual canvas and solves cursor transitions."""

    EDGE_TOLERANCE = 24  # px tolerance for touching edges across devices
    ENTRY_INSET = 4      # px inset inside new device edge to prevent bounce-back

    def __init__(self, master_id: str, master_name: str, master_monitors: List[MonitorInfo], master_ip: str = "127.0.0.1") -> None:
        self._lock = threading.RLock()
        self._master_id = master_id
        self._devices: Dict[str, DeviceNode] = {
            master_id: DeviceNode(
                device_id=master_id,
                name=master_name,
                monitors=list(master_monitors),
                is_master=True,
                canvas_x=0,
                canvas_y=0,
                ip=master_ip,
                connected=True,
            )
        }

    @property
    def master_id(self) -> str:
        return self._master_id

    def get_device(self, device_id: str) -> Optional[DeviceNode]:
        with self._lock:
            return self._devices.get(device_id)

    def get_all_devices(self) -> List[DeviceNode]:
        with self._lock:
            # Master first, then clients sorted by name
            master = self._devices.get(self._master_id)
            clients = sorted(
                (d for k, d in self._devices.items() if k != self._master_id),
                key=lambda d: d.name.lower(),
            )
            return ([master] if master else []) + clients

    def update_master_monitors(self, monitors: List[MonitorInfo], name: Optional[str] = None, ip: Optional[str] = None) -> None:
        with self._lock:
            m = self._devices[self._master_id]
            m.monitors = list(monitors)
            if name:
                m.name = name
            if ip:
                m.ip = ip

    def upsert_client(
        self,
        device_id: str,
        name: str,
        monitors: List[MonitorInfo],
        ip: str,
        saved_layout: Optional[Tuple[int, int]] = None,
    ) -> DeviceNode:
        with self._lock:
            existing = self._devices.get(device_id)
            if existing:
                existing.name = name
                existing.monitors = list(monitors)
                existing.ip = ip
                existing.connected = True
                return existing

            if saved_layout is not None:
                cx, cy = saved_layout
            else:
                # Auto-place cleanly to the right of the rightmost device, top-aligned
                rightmost = max(d.global_bounds[2] for d in self._devices.values())
                cx, cy = rightmost, 0

            node = DeviceNode(
                device_id=device_id,
                name=name,
                monitors=list(monitors),
                is_master=False,
                canvas_x=cx,
                canvas_y=cy,
                ip=ip,
                connected=True,
            )
            self._devices[device_id] = node
            return node

    def remove_client(self, device_id: str) -> None:
        with self._lock:
            if device_id != self._master_id:
                self._devices.pop(device_id, None)

    def set_device_position(self, device_id: str, canvas_x: int, canvas_y: int) -> None:
        with self._lock:
            dev = self._devices.get(device_id)
            if dev and not dev.is_master:
                dev.canvas_x = int(canvas_x)
                dev.canvas_y = int(canvas_y)

    def auto_arrange(self) -> Dict[str, Tuple[int, int]]:
        """Arrange all connected clients cleanly to the right of Master in a neat horizontal row."""
        with self._lock:
            master = self._devices[self._master_id]
            master.canvas_x = 0
            master.canvas_y = 0
            cursor_x = master.global_bounds[2]
            saved: Dict[str, Tuple[int, int]] = {}
            for dev in self.get_all_devices():
                if dev.is_master:
                    continue
                dev.canvas_x = cursor_x
                dev.canvas_y = 0
                saved[dev.device_id] = (dev.canvas_x, dev.canvas_y)
                cursor_x += dev.width
            return saved

    def check_master_exit(self, local_x: int, local_y: int, dx: int, dy: int) -> Optional[Tuple[str, int, int]]:
        """Check if Master's cursor pushed across a boundary into a connected Client.

        Returns (target_device_id, entry_local_x, entry_local_y) or None.
        """
        with self._lock:
            if len(self._devices) <= 1:
                return None
            master = self._devices[self._master_id]

            # Determine if cursor is at/past an outer edge while moving outward
            probe_x = local_x
            probe_y = local_y
            hit_edge = False

            if not master.contains_local(local_x, local_y):
                hit_edge = True
            else:
                # Windows often clamps cursor to [left, right-1] / [top, bottom-1].
                # Check if stepping 2px in the movement direction exits Master's monitor union.
                if dx > 0 and not master.contains_local(local_x + 2, local_y):
                    probe_x = local_x + max(self.ENTRY_INSET, dx)
                    hit_edge = True
                elif dx < 0 and not master.contains_local(local_x - 2, local_y):
                    probe_x = local_x + min(-self.ENTRY_INSET, dx)
                    hit_edge = True
                if dy > 0 and not master.contains_local(local_x, local_y + 2):
                    probe_y = local_y + max(self.ENTRY_INSET, dy)
                    hit_edge = True
                elif dy < 0 and not master.contains_local(local_x, local_y - 2):
                    probe_y = local_y + min(-self.ENTRY_INSET, dy)
                    hit_edge = True

            if not hit_edge:
                return None

            gx, gy = master.local_to_global(probe_x, probe_y)
            return self._find_neighbor_entry(self._master_id, gx, gy, dx, dy)

    def step_remote_cursor(
        self, active_device_id: str, cur_x: int, cur_y: int, dx: int, dy: int
    ) -> Tuple[str, int, int, bool]:
        """Advance cursor on active remote device by (dx, dy).

        Returns (new_device_id, new_local_x, new_local_y, switched_device).
        """
        with self._lock:
            dev = self._devices.get(active_device_id)
            if dev is None:
                m = self._devices[self._master_id]
                cx, cy = m.primary_center()
                return (self._master_id, cx, cy, True)

            nx = cur_x + dx
            ny = cur_y + dy

            # Fast path: still inside any monitor of the current device
            if dev.contains_local(nx, ny):
                return (active_device_id, nx, ny, False)

            # Check if crossing into Master or another Client
            gx, gy = dev.local_to_global(nx, ny)
            transition = self._find_neighbor_entry(active_device_id, gx, gy, dx, dy)
            if transition is not None:
                target_id, tx, ty = transition
                return (target_id, tx, ty, True)

            # No neighbor on that edge: clamp smoothly along current device's monitor union
            cx, cy = dev.clamp_local(nx, ny)
            return (active_device_id, cx, cy, False)

    def _find_neighbor_entry(
        self, from_id: str, gx: int, gy: int, dx: int, dy: int
    ) -> Optional[Tuple[str, int, int]]:
        """Find which other device owns (gx, gy), with uneven-resolution edge fallback."""
        # 1. Exact spatial match inside any neighbor's physical monitor
        for dev_id, dev in self._devices.items():
            if dev_id == from_id or not dev.connected:
                continue
            if dev.contains_global(gx, gy):
                lx, ly = dev.global_to_local(gx, gy)
                lx, ly = self._apply_entry_inset(dev, lx, ly, dx, dy)
                return (dev_id, lx, ly)

        # 2. Uneven-resolution edge fallback (e.g., crossing from 1440p bottom area into adjacent 1080p device)
        best: Optional[Tuple[float, str, int, int]] = None
        tol = self.EDGE_TOLERANCE
        for dev_id, dev in self._devices.items():
            if dev_id == from_id or not dev.connected:
                continue
            for ml, mt, mr, mb, _mon in dev.global_monitor_rects():
                # Crossing rightward into neighbor's left edge
                if dx > 0 and (ml - tol) <= gx <= (ml + tol * 2):
                    dist = 0 if mt <= gy < mb else min(abs(gy - mt), abs(gy - (mb - 1)))
                    clamped_y = max(mt, min(mb - 1, gy))
                    cand_gx = ml + self.ENTRY_INSET
                    lx, ly = dev.global_to_local(cand_gx, clamped_y)
                    lx, ly = dev.clamp_local(lx, ly)
                    if best is None or dist < best[0]:
                        best = (dist, dev_id, lx, ly)
                # Crossing leftward into neighbor's right edge
                elif dx < 0 and (mr - tol * 2) <= gx <= (mr + tol):
                    dist = 0 if mt <= gy < mb else min(abs(gy - mt), abs(gy - (mb - 1)))
                    clamped_y = max(mt, min(mb - 1, gy))
                    cand_gx = mr - 1 - self.ENTRY_INSET
                    lx, ly = dev.global_to_local(cand_gx, clamped_y)
                    lx, ly = dev.clamp_local(lx, ly)
                    if best is None or dist < best[0]:
                        best = (dist, dev_id, lx, ly)
                # Crossing downward into neighbor's top edge
                if dy > 0 and (mt - tol) <= gy <= (mt + tol * 2):
                    dist = 0 if ml <= gx < mr else min(abs(gx - ml), abs(gx - (mr - 1)))
                    clamped_x = max(ml, min(mr - 1, gx))
                    cand_gy = mt + self.ENTRY_INSET
                    lx, ly = dev.global_to_local(clamped_x, cand_gy)
                    lx, ly = dev.clamp_local(lx, ly)
                    if best is None or dist < best[0]:
                        best = (dist, dev_id, lx, ly)
                # Crossing upward into neighbor's bottom edge
                elif dy < 0 and (mb - tol * 2) <= gy <= (mb + tol):
                    dist = 0 if ml <= gx < mr else min(abs(gx - ml), abs(gx - (mr - 1)))
                    clamped_x = max(ml, min(mr - 1, gx))
                    cand_gy = mb - 1 - self.ENTRY_INSET
                    lx, ly = dev.global_to_local(clamped_x, cand_gy)
                    lx, ly = dev.clamp_local(lx, ly)
                    if best is None or dist < best[0]:
                        best = (dist, dev_id, lx, ly)

        if best is not None:
            return (best[1], best[2], best[3])
        return None

    def _apply_entry_inset(self, dev: DeviceNode, lx: int, ly: int, dx: int, dy: int) -> Tuple[int, int]:
        """Nudge cursor slightly inside target device's edge so it never immediately bounces back."""
        nx, ny = lx, ly
        if dx > 0:
            nx = lx + self.ENTRY_INSET
        elif dx < 0:
            nx = lx - self.ENTRY_INSET
        if dy > 0:
            ny = ly + self.ENTRY_INSET
        elif dy < 0:
            ny = ly - self.ENTRY_INSET
        return dev.clamp_local(nx, ny)
