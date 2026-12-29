"""Main desktop GUI for connect-control (Master & Client modes, visual multi-monitor layout, scroll & clipboard controls)."""

from __future__ import annotations

import datetime
import queue
import sys
from pathlib import Path
import tkinter as tk
from tkinter import ttk
from typing import List, Optional

from core.config import (
    AUDIO_MODE_ALL,
    AUDIO_MODE_EXTENDED,
    AUDIO_MODE_OFF,
    AppConfig,
    MAX_SCROLL_SENSITIVITY,
    MIN_SCROLL_SENSITIVITY,
    clamp_audio_volume,
    clamp_scroll_sensitivity,
    normalize_audio_mode,
)
from core.network_client import ClientController, DiscoveredMaster
from core.network_master import MasterController
from core.protocol import get_local_ip
from core.topology import DeviceNode
from ui.layout_canvas import LayoutCanvas
from ui.window_viewer import WindowViewerManager
from win32.clipboard import HAS_PIL
from win32.display import apply_dark_titlebar, get_monitors

# Warm Charcoal dark UI palette
BG_ROOT = "#141619"
BG_SIDEBAR = "#1B1E23"
BG_CARD = "#22262E"
BG_INPUT = "#171A1F"
BORDER_SUBTLE = "#2E333E"
TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"
TEXT_MUTED = "#6B7280"
ACCENT_BLUE = "#2563EB"
ACCENT_BLUE_HOVER = "#1D4ED8"
ACCENT_GREEN = "#10B981"
ACCENT_RED = "#DC2626"
ACCENT_AMBER = "#F59E0B"
BTN_SECONDARY = "#2B303A"


