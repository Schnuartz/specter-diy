import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class SDRAMBoundsTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "native C compiler required")
    def test_sdram_ramdevice_bounds_helper(self):
        root = Path(__file__).resolve().parents[2]
        include_dir = root / "f469-disco/usermods/sdram"
        harness = r'''
#include <stdint.h>
#include "sdram_bounds.h"

int main(void) {
    const size_t allowed_start = 0xC03FC800u;
    const size_t allowed_end = 0xC1000000u;
    const size_t start = allowed_start;
    const size_t len = allowed_end - allowed_start;
    const size_t block_size = 512;
    const size_t block_count = len / block_size;
    size_t address = 0;

    if (!sdram_get_block_start(allowed_start, allowed_end, start, len,
                               block_size, 0, block_size, &address) ||
        address != start) return 1;
    if (!sdram_get_block_start(allowed_start, allowed_end, start, len,
                               block_size, block_count - 1, block_size, &address) ||
        address != allowed_end - block_size) return 2;
    if (!sdram_get_block_start(allowed_start, allowed_end, start, len,
                               block_size, block_count, 0, &address) ||
        address != allowed_end) return 3;
    if (sdram_get_block_start(allowed_start, allowed_end, start, len,
                              block_size, block_count, block_size, &address)) return 4;
    if (sdram_get_block_start(allowed_start, allowed_end, start, len,
                              block_size, -1, block_size, &address)) return 5;
    if (sdram_get_block_start(allowed_start, allowed_end, start, len,
                              block_size, 0, block_size + 1, &address)) return 6;
    if (sdram_get_block_start(allowed_start, allowed_end, start - 1, len,
                              block_size, 0, block_size, &address)) return 7;
    if (sdram_get_block_start(allowed_start, allowed_end, start, SIZE_MAX,
                              block_size, 0, block_size, &address)) return 8;
    if (sdram_get_block_start(allowed_start, allowed_end, start, len,
                              0, 0, 0, &address)) return 9;
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sdram_bounds_test.c"
            binary = Path(tmp) / "sdram_bounds_test"
            source.write_text(harness)
            subprocess.run(
                ["gcc", "-std=c99", "-Wall", "-Werror", "-I", str(include_dir), str(source), "-o", str(binary)],
                check=True,
            )
            subprocess.run([str(binary)], check=True)
