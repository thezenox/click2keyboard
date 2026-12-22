"""Pretend to be a training app, and check what our network output offers.

This does what TrainingPeaks Virtual would do: browse for the WFTNP service on
the LAN, connect, discover the services and characteristics, subscribe to the
button characteristic, and print every notification that arrives.

Point it at the shifter while that is running with the network output enabled.
If the probe sees your shifts but the training app does not, the problem is on
the app's side of the wire, not ours -- which is the question worth being able
to answer separately.

    python tools/wftnp_probe.py                  # find it over mDNS
    python tools/wftnp_probe.py --host 192.168.1.5
    python tools/wftnp_probe.py --discover-only  # just show what is advertised
"""
from __future__ import annotations

import argparse
import socket
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clickshift import obc  # noqa: E402
from clickshift import wftnp  # noqa: E402


def discover(timeout: float):
    """Browse for WFTNP devices; returns a list of (name, host, port, txt)."""
    from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

    found = []

    class Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name, timeout=3000)
            if info is None:
                return
            addresses = [socket.inet_ntoa(a) for a in info.addresses if len(a) == 4]
            txt = {
                k.decode("utf-8", "replace"): (v or b"").decode("utf-8", "replace")
                for k, v in (info.properties or {}).items()
            }
            found.append((name, addresses[0] if addresses else "", info.port, txt))

        def update_service(self, zc, type_, name):
            pass

        def remove_service(self, zc, type_, name):
            pass

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, wftnp.SERVICE_TYPE, Listener())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not found:
            time.sleep(0.2)
        time.sleep(0.4)
    finally:
        zc.close()
    return found


class Probe:
    def __init__(self, host: str, port: int):
        self.sock = socket.create_connection((host, port), timeout=10)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.seq = 0

    def close(self):
        self.sock.close()

    def _recv_exactly(self, count: int) -> bytes:
        chunks = b""
        while len(chunks) < count:
            part = self.sock.recv(count - len(chunks))
            if not part:
                raise ConnectionError("the device closed the connection")
            chunks += part
        return chunks

    def read_message(self):
        head = self._recv_exactly(wftnp.HEADER_SIZE)
        version, msg_type, seq, resp, length = wftnp.decode_header(head)
        data = self._recv_exactly(length) if length else b""
        return version, msg_type, seq, resp, data

    def request(self, msg_type: int, data: bytes = b""):
        self.seq = (self.seq + 1) % 256
        self.sock.sendall(wftnp.encode(msg_type, self.seq, 0, data))
        while True:
            version, got_type, seq, resp, payload = self.read_message()
            if got_type == wftnp.MSG_NOTIFICATION:
                report_notification(payload)
                continue
            return resp, payload


def report_notification(payload: bytes) -> None:
    if len(payload) < 16:
        print("   notification with a short payload: %s" % payload.hex(" "))
        return
    char = uuid.UUID(bytes=payload[:16])
    value = payload[16:]
    label = "button state" if char == obc.CHAR_BUTTON_STATE else str(char)
    decoded = ""
    if value and value[0] == obc.MSG_BUTTON_STATE:
        parts = []
        for i in range(1, len(value) - 1, 2):
            button, state = value[i], value[i + 1]
            name = {
                obc.BUTTON_SHIFT_UP: "shift up",
                obc.BUTTON_SHIFT_DOWN: "shift down",
                obc.BUTTON_GEAR_SET: "gear set",
            }.get(button, "button 0x%02x" % button)
            parts.append("%s %s" % (name, "PRESSED" if state else "released"))
        decoded = "  ->  " + ", ".join(parts)
    print("   NOTIFY %s: %s%s" % (label, value.hex(" "), decoded))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="skip discovery and connect to this address")
    parser.add_argument("--port", type=int, default=wftnp.DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=6.0,
                        help="how long to browse for the service")
    parser.add_argument("--discover-only", action="store_true")
    parser.add_argument("--listen", type=float, default=60.0,
                        help="seconds to stay subscribed (default: 60)")
    args = parser.parse_args()

    host, port = args.host, args.port

    if not host or args.discover_only:
        print("browsing for %s ..." % wftnp.SERVICE_TYPE)
        try:
            services = discover(args.timeout)
        except ImportError:
            print("zeroconf is not installed; use --host instead")
            return 2
        if not services:
            print("nothing found. Is the network output enabled?")
            return 1
        for name, address, service_port, txt in services:
            print("  found %s" % name)
            print("    address : %s:%s" % (address, service_port))
            for key, value in txt.items():
                print("    %-18s %s" % (key + ":", value))
        if args.discover_only:
            return 0
        host = services[0][1]
        port = services[0][2]

    print("\nconnecting to %s:%d ..." % (host, port))
    probe = Probe(host, port)
    try:
        # Apps send this right after connecting.
        app_info = bytes([obc.MSG_APP_INFORMATION, 1, 5]) + b"probe" \
            + bytes([3]) + b"1.0" + bytes([2, obc.BUTTON_SHIFT_UP,
                                           obc.BUTTON_SHIFT_DOWN])
        resp, _ = probe.request(
            wftnp.MSG_WRITE_CHARACTERISTIC,
            obc.CHAR_APP_INFORMATION.bytes + app_info,
        )
        print("  app information write -> response %d" % resp)

        resp, payload = probe.request(wftnp.MSG_DISCOVER_SERVICES)
        services_found = [uuid.UUID(bytes=payload[i:i + 16])
                          for i in range(0, len(payload) - 15, 16)]
        print("  services (%d) -> response %d" % (len(services_found), resp))
        for service in services_found:
            print("    %s%s" % (service,
                                "   <- OpenBikeControl" if service == obc.SERVICE
                                else ""))
        if obc.SERVICE not in services_found:
            print("  !! the OpenBikeControl service is missing")
            return 1

        resp, payload = probe.request(
            wftnp.MSG_DISCOVER_CHARACTERISTICS, obc.SERVICE.bytes
        )
        print("  characteristics -> response %d" % resp)
        body = payload[16:]
        for i in range(0, len(body) - 16, 17):
            char = uuid.UUID(bytes=body[i:i + 16])
            props = body[i + 16]
            flags = ",".join(
                n for bit, n in ((1, "read"), (2, "write"), (4, "notify"))
                if props & bit
            )
            print("    %s  [%s]" % (char, flags))

        resp, _ = probe.request(
            wftnp.MSG_READ_CHARACTERISTIC, obc.CHAR_BUTTON_STATE.bytes
        )
        print("  read button state -> response %d" % resp)

        resp, _ = probe.request(
            wftnp.MSG_ENABLE_NOTIFICATIONS,
            obc.CHAR_BUTTON_STATE.bytes + bytes([1]),
        )
        print("  subscribe -> response %d" % resp)
        if resp != 0:
            return 1

        print("\nsubscribed. Press the Click (or use \"Test keys\"). "
              "Ctrl-C to stop.\n")
        probe.sock.settimeout(args.listen)
        deadline = time.monotonic() + args.listen
        while time.monotonic() < deadline:
            try:
                _, msg_type, _, _, payload = probe.read_message()
            except socket.timeout:
                break
            if msg_type == wftnp.MSG_NOTIFICATION:
                report_notification(payload)
            else:
                print("   unexpected message type %d" % msg_type)
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        probe.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
