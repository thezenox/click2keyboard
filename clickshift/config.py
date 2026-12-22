"""Settings, stored as JSON next to the program.

Config and log files live beside the executable so the whole thing stays
portable. If that directory is not writable -- a read-only share, Program Files
-- we fall back to ``%APPDATA%\\ZwiftClickKeys``.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from . import APP_NAME

log = logging.getLogger(__name__)

CONFIG_NAME = "zwift_click_keys.json"


def program_dir() -> Path:
    """The directory the program was started from."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """Where config and logs go: next to the program if we may write there."""
    here = program_dir()
    probe = here / ".write_probe"
    try:
        probe.touch()
        return here
    except OSError:
        fallback = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError:
            return Path.home()
        return fallback
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def config_path() -> Path:
    return data_dir() / CONFIG_NAME


@dataclass
class Config:
    """Everything the user can change, plus the timing knobs."""

    # --- mapping ---
    up_key: str = "num plus"
    down_key: str = "num minus"
    #: Fire the key on "press" or on "release" of the button.
    fire_on: str = "press"
    #: How long the key is held down. Below roughly one frame (16 ms) a
    #: frame-sampled application can miss the keystroke entirely.
    hold_ms: int = 50

    # --- where shifts go ---
    #: "keyboard", "network" or "both". The network output speaks
    #: OpenBikeControl over WFTNP and does not depend on window focus.
    output_mode: str = "keyboard"
    network_port: int = 36866
    #: The name the training app shows in its device list.
    network_device_name: str = "Zwift Click Bridge"
    #: Advertised in the mDNS TXT record. The reverse-engineered spec describes
    #: this as 16-bit UUIDs, but OpenBikeControl's service is a 128-bit one, so
    #: the correct spelling is not certain -- hence a setting. Try the bare
    #: 128-bit UUID first; "0x1826" would claim to be an FTMS trainer instead.
    network_service_uuids: str = "d273f680-d548-419d-b9d1-fa0472345229"
    network_serial: str = "ZCB-0001"
    network_mac: str = "00:00:00:00:00:01"

    # --- device ---
    #: Substring matched against the advertised device name.
    name_filter: str = "Zwift Click"
    #: Pin one specific unit by BLE address. Empty means "whatever we find".
    address: str = ""

    # --- timing ---
    #: The Click deep-sleeps after about a minute of no activity unless we keep
    #: writing to it. Three seconds is what other implementations settled on.
    keepalive_interval: float = 3.0
    #: Consecutive failed keepalive writes before we call the link dead.
    keepalive_failures: int = 3
    #: Seconds of total silence from the device before we force a reconnect.
    #: Only enforced once the device has proven it answers our writes.
    reply_timeout: float = 15.0
    #: Pause between subscribing to notifications and sending the handshake.
    #: start_notify() can return before the subscription has really landed on
    #: the Windows backend, which leaves a connection with a dead notification
    #: stream.
    settle_delay: float = 0.5
    connect_timeout: float = 20.0
    scan_timeout: float = 30.0
    #: Timeout for a single GATT read, write or subscribe.
    write_timeout: float = 5.0
    #: How long we wait for disconnect() before abandoning the client object.
    #: It is known to hang on the Windows backend, and blocking here would
    #: freeze the only thread that could ever reconnect.
    disconnect_timeout: float = 5.0
    #: Upper bound for the reconnect backoff.
    max_backoff: float = 8.0

    # --- behaviour ---
    auto_connect: bool = True
    start_minimised: bool = False
    log_level: str = "INFO"

    # ------------------------------------------------------------------
    def validated(self) -> "Config":
        """Clamp everything into a range that cannot wedge the program."""
        from . import keys  # local import: keys is Windows-only

        for name, fallback in (("up_key", "num plus"), ("down_key", "num minus")):
            value = getattr(self, name)
            try:
                keys.resolve(value)
                setattr(self, name, keys.normalise(value))
            except keys.UnknownKeyError:
                log.warning("%s=%r is not a known key, using %r", name, value, fallback)
                setattr(self, name, fallback)

        from .output import MODES

        if self.fire_on not in ("press", "release"):
            self.fire_on = "press"
        if self.output_mode not in MODES:
            log.warning("output_mode=%r is not one of %s, using 'keyboard'",
                        self.output_mode, ", ".join(MODES))
            self.output_mode = "keyboard"
        self.network_port = int(min(max(int(self.network_port), 1), 65535))
        self.network_device_name = (
            str(self.network_device_name).strip() or "Zwift Click Bridge"
        )
        self.network_service_uuids = str(self.network_service_uuids).strip()
        self.network_serial = str(self.network_serial).strip() or "ZCB-0001"
        self.network_mac = str(self.network_mac).strip() or "00:00:00:00:00:01"
        self.hold_ms = int(min(max(int(self.hold_ms), 1), 1000))
        self.keepalive_interval = min(max(float(self.keepalive_interval), 0.5), 30.0)
        self.keepalive_failures = int(min(max(int(self.keepalive_failures), 1), 20))
        self.reply_timeout = min(max(float(self.reply_timeout), 5.0), 300.0)
        self.settle_delay = min(max(float(self.settle_delay), 0.0), 5.0)
        self.connect_timeout = min(max(float(self.connect_timeout), 5.0), 120.0)
        self.scan_timeout = min(max(float(self.scan_timeout), 5.0), 300.0)
        self.write_timeout = min(max(float(self.write_timeout), 1.0), 60.0)
        self.disconnect_timeout = min(max(float(self.disconnect_timeout), 1.0), 60.0)
        self.max_backoff = min(max(float(self.max_backoff), 1.0), 120.0)
        self.address = str(self.address).strip()
        self.name_filter = str(self.name_filter).strip() or "Zwift Click"
        if str(self.log_level).upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            self.log_level = "INFO"
        else:
            self.log_level = str(self.log_level).upper()
        return self

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or config_path()
        config = cls()
        try:
            raw = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return config.validated()
        except (OSError, ValueError) as exc:
            log.warning("could not read %s (%s), using defaults", path, exc)
            return config.validated()

        known = {f.name for f in fields(cls)}
        for key, value in raw.items():
            if key in known:
                setattr(config, key, value)
            else:
                log.debug("ignoring unknown setting %r", key)
        return config.validated()

    def save(self, path: Path | None = None) -> None:
        path = path or config_path()
        try:
            path.write_text(
                json.dumps(asdict(self), indent=2, sort_keys=True) + "\n", "utf-8"
            )
        except OSError as exc:
            log.warning("could not write %s: %s", path, exc)
