#!/usr/bin/env python3
"""
Verify that a signed Specter DIY upgrade file satisfies the production signing
policy - the same policy the on-device bootloader enforces in verify_multisig():

  * upgrade that contains a bootloader ("boot") section:
        >= bootloader_sig_threshold valid signatures from VENDOR keys
  * main-firmware-only upgrade:
        >= main_fw_sig_threshold valid signatures from VENDOR or MAINTAINER keys

This is deliberately independent of bootloader/tools/introspect-binary.py, which
puts vendor and maintainer keys into one combined lookup and does not restrict a
bootloader payload to vendor keys.

Used by .github/workflows/release-finalize.yml as the authoritative signature
gate, and covered by tools/tests/test_verify_release_signatures.py.

Usage:

    python3 tools/verify_release_signatures.py \
        --upgrade release/specter_upgrade.bin \
        --pubkeys bootloader/keys/production/pubkeys.c \
        --boot-threshold 2 \
        --main-threshold 2 \
        --provided-count 2

Exit code 0 = policy satisfied, non-zero = rejected (reason on stdout).
"""

import argparse
import io
import importlib.util
import os
import re
from pathlib import Path
import struct
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BOOTLOADER_TOOLS = os.path.join(_REPO_ROOT, "bootloader", "tools")
if _BOOTLOADER_TOOLS not in sys.path:
    sys.path.insert(0, _BOOTLOADER_TOOLS)

from core.blsection import make_signature_message  # noqa: E402
from core.integritychk import BL_ICR_OFFSET_FROM_END, icr_create  # noqa: E402
from core.memmap import get_memmap  # noqa: E402
from core.signature import verify  # noqa: E402
from parse_pubkeys import get_pubkey_info  # noqa: E402

# load_sections / parse_sections live in upgrade-generator.py, whose hyphenated
# name blocks a normal import (same trick as introspect-binary.py).
_spec = importlib.util.spec_from_file_location(
    "upgrade_generator", os.path.join(_BOOTLOADER_TOOLS, "upgrade-generator.py")
)
_ug = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ug)
load_sections = _ug.load_sections
parse_sections = _ug.parse_sections


class PolicyResult:
    def __init__(self, ok, reason, valid_signers, is_bootloader, threshold):
        self.ok = ok
        self.reason = reason
        self.valid_signers = list(valid_signers)
        self.is_bootloader = is_bootloader
        self.threshold = threshold

    def __bool__(self):
        return self.ok


def raw_signature_fingerprints(upgrade_bytes):
    """Read serialized signature records without the parser's dict deduplication."""
    header_size = 256
    signature_record_size = 80
    offset = 0
    signature_sections = 0
    fingerprints = []

    while offset < len(upgrade_bytes):
        if len(upgrade_bytes) - offset < header_size:
            raise ValueError("truncated section header")
        header = upgrade_bytes[offset:offset + header_size]
        name = header[8:24].split(b"\0", 1)[0]
        payload_size = struct.unpack_from("<I", header, 28)[0]
        payload_start = offset + header_size
        payload_end = payload_start + payload_size
        if payload_end > len(upgrade_bytes):
            raise ValueError("section payload extends beyond the upgrade file")

        if name == b"sign":
            signature_sections += 1
            payload = upgrade_bytes[payload_start:payload_end]
            if len(payload) % signature_record_size:
                raise ValueError("signature payload has a partial record")
            fingerprints.extend(
                payload[pos:pos + 16]
                for pos in range(0, len(payload), signature_record_size)
            )

        offset = payload_end

    if offset != len(upgrade_bytes):
        raise ValueError("trailing bytes after final section")
    if signature_sections != 1:
        raise ValueError(
            f"expected one signature section, found {signature_sections}"
        )
    return fingerprints


def configured_thresholds(pubkeys_c_path):
    """Read both thresholds from the trusted production key configuration."""
    contents = Path(pubkeys_c_path).read_text(encoding="utf-8")
    # Ignore C comments; reject missing/ambiguous declarations.
    contents = re.sub(r"/\*.*?\*/|//[^\n]*", "", contents, flags=re.DOTALL)
    values = []
    for field in ("bootloader_sig_threshold", "main_fw_sig_threshold"):
        matches = re.findall(r"\.\s*" + field + r"\s*=\s*([0-9]+)\s*[,}]", contents)
        if len(matches) != 1:
            raise ValueError(f"expected exactly one configured {field}")
        values.append(int(matches[0]))
    return tuple(values)


