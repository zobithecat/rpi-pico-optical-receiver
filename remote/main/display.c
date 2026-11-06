#include "display.h"

#include "board.h"
#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/ledc.h"
#include "driver/spi_master.h"
#include "esp_heap_caps.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_vendor.h"
#include "esp_log.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "lvgl.h"
#include "sdkconfig.h"

static const char *TAG = "display";

// SPI2 (HSPI): MOSI 13, CLK 14 and CS 15 are its IO_MUX pins, which allows 80 MHz
#define LCD_HOST SPI2_HOST
#define BUF_LINES 80     // 2 x 38 KB: fewer, larger chunks per frame (full redraw 35 -> 28 ms)
#define BL_TIMER LEDC_TIMER_0
#define BL_CHANNEL LEDC_CHANNEL_0

static esp_lcd_panel_handle_t s_panel;
static i2c_master_dev_handle_t s_touch;
static touch_hook_t s_hook;
static bool s_swallow;
static volatile uint32_t s_flush_started, s_flush_done;
#if CONFIG_REMOTE_PERF_LOG
static int64_t s_press_us;      // touch-down time, cleared by the first flush after it
#endif

static bool on_trans_done(esp_lcd_panel_io_handle_t io, esp_lcd_panel_io_event_data_t *e, void *ctx)
{
    s_flush_done++;
    lv_display_flush_ready((lv_display_t *)ctx);
    return false;
}

static void flush(lv_display_t *disp, const lv_area_t *area, uint8_t *px)
{
#if CONFIG_REMOTE_PERF_LOG
    if (s_press_us) {
        ESP_LOGI(TAG, "touch -> first flush %lld ms", (esp_timer_get_time() - s_press_us) / 1000);
        s_press_us = 0;
    }
#endif
    s_flush_started++;
    lv_draw_sw_rgb565_swap(px, lv_area_get_size(area));     // the panel wants big-endian RGB565
    esp_lcd_panel_draw_bitmap(s_panel, area->x1, area->y1, area->x2 + 1, area->y2 + 1, px);
}

static void touch_read(lv_indev_t *indev, lv_indev_data_t *data)
{
    uint8_t reg = 0x02, p[5];
    // the CST816D NACKs while it dozes; a failed read just means "not touched"
    bool pressed = i2c_master_transmit_receive(s_touch, &reg, 1, p, sizeof(p), 20) == ESP_OK &&
                   (p[0] & 0x0F) != 0;
    static bool was_pressed;
    if (!pressed) {
        was_pressed = s_swallow = false;
        data->state = LV_INDEV_STATE_RELEASED;
        return;
    }
    if (!was_pressed && s_hook && s_hook()) {
        s_swallow = true;     // this touch only woke the screen
    }
#if CONFIG_REMOTE_PERF_LOG
    if (!was_pressed && !s_swallow) {
        s_press_us = esp_timer_get_time();
    }
#endif
    was_pressed = true;
    if (s_swallow) {
        data->state = LV_INDEV_STATE_RELEASED;
        return;
    }
    int x = ((p[1] & 0x0F) << 8) | p[2];
    int y = ((p[3] & 0x0F) << 8) | p[4];
    data->point.x = x < BOARD_LCD_W ? x : BOARD_LCD_W - 1;
    data->point.y = y < BOARD_LCD_H ? y : BOARD_LCD_H - 1;
    data->state = LV_INDEV_STATE_PRESSED;
}

static uint32_t tick_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

void display_backlight(int percent)
{
    ledc_set_duty(LEDC_HIGH_SPEED_MODE, BL_CHANNEL, (uint32_t)percent * 255 / 100);
    ledc_update_duty(LEDC_HIGH_SPEED_MODE, BL_CHANNEL);
}

void display_wait_idle(void)
{
    while (s_flush_done != s_flush_started) {
        esp_rom_delay_us(50);
    }
}

void display_sleep(bool sleep)
{
    esp_lcd_panel_disp_sleep(s_panel, sleep);
}

