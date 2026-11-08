// Wi-Fi remote for the Pi 5 S/PDIF DSP pipeline (NiceMCU-32S-DEV 2.8" IPS board).
//
// Start-up order is chosen for "usable within a second of the power button":
//   NVS -> last known state -> Wi-Fi starts in the background (core 0)
//   -> panel + first frame with the cached state -> backlight on.
// User actions taken before the Pi answers are queued (net.c) and sent once connected.
//
// Auto-off: no input for REMOTE_SCREEN_OFF_S -> backlight off and panel asleep;
// no input for REMOTE_POWER_OFF_S -> the Pololu switch's OFF pin is driven high,
// or deep sleep (wake on the key or a touch) when no OFF pin is configured.

#include <stdbool.h>

#include "board.h"
#include "display.h"
#include "driver/gpio.h"
#include "driver/pulse_cnt.h"
#include "esp_adc/adc_cali.h"
#include "esp_adc/adc_cali_scheme.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_sleep.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "ha.h"
#include "lvgl.h"
#include "nvs_flash.h"
#include "sdkconfig.h"
#include "state.h"
#include "ui.h"

static const char *TAG = "remote";

#define KEY_LONG_MS 1500

static volatile int64_t s_last_input_us;
static volatile bool s_screen_on = true;
static volatile bool s_wake_request;
static int s_bl_pct = CONFIG_REMOTE_BACKLIGHT_PCT;     // what the backlight is set to

// ---------------------------------------------------------------- activity

static int64_t s_ui_shown_us;

static void input_seen(void)
{
    s_last_input_us = esp_timer_get_time();
}

// touch hook (LVGL read callback, main task): a touch on a dark screen only wakes it
static bool on_touch(void)
{
    input_seen();
    // a finger already down when the screen came up (the touch that woke the remote
    // from deep sleep) must not land on a button
    if (esp_timer_get_time() - s_ui_shown_us < 100000) {
        return true;
    }
    if (!s_screen_on) {
        s_wake_request = true;
        return true;
    }
    return false;
}

static void screen(bool on)
{
    if (on == s_screen_on) {
        return;
    }
    s_screen_on = on;
    if (on) {
        display_sleep(false);
        lv_obj_invalidate(lv_screen_active());
        lv_timer_handler();
        display_backlight(s_bl_pct);
    } else {
        display_backlight(0);
        display_sleep(true);
    }
    net_set_active(on);
    ha_set_active(on);
}

static void save_state(void)
{
    remote_state_t s;
    net_status_t st;
    net_view(&s, &st);
    if (s.valid) {
        state_save(&s);
    }
}

static void power_off(void)
{
    ESP_LOGI(TAG, "power off");
    // give queued actions a moment to reach the Pi and HA
    for (int i = 0; i < 30 && (net_busy() || ha_busy()); i++) {
        vTaskDelay(pdMS_TO_TICKS(100));
    }
    save_state();
    display_backlight(0);
    display_sleep(true);
#if CONFIG_REMOTE_OFF_GPIO >= 0
    gpio_set_level(CONFIG_REMOTE_OFF_GPIO, 1);
    vTaskDelay(pdMS_TO_TICKS(500));
    // still running: powered from USB, or the switch is not fitted
    gpio_set_level(CONFIG_REMOTE_OFF_GPIO, 0);
    ESP_LOGW(TAG, "OFF pin had no effect, deep sleep instead");
#endif
#if CONFIG_REMOTE_KEY_GPIO >= 0
    // wait for the key to be released, or it wakes us straight away
    while (gpio_get_level(CONFIG_REMOTE_KEY_GPIO) == 0) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    if (esp_sleep_enable_ext0_wakeup(CONFIG_REMOTE_KEY_GPIO, 0) != ESP_OK) {
        ESP_LOGW(TAG, "GPIO %d cannot wake from deep sleep", CONFIG_REMOTE_KEY_GPIO);
    }
#endif
    // touch wake only if the controller's INT line idles high now; a line stuck low
    // would wake the remote at once, over and over
    if (gpio_get_level(BOARD_TP_INT) == 1) {
        esp_sleep_enable_ext1_wakeup(1ULL << BOARD_TP_INT, ESP_EXT1_WAKEUP_ALL_LOW);
    }
    esp_deep_sleep_start();
}

// ---------------------------------------------------------------- ADC: battery, light sensor