def verify_initial_firmware(initial_bytes, payload_sections, pubkeys_c_path):
    """Match both flash payloads and their full ICRs to the signed upgrade.

    Initial programming on STM32F469 Discovery begins at FLASH_STARTUP
    (0x08000000). The bootloader's embedded memory map determines the
    section sizes and main start. The ICR includes payload CRC, length,
    version and record CRC. Startup code is covered separately by the
    pre-sign snapshot/manifest, not by the upgrade payload signatures.
    """
    flash_base = 0x08000000
    flash_end = 0x08200000
    payloads = {section.name: section for section in payload_sections}
    if set(payloads) != {"boot", "main"} or len(payload_sections) != 2:
        raise ValueError("initial firmware requires exactly one boot and main payload")
    boot, main = payloads["boot"], payloads["main"]
    memmap = get_memmap(boot.payload)
    boot_start = boot.attributes.get("bl_attr_base_addr")
    main_start = main.attributes.get("bl_attr_base_addr")
    if (boot.attributes.get("bl_attr_platform") != "stm32f469disco"
            or main.attributes.get("bl_attr_platform") != "stm32f469disco"
            or not isinstance(boot_start, int) or not isinstance(main_start, int)
            or main_start != memmap["main_firmware_start"]):
        raise ValueError("unexpected STM32F469 Discovery firmware addresses/platform")
    ranges = []
    expected_end = 0
    for name, section, address, size in (
        ("boot", boot, boot_start, memmap["bootloader_size"]),
        ("main", main, main_start, memmap["main_firmware_size"]),
    ):
        if not flash_base <= address < address + size <= flash_end:
            raise ValueError(f"{name} flash range out of bounds")
        if not 0 < len(section.payload) <= size - BL_ICR_OFFSET_FROM_END:
            raise ValueError(f"{name} payload exceeds its flash region")
        start = address - flash_base
        end = start + size
        ranges.append((start, end))
        icr = icr_create(section.payload)
        icr_offset = end - BL_ICR_OFFSET_FROM_END
        expected_end = max(expected_end, icr_offset + len(icr))
        if initial_bytes[start:start + len(section.payload)] != section.payload:
            raise ValueError(f"{name} initial payload differs from signed upgrade")
        if initial_bytes[icr_offset:icr_offset + len(icr)] != icr:
            raise ValueError(f"{name} initial ICR does not match full payload and CRC")
    if max(ranges[0][0], ranges[1][0]) < min(ranges[0][1], ranges[1][1]):
        raise ValueError("boot and main flash regions overlap")
    if len(initial_bytes) != expected_end:
        raise ValueError("unexpected initial firmware image length")

    info = get_pubkey_info(pubkeys_c_path)
    for role in ("vendor", "maintainer"):
        for owner, _, pubkey in info[role]:
            if pubkey not in boot.payload:
                raise ValueError(f"expected production key {owner} absent from bootloader payload")


