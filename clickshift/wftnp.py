"""WFTNP ("Wahoo Fitness Trainer Network Protocol", a.k.a. Direct Connect).

This is the device side: we advertise ourselves on the LAN over mDNS, a training
app connects over TCP, and from then on it is GATT carried over a TCP stream --
the app discovers our services and characteristics, subscribes to notifications,
and we push button presses at it.

Why bother, when we can already press keys: keystrokes only reach the window
that has focus. This does not. The training app may even run on a different
machine from the one the Click is paired to.

A warning about the protocol: Wahoo has never published a specification. The
framing below follows the reverse-engineered description at
https://github.com/elfrances/wahoo-fitness-tnp, and the header layout in
particular is not certain. Everything received is therefore logged as hex at
debug level, so an app that disagrees with our reading can be diagnosed from
the log rather than guessed at.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import struct
import threading
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional, Set, Tuple

from . import obc

log = logging.getLogger(__name__)

#: DNS-SD service type training apps browse for.
SERVICE_TYPE = "_wahoo-fitness-tnp._tcp.local."
DEFAULT_PORT = 36866

PROTOCOL_VERSION = 1

#: version, message type, sequence number, response code, data length (BE).
HEADER = struct.Struct(">BBBBH")
HEADER_SIZE = HEADER.size  # 6

# Message types
MSG_DISCOVER_SERVICES = 1
MSG_DISCOVER_CHARACTERISTICS = 2
MSG_READ_CHARACTERISTIC = 3
MSG_WRITE_CHARACTERISTIC = 4
MSG_ENABLE_NOTIFICATIONS = 5
MSG_NOTIFICATION = 6

MSG_NAMES = {
    MSG_DISCOVER_SERVICES: "discover services",
    MSG_DISCOVER_CHARACTERISTICS: "discover characteristics",
    MSG_READ_CHARACTERISTIC: "read characteristic",
    MSG_WRITE_CHARACTERISTIC: "write characteristic",
    MSG_ENABLE_NOTIFICATIONS: "enable notifications",
    MSG_NOTIFICATION: "notification",
}

# Response codes
RESP_SUCCESS = 0
RESP_INVALID_MESSAGE_TYPE = 1
RESP_GENERIC_ERROR = 2
RESP_SERVICE_NOT_FOUND = 3
RESP_CHARACTERISTIC_NOT_FOUND = 4
RESP_OPERATION_NOT_SUPPORTED = 5
RESP_WRITE_FAILED = 6


def encode(msg_type: int, seq: int, resp_code: int = RESP_SUCCESS,
           data: bytes = b"") -> bytes:
    """Build one WFTNP message."""
    return HEADER.pack(
        PROTOCOL_VERSION, msg_type & 0xFF, seq & 0xFF, resp_code & 0xFF, len(data)
    ) + data


def decode_header(raw: bytes) -> Tuple[int, int, int, int, int]:
    """(version, message type, sequence, response code, data length)."""
    return HEADER.unpack(raw)


def primary_ipv4() -> str:
    """The address other machines on the LAN would reach us on.

    Connecting a UDP socket sends nothing; it just makes the OS pick the
    interface it would route through, which is the one worth advertising.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 53))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


@dataclass
class NetworkStatus:
    running: bool = False
    port: int = DEFAULT_PORT
    address: str = ""
    name: str = ""
    clients: int = 0
    subscribed: int = 0
    #: What the connected app told us about itself, if anything.
    peer: str = ""
    app_info: str = ""
    error: str = ""
    notifications_sent: int = 0


@dataclass
class _Client:
    writer: asyncio.StreamWriter
    peer: str
    subscriptions: Set[uuid.UUID] = field(default_factory=set)


