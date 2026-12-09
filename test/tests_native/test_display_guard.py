"""Exercise the actual C display-update fault path with injected failures."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


def c_function(source, declaration):
    start = source.index(declaration)
    first = source.index("{", start)
    depth = 1
    for pos in range(first + 1, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[start:pos + 1]
    raise ValueError("unclosed C function")


class DisplayFaultGuardTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "native C compiler required")
    def test_fault_resets_before_queued_touch_can_run(self):
        source = (Path(__file__).resolve().parents[2] / "f469-disco/usermods/udisplay_f469/display.c").read_text()
        reset = c_function(source, "static void display_fault_reset(void)")
        update = c_function(source, "STATIC mp_obj_t display_update(mp_obj_t dt_obj)")
        harness = r'''
#include <setjmp.h>
#include <stdint.h>
#include <stdlib.h>
typedef void *mp_obj_t;
#define STATIC static
static mp_obj_t mp_const_none;
static jmp_buf reset_target;
static int healthy = 1, present = 1, irq_disabled, queued_touch, returned;
static uint32_t mp_obj_get_int(mp_obj_t value) { return 30; }
static int tft_healthy(void) { return healthy; }
static void lv_tick_inc(uint32_t dt) { (void)dt; }
static void lv_task_handler(void) { queued_touch = 1; }
static int tft_present(void) { return present; }
static void __disable_irq(void) { irq_disabled = 1; }
static void NVIC_SystemReset(void) { longjmp(reset_target, 1); }
''' + reset + "\n" + update + r'''
int main(void) {
    present = 0;
    if (!setjmp(reset_target)) { display_update(0); returned = 1; }
    if (returned || !queued_touch || !irq_disabled) return 1;
    queued_touch = irq_disabled = returned = 0;
    healthy = 0;
    if (!setjmp(reset_target)) { display_update(0); returned = 1; }
    if (returned || queued_touch || !irq_disabled) return 2;
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guard.c"
            binary = Path(tmp) / "guard"
            path.write_text(harness)
            subprocess.run(["gcc", "-std=c99", "-Wall", "-Werror", str(path), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    @unittest.skipUnless(shutil.which("gcc"), "native C compiler required")
    def test_flush_bounds_prevent_dma_outside_draw_buffer_or_screen(self):
        root = Path(__file__).resolve().parents[2]
        path = root / "f469-disco/usermods/udisplay_f469/lv_stm_hal/lv_stm_hal.c"
        driver = path.read_text()
        defines = "\n".join(line for line in driver.splitlines() if line.startswith("#define DRAW_BUFFER_"))
        flush = c_function(driver, "static void tft_flush(lv_disp_drv_t *drv,")
        harness = r'''
#include <assert.h>
#include <stdint.h>
#define LV_HOR_RES_MAX 480
#define LV_VER_RES_MAX 800
#define LV_COLOR_DEPTH 32
#define LCD_OK 0
typedef uint32_t lv_color_t;
typedef int lv_disp_drv_t;
typedef struct { int16_t x1, y1, x2, y2; } lv_area_t;
static int display_fault, frame_dirty, dma, ready, dma_result;
static uint32_t back_fb;
static int BSP_LCD_DrawBitmapRawTo(uint32_t fb, int x, int y, int w, int h, int color, const void *src) {
    dma++;
    return dma_result;
}
static void lv_disp_flush_ready(lv_disp_drv_t *drv) {
    ready++;
}
''' + defines + "\n" + flush + r'''
static void check(lv_area_t area, uintptr_t address, int valid) {
    display_fault = frame_dirty = dma = ready = 0;
    tft_flush(0, &area, (lv_color_t *)address);
    assert(ready == 1 && dma == valid && frame_dirty == valid && display_fault == !valid);
}
int main(void) {
    check((lv_area_t){0, 0, 479, 29}, DRAW_BUFFER_ADDR, 1);
    check((lv_area_t){479, 799, 479, 799}, DRAW_BUFFER_ADDR + DRAW_BUFFER_BYTES - 4, 1);
    check((lv_area_t){0, 0, 479, 29}, DRAW_BUFFER_ADDR + 4, 0);
    check((lv_area_t){0, 0, 479, 30}, DRAW_BUFFER_ADDR, 0);
    check((lv_area_t){0, 0, 480, 0}, DRAW_BUFFER_ADDR, 0);
    check((lv_area_t){0, 800, 0, 800}, DRAW_BUFFER_ADDR, 0);
    check((lv_area_t){-1, 0, 0, 0}, DRAW_BUFFER_ADDR, 0);
    check((lv_area_t){1, 0, 0, 0}, DRAW_BUFFER_ADDR, 0);
    check((lv_area_t){0, 0, 0, 0}, DRAW_BUFFER_ADDR - 4, 0);
    check((lv_area_t){0, 0, 0, 0}, DRAW_BUFFER_ADDR + 1, 0);
    check((lv_area_t){0, 0, 0, 0}, DRAW_BUFFER_ADDR + DRAW_BUFFER_BYTES, 0);

    dma_result = 1;
    display_fault = frame_dirty = dma = ready = 0;
    lv_area_t area = {0, 0, 0, 0};
    tft_flush(0, &area, (lv_color_t *)DRAW_BUFFER_ADDR);
    assert(dma == 1 && ready == 1 && display_fault && !frame_dirty);
    tft_flush(0, &area, (lv_color_t *)DRAW_BUFFER_ADDR);
    assert(dma == 1 && ready == 2);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "flush.c"
            binary = Path(tmp) / "flush"
            source.write_text(harness)
            subprocess.run(
                ["gcc", "-std=c99", "-Wall", "-Werror", str(source), "-o", str(binary)],
                check=True,
            )
            subprocess.run([str(binary)], check=True)
