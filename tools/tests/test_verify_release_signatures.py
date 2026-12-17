"""
Offline end-to-end tests for tools/verify_release_signatures.py and the
signature flow used by .github/workflows/release-finalize.yml.

No merge, no GitHub Actions, no real vendor signers: uses the committed test
key set (bootloader/keys/test/*.pem + pubkeys.c) and in-memory upgrade files.

    pip install cryptography intelhex bitstring click pytest
    pytest tools/tests -v
"""

import io
import os
import sys
import importlib.util
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BOOTLOADER_TOOLS = os.path.join(REPO_ROOT, "bootloader", "tools")
TEST_KEYS = os.path.join(REPO_ROOT, "bootloader", "keys", "test")
TEST_PUBKEYS_C = os.path.join(TEST_KEYS, "pubkeys.c")

for p in (os.path.join(REPO_ROOT, "tools"), BOOTLOADER_TOOLS):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.blsection import PayloadSection, SignatureSection, make_signature_message
from core.signature import seckey_from_pem, parse_recoverable_sig
from core.recovery import sign_recoverable

import verify_release_signatures as vrs

_spec = importlib.util.spec_from_file_location(
    "upgrade_generator", os.path.join(BOOTLOADER_TOOLS, "upgrade-generator.py")
)
_ug = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ug)

# Test key set: bootloader_sig_threshold = 2, main_fw_sig_threshold = 3
BOOT_THRESHOLD = 2
MAIN_THRESHOLD = 3


def _ver(major, minor, patch, rc=99):
    # rc == 99 means "final release"
    return f"{major * 10**8 + minor * 10**5 + patch * 100 + rc:010d}"


def build_unsigned(with_boot=True, main_ver=(1, 10, 5), boot_ver=(1, 2, 0)):
    sections = []
    if with_boot:
        sections.append(PayloadSection(
            "boot", b"BOOTLOADER<version:tag10>%s</version:tag10>"
                    % _ver(*boot_ver).encode()))
    sections.append(PayloadSection(
        "main", b"MAINFW<version:tag10>%s</version:tag10>"
                % _ver(*main_ver).encode()))
    sections.append(SignatureSection())
    buf = io.BytesIO()
    _ug.write_sections(buf, sections)
    return buf.getvalue()


def signing_message(upgrade_bytes):
    sections = _ug.load_sections(io.BytesIO(upgrade_bytes))
    payload_sections, _ = _ug.parse_sections(sections)
    return make_signature_message(payload_sections)


def seckey(name):
    return seckey_from_pem(open(os.path.join(TEST_KEYS, name + ".pem"), "rb").read())


def import_sig(upgrade_bytes, b64sig):
    """Mirror `upgrade-generator.py import-sig` including its at-import dedup."""
    sections = _ug.load_sections(io.BytesIO(upgrade_bytes))
    pl_sections, _ = _ug.parse_sections(sections)
    msg = make_signature_message(pl_sections)
    sig, pub = parse_recoverable_sig(b64sig, msg)
    _ug.add_signature(sections, sig, pub)  # ClickException on duplicate fingerprint
    out = io.BytesIO()
    _ug.write_sections(out, sections)
    return out.getvalue()


def sign_with(upgrade_bytes, *pem_names, message=None):
    u = upgrade_bytes
    msg = message if message is not None else signing_message(upgrade_bytes)
    for name in pem_names:
        u = import_sig(u, sign_recoverable(msg, seckey(name)))
    return u


def check(upgrade_bytes, provided_count):
    return vrs.check_signatures(
        upgrade_bytes, TEST_PUBKEYS_C, BOOT_THRESHOLD, MAIN_THRESHOLD,
        provided_count=provided_count,
    )