static adc_oneshot_unit_handle_t s_adc;
static adc_cali_handle_t s_cali;
static adc_channel_t s_bat_ch;
static bool s_bat_ok;
#if CONFIG_REMOTE_AUTO_BRIGHTNESS
static adc_channel_t s_ldr_ch;
static bool s_ldr_ok;
#endif

#if CONFIG_REMOTE_BAT_GPIO >= 0 || CONFIG_REMOTE_AUTO_BRIGHTNESS
static bool adc_channel(int gpio, adc_channel_t *ch)
{
    adc_unit_t unit;
    if (adc_oneshot_io_to_channel(gpio, &unit, ch) != ESP_OK || unit != ADC_UNIT_1) {
        ESP_LOGE(TAG, "GPIO %d is not an ADC1 pin", gpio);
        return false;
    }
    adc_oneshot_chan_cfg_t c = {.atten = ADC_ATTEN_DB_12, .bitwidth = ADC_BITWIDTH_DEFAULT};
    return adc_oneshot_config_channel(s_adc, *ch, &c) == ESP_OK;
}
#endif

static void adc_init(void)
{
    adc_oneshot_unit_init_cfg_t u = {.unit_id = ADC_UNIT_1};
    if (adc_oneshot_new_unit(&u, &s_adc) != ESP_OK) {
        return;
    }
    adc_cali_line_fitting_config_t cal = {
        .unit_id = ADC_UNIT_1, .atten = ADC_ATTEN_DB_12, .bitwidth = ADC_BITWIDTH_DEFAULT,
        .default_vref = 1100,      // used only when the chip has no eFuse calibration
    };
    if (adc_cali_create_scheme_line_fitting(&cal, &s_cali) != ESP_OK) {
        s_cali = NULL;
    }
#if CONFIG_REMOTE_BAT_GPIO >= 0
    s_bat_ok = adc_channel(CONFIG_REMOTE_BAT_GPIO, &s_bat_ch);
#endif
#if CONFIG_REMOTE_AUTO_BRIGHTNESS
    s_ldr_ok = adc_channel(BOARD_LDR, &s_ldr_ch);
#endif
}

static int adc_mv(adc_channel_t ch)
{
    int sum = 0, n = 0;
    for (int i = 0; i < 8; i++) {
        int raw, mv;
        if (adc_oneshot_read(s_adc, ch, &raw) != ESP_OK) {
            continue;
        }
        if (s_cali && adc_cali_raw_to_voltage(s_cali, raw, &mv) == ESP_OK) {
            sum += mv;
        } else {
            sum += raw * 3100 / 4095;
        }
        n++;
    }
    return n ? sum / n : -1;
}

static int battery_mv(void)
{
    if (!s_bat_ok) {
        return -1;
    }
    int mv = adc_mv(s_bat_ch);
    return mv < 0 ? -1 : mv * CONFIG_REMOTE_BAT_DIVIDER_X100 / 100;
}

// ---------------------------------------------------------------- backlight

// Light sensor (IO34): brighter room = lower voltage. Linear from BRIGHT_MV (full
// brightness) to DARK_MV (minimum).
#if CONFIG_REMOTE_AUTO_BRIGHTNESS
static int s_ldr_mv = -1;                              // filtered reading

static int light_to_pct(int mv)
{
    const int hi = CONFIG_REMOTE_BACKLIGHT_PCT, lo = CONFIG_REMOTE_BACKLIGHT_MIN_PCT;
    const int b = CONFIG_REMOTE_LDR_BRIGHT_MV, d = CONFIG_REMOTE_LDR_DARK_MV;
    if (mv <= b) return hi;
    if (mv >= d) return lo;
    return hi - (hi - lo) * (mv - b) / (d - b);
}

// Reads the sensor and moves the backlight toward the target, a few percent per call
// (called every 100 ms), so a passing shadow does not make the screen flicker.
static void backlight_tick(bool first)
{
    if (!s_ldr_ok) {
        return;
    }
    int mv = adc_mv(s_ldr_ch);
    if (mv < 0) {
        return;
    }
    s_ldr_mv = (first || s_ldr_mv < 0) ? mv : s_ldr_mv + (mv - s_ldr_mv) / 8;
    int target = light_to_pct(s_ldr_mv);
    int step = first ? 100 : 2;
    if (target > s_bl_pct) {
        s_bl_pct = s_bl_pct + step < target ? s_bl_pct + step : target;
    } else if (target < s_bl_pct) {
        s_bl_pct = s_bl_pct - step > target ? s_bl_pct - step : target;
    } else {
        ui_set_light(s_ldr_mv, s_bl_pct);
        return;
    }
    if (!first) {
        display_backlight(s_bl_pct);
    }
    ui_set_light(s_ldr_mv, s_bl_pct);
}
#else
static void backlight_tick(bool first) {}
#endif

