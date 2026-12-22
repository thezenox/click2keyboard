"""Where a shift actually goes.

Two routes, usable together:

* **keyboard** -- inject a key press. Works with anything that reads a
  keyboard, including the local web bike trainer, but only reaches the window
  that currently has focus.
* **network** -- announce ourselves as a WFTNP device and push OpenBikeControl
  button messages. TrainingPeaks Virtual supports this natively, and it does
  not care about focus at all.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import keys, wftnp
from .wftnp import NetworkStatus

log = logging.getLogger(__name__)

MODE_KEYBOARD = "keyboard"
MODE_NETWORK = "network"
MODE_BOTH = "both"
MODES = (MODE_KEYBOARD, MODE_NETWORK, MODE_BOTH)

MODE_LABELS = {
    MODE_KEYBOARD: "Keyboard",
    MODE_NETWORK: "Network",
    MODE_BOTH: "Keyboard + network",
}


@dataclass(frozen=True)
class OutputStatus:
    mode: str = MODE_KEYBOARD
    keys_dropped: int = 0
    network: NetworkStatus = None  # type: ignore[assignment]


class ShiftRouter:
    """Sends a shift to whichever outputs the current mode asks for."""

    def __init__(self, config, on_key_error=None) -> None:
        self.cfg = config
        self._lock = threading.Lock()
        self._sender = keys.KeySender(on_error=on_key_error)
        self._network = wftnp.WftnpServer(config)
        self._network_running = False
        self._started = False

    # ------------------------------------------------------------------
    @property
    def mode(self) -> str:
        return self.cfg.output_mode

    def uses_keyboard(self) -> bool:
        return self.mode in (MODE_KEYBOARD, MODE_BOTH)

    def uses_network(self) -> bool:
        return self.mode in (MODE_NETWORK, MODE_BOTH)

    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._sender.start()
        self._sync_network()

    def stop(self) -> None:
        self._started = False
        self._sender.stop()
        if self._network_running:
            self._network.stop()
            self._network_running = False

    def apply_config(self, config) -> None:
        """Adopt new settings; starts or stops the network side as needed."""
        self.cfg = config
        self._network.cfg = config
        if self._started:
            self._sync_network()

    def _sync_network(self) -> None:
        want = self.uses_network()
        if want and not self._network_running:
            log.info("enabling the network output")
            self._network.start()
            self._network_running = True
        elif not want and self._network_running:
            log.info("disabling the network output")
            self._network.stop()
            self._network_running = False

    # ------------------------------------------------------------------
    def shift(self, direction: str) -> None:
        """Called from the BLE thread: must not block and must not raise."""
        if self.uses_keyboard():
            key = self.cfg.up_key if direction == "up" else self.cfg.down_key
            self._sender.tap(key, self.cfg.hold_ms)
        if self.uses_network() and self._network_running:
            self._network.send_button(direction, True)
            # A real button is held for a moment; mirror that rather than
            # sending a press the app has to guess the end of.
            threading.Timer(
                max(1, self.cfg.hold_ms) / 1000.0,
                self._release, (direction,),
            ).start()

    def _release(self, direction: str) -> None:
        try:
            self._network.send_button(direction, False)
        except Exception:  # noqa: BLE001
            log.exception("could not send the button release")

    def test(self) -> None:
        """Fire both directions once, to check the receiving end."""
        log.info("test: sending a shift up, then a shift down (mode: %s)", self.mode)
        self.shift("up")
        time.sleep(max(1, self.cfg.hold_ms) / 1000.0 + 0.1)
        self.shift("down")

    def set_device_status(self, battery: Optional[int], connected: bool) -> None:
        self._network.set_device_status(battery, connected)

    # ------------------------------------------------------------------
    def snapshot(self) -> OutputStatus:
        return OutputStatus(
            mode=self.mode,
            keys_dropped=self._sender.dropped,
            network=self._network.snapshot(),
        )
