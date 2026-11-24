"""Tests for the frame decoding and the press/release edge logic.

Pure logic, no BLE and no hardware, so this runs anywhere.
"""
import unittest

from clickshift import protocol
from clickshift.protocol import Battery, Buttons, ShiftDecider, Unknown


def frame(hexstring: str) -> bytes:
    return bytes.fromhex(hexstring.replace(" ", ""))


class TestVarint(unittest.TestCase):
    def test_single_byte(self):
        self.assertEqual(protocol.read_varint(b"\x05", 0), (5, 1))

    def test_multi_byte(self):
        # 0x1000 encodes as 80 20, 0x100 as 80 02.
        self.assertEqual(protocol.read_varint(frame("80 20"), 0), (0x1000, 2))
        self.assertEqual(protocol.read_varint(frame("80 02"), 0), (0x100, 2))

    def test_truncated(self):
        self.assertEqual(protocol.read_varint(b"\x80", 0), (None, 1))

    def test_absurdly_long_does_not_hang(self):
        value, _ = protocol.read_varint(b"\x80" * 40, 0)
        self.assertIsNone(value)


class TestParseFields(unittest.TestCase):
    def test_two_varints(self):
        self.assertEqual(protocol.parse_fields(frame("08 00 10 01")), {1: 0, 2: 1})

    def test_skips_length_delimited(self):
        # field 3, wire type 2, 2 bytes payload, then field 1 = 7
        self.assertEqual(protocol.parse_fields(frame("1a 02 aa bb 08 07")), {1: 7})

    def test_garbage_terminates(self):
        self.assertIsInstance(protocol.parse_fields(frame("ff ff ff")), dict)


class TestButtonFramesV1(unittest.TestCase):
    """Older Click: type 0x37, field 1 = "+", field 2 = "-", 0 means pressed."""

    def test_plus_pressed(self):
        self.assertEqual(
            protocol.decode_async_frame(frame("37 08 00 10 01")),
            Buttons(up=True, down=False),
        )

    def test_minus_pressed(self):
        self.assertEqual(
            protocol.decode_async_frame(frame("37 08 01 10 00")),
            Buttons(up=False, down=True),
        )

    def test_nothing_pressed(self):
        self.assertEqual(
            protocol.decode_async_frame(frame("37 08 01 10 01")),
            Buttons(up=False, down=False),
        )

    def test_empty_payload_is_not_a_button_frame(self):
        """A bare 0x37 byte must not be read as "both buttons released".

        This is the battery collision: the standard battery characteristic
        reports a plain percentage byte, and 55 % is 0x37. Reporting that as a
        released state would corrupt the edge tracking.
        """
        self.assertIsNone(protocol.decode_async_frame(frame("37")))


class TestButtonFramesV2(unittest.TestCase):
    """Newer Click / Play: type 0x23, field 1 is a bitmask, clear bit = pressed."""

    IDLE = 0x1100  # both shift bits set == both released

    def _mask_frame(self, mask: int) -> bytes:
        payload = bytearray([0x08])
        while True:
            byte = mask & 0x7F
            mask >>= 7
            payload.append(byte | (0x80 if mask else 0))
            if not mask:
                break
        return bytes([0x23]) + bytes(payload)

    def test_idle(self):
        self.assertEqual(
            protocol.decode_async_frame(self._mask_frame(self.IDLE)),
            Buttons(up=False, down=False),
        )

    def test_shift_up_pressed(self):
        mask = self.IDLE & ~protocol.V2_BIT_SHIFT_UP
        self.assertEqual(
            protocol.decode_async_frame(self._mask_frame(mask)),
            Buttons(up=True, down=False),
        )

    def test_shift_down_pressed(self):
        mask = self.IDLE & ~protocol.V2_BIT_SHIFT_DOWN
        self.assertEqual(
            protocol.decode_async_frame(self._mask_frame(mask)),
            Buttons(up=False, down=True),
        )

    def test_missing_mask_is_undecodable(self):
        self.assertIsNone(protocol.decode_async_frame(frame("23")))


class TestOtherFrames(unittest.TestCase):
    def test_battery(self):
        self.assertEqual(
            protocol.decode_async_frame(frame("19 08 01 10 4b")), Battery(75)
        )

    def test_battery_out_of_range(self):
        self.assertIsNone(protocol.decode_async_frame(frame("19 10 ff 01")))

    def test_unknown_type(self):
        decoded = protocol.decode_async_frame(frame("2a 01 02 03"))
        self.assertEqual(decoded, Unknown(0x2A, 3))

    def test_empty(self):
        self.assertIsNone(protocol.decode_async_frame(b""))


class TestShiftDecider(unittest.TestCase):
    def test_fires_once_per_press(self):
        decider = ShiftDecider("press")
        self.assertEqual(decider.feed(Buttons(True, False)), ["up"])
        # A repeated notification of the same state must not shift again.
        self.assertEqual(decider.feed(Buttons(True, False)), [])
        self.assertEqual(decider.feed(Buttons(False, False)), [])
        self.assertEqual(decider.feed(Buttons(True, False)), ["up"])

    def test_fire_on_release(self):
        decider = ShiftDecider("release")
        self.assertEqual(decider.feed(Buttons(False, True)), [])
        self.assertEqual(decider.feed(Buttons(False, False)), ["down"])

    def test_both_buttons(self):
        decider = ShiftDecider("press")
        self.assertEqual(decider.feed(Buttons(True, True)), ["up", "down"])

    def test_reset_forgets_state(self):
        decider = ShiftDecider("press")
        decider.feed(Buttons(True, False))
        decider.reset()
        # After a reconnect the same pressed state is a fresh press.
        self.assertEqual(decider.feed(Buttons(True, False)), ["up"])

    def test_release_mode_does_not_fire_on_reset_state(self):
        decider = ShiftDecider("release")
        decider.feed(Buttons(True, False))
        decider.reset()
        self.assertEqual(decider.feed(Buttons(False, False)), [])


if __name__ == "__main__":
    unittest.main()
