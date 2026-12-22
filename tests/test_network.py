"""Tests for the OpenBikeControl encoding and the WFTNP framing.

Pure encoding and dispatch logic -- no sockets, no mDNS, so this runs anywhere.
"""
import unittest
import uuid

from clickshift import obc, wftnp
from clickshift.config import Config


class TestOpenBikeControl(unittest.TestCase):
    def test_shift_up_pressed_is_three_bytes(self):
        """The example from the specification."""
        self.assertEqual(obc.shift("up", True), bytes([0x01, 0x01, 0x01]))

    def test_shift_encoding(self):
        self.assertEqual(obc.shift("up", False), bytes([0x01, 0x01, 0x00]))
        self.assertEqual(obc.shift("down", True), bytes([0x01, 0x02, 0x01]))
        self.assertEqual(obc.shift("down", False), bytes([0x01, 0x02, 0x00]))

    def test_unknown_direction(self):
        with self.assertRaises(ValueError):
            obc.shift("sideways", True)

    def test_gear_set_is_offset_by_one(self):
        """Gear 1 travels as 0x02; 0x00 and 0x01 are reserved no-ops."""
        self.assertEqual(obc.gear_set(1), bytes([0x01, 0x03, 0x02]))
        self.assertEqual(obc.gear_set(11), bytes([0x01, 0x03, 0x0C]))
        with self.assertRaises(ValueError):
            obc.gear_set(0)

    def test_idle_reports_both_released(self):
        self.assertEqual(obc.idle(), bytes([0x01, 0x01, 0x00, 0x02, 0x00]))

    def test_multiple_buttons_in_one_message(self):
        encoded = obc.button_state([(0x01, 0x01), (0x30, 0x01), (0x14, 0x01)])
        self.assertEqual(encoded, bytes([0x01, 0x01, 0x01, 0x30, 0x01, 0x14, 0x01]))

    def test_device_status(self):
        self.assertEqual(obc.device_status(93, True), bytes([0x02, 93, 0x01]))
        self.assertEqual(obc.device_status(250, False), bytes([0x02, 100, 0x00]))

    def test_describe_app_information(self):
        value = (bytes([obc.MSG_APP_INFORMATION, 1, 3]) + b"tpv"
                 + bytes([5]) + b"1.2.3" + bytes([2, 0x01, 0x02]))
        described = obc.describe_app_information(value)
        self.assertIn("tpv", described)
        self.assertIn("1.2.3", described)
        self.assertIn("0x01", described)

    def test_describe_app_information_survives_garbage(self):
        self.assertIsInstance(obc.describe_app_information(b"\x04\x01"), str)
        self.assertIsInstance(obc.describe_app_information(b""), str)
        self.assertIsInstance(obc.describe_app_information(b"\x04\x01\xff"), str)


class TestWftnpFraming(unittest.TestCase):
    def test_header_is_six_bytes(self):
        self.assertEqual(wftnp.HEADER_SIZE, 6)

    def test_round_trip(self):
        message = wftnp.encode(wftnp.MSG_NOTIFICATION, 7, 0, b"\x01\x02")
        version, msg_type, seq, resp, length = wftnp.decode_header(
            message[:wftnp.HEADER_SIZE]
        )
        self.assertEqual(version, wftnp.PROTOCOL_VERSION)
        self.assertEqual(msg_type, wftnp.MSG_NOTIFICATION)
        self.assertEqual(seq, 7)
        self.assertEqual(resp, 0)
        self.assertEqual(length, 2)
        self.assertEqual(message[wftnp.HEADER_SIZE:], b"\x01\x02")

    def test_length_is_big_endian(self):
        message = wftnp.encode(1, 0, 0, b"x" * 258)
        self.assertEqual(message[4:6], bytes([0x01, 0x02]))

    def test_empty_payload(self):
        self.assertEqual(len(wftnp.encode(wftnp.MSG_DISCOVER_SERVICES, 1)), 6)

    def test_uuid_bytes_are_in_written_order(self):
        """The protocol sends UUIDs big-endian, not BLE's little-endian order."""
        self.assertEqual(obc.SERVICE.bytes[:4], bytes([0xD2, 0x73, 0xF6, 0x80]))
        self.assertNotEqual(obc.SERVICE.bytes, obc.SERVICE.bytes_le)


class _FakeWriter:
    def __init__(self):
        self.written = b""

    def write(self, data):
        self.written += data