class ConnectControlApp:
    """Top-level Tkinter application with thread-safe UI dispatch."""

    def __init__(self, config: AppConfig, autostart: bool = False) -> None:
        self.config = config
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()

        self._master: Optional[MasterController] = None
        self._client: Optional[ClientController] = None
        self._discovered_masters: List[DiscoveredMaster] = []

        self.root = tk.Tk()
        self.root.title("Connect Control — Multi-Monitor LAN Input & Clipboard")
        self.root.geometry("1160x740")
        self.root.minsize(920, 580)
        self.root.configure(bg=BG_ROOT)

        # Set window icon (works both from source and PyInstaller --onefile bundle)
        try:
            base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
            ico_path = base_dir / "assets" / "icon.ico"
            if ico_path.exists():
                self.root.iconbitmap(default=str(ico_path))
        except Exception:
            pass

        # Apply Windows 10/11 dark titlebar & record own HWND so Master never parks itself
        self._own_hwnd: Optional[int] = None
        self.root.update_idletasks()
        try:
            hwnd = int(self.root.wm_frame(), 16)
            self._own_hwnd = hwnd
            apply_dark_titlebar(hwnd)
        except Exception:
            pass

        self._viewer_mgr = WindowViewerManager(
            self.root,
            on_user_close=self._on_viewer_closed_by_user,
            on_drag_state=self._on_viewer_drag_state,
            on_window_input=self._on_viewer_window_input,
        )

        self._setup_styles()
        self._build_ui()
        self._sync_mode_ui()
        self._refresh_canvas_preview()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(40, self._poll_ui_queue)

        if autostart:
            self.root.after(150, self._toggle_service)

    def run(self) -> None:
        self.root.mainloop()

    # ---------------- Styles & Layout ----------------

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background=BG_ROOT)
        style.configure("Sidebar.TFrame", background=BG_SIDEBAR)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=BTN_SECONDARY,
            troughcolor=BG_SIDEBAR,
            bordercolor=BG_SIDEBAR,
            arrowcolor=TEXT_MUTED,
            relief="flat",
        )

    def _build_ui(self) -> None:
        # Top Header Bar
        topbar = tk.Frame(self.root, bg=BG_SIDEBAR, height=58)
        topbar.pack(side="top", fill="x")
        topbar.pack_propagate(False)

        left_brand = tk.Frame(topbar, bg=BG_SIDEBAR)
        left_brand.pack(side="left", padx=18)

        tk.Label(
            left_brand,
            text="Connect Control",
            bg=BG_SIDEBAR,
            fg=TEXT_PRIMARY,
            font=("Segoe UI Semibold", 13),
        ).pack(side="left")

        tk.Label(
            left_brand,
            text="LAN Wi-Fi • Zero Server",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
            padx=8,
            pady=3,
        ).pack(side="left", padx=(10, 0))

        # Mode Switcher (center-left)
        mode_wrap = tk.Frame(topbar, bg=BG_INPUT, padx=3, pady=3)
        mode_wrap.pack(side="left", padx=24)

        self._mode_var = tk.StringVar(value=self.config.mode)
        self._btn_mode_master = tk.Button(
            mode_wrap,
            text="Master (Host)",
            font=("Segoe UI Semibold", 9),
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
            command=lambda: self._switch_mode("master"),
        )
        self._btn_mode_master.pack(side="left")

        self._btn_mode_client = tk.Button(
            mode_wrap,
            text="Client (Target)",
            font=("Segoe UI Semibold", 9),
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
            command=lambda: self._switch_mode("client"),
        )
        self._btn_mode_client.pack(side="left", padx=(3, 0))

        # Right Status + Start/Stop Button
        right_ctrl = tk.Frame(topbar, bg=BG_SIDEBAR)
        right_ctrl.pack(side="right", padx=18)

        self._status_dot = tk.Label(
            right_ctrl, text="●", bg=BG_SIDEBAR, fg=TEXT_MUTED, font=("Segoe UI", 11)
        )
        self._status_dot.pack(side="left", padx=(0, 6))

        self._status_label = tk.Label(
            right_ctrl,
            text="Stopped",
            bg=BG_SIDEBAR,
            fg=TEXT_SECONDARY,
            font=("Segoe UI Semibold", 9),
        )
        self._status_label.pack(side="left", padx=(0, 14))

        self._btn_toggle = tk.Button(
            right_ctrl,
            text="Start Master",
            bg=ACCENT_BLUE,
            fg="#FFFFFF",
            activebackground=ACCENT_BLUE_HOVER,
            activeforeground="#FFFFFF",
            font=("Segoe UI Semibold", 9),
            bd=0,
            padx=18,
            pady=7,
            cursor="hand2",
            command=self._toggle_service,
        )
        self._btn_toggle.pack(side="left")

        # Subtle horizontal divider
        tk.Frame(self.root, bg=BORDER_SUBTLE, height=1).pack(side="top", fill="x")

        # Main Body Split
        body = tk.Frame(self.root, bg=BG_ROOT)
        body.pack(side="top", fill="both", expand=True)

        # Left Scrollable Sidebar (prevents clipping on 580px+ heights or multiple clients)
        self._sidebar_shell = tk.Frame(body, bg=BG_SIDEBAR, width=334)
        self._sidebar_shell.pack(side="left", fill="y")
        self._sidebar_shell.pack_propagate(False)

        self._sidebar_canvas = tk.Canvas(
            self._sidebar_shell,
            bg=BG_SIDEBAR,
            highlightthickness=0,
            bd=0,
        )
        self._sidebar_scroll = ttk.Scrollbar(
            self._sidebar_shell,
            orient="vertical",
            command=self._sidebar_canvas.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self._sidebar_canvas.configure(yscrollcommand=self._sidebar_scroll.set)
        self._sidebar_canvas.pack(side="left", fill="both", expand=True)

        self._sidebar_inner = tk.Frame(self._sidebar_canvas, bg=BG_SIDEBAR)
        self._sidebar_win_id = self._sidebar_canvas.create_window(
            (0, 0), window=self._sidebar_inner, anchor="nw"
        )

        self._sidebar_inner.bind("<Configure>", self._on_sidebar_configure)
        self._sidebar_canvas.bind("<Configure>", self._on_sidebar_canvas_resize)
        self.root.bind_all("<MouseWheel>", self._on_sidebar_wheel, add="+")

        tk.Frame(body, bg=BORDER_SUBTLE, width=1).pack(side="left", fill="y")

        # Build sidebar cards
        self._build_sidebar(self._sidebar_inner)

        # Right Main Content (Canvas + Toolbar + Activity Log)
        right_main = tk.Frame(body, bg=BG_ROOT)
        right_main.pack(side="left", fill="both", expand=True)

        self._build_workspace(right_main)

    def _sidebar_wrap_px(self, extra_pad: int = 72) -> int:
        w = self._sidebar_canvas.winfo_width()
        if w <= 1:
            w = 320
        return max(170, w - extra_pad)

    def _update_sidebar_wraplengths(self) -> None:
        wrap_card = self._sidebar_wrap_px(64)
        wrap_box = self._sidebar_wrap_px(80)
        for lbl, wl in (
            (getattr(self, "_master_ip_hint_label", None), wrap_card),
            (getattr(self, "_failsafe_label", None), wrap_box),
            (getattr(self, "_empty_clients_label", None), wrap_card),
            (getattr(self, "_empty_discovered_label", None), wrap_card),
            (getattr(self, "_cast_hint_label", None), wrap_card),
            (getattr(self, "_audio_hint_label", None), wrap_card),
            (getattr(self, "_client_audio_hint_label", None), wrap_card),
        ):
            if lbl is not None and lbl.winfo_exists():
                lbl.configure(wraplength=wl)

    def _on_sidebar_configure(self, _event=None) -> None:
        self._sidebar_canvas.configure(scrollregion=self._sidebar_canvas.bbox("all"))
        req_h = self._sidebar_inner.winfo_reqheight()
        vis_h = self._sidebar_canvas.winfo_height()
        if req_h > vis_h > 1:
            if not self._sidebar_scroll.winfo_ismapped():
                self._sidebar_scroll.pack(side="right", fill="y", before=self._sidebar_canvas)
        else:
            if self._sidebar_scroll.winfo_ismapped():
                self._sidebar_scroll.pack_forget()
            self._sidebar_canvas.yview_moveto(0.0)

    def _on_sidebar_canvas_resize(self, event) -> None:
        self._sidebar_canvas.itemconfigure(self._sidebar_win_id, width=event.width)
        self._update_sidebar_wraplengths()
        self._on_sidebar_configure()

    def _is_in_sidebar(self, widget: tk.Widget | None) -> bool:
        cur = widget
        while cur is not None:
            if cur is self._sidebar_shell:
                return True
            cur = getattr(cur, "master", None)
        return False

    def _on_sidebar_wheel(self, event) -> None:
        if not self._is_in_sidebar(getattr(event, "widget", None)):
            return
        if self._sidebar_inner.winfo_reqheight() > self._sidebar_canvas.winfo_height():
            step = -1 if event.delta > 0 else 1
            self._sidebar_canvas.yview_scroll(step, "units")

    def _build_sidebar(self, parent: tk.Frame) -> None:
        pad = {"padx": 14, "pady": (12, 0)}

        # --- Card 1: Device & Pairing Security ---
        card_net = self._make_card(parent, "DEVICE & PAIRING SECURITY", **pad)

        # Local IP row
        row_ip = tk.Frame(card_net, bg=BG_CARD)
        row_ip.pack(fill="x", pady=(0, 8))
        tk.Label(row_ip, text="Local Wi-Fi IP", bg=BG_CARD, fg=TEXT_SECONDARY, font=("Segoe UI", 9)).pack(side="left")
        self._ip_label = tk.Label(
            row_ip, text=get_local_ip(), bg=BG_INPUT, fg=ACCENT_GREEN, font=("Consolas", 9, "bold"), padx=8, pady=2
        )
        self._ip_label.pack(side="right")

        # Device Name
        tk.Label(card_net, text="Device Name", bg=BG_CARD, fg=TEXT_SECONDARY, font=("Segoe UI", 8)).pack(anchor="w")
        self._name_var = tk.StringVar(value=self.config.device_name)
        name_entry = tk.Entry(
            card_net,
            textvariable=self._name_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            highlightcolor=ACCENT_BLUE,
            font=("Segoe UI", 9),
        )
        name_entry.pack(fill="x", ipady=5, pady=(3, 8))
        name_entry.bind("<FocusOut>", lambda _e: self._save_basic_fields())
        name_entry.bind("<Return>", lambda _e: self._save_basic_fields())

        # Pairing PIN (AES-256-GCM)
        pin_head = tk.Frame(card_net, bg=BG_CARD)
        pin_head.pack(fill="x")
        tk.Label(pin_head, text="Pairing PIN (AES-256-GCM)", bg=BG_CARD, fg=TEXT_SECONDARY, font=("Segoe UI", 8)).pack(side="left")

        pin_row = tk.Frame(card_net, bg=BG_CARD)
        pin_row.pack(fill="x", pady=(3, 4))

        self._pin_var = tk.StringVar(value=self.config.pin)
        self._pin_entry = tk.Entry(
            pin_row,
            textvariable=self._pin_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            highlightcolor=ACCENT_BLUE,
            font=("Consolas", 11, "bold"),
            width=12,
        )
        self._pin_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self._pin_entry.bind("<FocusOut>", lambda _e: self._save_basic_fields())
        self._pin_entry.bind("<Return>", lambda _e: self._save_basic_fields())

        tk.Button(
            pin_row,
            text="New",
            bg=BTN_SECONDARY,
            fg=TEXT_PRIMARY,
            bd=0,
            padx=10,
            pady=5,
            font=("Segoe UI", 8),
            cursor="hand2",
            command=self._regenerate_pin,
        ).pack(side="left", padx=(6, 0))

        # --- Card 2: Master/Client Dynamic Section ---
        self._card_clients = self._make_card(parent, "CONNECTED DEVICES", **pad)
        self._devices_list_frame = tk.Frame(self._card_clients, bg=BG_CARD)
        self._devices_list_frame.pack(fill="x")

        self._card_connect = self._make_card(parent, "CONNECT TO MASTER", **pad)
        self._master_ip_hint_label = tk.Label(
            self._card_connect,
            text="Master IP (leave empty for Wi-Fi auto-discover)",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
            anchor="w",
            justify="left",
            wraplength=256,
        )
        self._master_ip_hint_label.pack(fill="x", anchor="w")

        ip_row = tk.Frame(self._card_connect, bg=BG_CARD)
        ip_row.pack(fill="x", pady=(3, 8))

        self._manual_ip_var = tk.StringVar(value=self.config.manual_host)
        ip_entry = tk.Entry(
            ip_row,
            textvariable=self._manual_ip_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            highlightcolor=ACCENT_BLUE,
            font=("Consolas", 9),
        )
        ip_entry.pack(side="left", fill="x", expand=True, ipady=5)
        ip_entry.bind("<FocusOut>", lambda _e: self._save_basic_fields())
        ip_entry.bind("<Return>", lambda _e: self._apply_manual_ip())

        tk.Button(
            ip_row,
            text="Apply",
            bg=BTN_SECONDARY,
            fg=TEXT_PRIMARY,
            bd=0,
            padx=10,
            pady=5,
            font=("Segoe UI", 8),
            cursor="hand2",
            command=self._apply_manual_ip,
        ).pack(side="left", padx=(6, 0))

        tk.Label(
            self._card_connect,
            text="Discovered Masters on Wi-Fi:",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
        ).pack(anchor="w", pady=(2, 4))

        self._discovered_frame = tk.Frame(self._card_connect, bg=BG_CARD)
        self._discovered_frame.pack(fill="x")

        # --- Card 2b: Extended Windows (Option A Interactive / View-Only on Client, Master mode) ---
        self._card_cast = self._make_card(parent, "EXTENDED WINDOWS", **pad)

        self._win_cast_var = tk.BooleanVar(value=bool(self.config.window_cast_enabled and HAS_PIL))
        cast_lbl = "Drag Windows to Client Displays" if HAS_PIL else "Extend Windows (install Pillow)"
        tk.Checkbutton(
            self._card_cast,
            text=cast_lbl,
            variable=self._win_cast_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY if HAS_PIL else TEXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            state="normal" if HAS_PIL else "disabled",
            command=self._on_window_cast_toggle,
        ).pack(anchor="w")

        self._win_ctrl_var = tk.BooleanVar(value=bool(self.config.window_cast_allow_control))
        tk.Checkbutton(
            self._card_cast,
            text="Allow Client to Control Window (Click/Type)",
            variable=self._win_ctrl_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY if HAS_PIL else TEXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 8),
            state="normal" if HAS_PIL else "disabled",
            command=self._on_window_control_toggle,
        ).pack(anchor="w", pady=(2, 0))

        self._cast_hint_label = tk.Label(
            self._card_cast,
            text="Drag a window titlebar past the Client edge, or press Ctrl+Alt+W (Send) / Ctrl+Alt+Shift+W (Recall All).",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
            anchor="w",
            justify="left",
            wraplength=256,
        )
        self._cast_hint_label.pack(fill="x", anchor="w", pady=(3, 6))

        self._cast_list_frame = tk.Frame(self._card_cast, bg=BG_CARD)
        self._cast_list_frame.pack(fill="x")

        # --- Card 2c: Audio Output to Client (Master mode) ---
        self._card_audio_master = self._make_card(parent, "AUDIO OUTPUT TO CLIENT", **pad)

        audio_head = tk.Frame(self._card_audio_master, bg=BG_CARD)
        audio_head.pack(fill="x", pady=(0, 6))
        tk.Label(
            audio_head,
            text="Stream Source",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
        ).pack(side="left")
        self._audio_status_badge = tk.Label(
            audio_head,
            text="Off",
            bg=BG_INPUT,
            fg=TEXT_MUTED,
            font=("Segoe UI Semibold", 7),
            padx=7,
            pady=2,
        )
        self._audio_status_badge.pack(side="right")

        self._audio_mode_var = tk.StringVar(value=normalize_audio_mode(self.config.audio_mode))
        for val, label in (
            (AUDIO_MODE_OFF, "Off (Master speakers only)"),
            (AUDIO_MODE_EXTENDED, "Extended Windows Only (per-app)"),
            (AUDIO_MODE_ALL, "All Master Audio (system-wide)"),
        ):
            tk.Radiobutton(
                self._card_audio_master,
                text=label,
                value=val,
                variable=self._audio_mode_var,
                bg=BG_CARD,
                fg=TEXT_PRIMARY,
                selectcolor=BG_INPUT,
                activebackground=BG_CARD,
                activeforeground=TEXT_PRIMARY,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=self._on_audio_mode_change,
            ).pack(anchor="w", pady=(1, 0))

        self._audio_hint_label = tk.Label(
            self._card_audio_master,
            text="Low-latency 48 kHz encrypted UDP audio. Silent gaps use 0 KB/s.",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI", 7),
            anchor="w",
            justify="left",
            wraplength=256,
        )
        self._audio_hint_label.pack(fill="x", anchor="w", pady=(5, 0))

        # --- Card 2d: Master Audio Receiver (Client mode) ---
        self._card_audio_client = self._make_card(parent, "MASTER AUDIO RECEIVER", **pad)

        self._client_audio_var = tk.BooleanVar(value=bool(self.config.client_audio_enabled))
        tk.Checkbutton(
            self._card_audio_client,
            text="Play Audio Streamed from Master",
            variable=self._client_audio_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            command=self._on_client_audio_toggle,
        ).pack(anchor="w")

        vol_head = tk.Frame(self._card_audio_client, bg=BG_CARD)
        vol_head.pack(fill="x", pady=(6, 0))
        tk.Label(
            vol_head,
            text="Output Volume",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
        ).pack(side="left")

        self._client_vol_var = tk.IntVar(value=clamp_audio_volume(self.config.client_audio_volume))
        self._client_vol_badge = tk.Label(
            vol_head,
            text=f"{self._client_vol_var.get()}%",
            bg=BG_INPUT,
            fg=ACCENT_GREEN,
            font=("Consolas", 9, "bold"),
            padx=7,
            pady=1,
        )
        self._client_vol_badge.pack(side="right")

        self._client_vol_slider = tk.Scale(
            self._card_audio_client,
            from_=0,
            to=100,
            resolution=5,
            orient="horizontal",
            variable=self._client_vol_var,
            showvalue=False,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            troughcolor=BG_INPUT,
            activebackground=ACCENT_BLUE,
            highlightthickness=0,
            bd=0,
            sliderlength=16,
            cursor="hand2",
            command=self._on_client_vol_move,
        )
        self._client_vol_slider.pack(fill="x", pady=(4, 0))
        self._client_vol_slider.bind("<ButtonRelease-1>", self._on_client_vol_release)

        self._client_audio_hint_label = tk.Label(
            self._card_audio_client,
            text="Select 'Extended Windows Only' or 'All Master Audio' on Master to stream sound here.",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI", 7),
            anchor="w",
            justify="left",
            wraplength=256,
        )
        self._client_audio_hint_label.pack(fill="x", anchor="w", pady=(4, 0))

        # --- Card 3: Touchpad & Scroll Settings (Master mode) ---
        self._card_scroll = self._make_card(parent, "TOUCHPAD & SCROLL", **pad)

        sens_head = tk.Frame(self._card_scroll, bg=BG_CARD)
        sens_head.pack(fill="x")
        tk.Label(
            sens_head,
            text="Scroll Sensitivity",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 9),
        ).pack(side="left")

        tk.Button(
            sens_head,
            text="Reset",
            bg=BTN_SECONDARY,
            fg=TEXT_SECONDARY,
            activebackground=BG_INPUT,
            activeforeground=TEXT_PRIMARY,
            bd=0,
            padx=7,
            pady=2,
            font=("Segoe UI", 7),
            cursor="hand2",
            command=self._reset_scroll_sensitivity,
        ).pack(side="right", padx=(6, 0))

        self._scroll_sens_var = tk.DoubleVar(value=clamp_scroll_sensitivity(self.config.scroll_sensitivity))
        self._scroll_sens_badge = tk.Label(
            sens_head,
            text=f"{self._scroll_sens_var.get():.1f}x",
            bg=BG_INPUT,
            fg=ACCENT_GREEN,
            font=("Consolas", 9, "bold"),
            padx=7,
            pady=1,
        )
        self._scroll_sens_badge.pack(side="right")

        self._scroll_slider = tk.Scale(
            self._card_scroll,
            from_=MIN_SCROLL_SENSITIVITY,
            to=MAX_SCROLL_SENSITIVITY,
            resolution=0.1,
            orient="horizontal",
            variable=self._scroll_sens_var,
            showvalue=False,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            troughcolor=BG_INPUT,
            activebackground=ACCENT_BLUE,
            highlightthickness=0,
            bd=0,
            sliderlength=16,
            cursor="hand2",
            command=self._on_scroll_slider_move,
        )
        self._scroll_slider.pack(fill="x", pady=(6, 0))
        self._scroll_slider.bind("<ButtonRelease-1>", self._on_scroll_slider_release)

        ticks = tk.Frame(self._card_scroll, bg=BG_CARD)
        ticks.pack(fill="x", pady=(1, 8))
        tk.Label(ticks, text="0.2x Slow", bg=BG_CARD, fg=TEXT_MUTED, font=("Segoe UI", 7)).pack(side="left")
        tk.Label(ticks, text="1.0x", bg=BG_CARD, fg=TEXT_MUTED, font=("Segoe UI", 7)).pack(side="left", padx=(42, 0))
        tk.Label(ticks, text="4.0x Fast", bg=BG_CARD, fg=TEXT_MUTED, font=("Segoe UI", 7)).pack(side="right")

        self._scroll_rev_var = tk.BooleanVar(value=bool(self.config.scroll_reverse))
        tk.Checkbutton(
            self._card_scroll,
            text="Reverse / Natural Scroll (Touchpad)",
            variable=self._scroll_rev_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            command=self._on_scroll_reverse_toggle,
        ).pack(anchor="w")

        self._game_lock_var = tk.BooleanVar(value=bool(self.config.game_cursor_lock_guard))
        tk.Checkbutton(
            self._card_scroll,
            text="Lock to Master in Games (Auto Cursor-Lock)",
            variable=self._game_lock_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 8),
            command=self._on_game_lock_toggle,
        ).pack(anchor="w", pady=(6, 0))

        # --- Card 4: Shared Clipboard & Safety ---
        self._card_feat = self._make_card(parent, "SHARED CLIPBOARD & SAFETY", padx=14, pady=(12, 14))
        card_feat = self._card_feat

        self._clip_text_var = tk.BooleanVar(value=self.config.clipboard_text)
        self._clip_img_var = tk.BooleanVar(value=self.config.clipboard_images and HAS_PIL)
        self._clip_files_var = tk.BooleanVar(value=bool(self.config.clipboard_files))

        tk.Checkbutton(
            card_feat,
            text="Sync Clipboard Text (Ctrl+C / Ctrl+V)",
            variable=self._clip_text_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            command=self._on_clipboard_toggle,
        ).pack(anchor="w")

        img_label = "Sync Clipboard Images (Screenshots)" if HAS_PIL else "Sync Images (install Pillow)"
        cb_img = tk.Checkbutton(
            card_feat,
            text=img_label,
            variable=self._clip_img_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY if HAS_PIL else TEXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            state="normal" if HAS_PIL else "disabled",
            command=self._on_clipboard_toggle,
        )
        cb_img.pack(anchor="w", pady=(3, 3))

        tk.Checkbutton(
            card_feat,
            text="Sync Clipboard Files (Explorer Copy/Paste)",
            variable=self._clip_files_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            command=self._on_clipboard_toggle,
        ).pack(anchor="w", pady=(0, 8))

        self._failsafe_label = tk.Label(
            card_feat,
            text="Failsafe: Ctrl + Alt + Esc (Return to Master)\nLock Master: Ctrl + Alt + L (Toggle Game Lock)",
            bg=BG_INPUT,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
            anchor="w",
            justify="left",
            wraplength=244,
            padx=8,
            pady=6,
        )
        self._failsafe_label.pack(fill="x")

    def _make_card(self, parent: tk.Widget, title: str, **pack_kw) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=BG_CARD,
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            padx=12,
            pady=10,
        )
        outer.pack(fill="x", **pack_kw)
        tk.Label(
            outer,
            text=title,
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI Semibold", 8),
        ).pack(anchor="w", pady=(0, 8))
        return outer

    def _build_workspace(self, parent: tk.Frame) -> None:
        # Canvas Toolbar
        toolbar = tk.Frame(parent, bg=BG_SIDEBAR, height=44)
        toolbar.pack(side="top", fill="x")
        toolbar.pack_propagate(False)

        self._canvas_title = tk.Label(
            toolbar,
            text="Virtual Multi-Monitor Layout",
            bg=BG_SIDEBAR,
            fg=TEXT_PRIMARY,
            font=("Segoe UI Semibold", 10),
        )
        self._canvas_title.pack(side="left", padx=16)

        btn_cfg = {
            "bg": BTN_SECONDARY,
            "fg": TEXT_PRIMARY,
            "bd": 0,
            "padx": 11,
            "pady": 5,
            "font": ("Segoe UI", 8),
            "cursor": "hand2",
        }

        tk.Button(toolbar, text="Fit View", command=lambda: self.canvas.fit_view(), **btn_cfg).pack(
            side="right", padx=(6, 14)
        )
        self._btn_arrange = tk.Button(
            toolbar, text="Auto-Arrange", command=self._auto_arrange, **btn_cfg
        )
        self._btn_arrange.pack(side="right", padx=4)

        tk.Button(
            toolbar, text="Refresh Displays", command=self._refresh_displays, **btn_cfg
        ).pack(side="right", padx=4)

        tk.Frame(parent, bg=BORDER_SUBTLE, height=1).pack(side="top", fill="x")

        # Interactive Multi-Monitor Canvas
        self.canvas = LayoutCanvas(
            parent,
            on_device_moved=self._on_canvas_device_moved,
            on_device_double_click=self._on_canvas_device_double_click,
        )
        self.canvas.pack(side="top", fill="both", expand=True)

        # Bottom Activity Log Panel
        tk.Frame(parent, bg=BORDER_SUBTLE, height=1).pack(side="top", fill="x")
        log_frame = tk.Frame(parent, bg=BG_SIDEBAR, height=135)
        log_frame.pack(side="bottom", fill="x")
        log_frame.pack_propagate(False)

        log_head = tk.Frame(log_frame, bg=BG_SIDEBAR)
        log_head.pack(fill="x", padx=14, pady=(6, 2))
        tk.Label(
            log_head, text="ACTIVITY LOG", bg=BG_SIDEBAR, fg=TEXT_MUTED, font=("Segoe UI Semibold", 8)
        ).pack(side="left")

        tk.Button(
            log_head,
            text="Clear",
            bg=BG_SIDEBAR,
            fg=TEXT_SECONDARY,
            bd=0,
            font=("Segoe UI", 8),
            cursor="hand2",
            command=self._clear_log,
        ).pack(side="right")

        self._log_text = tk.Text(
            log_frame,
            bg=BG_INPUT,
            fg=TEXT_SECONDARY,
            font=("Consolas", 8),
            bd=0,
            padx=12,
            pady=6,
            state="disabled",
            wrap="word",
        )
        self._log_text.pack(fill="both", expand=True, padx=12, pady=(0, 8))

    # ---------------- Mode & Service Lifecycle ----------------

    def _is_any_running(self) -> bool:
        return bool((self._master and self._master.is_running) or (self._client and self._client.is_running))

    def _switch_mode(self, mode: str) -> None:
        if self._mode_var.get() == mode:
            return
        if self._is_any_running():
            self._stop_active_service()
        self._mode_var.set(mode)
        self.config.mode = mode
        self.config.save()
        self._sync_mode_ui()
        self._refresh_canvas_preview()

    def _sync_mode_ui(self) -> None:
        mode = self._mode_var.get()
        running = self._is_any_running()

        if mode == "master":
            self._btn_mode_master.configure(bg=ACCENT_BLUE, fg="#FFFFFF")
            self._btn_mode_client.configure(bg=BG_INPUT, fg=TEXT_SECONDARY)
            self._card_connect.pack_forget()
            self._card_audio_client.pack_forget()
            self._card_clients.pack(fill="x", padx=14, pady=(12, 0), before=self._card_feat)
            self._card_cast.pack(fill="x", padx=14, pady=(12, 0), before=self._card_feat)
            self._card_audio_master.pack(fill="x", padx=14, pady=(12, 0), before=self._card_feat)
            self._card_scroll.pack(fill="x", padx=14, pady=(12, 0), before=self._card_feat)
            self._btn_arrange.pack(side="right", padx=4)
            self.canvas.set_interactive(True)
            self._canvas_title.configure(text="Virtual Multi-Monitor Layout (Drag Clients to Snap)")
            self._btn_toggle.configure(
                text="Stop Master" if running else "Start Master",
                bg=ACCENT_RED if running else ACCENT_BLUE,
            )
        else:
            self._btn_mode_client.configure(bg=ACCENT_BLUE, fg="#FFFFFF")
            self._btn_mode_master.configure(bg=BG_INPUT, fg=TEXT_SECONDARY)
            self._card_clients.pack_forget()
            self._card_cast.pack_forget()
            self._card_audio_master.pack_forget()
            self._card_scroll.pack_forget()
            self._card_connect.pack(fill="x", padx=14, pady=(12, 0), before=self._card_feat)
            self._card_audio_client.pack(fill="x", padx=14, pady=(12, 0), before=self._card_feat)
            self._btn_arrange.pack_forget()
            self.canvas.set_interactive(False)
            self._canvas_title.configure(text="Client Local Displays (Auto-Reported to Master)")
            self._btn_toggle.configure(
                text="Disconnect" if running else "Start Client",
                bg=ACCENT_RED if running else ACCENT_BLUE,
            )

        self._render_sidebar_lists()
        self.root.after_idle(self._on_sidebar_configure)

    def _toggle_service(self) -> None:
        self._save_basic_fields()
        if self._is_any_running():
            self._stop_active_service()
            return

        mode = self._mode_var.get()
        try:
            if mode == "master":
                self._master = MasterController(
                    config=self.config,
                    on_log=self._enqueue_log,
                    on_state_changed=self._enqueue_state_refresh,
                    on_cursor_update=self._enqueue_cursor_update,
                    own_hwnd=self._own_hwnd,
                )
                self._master.start()
            else:
                self._client = ClientController(
                    config=self.config,
                    on_log=self._enqueue_log,
                    on_state_changed=self._enqueue_state_refresh,
                    on_masters_updated=self._enqueue_masters_update,
                    on_window_start=self._enqueue_window_start,
                    on_window_frame=self._enqueue_window_frame,
                    on_window_move=self._enqueue_window_move,
                    on_window_stop=self._enqueue_window_stop,
                    on_window_mode=self._enqueue_window_mode,
                )
                self._client.start(manual_host=self._manual_ip_var.get())
        except Exception as exc:
            self._append_log(f"Error starting {mode}: {exc}")
            self._stop_active_service()
        self._sync_mode_ui()
        self._refresh_ui_state()

    def _stop_active_service(self) -> None:
        if self._master:
            self._master.stop()
            self._master = None
        if self._client:
            self._client.stop()
            self._client = None
        self._viewer_mgr.close_all()
        self._discovered_masters.clear()
        self._sync_mode_ui()
        self._refresh_ui_state()

    # ---------------- UI Actions ----------------

    def _save_basic_fields(self) -> None:
        name = self._name_var.get().strip()
        if name:
            self.config.device_name = name
        old_pin = self.config.pin
        pin = self._pin_var.get().strip()
        pin_changed = len(pin) >= 4 and pin != old_pin
        if len(pin) >= 4:
            self.config.pin = pin
        self.config.manual_host = self._manual_ip_var.get().strip()
        self.config.scroll_sensitivity = clamp_scroll_sensitivity(self._scroll_sens_var.get())
        self.config.scroll_reverse = bool(self._scroll_rev_var.get())
        self.config.save()

        if pin_changed:
            if self._client and self._client.is_running:
                self._client.update_pin(pin)
                self._append_log(f"Pairing PIN updated to {pin} (applied immediately, reconnecting...)")
            elif self._master and self._master.is_running:
                self._master.update_pin(pin)
                self._append_log(f"Pairing PIN updated to {pin} (active immediately)")

    def _regenerate_pin(self) -> None:
        new_pin = self.config.regenerate_pin()
        self._pin_var.set(new_pin)
        if self._master and self._master.is_running:
            self._master.update_pin(new_pin)
            self._append_log(f"Generated new Pairing PIN: {new_pin} (active immediately)")
        elif self._client and self._client.is_running:
            self._client.update_pin(new_pin)
            self._append_log(f"Generated new Pairing PIN: {new_pin} (applied immediately)")
        else:
            self._append_log(f"Generated new Pairing PIN: {new_pin}")

    def _apply_manual_ip(self) -> None:
        self._save_basic_fields()
        host = self._manual_ip_var.get().strip()
        if self._client and self._client.is_running:
            self._client.set_target_master(host)
            self._append_log(f"Target Master set to: {host or 'Auto-discover on Wi-Fi'}")

    def _on_scroll_slider_move(self, val: str) -> None:
        sens = clamp_scroll_sensitivity(float(val))
        self._scroll_sens_badge.configure(text=f"{sens:.1f}x")
        rev = bool(self._scroll_rev_var.get())
        if self._master:
            self._master.update_scroll_settings(sens, rev, persist=False)
        else:
            self.config.scroll_sensitivity = sens

    def _on_scroll_slider_release(self, _event=None) -> None:
        sens = clamp_scroll_sensitivity(self._scroll_sens_var.get())
        rev = bool(self._scroll_rev_var.get())
        self._scroll_sens_badge.configure(text=f"{sens:.1f}x")
        if self._master:
            self._master.update_scroll_settings(sens, rev, persist=True)
        else:
            self.config.scroll_sensitivity = sens
            self.config.scroll_reverse = rev
            self.config.save()
        self._append_log(f"Scroll sensitivity set to {sens:.1f}x")

    def _reset_scroll_sensitivity(self) -> None:
        self._scroll_sens_var.set(1.0)
        self._scroll_sens_badge.configure(text="1.0x")
        rev = bool(self._scroll_rev_var.get())
        if self._master:
            self._master.update_scroll_settings(1.0, rev, persist=True)
        else:
            self.config.scroll_sensitivity = 1.0
            self.config.save()
        self._append_log("Scroll sensitivity reset to 1.0x")

    def _on_scroll_reverse_toggle(self) -> None:
        sens = clamp_scroll_sensitivity(self._scroll_sens_var.get())
        rev = bool(self._scroll_rev_var.get())
        if self._master:
            self._master.update_scroll_settings(sens, rev, persist=True)
        else:
            self.config.scroll_sensitivity = sens
            self.config.scroll_reverse = rev
            self.config.save()
        mode_lbl = "Reverse / Natural" if rev else "Standard"
        self._append_log(f"Scroll direction set to {mode_lbl}")

    def _on_game_lock_toggle(self) -> None:
        enabled = bool(self._game_lock_var.get())
        if self._master:
            self._master.update_game_cursor_lock_guard(enabled)
        else:
            self.config.game_cursor_lock_guard = enabled
            self.config.save()
        self._append_log(f"Game Cursor-Lock Guard {'enabled' if enabled else 'disabled'}")

    def _on_window_cast_toggle(self) -> None:
        enabled = bool(self._win_cast_var.get())
        allow_ctrl = bool(self._win_ctrl_var.get())
        if self._master:
            self._master.update_window_cast_settings(enabled, allow_control=allow_ctrl)
        else:
            self.config.window_cast_enabled = enabled
            self.config.window_cast_allow_control = allow_ctrl
            self.config.save()
        self._append_log(f"Extended Windows {'enabled' if enabled else 'disabled'}")

    def _on_window_control_toggle(self) -> None:
        enabled = bool(self._win_cast_var.get())
        allow_ctrl = bool(self._win_ctrl_var.get())
        if self._master:
            self._master.update_window_cast_settings(enabled, allow_control=allow_ctrl)
        else:
            self.config.window_cast_allow_control = allow_ctrl
            self.config.save()
        mode_lbl = "Interactive Control ON" if allow_ctrl else "View-Only (Locked)"
        self._append_log(f"Extended Window mode: {mode_lbl}")

    def _on_audio_mode_change(self) -> None:
        mode = normalize_audio_mode(self._audio_mode_var.get())
        if self._master:
            self._master.update_audio_mode(mode)
        else:
            self.config.audio_mode = mode
            self.config.save()
        labels = {
            AUDIO_MODE_OFF: "Off",
            AUDIO_MODE_EXTENDED: "Extended Windows Only",
            AUDIO_MODE_ALL: "All Master Audio",
        }
        self._append_log(f"Audio output to Client: {labels.get(mode, mode)}")
        self._refresh_audio_badge()

    def _on_client_audio_toggle(self) -> None:
        enabled = bool(self._client_audio_var.get())
        vol = clamp_audio_volume(self._client_vol_var.get())
        if self._client:
            self._client.update_audio_settings(enabled, vol, persist=True)
        else:
            self.config.client_audio_enabled = enabled
            self.config.client_audio_volume = vol
            self.config.save()
        self._append_log(f"Client audio receiver {'unmuted' if enabled else 'muted'}")

    def _on_client_vol_move(self, val: str) -> None:
        vol = clamp_audio_volume(int(float(val)))
        self._client_vol_badge.configure(text=f"{vol}%")
        enabled = bool(self._client_audio_var.get())
        if self._client:
            self._client.update_audio_settings(enabled, vol, persist=False)
        else:
            self.config.client_audio_volume = vol

    def _on_client_vol_release(self, _event=None) -> None:
        vol = clamp_audio_volume(self._client_vol_var.get())
        self._client_vol_badge.configure(text=f"{vol}%")
        enabled = bool(self._client_audio_var.get())
        if self._client:
            self._client.update_audio_settings(enabled, vol, persist=True)
        else:
            self.config.client_audio_enabled = enabled
            self.config.client_audio_volume = vol
            self.config.save()
        self._append_log(f"Client audio volume set to {vol}%")

    def _recall_single_window(self, wid: int) -> None:
        if self._master and self._master.is_running:
            self._master.recall_window(wid, reason="Recalled from Master UI")

    def _recall_all_windows(self) -> None:
        if self._master and self._master.is_running:
            self._master.recall_all_windows(reason="Recalled All from Master UI")

    def _on_viewer_closed_by_user(self, wid: int, reason: str) -> None:
        if self._client and self._client.is_running:
            self._client.notify_window_closed(wid, reason=reason)

    def _on_viewer_drag_state(self, wid: int, dragging: bool) -> None:
        if self._client and self._client.is_running:
            self._client.notify_window_drag(wid, dragging)

    def _on_viewer_window_input(self, wid: int, event: dict) -> None:
        if self._client and self._client.is_running:
            self._client.send_window_input(wid, event)

    def _on_clipboard_toggle(self) -> None:
        t = bool(self._clip_text_var.get())
        img = bool(self._clip_img_var.get())
        files = bool(self._clip_files_var.get())
        if self._master:
            self._master.update_clipboard_settings(t, img, files)
        elif self._client:
            self._client.update_clipboard_settings(t, img, files)
        else:
            self.config.clipboard_text = t
            self.config.clipboard_images = img
            self.config.clipboard_files = files
            self.config.save()

    def _refresh_displays(self) -> None:
        self._ip_label.configure(text=get_local_ip())
        if self._master and self._master.is_running:
            mons = self._master.refresh_local_displays()
            self._append_log(f"Refreshed Master displays: {len(mons)} monitor(s)")
        elif self._client and self._client.is_running:
            mons = self._client.refresh_local_displays()
            self._append_log(f"Refreshed Client displays: {len(mons)} monitor(s)")
        else:
            mons = get_monitors()
            self._append_log(f"Detected {len(mons)} local display(s)")
            self._refresh_canvas_preview()
        self.canvas.fit_view()

    def _auto_arrange(self) -> None:
        if not self._master:
            return
        saved = self._master.topology.auto_arrange()
        for dev_id, (x, y) in saved.items():
            self.config.set_layout(dev_id, x, y)
        self.canvas.set_devices(
            self._master.topology.get_all_devices(),
            self._master.active_device_id,
            auto_fit=True,
        )
        self._append_log("Auto-arranged connected displays.")

    def _on_canvas_device_moved(self, device_id: str, canvas_x: int, canvas_y: int) -> None:
        if self._master:
            self._master.topology.set_device_position(device_id, canvas_x, canvas_y)
            self.config.set_layout(device_id, canvas_x, canvas_y)
            dev = self._master.topology.get_device(device_id)
            if dev:
                self._append_log(f"Saved layout for {dev.name} at ({canvas_x}, {canvas_y})")

    def _on_canvas_device_double_click(self, device_id: str) -> None:
        if self._master and self._master.is_running:
            self._master.jump_to_device(device_id)

    # ---------------- Thread-Safe UI Updates ----------------

    def _enqueue_log(self, msg: str) -> None:
        self._ui_queue.put(("log", msg))

    def _enqueue_state_refresh(self) -> None:
        self._ui_queue.put(("state", None))

    def _enqueue_cursor_update(self, device_id: str, x: int, y: int) -> None:
        self._ui_queue.put(("cursor", (device_id, x, y)))

    def _enqueue_masters_update(self, masters: List[DiscoveredMaster]) -> None:
        self._ui_queue.put(("masters", masters))

    def _enqueue_window_start(self, info: dict) -> None:
        self._ui_queue.put(("win_start", info))

    def _enqueue_window_frame(self, wid: int, _w: int, _h: int, _fmt: int, img_bytes: bytes) -> None:
        self._ui_queue.put(("win_frame", (wid, img_bytes)))

    def _enqueue_window_move(self, wid: int, x: int, y: int) -> None:
        self._ui_queue.put(("win_move", (wid, x, y)))

    def _enqueue_window_stop(self, wid: int, _reason: str) -> None:
        self._ui_queue.put(("win_stop", wid))

    def _enqueue_window_mode(self, allow_control: bool) -> None:
        self._ui_queue.put(("win_mode", bool(allow_control)))

    def _poll_ui_queue(self) -> None:
        need_state = False
        latest_cursor = None
        latest_frames: dict[int, bytes] = {}
        latest_moves: dict[int, tuple[int, int]] = {}
        while True:
            try:
                kind, data = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(data)
            elif kind == "state":
                need_state = True
            elif kind == "cursor":
                latest_cursor = data
            elif kind == "masters":
                self._discovered_masters = data
                self._render_discovered_masters()
            elif kind == "win_start":
                self._viewer_mgr.open_or_update(data)
            elif kind == "win_frame":
                wid, img_bytes = data
                latest_frames[int(wid)] = img_bytes
            elif kind == "win_move":
                wid, x, y = data
                latest_moves[int(wid)] = (x, y)
            elif kind == "win_mode":
                self._viewer_mgr.set_master_control_allowed(bool(data))
            elif kind == "win_stop":
                wid = int(data)
                latest_frames.pop(wid, None)
                latest_moves.pop(wid, None)
                self._viewer_mgr.close_window(wid)

        for wid, (x, y) in latest_moves.items():
            self._viewer_mgr.move_window(wid, x, y)
        for wid, img_bytes in latest_frames.items():
            self._viewer_mgr.push_frame(wid, img_bytes)

        if need_state:
            self._refresh_ui_state()
        if latest_cursor:
            self.canvas.update_cursor(*latest_cursor)

        poll_ms = 8 if self._viewer_mgr.active_count > 0 else 20
        self.root.after(poll_ms, self._poll_ui_queue)

    def _refresh_canvas_preview(self) -> None:
        """Render local monitors even before the Master/Client service starts."""
        mons = get_monitors()
        preview_node = DeviceNode(
            device_id=self.config.device_id,
            name=self.config.device_name,
            monitors=mons,
            is_master=(self._mode_var.get() == "master"),
            ip=get_local_ip(),
        )
        self.canvas.set_devices([preview_node], self.config.device_id, auto_fit=True)

    def _refresh_ui_state(self) -> None:
        if self._master and self._master.is_running:
            devices = self._master.topology.get_all_devices()
            active_id = self._master.active_device_id
            active_dev = self._master.topology.get_device(active_id)
            active_name = active_dev.name if active_dev else "Master"
            client_count = max(0, len(devices) - 1)

            locked, lock_reason = self._master.get_cursor_lock_status()
            lock_suffix = ""
            if locked:
                lock_suffix = " • Manual Lock" if lock_reason == "manual_lock" else " • Game Lock"
            self._status_dot.configure(fg=ACCENT_AMBER if locked else ACCENT_GREEN)
            self._status_label.configure(
                text=f"Master Active • {client_count} Client(s) • Focus: {active_name}{lock_suffix}",
                fg=TEXT_PRIMARY,
            )
            self.canvas.set_devices(devices, active_id)
        elif self._client and self._client.is_running:
            node = DeviceNode(
                device_id=self.config.device_id,
                name=self.config.device_name,
                monitors=self._client.monitors,
                is_master=False,
                ip=self._client.local_ip,
            )
            active_id = self.config.device_id if self._client.is_focused else ""
            self.canvas.set_devices([node], active_id)

            if self._client.is_connected:
                focus_txt = " (Controlled)" if self._client.is_focused else ""
                self._status_dot.configure(fg=ACCENT_GREEN)
                self._status_label.configure(
                    text=f"Connected to {self._client.master_info}{focus_txt}",
                    fg=TEXT_PRIMARY,
                )
            else:
                self._status_dot.configure(fg=ACCENT_AMBER)
                self._status_label.configure(text="Searching for Master on Wi-Fi...", fg=ACCENT_AMBER)
        else:
            self._status_dot.configure(fg=TEXT_MUTED)
            self._status_label.configure(text="Stopped", fg=TEXT_SECONDARY)
            self._refresh_canvas_preview()

        self._render_sidebar_lists()

    def _render_sidebar_lists(self) -> None:
        if self._mode_var.get() == "master":
            for child in self._devices_list_frame.winfo_children():
                child.destroy()

            if self._master and self._master.is_running:
                devices = self._master.topology.get_all_devices()
                for dev in devices:
                    is_active = dev.device_id == self._master.active_device_id
                    row = tk.Frame(
                        self._devices_list_frame,
                        bg=BG_INPUT,
                        highlightthickness=1,
                        highlightbackground=ACCENT_GREEN if is_active else BORDER_SUBTLE,
                        padx=8,
                        pady=6,
                    )
                    row.pack(fill="x", pady=(0, 6))

                    top = tk.Frame(row, bg=BG_INPUT)
                    top.pack(fill="x")
                    tag = "MASTER" if dev.is_master else "CLIENT"
                    tk.Label(
                        top,
                        text=f"{dev.name}",
                        bg=BG_INPUT,
                        fg=TEXT_PRIMARY,
                        font=("Segoe UI Semibold", 9),
                    ).pack(side="left")
                    tk.Label(
                        top,
                        text=tag,
                        bg=BG_CARD,
                        fg=ACCENT_GREEN if is_active else TEXT_MUTED,
                        font=("Segoe UI Semibold", 7),
                        padx=5,
                        pady=1,
                    ).pack(side="right")

                    mons = len(dev.monitors)
                    lat = f" • {dev.latency_ms:.0f} ms" if (not dev.is_master and dev.latency_ms > 0) else ""
                    tk.Label(
                        row,
                        text=f"{dev.ip} • {mons} display{'s' if mons != 1 else ''}{lat}",
                        bg=BG_INPUT,
                        fg=TEXT_SECONDARY,
                        font=("Segoe UI", 8),
                    ).pack(anchor="w", pady=(2, 0))
            else:
                self._empty_clients_label = tk.Label(
                    self._devices_list_frame,
                    text="Start Master to accept Wi-Fi Clients.\nClients will automatically report all their monitors.",
                    bg=BG_CARD,
                    fg=TEXT_MUTED,
                    font=("Segoe UI", 8),
                    anchor="w",
                    justify="left",
                    wraplength=self._sidebar_wrap_px(64),
                )
                self._empty_clients_label.pack(fill="x", anchor="w")
            self._render_cast_windows_list()
            self._refresh_audio_badge()
        else:
            self._render_discovered_masters()
        self.root.after_idle(self._on_sidebar_configure)

    def _refresh_audio_badge(self) -> None:
        if not hasattr(self, "_audio_status_badge"):
            return
        if self._master and self._master.is_running:
            txt = self._master.get_audio_status()
            active = txt.startswith("Streaming")
            fg = ACCENT_GREEN if active else (ACCENT_AMBER if txt != "Off" else TEXT_MUTED)
        else:
            mode = normalize_audio_mode(self._audio_mode_var.get())
            txt = "Off" if mode == AUDIO_MODE_OFF else "Ready"
            fg = TEXT_MUTED if mode == AUDIO_MODE_OFF else TEXT_SECONDARY
        self._audio_status_badge.configure(text=txt, fg=fg)

    def _render_cast_windows_list(self) -> None:
        for child in self._cast_list_frame.winfo_children():
            child.destroy()

        casts = self._master.get_cast_windows_snapshot() if (self._master and self._master.is_running) else []
        if not casts:
            return

        for item in casts:
            row = tk.Frame(
                self._cast_list_frame,
                bg=BG_INPUT,
                highlightthickness=1,
                highlightbackground=BORDER_SUBTLE,
                padx=8,
                pady=5,
            )
            row.pack(fill="x", pady=(0, 5))

            left = tk.Frame(row, bg=BG_INPUT)
            left.pack(side="left", fill="x", expand=True)

            short_title = item["title"]
            if len(short_title) > 22:
                short_title = short_title[:21] + "…"
            tk.Label(
                left,
                text=short_title,
                bg=BG_INPUT,
                fg=TEXT_PRIMARY,
                font=("Segoe UI Semibold", 8),
                anchor="w",
            ).pack(anchor="w")
            tk.Label(
                left,
                text=f"→ {item['target_name']}",
                bg=BG_INPUT,
                fg=ACCENT_GREEN,
                font=("Segoe UI", 7),
                anchor="w",
            ).pack(anchor="w")

            tk.Button(
                row,
                text="Recall",
                bg=BTN_SECONDARY,
                fg=TEXT_PRIMARY,
                bd=0,
                padx=8,
                pady=3,
                font=("Segoe UI", 7),
                cursor="hand2",
                command=lambda wid=item["wid"]: self._recall_single_window(wid),
            ).pack(side="right", padx=(6, 0))

        if len(casts) > 1:
            tk.Button(
                self._cast_list_frame,
                text=f"Recall All ({len(casts)})",
                bg=BTN_SECONDARY,
                fg=TEXT_PRIMARY,
                bd=0,
                padx=8,
                pady=4,
                font=("Segoe UI Semibold", 8),
                cursor="hand2",
                command=self._recall_all_windows,
            ).pack(fill="x", pady=(2, 0))

    def _render_discovered_masters(self) -> None:
        for child in self._discovered_frame.winfo_children():
            child.destroy()

        if not self._discovered_masters:
            msg = (
                "Listening for Master broadcast..."
                if (self._client and self._client.is_running)
                else "Start Client to discover Masters on Wi-Fi."
            )
            self._empty_discovered_label = tk.Label(
                self._discovered_frame,
                text=msg,
                bg=BG_CARD,
                fg=TEXT_MUTED,
                font=("Segoe UI", 8),
                anchor="w",
                justify="left",
                wraplength=self._sidebar_wrap_px(64),
            )
            self._empty_discovered_label.pack(fill="x", anchor="w")
            return

        for m in self._discovered_masters:
            row = tk.Frame(
                self._discovered_frame,
                bg=BG_INPUT,
                highlightthickness=1,
                highlightbackground=ACCENT_GREEN if m.pin_match else BORDER_SUBTLE,
                padx=8,
                pady=6,
            )
            row.pack(fill="x", pady=(0, 6))

            top = tk.Frame(row, bg=BG_INPUT)
            top.pack(fill="x")
            tk.Label(
                top, text=m.name, bg=BG_INPUT, fg=TEXT_PRIMARY, font=("Segoe UI Semibold", 9)
            ).pack(side="left")

            badge_txt = "PIN OK" if m.pin_match else "PIN DIFF"
            badge_fg = ACCENT_GREEN if m.pin_match else ACCENT_AMBER
            tk.Label(
                top, text=badge_txt, bg=BG_CARD, fg=badge_fg, font=("Segoe UI Semibold", 7), padx=5, pady=1
            ).pack(side="right")

            bot = tk.Frame(row, bg=BG_INPUT)
            bot.pack(fill="x", pady=(3, 0))
            tk.Label(
                bot,
                text=f"{m.ip}:{m.tcp_port} • {m.monitor_count} display(s)",
                bg=BG_INPUT,
                fg=TEXT_SECONDARY,
                font=("Segoe UI", 8),
            ).pack(side="left")

            tk.Button(
                bot,
                text="Connect",
                bg=ACCENT_BLUE,
                fg="#FFFFFF",
                bd=0,
                padx=8,
                pady=2,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=lambda ip=m.ip, port=m.tcp_port: self._connect_to_discovered(ip, port),
            ).pack(side="right")

    def _connect_to_discovered(self, ip: str, port: int) -> None:
        self._manual_ip_var.set(ip)
        self._save_basic_fields()
        if self._client and self._client.is_running:
            self._client.set_target_master(ip, port)
            self._append_log(f"Connecting to Master {ip}:{port}...")

    def _append_log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._log_text.configure(state="normal")
        self._log_text.insert("end", f"[{ts}] {msg}\n")
        self._log_text.see("end")
        self._log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")

    def _on_close(self) -> None:
        self._save_basic_fields()
        self._stop_active_service()
        self.root.destroy()