def check_signatures(upgrade_bytes, pubkeys_c_path, boot_threshold,
                     main_threshold, provided_count=None, *,
                     require_bootloader=False, expected_version=None,
                     expected_unsigned=None, initial_firmware=None):
    """Return a PolicyResult for an already-signed upgrade file (bytes)."""
    info = get_pubkey_info(pubkeys_c_path)
    vendor = {bytes.fromhex(fp): (owner, pk) for owner, fp, pk in info["vendor"]}
    maint = {bytes.fromhex(fp): (owner, pk) for owner, fp, pk in info["maintainer"]}

    # Mirror the on-device validate_pubkey_set(): a threshold must be >= 1 and
    # must not exceed the number of keys that can ever satisfy it. Otherwise the
    # key set itself is invalid and the bootloader would refuse to boot with it,
    # so "policy satisfied" would be a false statement.
    n_vendor = len(vendor)
    n_maint = len(maint)
    if not 1 <= boot_threshold <= n_vendor:
        return PolicyResult(
            False,
            f"invalid key set: bootloader_sig_threshold {boot_threshold} is not "
            f"in [1, {n_vendor}] (number of vendor keys)",
            [], True, boot_threshold,
        )
    if not 1 <= main_threshold <= n_vendor + n_maint:
        return PolicyResult(
            False,
            f"invalid key set: main_fw_sig_threshold {main_threshold} is not in "
            f"[1, {n_vendor + n_maint}] (vendor + maintainer keys)",
            [], False, main_threshold,
        )

    # Inspect the serialized records before load_sections() creates a dict,
    # where duplicate fingerprints would overwrite one another.
    try:
        raw_fingerprints = raw_signature_fingerprints(upgrade_bytes)
    except ValueError as exc:
        return PolicyResult(False, f"malformed serialized signature records: {exc}",
                            [], False, 0)

    if len(set(raw_fingerprints)) != len(raw_fingerprints):
        return PolicyResult(False, "signature section contains a duplicate raw signer record",
                            [], False, 0)

    sections = load_sections(io.BytesIO(upgrade_bytes))
    payload_sections, sig_section = parse_sections(sections)
    if sig_section is None:
        return PolicyResult(False, "upgrade file has no signature section",
                            [], False, 0)

    names = [section.name for section in payload_sections]
    if names not in (["main"], ["boot"], ["boot", "main"]):
        return PolicyResult(False, "invalid or duplicate payload types/order", [], False, 0)
    if require_bootloader and names != ["boot", "main"]:
        return PolicyResult(False, "combined bootloader and main firmware required", [], False, 0)
    if expected_version is not None:
        main_sections = [s for s in payload_sections if s.name == "main"]
        if len(main_sections) != 1 or main_sections[0].version_str != expected_version:
            return PolicyResult(False, "main firmware version differs from release tag", [], False, 0)

    message = make_signature_message(payload_sections)
    is_bootloader = any(s.name == "boot" for s in payload_sections)
    if expected_unsigned is not None:
        original_sections, original_sigs = parse_sections(
            load_sections(io.BytesIO(expected_unsigned))
        )
        if original_sigs.signatures or [s.serialize() for s in original_sections] != [
            s.serialize() for s in payload_sections
        ] or make_signature_message(original_sections) != message:
            return PolicyResult(False, "signed payload differs from trusted unsigned snapshot", [], is_bootloader, 0)
    if initial_firmware is not None:
        try:
            verify_initial_firmware(initial_firmware, payload_sections, pubkeys_c_path)
        except ValueError as exc:
            return PolicyResult(False, str(exc), [], is_bootloader, 0)

    if is_bootloader:
        accepted = vendor
        threshold = boot_threshold
        role = "vendor"
    else:
        accepted = {**maint, **vendor}
        threshold = main_threshold
        role = "vendor/maintainer"

    sigs = sig_section.signatures

    if len(raw_fingerprints) != len(sigs):
        return PolicyResult(
            False,
            f"signature section contains {len(raw_fingerprints)} raw records but "
            f"the parser recognized {len(sigs)} distinct signers",
            [], is_bootloader, threshold,
        )

    if provided_count is not None and len(raw_fingerprints) != provided_count:
        return PolicyResult(
            False,
            f"{provided_count} signatures provided but the upgrade file holds "
            f"{len(raw_fingerprints)} raw signature records (duplicate signer?)",
            [], is_bootloader, threshold,
        )

    valid_signers = []
    for fp, sig in sigs.items():
        if fp in accepted:
            owner, pubkey = accepted[fp]
            if not verify(sig, message, pubkey):
                return PolicyResult(
                    False, f"invalid signature for {owner} ({fp.hex()})",
                    valid_signers, is_bootloader, threshold,
                )
            valid_signers.append(owner)
        elif fp in maint and is_bootloader:
            # A maintainer-only key on a bootloader upgrade is not an error,
            # it simply does not count toward the vendor threshold.
            continue
        else:
            return PolicyResult(
                False, f"signer {fp.hex()} is not an accepted production key "
                       f"for this upgrade type",
                valid_signers, is_bootloader, threshold,
            )

    if len(valid_signers) < threshold:
        return PolicyResult(
            False,
            f"{len(valid_signers)} valid {role} signature(s), need {threshold}",
            valid_signers, is_bootloader, threshold,
        )

    return PolicyResult(True, "signature policy satisfied", valid_signers,
                        is_bootloader, threshold)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--upgrade", required=True,
                    help="path to the signed upgrade file")
    ap.add_argument("--pubkeys", required=True,
                    help="path to the production pubkeys.c")
    ap.add_argument("--boot-threshold", type=int, help="override for test/standalone use; defaults to pubkeys.c")
    ap.add_argument("--main-threshold", type=int, help="override for test/standalone use; defaults to pubkeys.c")
    ap.add_argument("--provided-count", type=int, default=None,
                    help="number of signatures that were imported; if given, "
                         "must equal the number of serialized signature records")
    ap.add_argument("--require-bootloader", action="store_true",
                    help="require exactly bootloader + main firmware")
    ap.add_argument("--expected-version", help="expected main firmware version (without v)")
    ap.add_argument("--expected-unsigned", type=Path, help="trusted unsigned build snapshot")
    ap.add_argument("--initial-firmware", type=Path, help="initial firmware from the final package")
    args = ap.parse_args(argv)
    if (args.boot_threshold is None) != (args.main_threshold is None):
        ap.error("provide both thresholds or neither")
    if args.boot_threshold is None:
        args.boot_threshold, args.main_threshold = configured_thresholds(args.pubkeys)

    with open(args.upgrade, "rb") as fh:
        upgrade_bytes = fh.read()

    expected_unsigned = (
        args.expected_unsigned.read_bytes()
        if args.expected_unsigned is not None else None
    )
    initial_firmware = (
        args.initial_firmware.read_bytes()
        if args.initial_firmware is not None else None
    )
    res = check_signatures(upgrade_bytes, args.pubkeys, args.boot_threshold,
                           args.main_threshold, args.provided_count,
                           require_bootloader=args.require_bootloader,
                           expected_version=args.expected_version,
                           expected_unsigned=expected_unsigned,
                           initial_firmware=initial_firmware)

    kind = "bootloader" if res.is_bootloader else "main-firmware"
    print(f"upgrade type       : {kind}")
    print(f"required threshold : {res.threshold}")
    print(f"valid signers      : {', '.join(res.valid_signers) or '(none)'}")
    print(f"result             : {res.reason}")

    if not res.ok:
        print("REJECTED: the on-device bootloader would not accept this upgrade.")
        return 1
    if args.initial_firmware:
        print("Initial firmware: boot/main payloads and full ICRs match; expected keys present in bootloader payload.")
    print("ACCEPTED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