def append_duplicate_raw_signature(upgrade_bytes):
    """Append a serialized duplicate while keeping the section CRCs valid."""
    data = bytearray(upgrade_bytes)
    offset = 0
    while offset < len(data):
        header = bytearray(data[offset:offset + 256])
        name = bytes(header[8:24]).split(b"\0", 1)[0]
        payload_size = struct.unpack_from("<I", header, 28)[0]
        payload_start = offset + 256
        payload_end = payload_start + payload_size
        payload = bytes(data[payload_start:payload_end])
        if name == b"sign":
            assert payload_size >= 80
            new_payload = payload + payload[:80]
            struct.pack_into("<I", header, 28, len(new_payload))
            struct.pack_into("<I", header, 32, zlib.crc32(new_payload) & 0xFFFFFFFF)
            struct.pack_into("<I", header, 252, zlib.crc32(header[:252]) & 0xFFFFFFFF)
            return bytes(data[:offset]) + bytes(header) + new_payload + bytes(data[payload_end:])
        offset = payload_end
    raise AssertionError("signature section not found")


def mutate_signature(upgrade_bytes):
    sections = _ug.load_sections(io.BytesIO(upgrade_bytes))
    _, signature_section = _ug.parse_sections(sections)
    fingerprint = next(iter(signature_section.signatures))
    signature = bytearray(signature_section.signatures[fingerprint])
    signature[10] ^= 0xFF
    signature_section.signatures[fingerprint] = bytes(signature)
    out = io.BytesIO()
    _ug.write_sections(out, sections)
    return out.getvalue()


def mutate_payload(upgrade_bytes):
    data = bytearray(upgrade_bytes)
    header = bytearray(data[:256])
    payload_size = struct.unpack_from("<I", header, 28)[0]
    assert payload_size > 0
    data[256] ^= 0x01
    payload = bytes(data[256:256 + payload_size])
    struct.pack_into("<I", header, 32, zlib.crc32(payload) & 0xFFFFFFFF)
    struct.pack_into("<I", header, 252, zlib.crc32(header[:252]) & 0xFFFFFFFF)
    data[:256] = header
    return bytes(data)


# --- bootloader upgrade: vendor-only, threshold 2 ---------------------------
def test_two_distinct_vendor_signatures_accepted():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    assert check(u, 2).ok


def test_one_vendor_signature_rejected():
    u = sign_with(build_unsigned(with_boot=True), "vend1")
    res = check(u, 1)
    assert not res.ok and "need 2" in res.reason


def test_three_vendor_signatures_accepted():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2", "vend3")
    assert check(u, 3).ok


def test_same_vendor_twice_rejected_at_import():
    base = build_unsigned(with_boot=True)
    u = sign_with(base, "vend1")
    with pytest.raises(Exception):
        import_sig(u, sign_recoverable(signing_message(base), seckey("vend1")))


def test_vendor_plus_maintainer_only_below_vendor_threshold_rejected():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "maint1")
    res = check(u, 2)
    assert not res.ok and "need 2" in res.reason


def test_two_vendor_plus_maintainer_only_accepted():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2", "maint1")
    assert check(u, 3).ok


def test_tampered_signature_byte_rejected():
    base = build_unsigned(with_boot=True)
    u = sign_with(base, "vend1", "vend2")
    sections = _ug.load_sections(io.BytesIO(u))
    _, sig_section = _ug.parse_sections(sections)
    fp = next(iter(sig_section.signatures))
    blob = bytearray(sig_section.signatures[fp])
    blob[10] ^= 0xFF
    sig_section.signatures[fp] = bytes(blob)
    out = io.BytesIO()
    _ug.write_sections(out, sections)
    res = check(out.getvalue(), 2)
    assert not res.ok and "invalid signature" in res.reason


def test_signatures_over_wrong_message_rejected():
    base = build_unsigned(with_boot=True)
    wrong_msg = signing_message(build_unsigned(with_boot=True, main_ver=(9, 9, 9)))
    u = sign_with(base, "vend1", "vend2", message=wrong_msg)
    assert not check(u, 2).ok


def test_valid_signature_from_foreign_key_rejected():
    base = build_unsigned(with_boot=True)
    foreign = (42).to_bytes(32, "big")
    u = import_sig(base, sign_recoverable(signing_message(base), foreign))
    u = import_sig(u, sign_recoverable(signing_message(base), seckey("vend1")))
    res = check(u, 2)
    assert not res.ok and "not an accepted production key" in res.reason


