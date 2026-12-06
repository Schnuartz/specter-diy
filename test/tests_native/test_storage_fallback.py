import os
import builtins
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import platform
from apps.wallets.wallet import WalletError
from apps.wallets.manager import WalletManager
from tests.util import clear_testdir, get_keystore, get_wallets_app, show_loader, communicate


class StorageFallbackTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "bash required")
    def test_release_builds_default_to_qspi_and_isolate_opt_in(self):
        script = Path(__file__).resolve().parents[2] / "build_firmware.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "make"
            fake.write_text("#!/bin/sh\nmkdir -p bin\nprintf '%s\\n' \"$*\" >> make.log\ntouch bin/specter-diy.bin bin/specter-diy.hex\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ.get("PATH", ""))
            env.pop("F469_DISABLE_QSPI", None)
            subprocess.run(["bash", str(script), "nobootloader"], cwd=tmp, env=env, check=True, stdout=subprocess.PIPE)
            self.assertIn("F469_DISABLE_QSPI=0", (root / "make.log").read_text())
            self.assertTrue((root / "release/disco-nobootloader.bin").exists())
            env["F469_DISABLE_QSPI"] = "1"
            subprocess.run(["bash", str(script), "nobootloader"], cwd=tmp, env=env, check=True, stdout=subprocess.PIPE)
            self.assertIn("F469_DISABLE_QSPI=1", (root / "make.log").read_text())
            self.assertTrue((root / "release/defective-qspi/disco-nobootloader.bin").exists())

    def test_only_explicit_disabled_build_redirects_qspi(self):
        with patch.object(platform, "simulator", False), \
             patch.object(platform.pyb, "f469_qspi_disabled", 1, create=True), \
             patch.object(platform.os, "stat", side_effect=OSError(19)):
            self.assertTrue(platform.fpath("/qspi/wallets").endswith("/flash/qspi/wallets"))

        with patch.object(platform, "simulator", False), \
             patch.object(platform.pyb, "f469_qspi_disabled", 0, create=True), \
             patch.object(platform.os, "stat", side_effect=OSError(19)):
            with self.assertRaises(OSError):
                platform.fpath("/qspi/wallets")

    def test_reserve_accounts_for_allocation_and_fails_closed(self):
        with patch.object(platform, "simulator", False), \
             patch.object(platform.os, "statvfs", return_value=(512, 512, 100, 34, 34, 0, 0, 0, 0, 0)):
            # 16 KiB reserve plus three 512-byte blocks cannot fit.
            with self.assertRaises(OSError):
                platform.ensure_qspi_space(1)
        with patch.object(platform, "simulator", False), \
             patch.object(platform.os, "statvfs", side_effect=OSError(5)):
            with self.assertRaises(OSError):
                platform.ensure_qspi_space(1)

    def test_failed_wallet_load_preserves_existing_and_partial_wallets(self):
        clear_testdir()
        try:
            ks = get_keystore()
            manager = get_wallets_app(ks, "regtest").manager
            default_descriptor = manager.path + "/0/descriptor"
            with open(default_descriptor, "rb") as f:
                original = f.read()
            partial = manager.path + "/1"
            os.mkdir(partial)
            with open(partial + "/descriptor", "wb") as f:
                f.write(b"interrupted write")
            with self.assertRaises(WalletError):
                manager.load_wallets()
            self.assertTrue(os.path.exists(partial + "/descriptor"))
            with open(default_descriptor, "rb") as f:
                self.assertEqual(f.read(), original)
        finally:
            clear_testdir()

    def test_failed_new_wallet_is_not_registered_or_left_partial(self):
        clear_testdir()
        try:
            manager = get_wallets_app(get_keystore(), "regtest").manager
            class BrokenWallet:
                def save(self, keystore, path):
                    with open(path + "/descriptor", "wb") as f:
                        f.write(b"partial")
                    raise OSError(28)
            wallet = BrokenWallet()
            with self.assertRaises(OSError):
                manager.add_wallet(wallet)
            self.assertNotIn(wallet, manager.wallets)
            self.assertFalse(os.path.exists(manager.path + "/1"))
            self.assertTrue(os.path.exists(manager.path + "/0/descriptor"))
        finally:
            clear_testdir()

    def test_failed_default_creation_removes_only_new_directory(self):
        clear_testdir()
        try:
            ks = get_keystore()
            manager = WalletManager("testdir/newwallets")
            def fail_creation(path):
                with open(path + "/descriptor", "wb") as f:
                    f.write(b"partial")
                raise OSError(28)
            with patch.object(manager, "create_default_wallet", side_effect=fail_creation):
                with self.assertRaises(OSError):
                    manager.init(ks, "regtest", show_loader, communicate)
            self.assertFalse(os.path.exists(manager.path + "/0"))
        finally:
            clear_testdir()

    def test_interrupted_fallback_replacement_preserves_old_authenticated_data(self):
        clear_testdir()
        try:
            ks = get_keystore()
            path = "testdir/encrypted"
            with patch.object(platform, "is_qspi_path", return_value=True), \
                 patch.object(platform, "ensure_qspi_space"):
                ks.save_aead(path, plaintext=b"old")
                real_rename = os.rename
                def fail_install(src, dst):
                    if src == path + ".tmp":
                        raise OSError(28)
                    return real_rename(src, dst)
                with patch.object(os, "rename", side_effect=fail_install):
                    with self.assertRaises(OSError):
                        ks.save_aead(path, plaintext=b"new")
                self.assertEqual(ks.load_aead(path)[1], b"old")
                ks.save_aead(path, plaintext=b"new")
                self.assertEqual(ks.load_aead(path)[1], b"new")
                self.assertFalse(os.path.exists(path + ".bak"))
        finally:
            clear_testdir()

    def test_interruption_at_each_fallback_replacement_step(self):
        clear_testdir()
        try:
            ks = get_keystore()
            real_rename, real_remove = os.rename, os.remove
            for failure in ("sync1", "sync2", "sync3", "sync4", "backup", "install", "remove"):
                path = "testdir/step_" + failure
                with patch.object(platform, "is_qspi_path", return_value=True), \
                     patch.object(platform, "ensure_qspi_space"):
                    ks.save_aead(path, plaintext=b"old")
                    calls = [0]
                    def injected_sync():
                        calls[0] += 1
                        if failure == "sync%d" % calls[0]:
                            raise OSError(5)
                    def injected_rename(src, dst):
                        if (failure == "backup" and src == path) or (failure == "install" and src == path + ".tmp"):
                            raise OSError(5)
                        # MicroPython FAT unlinks an existing destination before
                        # rename; both destinations must always be absent.
                        self.assertFalse(os.path.exists(dst))
                        return real_rename(src, dst)
                    def injected_remove(target):
                        if failure == "remove" and target == path + ".bak":
                            raise OSError(5)
                        return real_remove(target)
                    with patch.object(ks, "_fallback_sync", side_effect=injected_sync), \
                         patch.object(os, "rename", side_effect=injected_rename), \
                         patch.object(os, "remove", side_effect=injected_remove):
                        with self.assertRaises(OSError, msg=failure):
                            ks.save_aead(path, plaintext=b"new")
                    self.assertIn(ks.load_aead(path)[1], (b"old", b"new"), failure)
        finally:
            clear_testdir()

    def test_corrupt_fallback_target_does_not_hide_integrity_failure(self):
        clear_testdir()
        try:
            ks = get_keystore()
            path = "testdir/encrypted"
            with patch.object(platform, "is_qspi_path", return_value=True), \
                 patch.object(platform, "ensure_qspi_space"):
                ks.save_aead(path, plaintext=b"old")
                os.rename(path, path + ".bak")
                with open(path, "wb") as f:
                    f.write(b"tampered")
                with self.assertRaises(Exception):
                    ks.load_aead(path)
                with self.assertRaises(Exception):
                    ks.save_aead(path, plaintext=b"new")
                self.assertTrue(os.path.exists(path + ".bak"))
                os.remove(path)
                self.assertEqual(ks.load_aead(path)[1], b"old")
                with open(path + ".bak", "wb") as f:
                    f.write(b"tampered backup")
                with self.assertRaises(Exception):
                    ks.load_aead(path)
        finally:
            clear_testdir()

    def test_short_write_and_close_failure_do_not_truncate_old_file(self):
        clear_testdir()
        try:
            ks = get_keystore()
            real_open = builtins.open
            for mode in ("short", "close"):
                path = "testdir/failed_" + mode
                with patch.object(platform, "is_qspi_path", return_value=True), \
                     patch.object(platform, "ensure_qspi_space"):
                    ks.save_aead(path, plaintext=b"old")
                    class FaultyFile:
                        def __init__(self):
                            self.file = real_open(path + ".tmp", "wb")
                        def __enter__(self):
                            return self
                        def __exit__(self, *args):
                            self.file.close()
                            if mode == "close":
                                raise OSError(5)
                        def write(self, data):
                            if mode == "short":
                                return self.file.write(data[:1])
                            return self.file.write(data)
                    def injected_open(name, *args, **kwargs):
                        if name == path + ".tmp" and args and args[0] == "wb":
                            return FaultyFile()
                        return real_open(name, *args, **kwargs)
                    with patch.object(builtins, "open", side_effect=injected_open):
                        with self.assertRaises(OSError):
                            ks.save_aead(path, plaintext=b"new")
                    self.assertEqual(ks.load_aead(path)[1], b"old")
        finally:
            clear_testdir()
