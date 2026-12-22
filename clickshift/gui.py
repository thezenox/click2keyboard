"""tkinter front end.

tkinter ships with CPython, so the GUI costs no extra dependency and the frozen
build stays small. It runs on the main thread and learns about the world by
polling :meth:`ClickWorker.snapshot` -- no asyncio, no callbacks into widgets
from other threads, which is the usual way GUIs like this fall over.
"""
from __future__ import annotations

import collections
import ctypes
import logging
import os
import subprocess
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Deque, Optional, Tuple

from . import __version__, keys, logsetup
from .ble import ClickWorker, State
from .config import Config, config_path, data_dir
from .output import MODE_BOTH, MODE_KEYBOARD, MODE_NETWORK, ShiftRouter

log = logging.getLogger(__name__)

REFRESH_MS = 250
LOG_LINES = 400

#: Colour and wording per state.
_STATE_LOOK = {
    State.IDLE: ("#9e9e9e", "Not connected"),
    State.SCANNING: ("#f9a825", "Searching for the Click"),
    State.CONNECTING: ("#f9a825", "Connecting"),
    State.ACTIVATING: ("#f9a825", "Starting up"),
    State.LIVE: ("#2e7d32", "Shifting works"),
    State.STALE: ("#ef6c00", "Connected, but quiet"),
    State.RECONNECTING: ("#f9a825", "Reconnecting"),
    State.STOPPED: ("#9e9e9e", "Stopped"),
}


def enable_dpi_awareness() -> None:
    """Tell Windows this process scales itself.

    Without this the window is laid out at 96 dpi and then bitmap-stretched to
    the real scaling factor, which is why everything looks soft on a high-dpi
    screen. Must be called before the first Tk window exists.
    """
    user32 = ctypes.windll.user32
    # Per-monitor v2 (Windows 10 1703+): also scales the title bar and reacts
    # to the window being dragged to a monitor with a different scaling.
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    # Windows 8.1+: per-monitor v1.
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return
    except (AttributeError, OSError):
        pass
    # Anything older: system-wide awareness.
    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def _fit(text: str, width: int) -> str:
    """Clip to ``width`` characters so a value can never widen its column."""
    if len(text) <= width:
        return text
    return text[: max(1, width - 1)] + "…"


def _plural(count: int, noun: str) -> str:
    return "%d %s%s" % (count, noun, "" if count == 1 else "s")


