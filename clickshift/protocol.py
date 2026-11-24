"""Zwift Click BLE protocol: UUIDs, handshake payloads and frame decoding.

Everything in here is pure data handling -- no BLE, no I/O -- so it can be unit
tested without hardware.

The protocol knowledge comes from the reverse engineering work of
ajchellew/zwiftplay and michalbychawski/zwift-click-bridge.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, Union

# --------------------------------------------------------------------------
# GATT
# --------------------------------------------------------------------------
# Zwift's custom service. All of Zwift's accessories share the last four
# groups; only the first group differs between characteristics.
SERVICE = "00000001-19ca-4651-86e5-fa29dcdd09d1"
CHAR_ASYNC = "00000002-19ca-4651-86e5-fa29dcdd09d1"    # notify: buttons, battery, status
CHAR_SYNC_RX = "00000003-19ca-4651-86e5-fa29dcdd09d1"  # write:  handshake and keepalive
CHAR_SYNC_TX = "00000004-19ca-4651-86e5-fa29dcdd09d1"  # notify: the device's replies

CHAR_BATTERY = "00002a19-0000-1000-8000-00805f9b34fb"
CHAR_FIRMWARE = "00002a26-0000-1000-8000-00805f9b34fb"

# --------------------------------------------------------------------------
# Handshake and keepalive
# --------------------------------------------------------------------------
RIDE_ON = b"RideOn"

#: Written first on connect; the two trailing bytes are part of the activation
#: sequence used by zwift-click-bridge.
HANDSHAKE_START = RIDE_ON + b"\x02\x03"

#: Two further activation writes that follow the handshake.
ACTIVATE_STEPS: Tuple[bytes, ...] = (b"\x00\x08\x00", b"\x00\x08\x10")

#: Written every few seconds for as long as we are connected. Without it the
#: Click deep-sleeps after roughly a minute of no button activity and the link
#: dies with a supervision timeout.
KEEPALIVE = RIDE_ON

#: First byte of the device's reply to a keepalive write, seen on CHAR_SYNC_TX.
SYNC_TX_RIDE_ON = 0x52  # 'R'

#: A Click that has never been unlocked by the official Zwift app answers with
#: a crypto challenge instead. We cannot complete that handshake.
SYNC_TX_CHALLENGE = 0xFF

# --------------------------------------------------------------------------
# Message types on CHAR_ASYNC (first byte of every notification)
# --------------------------------------------------------------------------
MSG_BUTTONS_V1 = 0x37  # 55: older Click -- field 1 = "+", field 2 = "-"
MSG_BUTTONS_V2 = 0x23  # 35: Play / newer Click -- field 1 = a button bitmask
MSG_BATTERY = 0x19     # 25: field 2 = percent

#: Bit positions inside the V2 bitmask. A *cleared* bit means pressed.
V2_BIT_SHIFT_UP = 0x1000
V2_BIT_SHIFT_DOWN = 0x100


# --------------------------------------------------------------------------
# Minimal protobuf reading
# --------------------------------------------------------------------------
def read_varint(buf: bytes, i: int) -> Tuple[Optional[int], int]:
    """Read one protobuf varint from ``buf`` at ``i`` -> (value, next index).

    Returns ``(None, i)`` if the buffer ends mid-varint or the value is absurdly
    long, so a corrupt frame can never spin this forever.
    """
    result = 0
    shift = 0
    while i < len(buf):
        b = buf[i]
        result |= (b & 0x7F) << shift
        i += 1
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            return None, i
    return None, i


def parse_fields(buf: bytes) -> Dict[int, int]:
    """Parse a flat protobuf message, keeping the varint fields.

    Other wire types are skipped rather than decoded -- the Click only sends
    varints in the messages we care about.
    """
    out: Dict[int, int] = {}
    i = 0
    while i < len(buf):
        key, i = read_varint(buf, i)
        if key is None:
            break
        field, wire = key >> 3, key & 0x07
        if field == 0:
            break  # field numbers start at 1; this is not protobuf
        if wire == 0:
            val, i = read_varint(buf, i)
            if val is None:
                break
            out[field] = val
        elif wire == 2:  # length delimited
            length, i = read_varint(buf, i)
            if length is None:
                break
            i += length
        elif wire == 5:  # 32 bit
            i += 4
        elif wire == 1:  # 64 bit
            i += 8
        else:
            break
    return out


# --------------------------------------------------------------------------
# Decoded frames
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Buttons:
    """Current pressed state of the two shift buttons."""

    up: bool
    down: bool


@dataclass(frozen=True)
class Battery:
    percent: int


@dataclass(frozen=True)
class Unknown:
    msg_type: int
    length: int


Frame = Union[Buttons, Battery, Unknown]


def decode_async_frame(data: bytes) -> Optional[Frame]:
    """Decode one CHAR_ASYNC notification.

    Returns ``None`` when the frame carries no usable information. That matters:
    an undecodable button frame must never be reported as "both buttons
    released", because that would silently corrupt the press/release edge state
    we track.
    """
    data = bytes(data)
    if not data:
        return None
    msg_type, payload = data[0], data[1:]

    if msg_type == MSG_BATTERY:
        percent = parse_fields(payload).get(2)
        if percent is None or not 0 <= percent <= 100:
            return None
        return Battery(percent)

    if msg_type == MSG_BUTTONS_V1:
        fields = parse_fields(payload)
        # Both fields are normally present and explicit (08 00 10 01). A payload
        # carrying neither is not a button frame at all.
        if 1 not in fields and 2 not in fields:
            return None
        return Buttons(up=fields.get(1, 1) == 0, down=fields.get(2, 1) == 0)

    if msg_type == MSG_BUTTONS_V2:
        mask = parse_fields(payload).get(1)
        if mask is None:
            return None
        return Buttons(
            up=not mask & V2_BIT_SHIFT_UP,
            down=not mask & V2_BIT_SHIFT_DOWN,
        )

    return Unknown(msg_type, len(payload))


# --------------------------------------------------------------------------
# Button state -> shift events
# --------------------------------------------------------------------------
class ShiftDecider:
    """Turns a stream of button states into discrete shift events."""

    def __init__(self, fire_on: str = "press") -> None:
        self.fire_on = fire_on
        self._up = False
        self._down = False

    def feed(self, buttons: Buttons) -> List[str]:
        """Return the shifts ("up" / "down") this state change should trigger."""
        fired: List[str] = []
        for name, pressed in (("up", buttons.up), ("down", buttons.down)):
            attr = "_up" if name == "up" else "_down"
            if pressed != getattr(self, attr):
                if (self.fire_on == "press") == pressed:
                    fired.append(name)
                setattr(self, attr, pressed)
        return fired

    def reset(self) -> None:
        """Forget the current button state, e.g. after a reconnect."""
        self._up = False
        self._down = False
