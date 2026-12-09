"""Fault-inject the F469 wipe and factory-file C routines."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class FactoryResetTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "native C compiler required")
    def test_flash_and_factory_errors_keep_the_wipe_pending(self):
        root = Path(__file__).resolve().parents[2]
        firmware = (root / "f469-disco/micropython/ports/stm32/factoryreset.c").read_text()
        firmware = firmware[firmware.index("MP_WEAK int factory_reset_make_files"):]
        firmware = firmware[:firmware.index("#else // Generic STM32 factory reset")]
        firmware = firmware.replace(
            "extern const uint32_t _specter_wipe_start;", "static uint32_t marker[2];"
        ).replace("&_specter_wipe_start", "marker")

        harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define MICROPY_HW_F469_SPECTER_FACTORY_RESET 1
#define FLASH_BLOCK_SIZE 512
#define FLASH_PART1_START_BLOCK 256
#define MICROPY_HW_FLASH_FS_LABEL "flash"
#define MICROPY_HW_FLASH_FS2_LABEL "qspi"
#if !MICROPY_HW_F469DISC_DISABLE_QSPI
#define MICROPY_HW_BDEV2_IOCTL 1
#define FLASH_PART2_START_BLOCK 448
#define MICROPY_HW_SPIFLASH_SIZE_BITS (8 * 8 * FLASH_BLOCK_SIZE)
#define END_BLOCK 456
#else
#define END_BLOCK 448
#endif
#define MP_WEAK
#define NORETURN _Noreturn
#define MP_EIO 5
#define MP_ENODEV 19
#define MP_ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define MIN(a,b) ((a) < (b) ? (a) : (b))
#define PYB_LED_GREEN 2
#define mp_hal_pin_output(...) ((void)0)
#define mp_hal_pin_write(...) ((void)0)
#define mp_printf(...) ((void)0)
#define HAL_GetTick() 0
#define systick_wait_at_least(...) ((void)start_tick)
#define led_state(...) ((void)0)
#define __disable_irq() ((void)0)
#define __WFI() ((void)0)
#define NVIC_SystemReset() ((void)0)
#define FLASH (&flash_regs)
#define FLASH_ACR_DCEN 1
#define __HAL_FLASH_DATA_CACHE_DISABLE() ((void)0)
#define __HAL_FLASH_DATA_CACHE_RESET() ((void)0)
#define __HAL_FLASH_DATA_CACHE_ENABLE() ((void)0)
#define FF_MAX_SS 512
#define FA_WRITE 1
#define FA_CREATE_ALWAYS 2
#define FM_FAT 1
#define FR_OK 0

typedef int FATFS, FIL, FRESULT;
typedef unsigned int UINT, uint;
typedef char TCHAR;
typedef struct { FATFS fatfs; } fs_user_mount_t;
typedef struct { const char *name; size_t len; const char *data; } factory_file_t;
static const factory_file_t factory_files[] = {{"main.py", 2, "OK"}};
static struct { uint32_t ACR; } flash_regs;
enum { OK, WRITE, FLUSH, READ, MISMATCH, MKFS, LABEL, OPEN, FILE_WRITE, SHORT, CLOSE, ERASE };
static int fault, formats, closed, persisted;
static uint32_t next_block;

static int flash_write(uintptr_t address, const uint32_t *value, uint n) { return 0; }
static int flash_erase(uintptr_t address, uint n) {
    if (fault == ERASE) return -1;
    uint32_t *record = (uint32_t *)address;
    record[0] = record[1] = UINT32_MAX;
    return 0;
}
static int storage_init(void) { return 0; }
static uint32_t storage_get_block_count(void) { return END_BLOCK; }
static int storage_write_blocks(const uint8_t *data, uint32_t block, uint32_t n) {
    assert(next_block == block && block + n <= END_BLOCK);
    next_block += n;
    return fault == WRITE ? -1 : 0;
}
static int storage_flush(void) {
    assert(next_block == END_BLOCK);
    persisted = fault != FLUSH;
    return persisted ? 0 : -1;
}
static int storage_read_blocks_persistent(uint8_t *data, uint32_t block, uint32_t n) {
    assert(persisted && block >= FLASH_PART1_START_BLOCK && block + n <= END_BLOCK);
    memset(data, fault == MISMATCH, n * FLASH_BLOCK_SIZE);
    return fault == READ ? -1 : 0;
}
static void pyb_flash_init_vfs(fs_user_mount_t *vfs, uint part) {}
static int f_mkfs(FATFS *fatfs, int mode, int size, void *buf, size_t len) {
    assert(persisted);
    formats++;
    return fault == MKFS ? 1 : 0;
}
static int f_setlabel(FATFS *fatfs, const TCHAR *label) { return fault == LABEL; }
static int f_open(FATFS *fs, FIL *file, const char *name, int mode) { return fault == OPEN; }
static int f_write(FIL *file, const void *buf, size_t len, UINT *n) {
    *n = fault == SHORT ? len - 1 : len;
    return fault == FILE_WRITE;
}
static int f_close(FIL *file) {
    closed++;
    return fault == CLOSE;
}
''' + firmware + r'''
int main(void) {
    marker[0] = marker[1] = UINT32_MAX;
    assert(!specter_wipe_pending());
    marker[!MICROPY_HW_F469DISC_DISABLE_QSPI] = 0;
    assert(specter_wipe_recover() != 0 && next_block == 0);
    marker[!MICROPY_HW_F469DISC_DISABLE_QSPI] = UINT32_MAX;
    marker[MICROPY_HW_F469DISC_DISABLE_QSPI] = 1;
    assert(specter_wipe_pending() && specter_wipe_recover() != 0 && next_block == 0);
    marker[MICROPY_HW_F469DISC_DISABLE_QSPI] = 0;
    for (fault = WRITE; fault <= CLOSE; fault++) {
        next_block = FLASH_PART1_START_BLOCK;
        formats = closed = persisted = 0;
        assert(specter_wipe_recover() != 0 && specter_wipe_pending());
        assert(formats == (fault >= MKFS));
        assert(closed == (fault >= FILE_WRITE));
    }
    fault = OK;
    next_block = FLASH_PART1_START_BLOCK;
    formats = 0;
    assert(specter_wipe_recover() == 0 && specter_wipe_pending());
    assert(formats == (MICROPY_HW_F469DISC_DISABLE_QSPI ? 1 : 2));
    fault = ERASE;
    assert(specter_wipe_finish() != 0 && specter_wipe_pending());
    assert(!specter_take_completed_wipe());
    fault = OK;
    assert(specter_wipe_finish() == 0 && !specter_wipe_pending());
    assert(specter_take_completed_wipe());
    assert(!specter_take_completed_wipe());
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "factory_reset.c"
            binary = Path(tmp) / "factory_reset"
            source.write_text(harness)
            for qspi_disabled in (0, 1):
                with self.subTest(qspi_disabled=qspi_disabled):
                    subprocess.run(
                        ["gcc", "-std=c11", "-Wall", "-Werror",
                         f"-DMICROPY_HW_F469DISC_DISABLE_QSPI={qspi_disabled}",
                         str(source), "-o", str(binary)],
                        check=True,
                    )
                    subprocess.run([str(binary)], check=True)