def _age(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    if seconds < 1:
        return "just now"
    if seconds < 90:
        return "%.0f s ago" % seconds
    return "%.0f min ago" % (seconds / 60)


class App:
    def __init__(self, root: tk.Tk, config: Config, log_file: Optional[Path]) -> None:
        self.root = root
        self.cfg = config
        self.log_file = log_file
        self._log_lines: Deque[Tuple[str, str]] = collections.deque(maxlen=LOG_LINES)
        self._log_dirty = False
        self._last_key_error: Optional[str] = None
        self._tick_id: Optional[str] = None
        self._closing = False
        self._field_widths: dict = {}

        self.router = ShiftRouter(config, on_key_error=self._on_key_error)
        self.router.start()
        self.worker = ClickWorker(config, on_shift=self._on_shift)

        root.title("Zwift Click → keyboard  " + __version__)
        # minsize is in real pixels, so it has to follow the display scaling.
        scale = root.winfo_fpixels("1i") / 96.0
        root.minsize(int(640 * scale), int(680 * scale))
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._build()
        self._attach_log_handler()

        log.info("Zwift Click keyboard shifter %s", __version__)
        log.info("settings and log: %s", data_dir())
        if keys.is_elevated():
            log.info("running elevated")
        self.worker.start()
        if config.auto_connect:
            self.worker.set_enabled(True)

        self._tick_id = self.root.after(REFRESH_MS, self._tick)

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _build(self) -> None:
        pad = {"padx": 10, "pady": 4}
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        # --- status banner ---
        banner = ttk.Frame(outer)
        banner.grid(row=0, column=0, sticky="ew")
        self.dot = tk.Canvas(banner, width=18, height=18, highlightthickness=0,
                             bd=0, bg=self.root.cget("bg"))
        self._dot_id = self.dot.create_oval(2, 2, 16, 16, fill="#9e9e9e", outline="")
        self.dot.pack(side="left", padx=(0, 8))
        self.status_var = tk.StringVar(value="Starting")
        ttk.Label(banner, textvariable=self.status_var,
                  font=("Segoe UI", 14, "bold")).pack(side="left")
        self.detail_var = tk.StringVar(value="")
        ttk.Label(outer, textvariable=self.detail_var,
                  foreground="#555").grid(row=1, column=0, sticky="w", pady=(0, 8))

        # --- device ---
        device = ttk.LabelFrame(outer, text="Device", padding=8)
        device.grid(row=2, column=0, sticky="ew", pady=4)
        device.columnconfigure(1, weight=1)
        device.columnconfigure(3, weight=1)
        self.dev_name = self._field(device, 0, 0, "Name", 20)
        self.dev_addr = self._field(device, 0, 2, "Address", 20)
        self.dev_batt = self._field(device, 1, 0, "Battery", 20)
        self.dev_fw = self._field(device, 1, 2, "Firmware", 20)
        self.dev_reply = self._field(device, 2, 0, "Last reply", 20)
        self.dev_signal = self._field(device, 2, 2, "Signal", 20)

        # --- shifting ---
        shifting = ttk.LabelFrame(outer, text="Shifting", padding=8)
        shifting.grid(row=3, column=0, sticky="ew", pady=4)
        shifting.columnconfigure(1, weight=1)
        shifting.columnconfigure(3, weight=1)
        self.shift_counts = self._field(shifting, 0, 0, "Shifts", 20)
        self.shift_last = self._field(shifting, 0, 2, "Last shift", 20)
        self.link_stats = self._field(shifting, 1, 0, "Link", 20)
        self.target_win = self._field(shifting, 2, 0, "Keys go to", 56, span=3)

        # --- output ---
        output = ttk.LabelFrame(outer, text="Send shifts via", padding=8)
        output.grid(row=4, column=0, sticky="ew", pady=4)
        output.columnconfigure(3, weight=1)
        self.mode_var = tk.StringVar(value=self.cfg.output_mode)
        for col, (mode, label) in enumerate((
            (MODE_KEYBOARD, "Keyboard"),
            (MODE_NETWORK, "Network"),
            (MODE_BOTH, "Both"),
        )):
            ttk.Radiobutton(output, text=label, value=mode,
                            variable=self.mode_var).grid(
                row=0, column=col, sticky="w", padx=(6, 14), pady=3)
        self.mode_var.trace_add("write", lambda *_: self._apply_settings())
        self.net_status = self._field(output, 1, 0, "Network", 58, span=3)
        self.net_peer = self._field(output, 2, 0, "App", 58, span=3)

        # --- mapping ---
        mapping = ttk.LabelFrame(outer, text="Key mapping", padding=8)
        mapping.grid(row=5, column=0, sticky="ew", pady=4)
        for col in (1, 3):
            mapping.columnconfigure(col, weight=1)

        ttk.Label(mapping, text='"+" button').grid(row=0, column=0, sticky="w", **pad)
        self.up_var = tk.StringVar(value=self.cfg.up_key)
        up = ttk.Combobox(mapping, textvariable=self.up_var, width=14,
                          values=keys.SUGGESTED_KEYS)
        up.grid(row=0, column=1, sticky="w", **pad)

        ttk.Label(mapping, text='"−" button').grid(row=0, column=2, sticky="w", **pad)
        self.down_var = tk.StringVar(value=self.cfg.down_key)
        down = ttk.Combobox(mapping, textvariable=self.down_var, width=14,
                            values=keys.SUGGESTED_KEYS)
        down.grid(row=0, column=3, sticky="w", **pad)

        ttk.Label(mapping, text="Hold time").grid(row=1, column=0, sticky="w", **pad)
        hold_row = ttk.Frame(mapping)
        hold_row.grid(row=1, column=1, sticky="w", **pad)
        self.hold_var = tk.IntVar(value=self.cfg.hold_ms)
        ttk.Spinbox(hold_row, from_=1, to=500, increment=5, width=6,
                    textvariable=self.hold_var).pack(side="left")
        ttk.Label(hold_row, text="ms").pack(side="left", padx=(4, 0))

        ttk.Label(mapping, text="Trigger on").grid(row=1, column=2, sticky="w", **pad)
        fire_row = ttk.Frame(mapping)
        fire_row.grid(row=1, column=3, sticky="w", **pad)
        self.fire_var = tk.StringVar(value=self.cfg.fire_on)
        ttk.Radiobutton(fire_row, text="press", value="press",
                        variable=self.fire_var).pack(side="left")
        ttk.Radiobutton(fire_row, text="release", value="release",
                        variable=self.fire_var).pack(side="left", padx=(8, 0))

        for var in (self.up_var, self.down_var, self.fire_var):
            var.trace_add("write", lambda *_: self._apply_settings())
        self.hold_var.trace_add("write", lambda *_: self._apply_settings())

        # --- buttons ---
        buttons = ttk.Frame(outer)
        buttons.grid(row=6, column=0, sticky="ew", pady=(10, 4))
        self.connect_btn = ttk.Button(buttons, text="Disconnect",
                                      command=self._toggle_connect, width=13)
        self.connect_btn.pack(side="left")
        ttk.Button(buttons, text="Reconnect now",
                   command=self.worker.request_reconnect, width=15).pack(side="left", padx=6)
        ttk.Button(buttons, text="Test keys", command=self._test_keys,
                   width=11).pack(side="left", padx=6)
        ttk.Button(buttons, text="Open log folder", command=self._open_log_folder,
                   width=16).pack(side="right")

        # --- log ---
        log_frame = ttk.LabelFrame(outer, text="Log", padding=6)
        log_frame.grid(row=7, column=0, sticky="nsew", pady=4)
        outer.rowconfigure(7, weight=1)
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=10, wrap="none", state="disabled",
                                font=("Consolas", 9), relief="flat",
                                background="#1e1e1e", foreground="#d4d4d4")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, orient="vertical",
                               command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        hscroll = ttk.Scrollbar(log_frame, orient="horizontal",
                                command=self.log_text.xview)
        hscroll.grid(row=1, column=0, sticky="ew")
        self.log_text.configure(yscrollcommand=scroll.set, xscrollcommand=hscroll.set)
        self.log_text.tag_configure("WARNING", foreground="#dcdcaa")
        self.log_text.tag_configure("ERROR", foreground="#f48771")
        self.log_text.tag_configure("INFO", foreground="#d4d4d4")
        self.log_text.tag_configure("DEBUG", foreground="#808080")

    def _field(self, parent: ttk.Widget, row: int, col: int, label: str,
               width: int, span: int = 1) -> tk.StringVar:
        """A label/value pair whose value cannot change the column layout.

        The value label is given an explicit character width. Without it the
        grid column tracks the text, so the right-hand column visibly jumps
        sideways every time a counter ticks from "9 s ago" to "10 s ago".
        """
        ttk.Label(parent, text=label + ":").grid(
            row=row, column=col, sticky="w", padx=(6, 6), pady=3
        )
        var = tk.StringVar(value="-")
        ttk.Label(parent, textvariable=var, width=width, anchor="w").grid(
            row=row, column=col + 1, sticky="w", padx=(0, 12), pady=3,
            columnspan=span
        )
        self._field_widths[str(var)] = width
        return var

    def _set(self, var: tk.StringVar, text: str) -> None:
        var.set(_fit(text, self._field_widths.get(str(var), 999)))

    # ------------------------------------------------------------------
    # Wiring
    # ------------------------------------------------------------------
    def _attach_log_handler(self) -> None:
        handler = logsetup.CallbackHandler(self._sink_log)
        handler.setLevel(getattr(logging, self.cfg.log_level, logging.INFO))
        logging.getLogger().addHandler(handler)

    def _sink_log(self, level: str, text: str) -> None:
        # Called from any thread: only touch the deque here, never a widget.
        self._log_lines.append((level, text))
        self._log_dirty = True

    def _on_shift(self, direction: str) -> None:
        """Called on the BLE thread; must not block."""
        self.router.shift(direction)

    def _on_key_error(self, exc: Exception) -> None:
        self._last_key_error = str(exc)

    def _apply_settings(self) -> None:
        """Adopt whatever is in the widgets, then persist it."""
        try:
            hold = int(self.hold_var.get())
        except (tk.TclError, ValueError):
            return
        candidate = Config(**{**vars(self.cfg)})
        candidate.up_key = self.up_var.get()
        candidate.down_key = self.down_var.get()
        candidate.fire_on = self.fire_var.get()
        candidate.hold_ms = hold
        candidate.output_mode = self.mode_var.get()
        candidate.validated()
        if vars(candidate) == vars(self.cfg):
            return
        self.cfg = candidate
        self.worker.apply_config(candidate)
        self.router.apply_config(candidate)
        candidate.save()

    def _toggle_connect(self) -> None:
        running = self.worker.snapshot().state not in (State.IDLE, State.STOPPED)
        self.worker.set_enabled(not running)

    def _test_keys(self) -> None:
        """Fire one shift each way, to check the receiving end without the Click."""
        self.router.test()

    def _open_log_folder(self) -> None:
        target = str((self.log_file.parent if self.log_file else data_dir()))
        try:
            os.startfile(target)  # noqa: S606 -- a directory we control
        except OSError:
            subprocess.Popen(["explorer", target])

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------
    def _tick(self) -> None:
        self._tick_id = None
        if self._closing:
            return
        try:
            self._refresh()
        except Exception:  # noqa: BLE001 -- a UI hiccup must not stop the clock
            log.exception("refresh failed")
        finally:
            if not self._closing:
                self._tick_id = self.root.after(REFRESH_MS, self._tick)

    def _refresh(self) -> None:
        snap = self.worker.snapshot()
        colour, text = _STATE_LOOK.get(snap.state, ("#9e9e9e", snap.state.value))
        self.status_var.set(text)
        self.dot.itemconfigure(self._dot_id, fill=colour)

        live = snap.state in (State.LIVE, State.STALE)
        detail = snap.detail
        if live and not snap.answers_keepalive:
            # Kept out of the Device grid on purpose: this note is far longer
            # than the column and would push the right-hand column around.
            detail = "the device is not answering keepalives"
        if self._last_key_error:
            detail = self._last_key_error
        self.detail_var.set(detail)

        self._set(self.dev_name, snap.name or "-")
        self._set(self.dev_addr, snap.address or "-")
        self._set(self.dev_batt, "-" if snap.battery is None else "%d %%" % snap.battery)
        self._set(self.dev_fw, snap.firmware or "-")
        self._set(self.dev_signal, "-" if snap.rssi is None else "%d dBm" % snap.rssi)
        self._set(self.dev_reply, _age(snap.reply_age) if live else "-")

        self._set(self.shift_counts,
                  "%d up / %d down" % (snap.shifts_up, snap.shifts_down))
        self._set(self.shift_last, _age(snap.last_shift_age))
        self._set(self.link_stats, "%s / %s" % (
            _plural(snap.connects, "connect"), _plural(snap.drops, "drop")))

        # Keep the Device Status we would report to a connected app honest.
        self.router.set_device_status(snap.battery, live)

        out = self.router.snapshot()
        if not self.router.uses_keyboard():
            self._set(self.target_win, "not used in this mode")
        else:
            title = keys.foreground_window_title()
            process = keys.foreground_process_name()
            if not title:
                self._set(self.target_win, "-")
            elif title == self.root.title():
                self._set(self.target_win,
                          "this window — click your training app to focus it")
            else:
                self._set(self.target_win, "%s  (%s)" % (title, process or "?"))

        net = out.network
        if not self.router.uses_network():
            self._set(self.net_status, "off")
            self._set(self.net_peer, "-")
        elif net.error:
            self._set(self.net_status, "error: " + net.error)
            self._set(self.net_peer, "-")
        elif not net.running:
            self._set(self.net_status, "starting…")
            self._set(self.net_peer, "-")
        else:
            self._set(self.net_status, "%s:%d  as “%s”" % (
                net.address, net.port, net.name))
            if not net.clients:
                self._set(self.net_peer,
                          "waiting — pair “%s” in your training app"
                          % net.name)
            elif not net.subscribed:
                self._set(self.net_peer,
                          "%s connected, not subscribed yet" % net.peer)
            else:
                self._set(self.net_peer, "%s — %s, %d sent" % (
                    net.peer, net.app_info or "subscribed",
                    net.notifications_sent))

        running = snap.state not in (State.IDLE, State.STOPPED)
        self.connect_btn.configure(text="Disconnect" if running else "Connect")

        if self._log_dirty:
            self._log_dirty = False
            self._redraw_log()

    def _redraw_log(self) -> None:
        at_bottom = self.log_text.yview()[1] > 0.999
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        for level, line in self._log_lines:
            self.log_text.insert("end", line + "\n", level)
        self.log_text.configure(state="disabled")
        if at_bottom:
            self.log_text.see("end")

    # ------------------------------------------------------------------
    def on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        log.info("shutting down")
        if self._tick_id is not None:
            try:
                self.root.after_cancel(self._tick_id)
            except tk.TclError:
                pass
            self._tick_id = None
        try:
            self.cfg.save()
        except Exception:  # noqa: BLE001
            log.exception("could not save settings")
        self.worker.stop()
        self.router.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass  # already gone


