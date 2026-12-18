#!/usr/bin/env python3
"""Verify the final F469 initial image against its signed upgrade payloads."""

import argparse
import io
import os
import struct
import sys
import zlib

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BOOTLOADER_TOOLS = os.path.join(_REPO_ROOT, "bootloader", "tools")
if _BOOTLOADER_TOOLS not in sys.path:
    sys.path.insert(0, _BOOTLOADER_TOOLS)

from core.blsection import PayloadSection, SignatureSection  # noqa: E402
from core.memmap import get_memmap  # noqa: E402

_spec_path = os.path.join(_BOOTLOADER_TOOLS, "upgrade-generator.py")
import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location("upgrade_generator", _spec_path)
_upgrade_generator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_upgrade_generator)
load_sections = _upgrade_generator.load_sections
parse_sections = _upgrade_generator.parse_sections

FLASH_BASE = 0x08000000
EXPECTED_MAIN_BASE = 0x08020000
EXPECTED_MAIN_SIZE = 1664 * 1024
EXPECTED_BOOT_BASE = 0x081C0000
EXPECTED_BOOT_SIZE = 128 * 1024
ICR_SIZE = 32
VCR_SIZE = 32
ICR_OFFSET_FROM_SECTION_END = ICR_SIZE + VCR_SIZE
ICR_MAGIC = 0x47544E49
ICR_REVISION = 1


def _read_icr(image, section_name, section_base, section_size, payload):
    icr_address = section_base + section_size - ICR_OFFSET_FROM_SECTION_END
    offset = icr_address - FLASH_BASE
    end = offset + ICR_SIZE
    if offset < 0 or end > len(image):
        raise ValueError(f"{section_name} ICR is outside initial firmware")

    record = image[offset:end]
    (magic, revision, version, payload_size, payload_crc,
     aux_size, aux_crc, struct_crc) = struct.unpack("<8I", record)
    if magic != ICR_MAGIC:
        raise ValueError(f"{section_name} ICR magic is invalid")
    if revision != ICR_REVISION:
        raise ValueError(f"{section_name} ICR revision {revision} is unsupported")
    if zlib.crc32(record[:28]) & 0xFFFFFFFF != struct_crc:
        raise ValueError(f"{section_name} ICR self-CRC is invalid")
    if aux_size != 0 or aux_crc != 0:
        raise ValueError(f"{section_name} ICR contains an unsupported auxiliary payload")
    if payload_size != len(payload):
        raise ValueError(
            f"{section_name} ICR payload size {payload_size} does not match "
            f"signed upgrade payload size {len(payload)}"
        )
    if payload_size <= 0 or payload_size > section_size - ICR_OFFSET_FROM_SECTION_END:
        raise ValueError(f"{section_name} ICR payload size is outside its memory section")

    payload_offset = section_base - FLASH_BASE
    payload_end = payload_offset + payload_size
    if payload_offset < 0 or payload_end > len(image):
        raise ValueError(f"{section_name} payload is outside initial firmware")
    image_payload = image[payload_offset:payload_end]
    actual_crc = zlib.crc32(image_payload) & 0xFFFFFFFF
    if actual_crc != payload_crc:
        raise ValueError(f"{section_name} ICR payload CRC is invalid")
    if image_payload != payload:
        raise ValueError(f"{section_name} payload differs from the signed upgrade")
    return version, actual_crc, payload_size


def verify_initial_firmware(initial_bytes, upgrade_bytes, expected_version):
    """Raise ValueError unless the image records and firmware match the upgrade."""
    sections = load_sections(io.BytesIO(upgrade_bytes))
    payload_sections, signatures = parse_sections(sections)
    if signatures is None or not signatures.signatures:
        raise ValueError("upgrade must contain at least one serialized signature")

    by_name = {}
    for section in payload_sections:
        if not isinstance(section, PayloadSection):
            raise ValueError("upgrade contains a non-payload section before signatures")
        if section.name in by_name:
            raise ValueError(f"upgrade contains duplicate {section.name!r} sections")
        by_name[section.name] = section
    if set(by_name) != {"boot", "main"}:
        raise ValueError("upgrade must contain exactly one boot and one main section")

    boot = by_name["boot"]
    main = by_name["main"]
    if boot.attributes.get("bl_attr_platform") != "stm32f469disco":
        raise ValueError("bootloader section is not for stm32f469disco")
    if main.attributes.get("bl_attr_platform") != "stm32f469disco":
        raise ValueError("main section is not for stm32f469disco")
    if main.version_str != expected_version:
        raise ValueError(
            f"main section version {main.version_str} does not match "
            f"expected {expected_version}"
        )

    boot_base = boot.attributes.get("bl_attr_base_addr")
    main_base = main.attributes.get("bl_attr_base_addr")
    if boot_base != EXPECTED_BOOT_BASE or main_base != EXPECTED_MAIN_BASE:
        raise ValueError("upgrade section base addresses do not match the F469 memory map")

    memory_map = get_memmap(boot.payload)
    if (memory_map.get("main_firmware_start") != EXPECTED_MAIN_BASE
            or memory_map.get("main_firmware_size") != EXPECTED_MAIN_SIZE
            or memory_map.get("bootloader_size") != EXPECTED_BOOT_SIZE):
        raise ValueError("bootloader memory map does not match the reviewed F469 layout")
    if EXPECTED_MAIN_BASE + EXPECTED_MAIN_SIZE != EXPECTED_BOOT_BASE:
        raise ValueError("trusted F469 memory map contains an unexpected gap or overlap")

    boot_version, boot_crc, boot_size = _read_icr(
        initial_bytes, "bootloader", boot_base, EXPECTED_BOOT_SIZE, boot.payload
    )
    main_version, main_crc, main_size = _read_icr(
        initial_bytes, "main", main_base, EXPECTED_MAIN_SIZE, main.payload
    )
    if boot_version != boot.version or main_version != main.version:
        raise ValueError("initial firmware ICR version differs from signed upgrade")

    return (
        f"Initial firmware verified: signed boot payload {boot_size} bytes "
        f"(CRC32 {boot_crc:08x}), signed main payload {main_size} bytes "
        f"(CRC32 {main_crc:08x}), version {expected_version}."
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initial", required=True, help="final packaged initial firmware")
    parser.add_argument("--upgrade", required=True, help="final packaged signed upgrade")
    parser.add_argument("--expected-version", required=True, help="expected main firmware version")
    args = parser.parse_args(argv)

    try:
        with open(args.initial, "rb") as source:
            initial = source.read()
        with open(args.upgrade, "rb") as source:
            upgrade = source.read()
        result = verify_initial_firmware(initial, upgrade, args.expected_version)
    except (OSError, ValueError, struct.error) as exc:
        print(f"REJECTED: {exc}")
        return 1

    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