class WftnpServer:
    """Advertises this machine as a WFTNP device and serves one GATT service."""

    def __init__(self, config) -> None:
        self.cfg = config
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._clients: Dict[int, _Client] = {}
        self._next_client_id = 0
        self._zeroconf = None
        self._service_info = None
        self._mdns_lock = threading.Lock()
        self._mdns_closing = False
        self._lock = threading.Lock()
        self._status = NetworkStatus(port=config.network_port)
        #: Last value reported on the button characteristic, for reads.
        self._button_value = obc.idle()
        self._battery = 100
        self._click_connected = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._thread_main, name="wftnp", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning("network thread did not stop within %.0f s", timeout)
            self._thread = None

    def snapshot(self) -> NetworkStatus:
        with self._lock:
            status = NetworkStatus(**vars(self._status))
        return status

    def _update(self, **changes) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._status, key, value)

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    def send_button(self, direction: str, pressed: bool) -> None:
        """Notify every subscribed app that a shift button changed.

        Safe to call from any thread, never blocks and never raises.
        """
        try:
            value = obc.shift(direction, pressed)
        except ValueError:
            log.error("cannot encode shift %r", direction)
            return
        self._notify(obc.CHAR_BUTTON_STATE, value)

    def set_device_status(self, battery_percent: Optional[int],
                          click_connected: bool) -> None:
        """Keep the Device Status we would report in sync with reality."""
        if battery_percent is not None:
            self._battery = battery_percent
        self._click_connected = click_connected

    def _notify(self, characteristic: uuid.UUID, value: bytes) -> None:
        if characteristic == obc.CHAR_BUTTON_STATE:
            self._button_value = value
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._notify_on_loop, characteristic, value)
        except RuntimeError:
            pass

    def _notify_on_loop(self, characteristic: uuid.UUID, value: bytes) -> None:
        payload = characteristic.bytes + value
        message = encode(MSG_NOTIFICATION, 0, RESP_SUCCESS, payload)
        sent = 0
        for client in list(self._clients.values()):
            if characteristic not in client.subscriptions:
                continue
            try:
                client.writer.write(message)
                sent += 1
            except Exception as exc:  # noqa: BLE001
                log.debug("could not write to %s: %r", client.peer, exc)
        if sent:
            with self._lock:
                self._status.notifications_sent += 1
            log.debug("notified %d client(s): %s", sent, value.hex(" "))

    # ------------------------------------------------------------------
    # Thread / loop
    # ------------------------------------------------------------------
    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
            loop.run_forever()
        except Exception as exc:  # noqa: BLE001
            log.exception("network thread crashed")
            self._update(running=False, error=str(exc))
        finally:
            try:
                loop.run_until_complete(self._shutdown())
            except Exception:  # noqa: BLE001
                pass
            self._unregister_mdns()
            self._loop = None
            loop.close()
            self._update(running=False, clients=0, subscribed=0)
            log.info("network output stopped")

    async def _serve(self) -> None:
        port = self.cfg.network_port
        try:
            self._server = await asyncio.start_server(
                self._handle_client, host="0.0.0.0", port=port
            )
        except OSError as exc:
            log.error("could not listen on port %d: %s", port, exc)
            self._update(running=False, error=str(exc))
            raise

        address = primary_ipv4()
        name = self.cfg.network_device_name
        self._update(running=True, port=port, address=address, name=name, error="")
        log.info("network output listening on %s:%d as %r", address, port, name)

        # Registering a service does conflict probing and takes a couple of
        # seconds. Doing that here would block the event loop before it ever
        # starts accepting, so an app connecting straight away would be left
        # hanging. It goes on its own thread instead.
        threading.Thread(
            target=self._register_mdns,
            args=(address, port, name),
            name="wftnp-mdns",
            daemon=True,
        ).start()

    async def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._server = None
        for client in list(self._clients.values()):
            try:
                client.writer.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()

    # ------------------------------------------------------------------
    # mDNS
    # ------------------------------------------------------------------
    def _register_mdns(self, address: str, port: int, name: str) -> None:
        try:
            from zeroconf import ServiceInfo, Zeroconf
        except ImportError:
            log.error(
                "zeroconf is not installed, so the app cannot discover us; "
                "install it or point the app at %s:%d manually", address, port
            )
            self._update(error="zeroconf missing")
            return

        # Which service UUIDs we claim to offer. The reverse-engineered spec
        # describes this as a list of 16-bit UUIDs, but OpenBikeControl's is a
        # 128-bit one, so the right spelling here is genuinely unknown. It is a
        # setting precisely so it can be tried both ways without a rebuild.
        properties = {
            "serial-number": self.cfg.network_serial,
            "mac-address": self.cfg.network_mac,
            "ble-service-uuids": self.cfg.network_service_uuids,
        }
        safe_name = name.replace(".", " ")
        try:
            with self._mdns_lock:
                if self._mdns_closing:
                    return
                self._zeroconf = Zeroconf()
            self._service_info = ServiceInfo(
                SERVICE_TYPE,
                "%s.%s" % (safe_name, SERVICE_TYPE),
                addresses=[socket.inet_aton(address)],
                port=port,
                properties=properties,
                server="%s.local." % safe_name.replace(" ", "-"),
            )
            # strict=False is required, not optional: DNS-SD limits a service
            # name to 15 characters and "wahoo-fitness-tnp" is 17. Wahoo's own
            # devices advertise it anyway, so the apps browsing for it expect
            # exactly this name -- we have to break the same rule to be found.
            self._zeroconf.register_service(self._service_info, strict=False)
            log.info("announced over mDNS as %r on %s", safe_name, SERVICE_TYPE)
            log.debug("mDNS TXT: %s", properties)
        except Exception as exc:  # noqa: BLE001
            log.error("mDNS announcement failed: %s", exc)
            self._update(error="mDNS: %s" % exc)

    def _unregister_mdns(self) -> None:
        with self._mdns_lock:
            self._mdns_closing = True
            zeroconf, info = self._zeroconf, self._service_info
            self._zeroconf = None
            self._service_info = None
        if zeroconf is None:
            return
        try:
            if info is not None:
                zeroconf.unregister_service(info)
            zeroconf.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------
    async def _handle_client(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        peer = "?"
        try:
            peer = "%s:%d" % writer.get_extra_info("peername")[:2]
        except Exception:  # noqa: BLE001
            pass
        client_id = self._next_client_id
        self._next_client_id += 1
        client = _Client(writer=writer, peer=peer)
        self._clients[client_id] = client
        self._update(clients=len(self._clients), peer=peer)
        log.info("app connected from %s", peer)

        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:  # noqa: BLE001
            pass

        try:
            while True:
                head = await reader.readexactly(HEADER_SIZE)
                version, msg_type, seq, resp_code, length = decode_header(head)
                data = await reader.readexactly(length) if length else b""
                log.debug(
                    "<- %s v%d seq=%d len=%d data=%s",
                    MSG_NAMES.get(msg_type, "type 0x%02x" % msg_type),
                    version, seq, length, data.hex(" "),
                )
                reply = self._dispatch(client, msg_type, seq, data)
                if reply is not None:
                    writer.write(reply)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("error while serving %s", peer)
        finally:
            self._clients.pop(client_id, None)
            self._update(
                clients=len(self._clients),
                subscribed=sum(1 for c in self._clients.values() if c.subscriptions),
            )
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            log.info("app disconnected (%s)", peer)

    def _dispatch(self, client: _Client, msg_type: int, seq: int,
                  data: bytes) -> Optional[bytes]:
        if msg_type == MSG_DISCOVER_SERVICES:
            return encode(msg_type, seq, RESP_SUCCESS, obc.SERVICE.bytes)

        if msg_type == MSG_DISCOVER_CHARACTERISTICS:
            if len(data) < 16:
                return encode(msg_type, seq, RESP_GENERIC_ERROR)
            requested = uuid.UUID(bytes=data[:16])
            if requested != obc.SERVICE:
                log.debug("unknown service requested: %s", requested)
                return encode(msg_type, seq, RESP_SERVICE_NOT_FOUND, data[:16])
            payload = bytearray(obc.SERVICE.bytes)
            for char_uuid, properties in obc.CHARACTERISTICS:
                payload += char_uuid.bytes
                payload.append(properties)
            return encode(msg_type, seq, RESP_SUCCESS, bytes(payload))

        if msg_type == MSG_READ_CHARACTERISTIC:
            if len(data) < 16:
                return encode(msg_type, seq, RESP_GENERIC_ERROR)
            requested = uuid.UUID(bytes=data[:16])
            if requested == obc.CHAR_BUTTON_STATE:
                return encode(msg_type, seq, RESP_SUCCESS,
                              requested.bytes + self._button_value)
            return encode(msg_type, seq, RESP_CHARACTERISTIC_NOT_FOUND, data[:16])

        if msg_type == MSG_WRITE_CHARACTERISTIC:
            if len(data) < 16:
                return encode(msg_type, seq, RESP_GENERIC_ERROR)
            requested = uuid.UUID(bytes=data[:16])
            value = data[16:]
            if requested == obc.CHAR_APP_INFORMATION:
                described = obc.describe_app_information(value)
                log.info("app information: %s", described)
                self._update(app_info=described)
            elif requested == obc.CHAR_HAPTIC:
                # We have nothing to buzz, but acknowledging keeps the app happy.
                log.debug("haptic request ignored: %s", value.hex(" "))
            else:
                return encode(msg_type, seq, RESP_CHARACTERISTIC_NOT_FOUND,
                              data[:16])
            return encode(msg_type, seq, RESP_SUCCESS, requested.bytes)

        if msg_type == MSG_ENABLE_NOTIFICATIONS:
            if len(data) < 16:
                return encode(msg_type, seq, RESP_GENERIC_ERROR)
            requested = uuid.UUID(bytes=data[:16])
            enable = bool(data[16]) if len(data) > 16 else True
            known = any(requested == c for c, _ in obc.CHARACTERISTICS)
            if not known:
                return encode(msg_type, seq, RESP_CHARACTERISTIC_NOT_FOUND,
                              data[:16])
            if enable:
                client.subscriptions.add(requested)
            else:
                client.subscriptions.discard(requested)
            self._update(
                subscribed=sum(1 for c in self._clients.values() if c.subscriptions)
            )
            log.info("%s notifications for %s",
                     "enabled" if enable else "disabled",
                     "button state" if requested == obc.CHAR_BUTTON_STATE
                     else str(requested))
            return encode(msg_type, seq, RESP_SUCCESS, requested.bytes)

        log.warning("unsupported message type 0x%02x from %s", msg_type, client.peer)
        return encode(msg_type, seq, RESP_INVALID_MESSAGE_TYPE)
