"""BLE session handling for the Zwift Click.

bleak runs on a dedicated thread with its own event loop. The rest of the
program never touches asyncio: it reads :meth:`ClickWorker.snapshot` whenever it
wants to know what is going on, and gets a callback for each shift.

Three things in here are what make this robust, and all three were missing from
the first version of this project:

* **A keepalive.** ``RideOn`` is written every few seconds. Without it the Click
  deep-sleeps after about a minute of no button activity and the link dies with
  a supervision timeout.
* **A heartbeat that does not depend on anybody pressing a button.** The device
  answers every keepalive write on ``CHAR_SYNC_TX``, so silence there is a
  trustworthy "this link is dead" signal. Watching only for button
  notifications would be useless -- an idle Click is legitimately silent.
* **A timeout on every single BLE call.** ``is_connected`` can keep reporting
  ``True`` after the link dropped, and ``disconnect()`` can hang forever on the
  Windows backend. Either one on its own is enough to wedge the program for the
  rest of the ride.
"""
from __future__ import annotations

import asyncio
import enum
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from . import protocol
from .config import Config

log = logging.getLogger(__name__)


class State(enum.Enum):
    IDLE = "idle"
    SCANNING = "scanning"
    CONNECTING = "connecting"
    ACTIVATING = "activating"
    LIVE = "live"
    STALE = "stale"
    RECONNECTING = "reconnecting"
    STOPPED = "stopped"


class _Expected(Exception):
    """Something normal that ends a session; logged quietly."""


class DeviceNotFound(_Expected):
    pass


class LinkLost(_Expected):
    pass


class Interrupted(_Expected):
    """A command from the UI aborted what we were doing."""


@dataclass(frozen=True)
class Snapshot:
    """Everything the UI needs, read in one consistent go."""

    state: State = State.IDLE
    detail: str = ""
    name: str = ""
    address: str = ""
    firmware: str = ""
    rssi: Optional[int] = None
    battery: Optional[int] = None
    #: Seconds since the device last said anything at all.
    reply_age: Optional[float] = None
    #: Whether the device has answered a keepalive during this session. When it
    #: has not, the silence watchdog cannot be used and we rely on the
    #: disconnect callback and failing writes instead.
    answers_keepalive: bool = False
    shifts_up: int = 0
    shifts_down: int = 0
    #: Seconds since the last shift was sent.
    last_shift_age: Optional[float] = None
    connects: int = 0
    drops: int = 0


