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
    def test_missing_ack_requires_confirmed_factory_default(self):
        class FakeScanner:
            scanner_model = qr.MODEL_GM65
            baudrate = qr.BAUD_RATE_115200

            def __init__(self, mode):
                self.mode = mode

            def query(self, data):
                return None

            def _set_baud(self, baudrate):
                self.baudrate = baudrate

            def get_setting(self, addr, **kwargs):
                return self.mode

        with patch.object(qr.time, "sleep_ms", lambda _delay: None, create=True):
            verified = FakeScanner(0x02)
            self.assertTrue(qr.QRHost._send_factory_reset(verified))
            self.assertEqual(verified.baudrate, qr.BAUD_RATE_9600)

            wrong_mode = FakeScanner(0x01)
            self.assertFalse(qr.QRHost._send_factory_reset(wrong_mode))
            self.assertEqual(wrong_mode.baudrate, qr.BAUD_RATE_115200)

            unreadable_mode = FakeScanner(None)
            self.assertFalse(qr.QRHost._send_factory_reset(unreadable_mode))
            self.assertEqual(unreadable_mode.baudrate, qr.BAUD_RATE_115200)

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

