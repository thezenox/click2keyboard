"""OpenBikeControl: the controller protocol TrainingPeaks Virtual speaks natively.

An open standard (MIT, free to implement) published at https://openbikecontrol.org.
A training app subscribes to the Button State characteristic and we notify it
whenever a button changes -- which is the whole protocol, as far as shifting is
concerned.

The same three-byte message works over BLE and over the network transport, so
everything here is pure encoding with no transport knowledge.

Spec: https://openbikecontrol.org/protocol and .../ble
"""
from __future__ import annotations

import uuid
from typing import Iterable, Sequence, Tuple

# --------------------------------------------------------------------------
# GATT layout
# --------------------------------------------------------------------------
SERVICE = uuid.UUID("d273f680-d548-419d-b9d1-fa0472345229")
CHAR_BUTTON_STATE = uuid.UUID("d273f681-d548-419d-b9d1-fa0472345229")
CHAR_HAPTIC = uuid.UUID("d273f682-d548-419d-b9d1-fa0472345229")
CHAR_APP_INFORMATION = uuid.UUID("d273f683-d548-419d-b9d1-fa0472345229")

# Characteristic property bits, as used by the network transport.
PROP_READ = 0x01
PROP_WRITE = 0x02
PROP_NOTIFY = 0x04

#: What we expose: a button source the app reads and subscribes to, plus the
#: two characteristics the app writes to.
CHARACTERISTICS: Sequence[Tuple[uuid.UUID, int]] = (
    (CHAR_BUTTON_STATE, PROP_READ | PROP_NOTIFY),
    (CHAR_HAPTIC, PROP_WRITE),
    (CHAR_APP_INFORMATION, PROP_WRITE),
)

# --------------------------------------------------------------------------
# Message types (first byte of a characteristic value)
# --------------------------------------------------------------------------
MSG_BUTTON_STATE = 0x01     # device -> app
MSG_DEVICE_STATUS = 0x02    # device -> app
MSG_HAPTIC = 0x03           # app -> device
MSG_APP_INFORMATION = 0x04  # app -> device

# --------------------------------------------------------------------------
# Button identifiers inside a Button State message
# --------------------------------------------------------------------------
BUTTON_SHIFT_UP = 0x01
BUTTON_SHIFT_DOWN = 0x02
BUTTON_GEAR_SET = 0x03
BUTTON_CHAINRING_SET = 0x04
BUTTON_CASSETTE_SET = 0x05

STATE_RELEASED = 0x00
STATE_PRESSED = 0x01

#: Our two shift directions mapped onto the protocol's button ids.
BUTTON_FOR_DIRECTION = {"up": BUTTON_SHIFT_UP, "down": BUTTON_SHIFT_DOWN}


def button_state(pairs: Iterable[Tuple[int, int]]) -> bytes:
    """Encode a Button State message from (button id, state) pairs.

    >>> button_state([(BUTTON_SHIFT_UP, STATE_PRESSED)]).hex(" ")
    '01 01 01'
    """
    out = bytearray([MSG_BUTTON_STATE])
    for button_id, state in pairs:
        out.append(button_id & 0xFF)
        out.append(state & 0xFF)
    return bytes(out)


def shift(direction: str, pressed: bool) -> bytes:
    """Encode one shift button going down or coming back up."""
    try:
        button_id = BUTTON_FOR_DIRECTION[direction]
    except KeyError:
        raise ValueError("unknown shift direction: " + repr(direction)) from None
    return button_state([(button_id, STATE_PRESSED if pressed else STATE_RELEASED)])


def gear_set(gear: int) -> bytes:
    """Select an absolute gear (1-based).

    The protocol encodes the index offset by one, so gear 1 travels as 0x02 --
    0x00 and 0x01 are reserved as no-ops for these button ids.
    """
    if gear < 1:
        raise ValueError("gear must be 1 or greater")
    return button_state([(BUTTON_GEAR_SET, gear + 1)])


def idle() -> bytes:
    """Both shift buttons released: the resting state we report on a read."""
    return button_state([
        (BUTTON_SHIFT_UP, STATE_RELEASED),
        (BUTTON_SHIFT_DOWN, STATE_RELEASED),
    ])


def device_status(battery_percent: int, connected: bool) -> bytes:
    """Device Status message: battery level and whether our Click is attached."""
    return bytes([
        MSG_DEVICE_STATUS,
        max(0, min(100, int(battery_percent))) & 0xFF,
        0x01 if connected else 0x00,
    ])


def describe_app_information(value: bytes) -> str:
    """Decode an App Information write into something loggable.

    Layout: 0x04, version, appIdLen, appId, appVerLen, appVer, buttonCount,
    buttonIds. Apps send it right after connecting, so this is how we find out
    what actually talked to us -- worth logging verbatim while the network
    transport is still being proven out.
    """
    if len(value) < 3 or value[0] != MSG_APP_INFORMATION:
        return "unrecognised app information: " + value.hex(" ")
    try:
        i = 2
        id_len = value[i]
        i += 1
        app_id = value[i:i + id_len].decode("utf-8", "replace")
        i += id_len
        ver_len = value[i]
        i += 1
        app_version = value[i:i + ver_len].decode("utf-8", "replace")
        i += ver_len
        buttons = []
        if i < len(value):
            count = value[i]
            i += 1
            buttons = list(value[i:i + count])
        return "app %r version %r, %d button(s): %s" % (
            app_id, app_version, len(buttons),
            ", ".join("0x%02x" % b for b in buttons) or "-",
        )
    except (IndexError, ValueError):
        return "malformed app information: " + value.hex(" ")