// ---------------------------------------------------------------- key and encoder

#if CONFIG_REMOTE_ENC_A_GPIO >= 0 && CONFIG_REMOTE_ENC_B_GPIO >= 0
#define HAVE_ENCODER 1
static pcnt_unit_handle_t s_enc;

static void encoder_init(void)
{
    pcnt_unit_config_t uc = {.low_limit = -1000, .high_limit = 1000};
    ESP_ERROR_CHECK(pcnt_new_unit(&uc, &s_enc));
    pcnt_glitch_filter_config_t f = {.max_glitch_ns = 1000};
    ESP_ERROR_CHECK(pcnt_unit_set_glitch_filter(s_enc, &f));
    pcnt_chan_config_t a = {.edge_gpio_num = CONFIG_REMOTE_ENC_A_GPIO, .level_gpio_num = CONFIG_REMOTE_ENC_B_GPIO};
    pcnt_chan_config_t b = {.edge_gpio_num = CONFIG_REMOTE_ENC_B_GPIO, .level_gpio_num = CONFIG_REMOTE_ENC_A_GPIO};
    pcnt_channel_handle_t ca, cb;
    ESP_ERROR_CHECK(pcnt_new_channel(s_enc, &a, &ca));
    ESP_ERROR_CHECK(pcnt_new_channel(s_enc, &b, &cb));
    // x4 quadrature decoding
    pcnt_channel_set_edge_action(ca, PCNT_CHANNEL_EDGE_ACTION_DECREASE, PCNT_CHANNEL_EDGE_ACTION_INCREASE);
    pcnt_channel_set_level_action(ca, PCNT_CHANNEL_LEVEL_ACTION_KEEP, PCNT_CHANNEL_LEVEL_ACTION_INVERSE);
    pcnt_channel_set_edge_action(cb, PCNT_CHANNEL_EDGE_ACTION_INCREASE, PCNT_CHANNEL_EDGE_ACTION_DECREASE);
    pcnt_channel_set_level_action(cb, PCNT_CHANNEL_LEVEL_ACTION_KEEP, PCNT_CHANNEL_LEVEL_ACTION_INVERSE);
    // the pins idle high on most encoders (common to GND)
    if (CONFIG_REMOTE_ENC_A_GPIO < 34) gpio_pullup_en(CONFIG_REMOTE_ENC_A_GPIO);
    if (CONFIG_REMOTE_ENC_B_GPIO < 34) gpio_pullup_en(CONFIG_REMOTE_ENC_B_GPIO);
    ESP_ERROR_CHECK(pcnt_unit_enable(s_enc));
    ESP_ERROR_CHECK(pcnt_unit_clear_count(s_enc));
    ESP_ERROR_CHECK(pcnt_unit_start(s_enc));
}

static void encoder_poll(void)
{
    static int acc;
    int count;
    if (pcnt_unit_get_count(s_enc, &count) != ESP_OK || count == 0) {
        return;
    }
    pcnt_unit_clear_count(s_enc);
    acc += count;
    int detents = acc / CONFIG_REMOTE_ENC_STEPS_PER_DETENT;
    acc -= detents * CONFIG_REMOTE_ENC_STEPS_PER_DETENT;
    input_seen();
    if (!s_screen_on) {
        s_wake_request = true;
        return;     // first turn only wakes the screen
    }
    if (detents) {
        net_volume_delta(detents * CONFIG_REMOTE_ENC_DB_X10 / 10.0f);
    }
}
#endif

static void key_poll(void)
{
#if CONFIG_REMOTE_KEY_GPIO >= 0
    static int64_t down_us;
    static bool long_done;
    static bool armed;      // false until the key is seen released (it may have woken us)
    bool down = gpio_get_level(CONFIG_REMOTE_KEY_GPIO) == 0;
    int64_t now = esp_timer_get_time();
    if (!armed) {
        armed = !down;
        return;
    }
    if (down && !down_us) {
        down_us = now;
        long_done = false;
        input_seen();
    } else if (down && !long_done && now - down_us > KEY_LONG_MS * 1000LL) {
        long_done = true;
        power_off();
    } else if (!down && down_us) {
        if (!long_done && now - down_us > 30000) {     // debounced short press
            if (!s_screen_on) {
                s_wake_request = true;
            } else {
                remote_state_t v;
                net_status_t st;
                net_view(&v, &st);
                net_set_mute(!v.mute);
            }
        }
        down_us = 0;
        input_seen();
    }
#endif
}