void display_init(touch_hook_t hook)
{
    s_hook = hook;

    // backlight off until the first frame is on the panel
    ledc_timer_config_t t = {
        .speed_mode = LEDC_HIGH_SPEED_MODE,
        .duty_resolution = LEDC_TIMER_8_BIT,
        .timer_num = BL_TIMER,
        .freq_hz = 5000,
        .clk_cfg = LEDC_AUTO_CLK,
    };
    ESP_ERROR_CHECK(ledc_timer_config(&t));
    ledc_channel_config_t ch = {
        .gpio_num = BOARD_LCD_BL,
        .speed_mode = LEDC_HIGH_SPEED_MODE,
        .channel = BL_CHANNEL,
        .timer_sel = BL_TIMER,
        .duty = 0,
    };
    ESP_ERROR_CHECK(ledc_channel_config(&ch));

    // shared hardware reset of panel and touch controller
    gpio_reset_pin(BOARD_LCD_TP_RST);
    gpio_set_direction(BOARD_LCD_TP_RST, GPIO_MODE_OUTPUT);
    gpio_set_level(BOARD_LCD_TP_RST, 0);
    esp_rom_delay_us(10 * 1000);
    gpio_set_level(BOARD_LCD_TP_RST, 1);
    esp_rom_delay_us(20 * 1000);

    lv_init();
    lv_tick_set_cb(tick_ms);
    lv_display_t *disp = lv_display_create(BOARD_LCD_W, BOARD_LCD_H);
    lv_display_set_color_format(disp, LV_COLOR_FORMAT_RGB565);

    size_t buf_bytes = BOARD_LCD_W * BUF_LINES * 2;
    void *b1 = heap_caps_malloc(buf_bytes, MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
    void *b2 = heap_caps_malloc(buf_bytes, MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
    assert(b1 && b2);
    lv_display_set_buffers(disp, b1, b2, buf_bytes, LV_DISPLAY_RENDER_MODE_PARTIAL);
    lv_display_set_flush_cb(disp, flush);

    spi_bus_config_t bus = {
        .mosi_io_num = BOARD_LCD_MOSI,
        .miso_io_num = -1,
        .sclk_io_num = BOARD_LCD_CLK,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = (int)buf_bytes,
    };
    ESP_ERROR_CHECK(spi_bus_initialize(LCD_HOST, &bus, SPI_DMA_CH_AUTO));
    esp_lcd_panel_io_spi_config_t io_cfg = {
        .cs_gpio_num = BOARD_LCD_CS,
        .dc_gpio_num = BOARD_LCD_DC,
        .spi_mode = 0,
        .pclk_hz = CONFIG_REMOTE_LCD_SPI_HZ,
        .trans_queue_depth = 4,
        .on_color_trans_done = on_trans_done,
        .user_ctx = disp,
        .lcd_cmd_bits = 8,
        .lcd_param_bits = 8,
    };
    esp_lcd_panel_io_handle_t io;
    ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)LCD_HOST, &io_cfg, &io));
    esp_lcd_panel_dev_config_t pcfg = {
        .reset_gpio_num = -1,
        .rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB,
        .bits_per_pixel = 16,
    };
    ESP_ERROR_CHECK(esp_lcd_new_panel_st7789(io, &pcfg, &s_panel));
    ESP_ERROR_CHECK(esp_lcd_panel_init(s_panel));
    ESP_ERROR_CHECK(esp_lcd_panel_invert_color(s_panel, true));     // IPS panel
    ESP_ERROR_CHECK(esp_lcd_panel_disp_on_off(s_panel, true));

    i2c_master_bus_config_t i2c = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = BOARD_TP_SDA,
        .scl_io_num = BOARD_TP_SCL,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    i2c_master_bus_handle_t i2c_bus;
    ESP_ERROR_CHECK(i2c_new_master_bus(&i2c, &i2c_bus));
    i2c_device_config_t dev = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = BOARD_TP_ADDR,
        .scl_speed_hz = 400000,
    };
    ESP_ERROR_CHECK(i2c_master_bus_add_device(i2c_bus, &dev, &s_touch));
    esp_log_level_set("i2c.master", ESP_LOG_NONE);    // NACKs from the dozing controller

    lv_indev_t *touch = lv_indev_create();
    lv_indev_set_type(touch, LV_INDEV_TYPE_POINTER);
    lv_indev_set_display(touch, disp);
    lv_indev_set_read_cb(touch, touch_read);

    gpio_config_t intr = {.pin_bit_mask = 1ULL << BOARD_TP_INT, .mode = GPIO_MODE_INPUT};
    gpio_config(&intr);
    ESP_LOGI(TAG, "ready");
}