class TestDispatch(unittest.TestCase):
    """The request/response behaviour an app will exercise."""

    def setUp(self):
        self.server = wftnp.WftnpServer(Config().validated())
        self.client = wftnp._Client(writer=_FakeWriter(), peer="test")

    def _call(self, msg_type, data=b""):
        reply = self.server._dispatch(self.client, msg_type, 42, data)
        self.assertIsNotNone(reply)
        _, got_type, seq, resp, length = wftnp.decode_header(
            reply[:wftnp.HEADER_SIZE]
        )
        self.assertEqual(got_type, msg_type)
        self.assertEqual(seq, 42, "the sequence number must be echoed back")
        return resp, reply[wftnp.HEADER_SIZE:]

    def test_discover_services_returns_the_obc_service(self):
        resp, payload = self._call(wftnp.MSG_DISCOVER_SERVICES)
        self.assertEqual(resp, wftnp.RESP_SUCCESS)
        self.assertEqual(uuid.UUID(bytes=payload), obc.SERVICE)

    def test_discover_characteristics(self):
        resp, payload = self._call(
            wftnp.MSG_DISCOVER_CHARACTERISTICS, obc.SERVICE.bytes
        )
        self.assertEqual(resp, wftnp.RESP_SUCCESS)
        self.assertEqual(uuid.UUID(bytes=payload[:16]), obc.SERVICE)
        body = payload[16:]
        self.assertEqual(len(body), 3 * 17)
        first = uuid.UUID(bytes=body[:16])
        self.assertEqual(first, obc.CHAR_BUTTON_STATE)
        self.assertEqual(body[16], obc.PROP_READ | obc.PROP_NOTIFY)

    def test_unknown_service_is_rejected(self):
        resp, _ = self._call(wftnp.MSG_DISCOVER_CHARACTERISTICS, uuid.uuid4().bytes)
        self.assertEqual(resp, wftnp.RESP_SERVICE_NOT_FOUND)

    def test_read_button_state(self):
        resp, payload = self._call(
            wftnp.MSG_READ_CHARACTERISTIC, obc.CHAR_BUTTON_STATE.bytes
        )
        self.assertEqual(resp, wftnp.RESP_SUCCESS)
        self.assertEqual(payload[16:], obc.idle())

    def test_read_unknown_characteristic(self):
        resp, _ = self._call(wftnp.MSG_READ_CHARACTERISTIC, uuid.uuid4().bytes)
        self.assertEqual(resp, wftnp.RESP_CHARACTERISTIC_NOT_FOUND)

    def test_subscribe_and_unsubscribe(self):
        resp, _ = self._call(
            wftnp.MSG_ENABLE_NOTIFICATIONS, obc.CHAR_BUTTON_STATE.bytes + b"\x01"
        )
        self.assertEqual(resp, wftnp.RESP_SUCCESS)
        self.assertIn(obc.CHAR_BUTTON_STATE, self.client.subscriptions)

        resp, _ = self._call(
            wftnp.MSG_ENABLE_NOTIFICATIONS, obc.CHAR_BUTTON_STATE.bytes + b"\x00"
        )
        self.assertEqual(resp, wftnp.RESP_SUCCESS)
        self.assertNotIn(obc.CHAR_BUTTON_STATE, self.client.subscriptions)

    def test_app_information_write_is_recorded(self):
        value = (bytes([obc.MSG_APP_INFORMATION, 1, 3]) + b"tpv"
                 + bytes([3]) + b"9.9" + bytes([0]))
        resp, payload = self._call(
            wftnp.MSG_WRITE_CHARACTERISTIC,
            obc.CHAR_APP_INFORMATION.bytes + value,
        )
        self.assertEqual(resp, wftnp.RESP_SUCCESS)
        self.assertEqual(uuid.UUID(bytes=payload), obc.CHAR_APP_INFORMATION)
        self.assertIn("tpv", self.server.snapshot().app_info)

    def test_unknown_message_type(self):
        resp, _ = self._call(99)
        self.assertEqual(resp, wftnp.RESP_INVALID_MESSAGE_TYPE)

    def test_truncated_payload_does_not_crash(self):
        resp, _ = self._call(wftnp.MSG_DISCOVER_CHARACTERISTICS, b"\x01\x02")
        self.assertEqual(resp, wftnp.RESP_GENERIC_ERROR)


class TestOutputModes(unittest.TestCase):
    def test_config_rejects_an_unknown_mode(self):
        config = Config()
        config.output_mode = "carrier pigeon"
        config.validated()
        self.assertEqual(config.output_mode, "keyboard")

    def test_known_modes_survive(self):
        for mode in ("keyboard", "network", "both"):
            config = Config()
            config.output_mode = mode
            config.validated()
            self.assertEqual(config.output_mode, mode)

    def test_port_is_clamped(self):
        config = Config()
        config.network_port = 999999
        config.validated()
        self.assertEqual(config.network_port, 65535)


if __name__ == "__main__":
    unittest.main()
