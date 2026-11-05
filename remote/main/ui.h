#pragma once

// Builds the remote screen. `on_input` is called for every button press (keeps the
// auto-off timer from expiring). The screen refreshes itself from net_view().
void ui_init(void (*on_input)(void));

// Light sensor reading and the backlight level it chose (settings screen).
void ui_set_light(int mv, int pct);

// Battery voltage for the status bar; <0 hides it.
void ui_set_battery(int mv);