def run() -> int:
    from . import instance

    # Before any Tk window exists, or Windows stretches a 96 dpi bitmap.
    enable_dpi_awareness()

    config = Config.load()
    log_file = logsetup.setup(data_dir(), config.log_level)
    if not config_path().exists():
        # Write the defaults out on first run, so the timing knobs are
        # discoverable without reading the source.
        config.save()

    if not instance.acquire():
        root = tk.Tk()
        root.withdraw()
        from tkinter import messagebox

        messagebox.showinfo(
            "Zwift Click → keyboard",
            "The program is already running.\n\nLook for its window; only one "
            "copy can use the Click at a time.",
        )
        return 1

    root = tk.Tk()
    try:
        dpi = root.winfo_fpixels("1i")
        # Point sizes -> pixels. Now that we are dpi aware this is the real dpi,
        # so fonts are rendered at their true size instead of being upscaled.
        root.call("tk", "scaling", dpi / 72.0)
        log.info("display scaling: %.0f dpi (%.0f %%)", dpi, dpi / 96.0 * 100)
    except tk.TclError:
        pass
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass

    app = App(root, config, log_file)
    if config.start_minimised:
        root.iconify()
    try:
        root.mainloop()
    finally:
        # Safety net: if the loop ended without going through the close button,
        # the BLE and key threads still have to be shut down.
        app.on_close()
    return 0
