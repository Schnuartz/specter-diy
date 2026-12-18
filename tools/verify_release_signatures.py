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
        --provided-count 2

Exit code 0 = policy satisfied, non-zero = rejected (reason on stdout).
"""

import argparse
import io
import importlib.util
import os
import re
import struct
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BOOTLOADER_TOOLS = os.path.join(_REPO_ROOT, "bootloader", "tools")
if _BOOTLOADER_TOOLS not in sys.path:
    sys.path.insert(0, _BOOTLOADER_TOOLS)

from core.blsection import make_signature_message  # noqa: E402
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


def thresholds_from_pubkeys(pubkeys_c_path):
    """Read both production thresholds from the authoritative key-set source."""
    with open(pubkeys_c_path, encoding="utf-8") as source:
        content = source.read()

    thresholds = {}
    for field in ("bootloader_sig_threshold", "main_fw_sig_threshold"):
        matches = re.findall(
            rf"(?m)^\s*\.{field}\s*=\s*([0-9]+)\s*(?:,|}})\s*;?\s*$",
            content,
        )
        if len(matches) != 1:
            raise ValueError(f"expected exactly one {field} initializer")
        thresholds[field] = int(matches[0])
    return thresholds["bootloader_sig_threshold"], thresholds["main_fw_sig_threshold"]


def check_signatures(upgrade_bytes, pubkeys_c_path, provided_count=None,
                     require_bootloader=False, require_main=False,
                     expected_version=None):
    """Return a PolicyResult for an already-signed upgrade file (bytes)."""
    info = get_pubkey_info(pubkeys_c_path)
    vendor = {bytes.fromhex(fp): (owner, pk) for owner, fp, pk in info["vendor"]}
    maint = {bytes.fromhex(fp): (owner, pk) for owner, fp, pk in info["maintainer"]}

    try:
        boot_threshold, main_threshold = thresholds_from_pubkeys(pubkeys_c_path)
    except (OSError, ValueError) as exc:
        return PolicyResult(False, f"invalid trusted key policy: {exc}",
                            [], False, 0)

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

    try:
        sections = load_sections(io.BytesIO(upgrade_bytes))
        payload_sections, sig_section = parse_sections(sections)
    except Exception as exc:
        return PolicyResult(False, f"malformed upgrade sections: {exc}",
                            [], False, 0)
    if sig_section is None:
        return PolicyResult(False, "upgrade file has no signature section",
                            [], False, 0)

    names = [section.name for section in payload_sections]
    if len(names) != len(set(names)):
        return PolicyResult(False, "upgrade file contains duplicate payload sections",
                            [], False, 0)
    if require_bootloader and "boot" not in names:
        return PolicyResult(False, "upgrade is missing the required bootloader section",
                            [], True, boot_threshold)
    if require_main and "main" not in names:
        return PolicyResult(False, "upgrade is missing the required main firmware section",
                            [], False, main_threshold)
    if require_bootloader and require_main and set(names) != {"boot", "main"}:
        return PolicyResult(
            False, "upgrade must contain exactly one bootloader and one main firmware section",
            [], False, 0,
        )
    if expected_version is not None:
        main_sections = [section for section in payload_sections if section.name == "main"]
        if len(main_sections) != 1 or main_sections[0].version_str != expected_version:
            actual = main_sections[0].version_str if len(main_sections) == 1 else "(missing)"
            return PolicyResult(
                False,
                f"main firmware version {actual} does not match expected {expected_version}",
                [], False, main_threshold,
            )

    message = make_signature_message(payload_sections)
    is_bootloader = any(s.name == "boot" for s in payload_sections)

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
    ap.add_argument("--provided-count", type=int, default=None,
                    help="number of signatures that were imported; if given, "
                         "must equal the number of serialized signature records")
    ap.add_argument("--require-bootloader", action="store_true",
                    help="reject upgrades without exactly one bootloader payload")
    ap.add_argument("--require-main", action="store_true",
                    help="reject upgrades without exactly one main firmware payload")
    ap.add_argument("--expected-version",
                    help="require the main firmware payload to have this version")
    args = ap.parse_args(argv)

    with open(args.upgrade, "rb") as fh:
        upgrade_bytes = fh.read()

    res = check_signatures(
        upgrade_bytes,
        args.pubkeys,
        provided_count=args.provided_count,
        require_bootloader=args.require_bootloader,
        require_main=args.require_main,
        expected_version=args.expected_version,
    )

    kind = "bootloader" if res.is_bootloader else "main-firmware"
    print(f"upgrade type       : {kind}")
    print(f"required threshold : {res.threshold}")
    print(f"valid signers      : {', '.join(res.valid_signers) or '(none)'}")
    print(f"result             : {res.reason}")

    if not res.ok:
        print("REJECTED: the on-device bootloader would not accept this upgrade.")
        return 1
    print("ACCEPTED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