// ---------------------------------------------------------------- main

static void leds_off(void)
{
    const int pins[] = {BOARD_LED_R, BOARD_LED_G, BOARD_LED_B};
    for (int i = 0; i < 3; i++) {
        gpio_reset_pin(pins[i]);
        gpio_set_direction(pins[i], GPIO_MODE_OUTPUT);
        gpio_set_level(pins[i], 1);      // active low
    }
}

void app_main(void)
{
#if CONFIG_REMOTE_OFF_GPIO >= 0
    // hold the power switch's OFF input low before anything else
    gpio_reset_pin(CONFIG_REMOTE_OFF_GPIO);
    gpio_set_direction(CONFIG_REMOTE_OFF_GPIO, GPIO_MODE_OUTPUT);
    gpio_set_level(CONFIG_REMOTE_OFF_GPIO, 0);
#endif
    leds_off();

    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    remote_state_t cached = {0};
    bool have_cache = state_load(&cached);
    net_start(have_cache ? &cached : NULL);     // Wi-Fi comes up while the panel initialises
    ha_start();

    display_init(on_touch);
    ui_init(input_seen);
    adc_init();
    ui_set_battery(battery_mv());
    backlight_tick(true);       // level from the room light, read before the backlight is on
    lv_timer_handler();                          // first frame (cached state) ...
    display_backlight(s_bl_pct);                 // ... then light it
    s_ui_shown_us = esp_timer_get_time();
#if CONFIG_REMOTE_PERF_LOG
    {
        int64_t t0 = esp_timer_get_time();
        for (int i = 0; i < 10; i++) {
            lv_obj_invalidate(lv_screen_active());
            lv_refr_now(NULL);
            display_wait_idle();
        }
        ESP_LOGI(TAG, "full redraw: %lld ms (render + SPI %d Hz), free internal heap %u, largest %u",
                 (esp_timer_get_time() - t0) / 10000, CONFIG_REMOTE_LCD_SPI_HZ,
                 heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                 heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    }
#endif
    ESP_LOGI(TAG, "screen up at %lld ms", esp_timer_get_time() / 1000);

#if CONFIG_REMOTE_KEY_GPIO >= 0
    gpio_config_t key = {.pin_bit_mask = 1ULL << CONFIG_REMOTE_KEY_GPIO, .mode = GPIO_MODE_INPUT};
    if (CONFIG_REMOTE_KEY_GPIO < 34) {
        key.pull_up_en = GPIO_PULLUP_ENABLE;     // 34-39 have no internal pull-up
    }
    gpio_config(&key);
#endif
#ifdef HAVE_ENCODER
    encoder_init();
#endif

    input_seen();
    int64_t next_bat = 0, next_light = 0;
    for (;;) {
        uint32_t wait_ms = lv_timer_handler();
        key_poll();
#ifdef HAVE_ENCODER
        encoder_poll();
#endif
        int64_t now = esp_timer_get_time();
        int64_t idle_s = (now - s_last_input_us) / 1000000;

        if (s_wake_request) {
            s_wake_request = false;
            screen(true);
        } else if (s_screen_on && idle_s >= CONFIG_REMOTE_SCREEN_OFF_S) {
            save_state();
            screen(false);
        }
        // power_off() itself waits up to 3 s for queued actions; it must not wait forever
        // (Pi down, Wi-Fi gone) or the battery runs flat
        if (CONFIG_REMOTE_POWER_OFF_S > 0 && idle_s >= CONFIG_REMOTE_POWER_OFF_S) {
            power_off();
        }
        if (now >= next_light && s_screen_on) {
            backlight_tick(false);
            next_light = now + 100000;
        }
        if (now >= next_bat && s_screen_on) {
            ui_set_battery(battery_mv());
            next_bat = now + 5000000;
        }
        vTaskDelay(pdMS_TO_TICKS(wait_ms < 10 ? wait_ms : 10) ?: 1);
    }
}
