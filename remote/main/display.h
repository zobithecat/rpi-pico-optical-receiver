// ST7789 panel + CST816D touch on the NiceMCU 2.8" board, wired into LVGL.
#pragma once

#include <stdbool.h>

// Called at the start of every touch. Returning true swallows the touch (LVGL sees nothing
// until the finger is lifted): used to wake the screen without pressing a button.
typedef bool (*touch_hook_t)(void);

void display_init(touch_hook_t hook);
void display_backlight(int percent);    // 0 = off
void display_sleep(bool sleep);         // panel sleep in/out (backlight is separate)

// Waits until every flush handed to the panel has been sent.
void display_wait_idle(void);