class ClickWorker:
    """Keeps a Zwift Click connected and reports its button presses."""

    def __init__(
        self,
        config: Config,
        on_shift: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = config
        self._on_shift = on_shift

        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()

        # Loop-thread state. Only ever mutated on the BLE thread.
        self._stopping = False
        self._enabled = config.auto_connect
        self._reconnect_requested = False
        self._wake: Optional[asyncio.Event] = None
        self._session_task: Optional[asyncio.Task] = None
        self._decider = protocol.ShiftDecider(config.fire_on)
        self._write_response: Optional[bool] = None
        self._saw_reply = False
        self._warned_no_reply = False
        self._have_sync_tx = False
        self._scanned_name = ""

        # Shared state behind _lock.
        self._state = State.IDLE
        self._detail = ""
        self._name = ""
        self._address = config.address
        self._firmware = ""
        self._rssi: Optional[int] = None
        self._battery: Optional[int] = None
        self._last_reply: Optional[float] = None
        self._last_shift: Optional[float] = None
        self._shifts = {"up": 0, "down": 0}
        self._connects = 0
        self._drops = 0

    # ------------------------------------------------------------------
    # Public API, all callable from any thread
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._thread_main, name="ble", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 8.0) -> None:
        def _do() -> None:
            self._stopping = True
            self._wakeup()
            # Cancel outright so a scan or a connect in progress cannot hold up
            # shutdown. Without this, closing the window appears to freeze for
            # as long as the current scan still had to run.
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()

        self._post(_do)
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning("BLE thread did not stop within %.0f s", timeout)
            self._thread = None

    def set_enabled(self, enabled: bool) -> None:
        """Connect and stay connected, or disconnect and stay off."""

        def _do() -> None:
            self._enabled = enabled
            self._wakeup()

        self._post(_do)

    def request_reconnect(self) -> None:
        """Drop the current link and build a fresh one."""

        def _do() -> None:
            self._reconnect_requested = True
            self._wakeup()

        self._post(_do)

    def apply_config(self, config: Config) -> None:
        """Adopt changed settings. Mapping changes take effect immediately."""
        self.cfg = config

        def _do() -> None:
            self._decider.fire_on = config.fire_on

        self._post(_do)

    def snapshot(self) -> Snapshot:
        now = time.monotonic()
        with self._lock:
            return Snapshot(
                state=self._state,
                detail=self._detail,
                name=self._name,
                address=self._address,
                firmware=self._firmware,
                rssi=self._rssi,
                battery=self._battery,
                reply_age=None if self._last_reply is None else now - self._last_reply,
                answers_keepalive=self._saw_reply,
                shifts_up=self._shifts["up"],
                shifts_down=self._shifts["down"],
                last_shift_age=None if self._last_shift is None else now - self._last_shift,
                connects=self._connects,
                drops=self._drops,
            )

    # ------------------------------------------------------------------
    # Thread plumbing
    # ------------------------------------------------------------------
    def _post(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the BLE thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(fn)
        except RuntimeError:
            pass  # loop shut down between the check and the call

    def _wakeup(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main())
        except Exception:  # noqa: BLE001
            log.exception("BLE thread crashed")
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                pass
            self._loop = None
            loop.close()
            self._update(state=State.STOPPED, detail="")
            log.info("BLE thread stopped")

    def _update(self, **changes: object) -> None:
        """Update the shared snapshot fields."""
        with self._lock:
            for key, value in changes.items():
                setattr(self, "_" + str(key), value)
        if "state" in changes:
            log.debug("state -> %s (%s)", changes["state"], changes.get("detail", ""))

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    async def _main(self) -> None:
        self._wake = asyncio.Event()
        backoff = 0.0
        log.info("BLE thread started")

        while not self._stopping:
            if not self._enabled:
                self._update(state=State.IDLE, detail="not connected")
                await self._sleep(None)
                continue

            self._reconnect_requested = False
            # The session runs as its own task so that stop() can cancel a scan
            # or a connect that is still in flight.
            task = asyncio.ensure_future(self._session())
            self._session_task = task
            try:
                await task
                backoff = 0.0
            except asyncio.CancelledError:
                if self._stopping:
                    break
                log.info("session aborted")
                backoff = 0.0
            except Interrupted as exc:
                log.debug("session interrupted: %s", exc)
                backoff = 0.0
            except _Expected as exc:
                log.info("session ended: %s", exc)
                backoff = min(max(backoff * 2, 1.0), self.cfg.max_backoff)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "session failed: %s", exc,
                    exc_info=log.isEnabledFor(logging.DEBUG),
                )
                backoff = min(max(backoff * 2, 1.0), self.cfg.max_backoff)
            finally:
                self._session_task = None

            if self._stopping or not self._enabled:
                continue
            if backoff:
                self._update(
                    state=State.RECONNECTING,
                    detail="retrying in %.0f s" % backoff,
                )
                await self._sleep(backoff)

    async def _session(self) -> None:
        device = await self._find_device()

        self._update(
            state=State.CONNECTING,
            detail=device.address,
            name=device.name or self._scanned_name or self.cfg.name_filter,
            address=device.address,
            firmware="",
            battery=None,
        )
        log.info("connecting to %s (%s)", device.name or "Zwift Click", device.address)

        loop = asyncio.get_running_loop()
        disconnected = asyncio.Event()

        def _on_disconnect(_client: BleakClient) -> None:
            # Called from a bleak-internal thread; hop back onto our loop.
            loop.call_soon_threadsafe(disconnected.set)

        client = BleakClient(
            device,
            disconnected_callback=_on_disconnect,
            timeout=self.cfg.connect_timeout,
        )
        await self._call(client.connect(), self.cfg.connect_timeout, "connect")
        with self._lock:
            self._connects += 1
        try:
            await self._activate(client)
            self._update(state=State.LIVE, detail="shifting active")
            log.info("connected and active")
            await self._pump(client, disconnected)
        finally:
            with self._lock:
                self._drops += 1
            await self._safe_disconnect(client)

    # ------------------------------------------------------------------
    # Finding the device
    # ------------------------------------------------------------------
    def _matches(self, device: BLEDevice, adv: AdvertisementData) -> bool:
        wanted = self.cfg.address.strip().lower()
        if wanted:
            # A pinned address is the whole criterion -- useful when there are
            # two Clicks in the house.
            return device.address.lower() == wanted
        name = device.name or adv.local_name or ""
        if self.cfg.name_filter.lower() in name.lower():
            return True
        advertised = {str(u).lower() for u in (adv.service_uuids or ())}
        return protocol.SERVICE.lower() in advertised

    async def _find_device(self) -> BLEDevice:
        self._update(
            state=State.SCANNING,
            detail="looking for the Click (press a button to wake it)",
        )
        log.info("scanning for the Click (up to %.0f s)", self.cfg.scan_timeout)

        seen_rssi: dict[str, int] = {}
        seen_name: dict[str, str] = {}

        def _filter(device: BLEDevice, adv: AdvertisementData) -> bool:
            if not self._matches(device, adv):
                return False
            if adv.rssi is not None:
                seen_rssi[device.address] = adv.rssi
            # A Click matched by its service UUID often has no name on the
            # BLEDevice; the advertisement usually still carries one.
            name = device.name or adv.local_name
            if name:
                seen_name[device.address] = name
            return True

        # A long scan is deliberate: it catches the advertisement the moment a
        # sleeping Click wakes up, instead of sleeping through it. It is raced
        # against the wake event so the UI never has to wait for it -- nothing
        # is connected yet at this point, so abandoning the scan is free.
        scan = asyncio.ensure_future(
            BleakScanner.find_device_by_filter(_filter, timeout=self.cfg.scan_timeout)
        )
        woken = asyncio.ensure_future(self._wake.wait()) if self._wake else None
        waitables = {scan} | ({woken} if woken is not None else set())
        try:
            await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if woken is not None and not woken.done():
                woken.cancel()
            if not scan.done():
                scan.cancel()

        if not scan.done() or scan.cancelled():
            if self._wake is not None:
                self._wake.clear()
            await asyncio.gather(scan, return_exceptions=True)
            raise Interrupted("scan cancelled by a command")

        device = scan.result()
        if device is None:
            raise DeviceNotFound(
                "no Zwift Click seen -- press a button on it to wake it up"
            )
        self._update(rssi=seen_rssi.get(device.address))
        self._scanned_name = seen_name.get(device.address, "")
        return device

    # ------------------------------------------------------------------
    # Activation
    # ------------------------------------------------------------------
    async def _activate(self, client: BleakClient) -> None:
        self._update(state=State.ACTIVATING, detail="handshake")
        self._saw_reply = False
        self._warned_no_reply = False
        self._decider.reset()
        self._mark_reply()

        await self._call(
            client.start_notify(protocol.CHAR_ASYNC, self._on_async),
            self.cfg.write_timeout,
            "subscribe to button notifications",
        )

        # The reply channel is what gives us a usable heartbeat. If it is not
        # available we can still shift, just with weaker failure detection.
        self._have_sync_tx = True
        try:
            await self._call(
                client.start_notify(protocol.CHAR_SYNC_TX, self._on_sync_tx),
                self.cfg.write_timeout,
                "subscribe to replies",
            )
        except Exception as exc:  # noqa: BLE001
            self._have_sync_tx = False
            log.warning("could not subscribe to the reply channel: %s", exc)

        firmware = await self._try_read(client, protocol.CHAR_FIRMWARE)
        if firmware:
            text = firmware.decode("utf-8", "replace").strip("\x00 ")
            self._update(firmware=text)
            log.info("firmware %s", text)

        # Let the subscriptions settle before the handshake. start_notify() can
        # return before the descriptor write has actually landed on the Windows
        # backend; sending the handshake into that window leaves us connected
        # with a notification stream that never delivers anything.
        if self.cfg.settle_delay:
            await asyncio.sleep(self.cfg.settle_delay)

        self._write_response = self._pick_write_mode(client)
        payloads: Tuple[bytes, ...] = (
            protocol.HANDSHAKE_START,
            *protocol.ACTIVATE_STEPS,
        )
        for payload in payloads:
            await self._write(client, payload, "activation write")
            await asyncio.sleep(0.3)

        # Read the battery once. Deliberately *not* a subscription: the standard
        # battery characteristic sends a bare percentage byte, and 55 % is 0x37,
        # which is also the Click's button-frame message type. Routing both into
        # one handler is how the previous version mistook a battery report for a
        # button frame. Live updates arrive on the async channel as type 0x19.
        battery = await self._try_read(client, protocol.CHAR_BATTERY)
        if battery:
            percent = battery[0]
            if 0 <= percent <= 100:
                self._update(battery=percent)
                log.info("battery %d%%", percent)

    def _pick_write_mode(self, client: BleakClient) -> bool:
        """Return the ``response=`` value to use for our writes."""
        try:
            char = client.services.get_characteristic(protocol.CHAR_SYNC_RX)
        except Exception:  # noqa: BLE001
            char = None
        if char is None:
            log.warning("the sync-write characteristic is missing; writing with response")
            return True
        if "write-without-response" in set(char.properties):
            return False
        return True

    async def _try_read(self, client: BleakClient, uuid: str) -> Optional[bytes]:
        try:
            data = await asyncio.wait_for(
                client.read_gatt_char(uuid), self.cfg.write_timeout
            )
            return bytes(data)
        except Exception as exc:  # noqa: BLE001 -- all of these are optional
            log.debug("could not read %s: %r", uuid, exc)
            return None

    # ------------------------------------------------------------------
    # The connected loop
    # ------------------------------------------------------------------
    async def _pump(self, client: BleakClient, disconnected: asyncio.Event) -> None:
        interval = self.cfg.keepalive_interval
        failures = 0

        while True:
            # Wait out one keepalive interval, but react at once to a disconnect
            # or to a command from the UI.
            await self._wait_first(interval, self._wake, disconnected)
            if self._wake is not None:
                self._wake.clear()

            if disconnected.is_set():
                raise LinkLost("the device disconnected")
            if self._stopping:
                raise LinkLost("shutting down")
            if not self._enabled:
                raise LinkLost("disconnect requested")
            if self._reconnect_requested:
                self._reconnect_requested = False
                raise LinkLost("reconnect requested")

            # --- keepalive ---
            try:
                await self._write(client, protocol.KEEPALIVE, "keepalive")
                failures = 0
            except Exception as exc:  # noqa: BLE001
                failures += 1
                log.warning(
                    "keepalive write failed (%d/%d): %s",
                    failures, self.cfg.keepalive_failures, exc,
                )
                if failures >= self.cfg.keepalive_failures:
                    raise LinkLost(
                        "keepalive failed %d times in a row" % failures
                    ) from exc

            # --- silence watchdog ---
            with self._lock:
                last = self._last_reply
            silence = 0.0 if last is None else time.monotonic() - last
            if silence > self.cfg.reply_timeout:
                if self._saw_reply:
                    raise LinkLost(
                        "no reply from the device for %.0f s" % silence
                    )
                if not self._warned_no_reply:
                    self._warned_no_reply = True
                    log.warning(
                        "this Click does not answer keepalive writes; falling back "
                        "to disconnect detection only"
                    )
                    self._update(state=State.STALE, detail="device is not answering")
            elif self._state is State.STALE:
                self._update(state=State.LIVE, detail="shifting active")

    async def _safe_disconnect(self, client: BleakClient) -> None:
        """Disconnect, but never wait forever for it.

        ``disconnect()`` is known to hang on the Windows backend. If it does we
        abandon the client object rather than block the only thread that could
        ever reconnect. Notifications are deliberately not stopped first:
        ``stop_notify()`` on a dead link is itself a documented deadlock.
        """
        try:
            await asyncio.wait_for(client.disconnect(), self.cfg.disconnect_timeout)
        except asyncio.TimeoutError:
            log.warning(
                "disconnect() did not return within %.0f s -- abandoning the "
                "connection and starting over",
                self.cfg.disconnect_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("disconnect raised: %r", exc)

    # ------------------------------------------------------------------
    # Notification handlers (called on the BLE thread)
    # ------------------------------------------------------------------
    def _mark_reply(self) -> None:
        with self._lock:
            self._last_reply = time.monotonic()

    def _on_async(self, _characteristic: object, data: bytearray) -> None:
        self._mark_reply()
        frame = protocol.decode_async_frame(data)

        if isinstance(frame, protocol.Buttons):
            for direction in self._decider.feed(frame):
                self._fire(direction)
        elif isinstance(frame, protocol.Battery):
            with self._lock:
                changed = self._battery != frame.percent
                self._battery = frame.percent
            # The Click reports this every few seconds. Logging each one at INFO
            # buries the connects and drops that the log exists for.
            log.log(
                logging.INFO if changed else logging.DEBUG,
                "battery %d%%", frame.percent,
            )
        elif isinstance(frame, protocol.Unknown):
            log.debug(
                "async frame type 0x%02x (%d bytes)", frame.msg_type, frame.length
            )
        else:
            log.debug("undecodable async frame: %s", bytes(data).hex(" "))

    def _on_sync_tx(self, _characteristic: object, data: bytearray) -> None:
        self._mark_reply()
        # Any reply at all proves the device is answering us, which is what the
        # watchdog needs. The content only matters for diagnostics.
        if not self._saw_reply:
            log.info("the device answers our keepalives")
        self._saw_reply = True
        if data and data[0] == protocol.SYNC_TX_CHALLENGE:
            log.warning(
                "the Click replied with an encryption challenge -- pair it with "
                "the official Zwift app once, then try again"
            )
        elif data and data[0] != protocol.SYNC_TX_RIDE_ON:
            log.debug("reply: %s", bytes(data).hex(" "))

    def _fire(self, direction: str) -> None:
        with self._lock:
            self._shifts[direction] += 1
            self._last_shift = time.monotonic()
        log.info("shift %s", direction)
        if self._on_shift is not None:
            try:
                self._on_shift(direction)
            except Exception:  # noqa: BLE001 -- must not break the BLE loop
                log.exception("shift handler raised")

    # ------------------------------------------------------------------
    # Small asyncio helpers
    # ------------------------------------------------------------------
    async def _call(self, coro: object, timeout: float, what: str) -> object:
        """Await ``coro`` with a timeout, turning a hang into a lost link."""
        try:
            return await asyncio.wait_for(coro, timeout)  # type: ignore[arg-type]
        except asyncio.TimeoutError as exc:
            raise LinkLost("%s timed out after %.0f s" % (what, timeout)) from exc

    async def _write(self, client: BleakClient, payload: bytes, what: str) -> None:
        await self._call(
            client.write_gatt_char(
                protocol.CHAR_SYNC_RX, payload, response=self._write_response
            ),
            self.cfg.write_timeout,
            what,
        )

    async def _wait_first(
        self, timeout: Optional[float], *events: Optional[asyncio.Event]
    ) -> bool:
        """Wait for the first of ``events``, or for ``timeout``.

        Returns True if an event fired.
        """
        real = [e for e in events if e is not None]
        if not real:
            await asyncio.sleep(timeout or 0)
            return False
        tasks = [asyncio.create_task(e.wait()) for e in real]
        try:
            done, _ = await asyncio.wait(
                tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            return bool(done)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _sleep(self, delay: Optional[float]) -> None:
        """Sleep, but wake up early when the UI asks for something.

        ``delay=None`` waits indefinitely for a command.
        """
        await self._wait_first(delay, self._wake)
        if self._wake is not None:
            self._wake.clear()