def test_duplicate_signer_backstop_in_verifier():
    # If import-sig's own dedup were bypassed, the verifier still rejects on the
    # provided-count mismatch.
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    res = check(u, 3)  # claim 3 provided but file has 2 distinct signers
    assert not res.ok and "duplicate signer" in res.reason


def test_duplicate_raw_signature_record_rejected():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    u = append_duplicate_raw_signature(u)
    res = check(u, 2)
    assert not res.ok and "duplicate raw signer record" in res.reason


def test_final_package_cli_accepts_valid_and_rejects_bad_signatures():
    valid = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    cases = (
        (valid, 0, "ACCEPTED"),
        (mutate_signature(valid), 1, "invalid signature"),
        (mutate_payload(valid), 1, "invalid signature"),
        (append_duplicate_raw_signature(valid), 1, "duplicate raw signer record"),
    )

    with tempfile.TemporaryDirectory() as temp:
        final_file = Path(temp) / "final-release" / "specter_upgrade_test.bin"
        final_file.parent.mkdir()
        for contents, expected_code, expected_output in cases:
            final_file.write_bytes(contents)
            result = subprocess.run(
                [
                    sys.executable,
                    vrs.__file__,
                    "--upgrade", str(final_file),
                    "--pubkeys", TEST_PUBKEYS_C,
                    "--boot-threshold", str(BOOT_THRESHOLD),
                    "--main-threshold", str(MAIN_THRESHOLD),
                    "--provided-count", "2",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            assert result.returncode == expected_code, result.stdout + result.stderr
            assert expected_output in result.stdout


def test_release_finalize_workflow_uses_trusted_post_package_gate():
    workflow_path = Path(REPO_ROOT) / ".github/workflows/release-finalize.yml"
    workflow = workflow_path.read_text(encoding="utf-8")
    assert "\n  workflow_dispatch:" not in workflow

    required_steps = (
        "name: Checkout exact release tag",
        "name: Prepare clean release output directory",
        "name: Validate release tag and bind it to reviewed master",
        "name: Prepare final release files and SHA-256 manifest",
        "name: Enforce bootloader signature policy (trusted verifier from master)",
        "name: Create final release summary",
    )
    positions = [workflow.index(step) for step in required_steps]
    assert positions == sorted(positions)
    assert 'build-production-firmware.sh" --prepare' in workflow
    assert '--upgrade "$FINAL_DIR/specter_upgrade_${RELEASE_TAG}.bin"' in workflow
    assert "Final release package matches the exact allowlist." in workflow
    assert "signature_5" in workflow
    assert "Snapshot pre-sign firmware outside the source mount" in workflow
    assert '--require-bootloader' in workflow
    assert '--expected-version "$VERSION"' in workflow
    assert '--expected-unsigned "$snapshot/unsigned.bin"' in workflow
    assert '--initial-firmware "$FINAL_DIR/initial_firmware_${RELEASE_TAG}.bin"' in workflow
    assert 'cmp "$snapshot/initial_firmware.bin"' in workflow
    assert '-v "$PWD:/app"' not in workflow


    policy = workflow[positions[4]:positions[5]]
    assert "docker run" not in policy
    assert "python3 ./bootloader/tools/" not in policy


# --- main-firmware-only upgrade: vendor OR maintainer, threshold 3 ----------
def test_main_only_maintainers_count_toward_threshold():
    u = sign_with(build_unsigned(with_boot=False), "maint1", "maint2", "vend1")
    res = check(u, 3)
    assert res.ok and not res.is_bootloader


def test_main_only_below_threshold_rejected():
    u = sign_with(build_unsigned(with_boot=False), "maint1", "vend1")
    assert not check(u, 2).ok


# --- key set / threshold invariants (mirror validate_pubkey_set) -----------
def test_zero_bootloader_threshold_rejected():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    res = vrs.check_signatures(u, TEST_PUBKEYS_C, 0, MAIN_THRESHOLD, provided_count=2)
    assert not res.ok and "invalid key set" in res.reason


def test_bootloader_threshold_above_vendor_key_count_rejected():
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    res = vrs.check_signatures(u, TEST_PUBKEYS_C, 999, MAIN_THRESHOLD, provided_count=2)
    assert not res.ok and "invalid key set" in res.reason


def test_zero_main_threshold_rejected():
    u = sign_with(build_unsigned(with_boot=False), "maint1", "maint2", "vend1")
    res = vrs.check_signatures(u, TEST_PUBKEYS_C, BOOT_THRESHOLD, 0, provided_count=3)
    assert not res.ok and "invalid key set" in res.reason


def test_production_thresholds_are_valid():
    prod = os.path.join(REPO_ROOT, "bootloader", "keys", "production", "pubkeys.c")
    u = sign_with(build_unsigned(with_boot=True), "vend1", "vend2")
    # production is 2-of-4 vendor / 2-of-8 vendor+maintainer -> key set is valid,
    # so this must fail on the signatures (test keys), not on "invalid key set".
    res = vrs.check_signatures(u, prod, 2, 2, provided_count=2)
    assert "invalid key set" not in res.reason


def test_release_gate_requires_combined_upgrade_expected_version_and_snapshot():
    unsigned = build_unsigned(with_boot=True)
    valid = sign_with(unsigned, "vend1", "vend2")
    options = dict(require_bootloader=True, expected_version="1.10.5",
                   expected_unsigned=unsigned)
    assert vrs.check_signatures(valid, TEST_PUBKEYS_C, 2, 3, 2, **options).ok

    # Valid main-only signatures are not sufficient for this release workflow.
    main_only = sign_with(build_unsigned(with_boot=False), "maint1", "maint2", "vend1")
    res = vrs.check_signatures(main_only, TEST_PUBKEYS_C, 2, 3, 3, **options)
    assert not res.ok and "combined" in res.reason

    wrong_version = sign_with(build_unsigned(main_ver=(1, 10, 6)), "vend1", "vend2")
    res = vrs.check_signatures(wrong_version, TEST_PUBKEYS_C, 2, 3, 2, **options)
    assert not res.ok and "version differs" in res.reason

    # Different bootloader with valid signatures and the same main version.
    different = sign_with(build_unsigned(boot_ver=(1, 2, 1)), "vend1", "vend2")
    res = vrs.check_signatures(different, TEST_PUBKEYS_C, 2, 3, 2, **options)
    assert not res.ok and "unsigned snapshot" in res.reason


def test_release_gate_cli_enforces_constraints(tmp_path):
    def run_cli(unsigned, signed, *, initial=None):
        upgrade_path = tmp_path / "upgrade.bin"
        unsigned_path = tmp_path / "unsigned.bin"
        upgrade_path.write_bytes(signed)
        unsigned_path.write_bytes(unsigned)
        _, signature_section = _ug.parse_sections(
            _ug.load_sections(io.BytesIO(signed))
        )
        args = [
            "--upgrade", str(upgrade_path),
            "--pubkeys", TEST_PUBKEYS_C,
            "--provided-count", str(len(signature_section.signatures)),
            "--require-bootloader",
            "--expected-version", "1.10.5",
            "--expected-unsigned", str(unsigned_path),
        ]
        if initial is not None:
            initial_path = tmp_path / "initial.bin"
            initial_path.write_bytes(initial)
            args.extend(("--initial-firmware", str(initial_path)))
        return vrs.main(args)

    unsigned = build_unsigned(with_boot=True)
    signed = sign_with(unsigned, "vend1", "vend2")
    assert run_cli(unsigned, signed) == 0

    main_only_unsigned = build_unsigned(with_boot=False)
    main_only_signed = sign_with(main_only_unsigned, "maint1", "maint2", "vend1")
    assert run_cli(main_only_unsigned, main_only_signed) == 1

    wrong_version = build_unsigned(with_boot=True, main_ver=(1, 10, 6))
    assert run_cli(wrong_version, sign_with(wrong_version, "vend1", "vend2")) == 1

    different_unsigned = build_unsigned(with_boot=True, boot_ver=(1, 2, 1))
    assert run_cli(unsigned, sign_with(different_unsigned, "vend1", "vend2")) == 1

    assert run_cli(unsigned, signed, initial=b"tampered initial firmware") == 1


def test_dynamic_three_of_five_vendor_threshold(tmp_path):
    from core.signature import pubkey_from_seckey

    keys = [n.to_bytes(32, "big") for n in range(41, 46)]
    lines = ["static const bl_pubkey_t vendor_pubkey_list[] = {"]
    for index, key in enumerate(keys):
        encoded = ", ".join(f"0x{byte:02x}" for byte in pubkey_from_seckey(key))
        lines.extend([f"// Vendor {index + 1}", "{.bytes = {" + encoded + "}},"])
    lines += ["};", "static const bl_pubkey_t maintainer_pubkey_list[] = { };",
              "static const int config[] = { .bootloader_sig_threshold = 3,",
              ".main_fw_sig_threshold = 3};"]
    config = tmp_path / "pubkeys.c"
    config.write_text("\n".join(lines))
    assert vrs.configured_thresholds(config) == (3, 3)

    unsigned = build_unsigned()
    message = signing_message(unsigned)
    signed = unsigned
    for index, key in enumerate(keys, 1):
        signed = import_sig(signed, sign_recoverable(message, key))
        result = vrs.check_signatures(signed, str(config), *vrs.configured_thresholds(config), index)
        assert result.ok == (index >= 3)


def test_initial_firmware_checks_both_complete_payloads_and_icrs():
    from core.integritychk import BL_ICR_OFFSET_FROM_END, icr_create
    from parse_pubkeys import get_pubkey_info

    flash_base = 0x08000000
    main_addr = 0x08020000
    boot_addr = 0x081C0000
    main_size = 1664 * 1024
    boot_size = 128 * 1024
    memory_map = b"<memory_map:lebin>" + b"\x04" + struct.pack(
        "<III", boot_size, main_addr, main_size) + b"</memory_map:lebin>"
    key_info = get_pubkey_info(TEST_PUBKEYS_C)
    keys = b"".join(pubkey for role in ("vendor", "maintainer")
                    for _, _, pubkey in key_info[role])
    boot_payload = b"BOOT<version:tag10>" + _ver(1, 2, 0).encode() + b"</version:tag10>" + memory_map + keys
    main_payload = b"MAIN<version:tag10>" + _ver(1, 10, 5).encode() + b"</version:tag10>"
    sections = [
        PayloadSection("boot", boot_payload, attributes={"bl_attr_base_addr": boot_addr,
                                                        "bl_attr_platform": "stm32f469disco"}),
        PayloadSection("main", main_payload, attributes={"bl_attr_base_addr": main_addr,
                                                        "bl_attr_platform": "stm32f469disco"}),
        SignatureSection(),
    ]
    unsigned = io.BytesIO()
    _ug.write_sections(unsigned, sections)
    unsigned = unsigned.getvalue()
    signed = sign_with(unsigned, "vend1", "vend2")

    image = bytearray(b"\xff" * (boot_addr - flash_base + boot_size - 32))
    for address, size, payload in ((boot_addr, boot_size, boot_payload),
                                   (main_addr, main_size, main_payload)):
        start = address - flash_base
        image[start:start + len(payload)] = payload
        icr = icr_create(payload)
        pos = start + size - BL_ICR_OFFSET_FROM_END
        image[pos:pos + len(icr)] = icr

    def verify_image(data):
        return vrs.check_signatures(signed, TEST_PUBKEYS_C, 2, 3, 2,
                                    require_bootloader=True,
                                    expected_version="1.10.5",
                                    expected_unsigned=unsigned,
                                    initial_firmware=bytes(data))

    assert verify_image(image).ok
    for address, size in ((boot_addr, boot_size), (main_addr, main_size)):
        start = address - flash_base
        for offset in (start, start + size - BL_ICR_OFFSET_FROM_END):
            altered = bytearray(image)
            altered[offset] ^= 1
            assert not verify_image(altered).ok
    assert not verify_image(image + b"\x00").ok
