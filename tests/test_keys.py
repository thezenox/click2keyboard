"""Tests for key-name resolution and scan-code mapping.

No keystrokes are injected here -- SendInput always goes to whatever window has
focus, so a test that actually typed would type into the developer's desktop.
What is checked is the mapping, which is where the subtle mistakes live.
"""
import unittest

from clickshift import keys


class TestNormalise(unittest.TestCase):
    def test_case_and_whitespace(self):
        self.assertEqual(keys.normalise("  NUM   Plus "), "num plus")

    def test_aliases(self):
        self.assertEqual(keys.normalise("Numpad +"), "num plus")
        self.assertEqual(keys.normalise("PgUp"), "page up")
        self.assertEqual(keys.normalise("ESCAPE"), "esc")
        self.assertEqual(keys.normalise("Return"), "enter")


class TestResolve(unittest.TestCase):
    def test_numpad_is_not_the_main_row(self):
        """The whole point of the default mapping: numpad +, not the "+" key."""
        self.assertEqual(keys.resolve("num plus"), 0x6B)   # VK_ADD
        self.assertEqual(keys.resolve("num minus"), 0x6D)  # VK_SUBTRACT
        self.assertEqual(keys.resolve("plus"), 0xBB)       # VK_OEM_PLUS
        self.assertEqual(keys.resolve("minus"), 0xBD)      # VK_OEM_MINUS

    def test_letters_digits_function_keys(self):
        self.assertEqual(keys.resolve("a"), 0x41)
        self.assertEqual(keys.resolve("z"), 0x5A)
        self.assertEqual(keys.resolve("0"), 0x30)
        self.assertEqual(keys.resolve("f1"), 0x70)
        self.assertEqual(keys.resolve("f12"), 0x7B)
        self.assertEqual(keys.resolve("f24"), 0x87)
        self.assertEqual(keys.resolve("num 8"), 0x68)

    def test_unknown(self):
        with self.assertRaises(keys.UnknownKeyError):
            keys.resolve("wobble")

    def test_every_suggested_key_resolves(self):
        for name in keys.SUGGESTED_KEYS:
            keys.resolve(name)

    def test_every_alias_target_exists(self):
        for alias, target in keys._ALIASES.items():
            keys.resolve(target)


class TestScanCodes(unittest.TestCase):
    def test_arrows_are_extended(self):
        """Without the extended flag, arrow up is indistinguishable from numpad 8."""
        for name in ("up", "down", "left", "right"):
            scan, extended = keys._scan_code(keys.resolve(name))
            self.assertTrue(scan, name)
            self.assertTrue(extended, name + " must be flagged extended")

    def test_numpad_is_not_extended(self):
        for name in ("num plus", "num minus", "num 8"):
            _, extended = keys._scan_code(keys.resolve(name))
            self.assertFalse(extended, name + " must not be flagged extended")

    def test_numpad_divide_is_extended(self):
        _, extended = keys._scan_code(keys.resolve("num divide"))
        self.assertTrue(extended)

    def test_arrow_up_and_numpad_8_share_a_scan_code(self):
        """Exactly why the extended flag matters."""
        up_scan, up_ext = keys._scan_code(keys.resolve("up"))
        kp_scan, kp_ext = keys._scan_code(keys.resolve("num 8"))
        self.assertEqual(up_scan, kp_scan)
        self.assertNotEqual(up_ext, kp_ext)

    def test_everything_maps_to_some_scan_code(self):
        missing = [n for n in keys.key_names() if not keys._scan_code(keys.resolve(n))[0]]
        self.assertEqual(missing, [])


class TestInputStruct(unittest.TestCase):
    def test_input_size_matches_win32(self):
        """A wrong struct size makes SendInput fail silently."""
        import ctypes
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(keys.INPUT), expected)


class TestKeySender(unittest.TestCase):
    def test_overflow_is_dropped_not_raised(self):
        """A backed-up queue must never block or crash the BLE thread."""
        sender = keys.KeySender(queue_limit=2)  # deliberately not started
        with self.assertLogs("clickshift.keys", level="WARNING"):
            for _ in range(10):
                sender.tap("a", 10)
        self.assertEqual(sender.dropped, 8)

    def test_stop_without_start_is_safe(self):
        keys.KeySender().stop()


if __name__ == "__main__":
    unittest.main()
