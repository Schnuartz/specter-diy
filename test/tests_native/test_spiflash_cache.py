import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from .test_display_guard import c_function


class SPIFlashCacheTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "native C compiler required")
    def test_partial_sector_read_invalidates_cache_after_successful_flush(self):
        root = Path(__file__).resolve().parents[2]
        driver = (root / "f469-disco/micropython/drivers/memory/spiflash.c").read_text()
        write = c_function(driver, "STATIC int mp_spiflash_cached_write_part(")
        harness = r'''
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define STATIC static
#define USE_WR_DELAY 1
#define SECTOR_SIZE 4096
#define MP_EIO 5
typedef struct _mp_spiflash_t mp_spiflash_t;
typedef struct { mp_spiflash_t *user; uint32_t block; uint8_t buf[SECTOR_SIZE]; } mp_spiflash_cache_t;
typedef struct { mp_spiflash_cache_t *cache; } config_t;
struct _mp_spiflash_t { config_t *config; int flags; };
static int fail_flush, fail_read, reads;
static int mp_spiflash_cache_flush_internal(mp_spiflash_t *self) {
    if (fail_flush) return -MP_EIO;
    self->flags &= ~1;
    return 0;
}
static int mp_spiflash_cache_flush(mp_spiflash_t *self) {
    return mp_spiflash_cache_flush_internal(self);
}
static int mp_spiflash_read_data(mp_spiflash_t *self, uint32_t addr, size_t len, uint8_t *dst) {
    reads++;
    memset(dst, 0x40 + addr / SECTOR_SIZE, fail_read ? len / 2 : len);
    return fail_read ? -MP_EIO : 0;
}
''' + write + r'''
int main(void) {
    mp_spiflash_cache_t cache = {.block = 0};
    config_t config = {&cache};
    mp_spiflash_t flash = {&config, 1};
    cache.user = &flash;
    memset(cache.buf, 0x40, sizeof(cache.buf));
    uint8_t value = 0x22;

    fail_flush = 1;
    assert(mp_spiflash_cached_write_part(&flash, SECTOR_SIZE, 1, &value) == -MP_EIO);
    assert(cache.block == 0 && flash.flags == 1 && reads == 0 && cache.buf[0] == 0x40);

    fail_flush = 0;
    fail_read = 1;
    assert(mp_spiflash_cached_write_part(&flash, SECTOR_SIZE, 1, &value) == -MP_EIO);
    assert(cache.buf[0] == 0x41 && cache.buf[SECTOR_SIZE - 1] == 0x40);
    assert(cache.block == UINT32_MAX && flash.flags == 0 && reads == 1);

    fail_read = 0;
    assert(mp_spiflash_cached_write_part(&flash, 0, 1, &value) == 0);
    assert(cache.block == 0 && flash.flags == 1 && reads == 2);
    assert(cache.buf[0] == value && cache.buf[1] == 0x40 && cache.buf[SECTOR_SIZE - 1] == 0x40);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "spiflash.c"
            binary = Path(tmp) / "spiflash"
            source.write_text(harness)
            subprocess.run(
                ["gcc", "-std=c99", "-Wall", "-Werror", str(source), "-o", str(binary)],
                check=True,
            )
            subprocess.run([str(binary)], check=True)
