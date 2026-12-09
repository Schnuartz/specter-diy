import os
from tempfile import TemporaryDirectory
from unittest.mock import Mock
import unittest
from unittest.mock import patch

import hosts.qr as qr
from hosts.core import Host
from hosts.usb import USBHost
from tests.util import clear_testdir


class HostSettingsRecoveryTest(unittest.TestCase):
    def test_legacy_or_invalid_settings_use_the_correct_host_default(self):
        with TemporaryDirectory() as tmp:
            class TestUSB(USBHost):
                SETTINGS_DIR = tmp

            class TestQR(Host):
                SETTINGS_DIR = tmp
                DEFAULT_SETTINGS = qr.QRHost.DEFAULT_SETTINGS

            with patch("hosts.usb.platform.enable_usb") as enable_usb, \
                 patch("hosts.usb.platform.disable_usb"):
                usb = TestUSB(tmp + "/usb")
                scanner = TestQR(tmp + "/scanner")
                for host in (usb, scanner):
                    with open(host.settings_fname, "wb"):
                        pass
                keystore = Mock()

                keystore.load_aead.return_value = (b"{}", b"")
                usb.load_settings(keystore)
                scanner.load_settings(keystore)
                self.assertFalse(usb.is_enabled)
                self.assertTrue(scanner.is_enabled)
                self.assertTrue(scanner.settings["sound"])
                enable_usb.assert_not_called()

                keystore.load_aead.return_value = (b'{"enabled":true,"aim":1}', b"")
                scanner.load_settings(keystore)
                self.assertFalse(scanner.is_enabled)

                keystore.load_aead.return_value = (b'{"enabled":true}', b"")
                usb.load_settings(keystore)
                self.assertTrue(usb.is_enabled)
                enable_usb.assert_called_once_with()

    def test_corrupted_host_settings_disable_host_and_are_preserved(self):
        clear_testdir()
        try:
            os.mkdir("testdir")
            class TestHost(Host):
                SETTINGS_DIR = "testdir/host-settings"

            host = TestHost("testdir/hosts")
            settings_path = host.settings_fname
            with open(settings_path, "wb") as settings:
                settings.write(b"corrupt authenticated settings")

            loaded = host.load_settings(object())

            self.assertFalse(loaded["enabled"])
            self.assertFalse(host.is_enabled)
            with open(settings_path, "rb") as settings:
                self.assertEqual(settings.read(), b"corrupt authenticated settings")
        finally:
            clear_testdir()


class QRFactoryResetRecoveryTest(unittest.TestCase):
    def test_missing_ack_requires_matching_factory_default_registers(self):
        class FakeScanner:
            scanner_model = qr.MODEL_GM65
            baudrate = qr.BAUD_RATE_115200
            _gm65_matches_factory_defaults = qr.QRHost._gm65_matches_factory_defaults
            _gm65_baud_matches = qr.QRHost._gm65_baud_matches

            def __init__(self):
                self.values = {
                    qr.SETTINGS_ADDR: 0x02,
                    qr.SERIAL_ADDR: 0,
                    qr.BAUD_RATE_ADDR: qr.GM65_DEFAULT_BAUD_REGS[0],
                    qr.BAUD_RATE_HIGH_ADDR: qr.GM65_DEFAULT_BAUD_REGS[1],
                }

            def query(self, data):
                return None

            def _set_baud(self, baudrate):
                self.baudrate = baudrate

            def get_setting(self, addr):
                return self.values.get(addr)

        with patch.object(qr.time, "sleep_ms", lambda _delay: None, create=True):
            verified = FakeScanner()
            self.assertTrue(qr.QRHost._send_factory_reset(verified))
            self.assertEqual(verified.baudrate, qr.BAUD_RATE_9600)

            for addr, value in ((qr.SETTINGS_ADDR, 1), (qr.SERIAL_ADDR, 1),
                                (qr.BAUD_RATE_ADDR, 0x1A), (qr.BAUD_RATE_HIGH_ADDR, None)):
                with self.subTest(addr=addr):
                    scanner = FakeScanner()
                    scanner.values[addr] = value
                    self.assertFalse(qr.QRHost._send_factory_reset(scanner))
                    self.assertEqual(scanner.baudrate, qr.BAUD_RATE_115200)

    def test_scanner_rejects_an_acknowledged_setting_that_was_not_applied(self):
        class FakeScanner:
            CMD_MODE = 0xD1
            _gm65_baud_matches = qr.QRHost._gm65_baud_matches
            manager = None

            def __init__(self, ignored):
                self.settings = {}
                self.ignored = ignored
                self.values = {qr.VERSION_ADDR: 0x86}

            def get_setting(self, addr, **kwargs):
                return self.values.get(addr, 0)

            def set_setting(self, addr, value):
                if addr != self.ignored:
                    self.values[addr] = value
                return True

            def save_settings_on_scanner(self):
                return True

            def query(self, _data):
                self.set_setting(qr.BAUD_RATE_ADDR, qr.BAUD_RATE[0])
                self.set_setting(qr.BAUD_RATE_HIGH_ADDR, qr.BAUD_RATE[1])
                return qr.SUCCESS

            def _set_baud(self, _baudrate):
                pass

        for ignored in (qr.QR_ADDR, qr.BAUD_RATE_ADDR):
            with self.subTest(ignored=ignored):
                self.assertFalse(qr.QRHost.configure_gm65(FakeScanner(ignored)))
        self.assertTrue(qr.QRHost.configure_gm65(FakeScanner(None)))

    def test_post_reset_configuration_failure_does_not_mark_reset_complete(self):
        class FakeScanner:
            _pre_reset_scanner = qr.QRHost._pre_reset_scanner
            _apply_post_reset_configuration = qr.QRHost._apply_post_reset_configuration

            def __init__(self):
                self.settings = {"enabled": True, "raw_fix_applied": True}
                self.configured = False
                self.marker_written = False

            def _send_factory_reset(self):
                return True

            def configure(self):
                return False

            def _mark_initial_reset_done(self):
                self.marker_written = True

        scanner = FakeScanner()
        old_settings = dict(scanner.settings)
        with patch.object(qr.time, "sleep_ms", lambda _delay: None, create=True):
            self.assertFalse(qr.QRHost._factory_reset_scanner_on_boot(scanner))
        self.assertEqual(scanner.settings, old_settings)
        self.assertFalse(scanner.marker_written)

