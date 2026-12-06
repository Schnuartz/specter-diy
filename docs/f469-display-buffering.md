# F469 display buffering

The F469 display driver keeps two 480×800 ARGB8888 framebuffers in SDRAM.
LVGL's partial refreshes are written to the back buffer. After the LVGL task
handler has finished, the LTDC shadow address is reloaded during vertical
blanking; only once the reload completes can the old front buffer be reused.
DMA2D copies the new front buffer to the spare buffer so unchanged pixels are
preserved when LVGL next renders partial rectangles. Transfers are synchronous.

The two buffers occupy `0xC0000000`–`0xC02EDFFF`; the Liquid proof workspace
starts at `0xC02EE000`, the LVGL draw buffer at `0xC03EE000`, and the SDRAM
ramdisk at `0xC03FC800`. A DMA2D error or a 100 ms reload timeout latches a
display fault and immediately resets the device before other tasks can process
queued input. If reset fails, execution halts with interrupts disabled. A
timeout does not establish which framebuffer LTDC owns.

This changes every display refresh and copies a full frame after each one.
It requires testing on actual STM32F469 hardware: startup, PIN
and wallet screens, rapid updates and QR animation, both supported panels,
and Liquid proof operations. Measure refresh latency and verify that no
tearing, stale rectangles, flicker, or SDRAM corruption occurs. A firmware
build or simulator test alone cannot validate scanout synchronization.
Landscape rotation is explicitly unavailable until LVGL resolution and touch
coordinates can be updated consistently.
