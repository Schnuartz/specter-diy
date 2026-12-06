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
