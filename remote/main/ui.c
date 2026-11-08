// Screens of the remote (240 x 320, portrait). A status bar on top, then two pages
// (three with Home Assistant configured) that are swiped left/right (dots at the bottom
// show which one):
//
// page 1 (main)
//   [dot] status                 3.92 V  [gear]
//   [   DOLBY DIGITAL 5.1   ]               format badge
//   640 kbps | 47 ms
//   [ - ]      -23.5 dB     [ + ]           volume
//   [ MUTE    ] [ NIGHT   ]
//   [ 5.1 / 2.0 ] [ UP-MIX ]                toggles
//
// page 2 (channels): one row per output channel
//   [ FL ] [ - ]  +2.0  [ + ]               name: tap = mute that channel
//
// page 3 (Home Assistant, ha.c)
//   [ > Song title (2 lines) / artist ]     now playing: tap = play/pause
//   [ 온도 22.5°C | 습도 39% | 이슬점 7.8°C ]   sensors (up to 3)
//   [ MOVIE   ] [ LIGHTS  ]                 up to 6 buttons; blue = on
//
// The gear in the status bar opens the settings panel: Wi-Fi/Pi details, RESTART,
// RESET (forget the saved AP and the cached state, then restart) and BACK.

#include "ui.h"

#include <stdio.h>
#include <string.h>

#include "esp_app_desc.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "lvgl.h"
#include "sdkconfig.h"
#include "board.h"
#include "ha.h"
#include "state.h"

#define C_BG 0x0d0d10
#define C_CARD 0x1f1f26
#define C_FG 0xeeeeee
#define C_MUT 0x8a8a99
#define C_ACC 0x0a7cff
#define C_BAD 0xd33333
#define C_OK 0x1a9e55
#define C_WARN 0xe0a020

#define TOP_H 26       // status bar height

// Noto Sans KR with Montserrat as fallback (main/fonts, tools/make_kr_font.py): HA names
// and song titles are often Korean. The rest of the UI keeps Montserrat.
LV_FONT_DECLARE(font_kr_14)
LV_FONT_DECLARE(font_kr_18)

static void (*s_on_input)(void);
static lv_obj_t *s_dot, *s_net, *s_bat, *s_badge, *s_badge_lbl, *s_info, *s_vol, *s_db;
static lv_obj_t *s_btn_mute, *s_btn_night, *s_btn_mode, *s_btn_upmix;
static lv_obj_t *s_lbl_mode, *s_sub_upmix;
static remote_state_t s_view;
static int s_bat_mv = -1;
static bool s_bat_dirty;
static lv_obj_t *s_set, *s_set_info, *s_btn_reset, *s_lbl_reset;
static lv_obj_t *s_tv, *s_tile_main, *s_tile_ch, *s_tile_ha, *s_dots[3];
static int s_ndots;
static lv_obj_t *s_ha_btn[HA_MAX_BUTTONS], *s_ha_lbl[HA_MAX_BUTTONS];
static lv_obj_t *s_ha_card, *s_ha_icon, *s_ha_title, *s_ha_artist, *s_ha_status;
static lv_obj_t *s_ha_sens[HA_MAX_SENSORS];
static lv_obj_t *s_ch_name[NUM_CH], *s_ch_val[NUM_CH];
static int s_light_mv = -1, s_light_pct = -1;
static int64_t s_reset_armed_until;     // RESET needs a second tap within 3 s

static lv_timer_t *s_refresh_timer;

// Every user action: keep the auto-off timer from expiring, and redraw now rather than
// at the next refresh tick.
static void input(void)
{
    if (s_on_input) {
        s_on_input();
    }
    if (s_refresh_timer) {
        lv_timer_ready(s_refresh_timer);
    }
}

// ---------------------------------------------------------------- events

// Steps on release or while held, not on press: a swipe that starts on a button
// scrolls the page instead of changing a level.
static bool is_step(lv_event_t *e)
{
    lv_event_code_t code = lv_event_get_code(e);
    return code == LV_EVENT_SHORT_CLICKED || code == LV_EVENT_LONG_PRESSED ||
           code == LV_EVENT_LONG_PRESSED_REPEAT;
}

static void on_vol(lv_event_t *e)
{
    if (!is_step(e)) {
        return;
    }
    int dir = (int)(intptr_t)lv_event_get_user_data(e);
    net_volume_delta(dir * CONFIG_REMOTE_VOL_STEP_X10 / 10.0f);
    input();
}

// user data: channel index * 2 + (0 = down, 1 = up)
static void on_trim(lv_event_t *e)
{
    if (!is_step(e)) {
        return;
    }
    int v = (int)(intptr_t)lv_event_get_user_data(e);
    net_channel_delta(v / 2, (v % 2 ? 1 : -1) * CONFIG_REMOTE_TRIM_STEP_X10 / 10.0f);
    input();
}

static void on_ch_mute(lv_event_t *e)
{
    int ch = (int)(intptr_t)lv_event_get_user_data(e);
    net_set_channel_mute(ch, !s_view.ch[ch].mute);
    input();
}

static void on_page(lv_event_t *e)
{
    lv_obj_t *t = lv_tileview_get_tile_active(s_tv);
    int page = t == s_tile_ch ? 1 : (s_tile_ha && t == s_tile_ha) ? 2 : 0;
    for (int i = 0; i < s_ndots; i++) {
        lv_obj_set_style_bg_color(s_dots[i], lv_color_hex(i == page ? C_MUT : 0x3a3a46), 0);
    }
    ha_set_visible(page == 2);      // HA is polled only while its page is shown
    input();
}

static void on_ha(lv_event_t *e)
{
    ha_press((int)(intptr_t)lv_event_get_user_data(e));
    input();
}

static void on_ha_media(lv_event_t *e)
{
    ha_media_play_pause();
    input();
}

static void on_toggle(lv_event_t *e)
{
    lv_obj_t *btn = lv_event_get_target(e);
    if (btn == s_btn_mute) {
        net_set_mute(!s_view.mute);
    } else if (btn == s_btn_night) {
        net_set_night(!s_view.night);
    } else if (btn == s_btn_mode) {
        net_set_stereo(!s_view.stereo);
    } else if (btn == s_btn_upmix) {
        net_set_upmix(!s_view.upmix);
    }
    input();
}

// ---------------------------------------------------------------- building

static lv_obj_t *label(lv_obj_t *parent, const lv_font_t *font, uint32_t color)
{
    lv_obj_t *l = lv_label_create(parent);
    lv_obj_set_style_text_font(l, font, 0);
    lv_obj_set_style_text_color(l, lv_color_hex(color), 0);
    lv_label_set_text(l, "");
    return l;
}

static lv_obj_t *button(lv_obj_t *parent, int x, int y, int w, int h)
{
    lv_obj_t *b = lv_button_create(parent);
    lv_obj_set_pos(b, x, y);
    lv_obj_set_size(b, w, h);
    lv_obj_set_style_radius(b, 12, 0);
    lv_obj_set_style_shadow_width(b, 0, 0);
    lv_obj_set_style_bg_color(b, lv_color_hex(C_CARD), 0);
    lv_obj_set_style_bg_color(b, lv_color_hex(0x3a3a46), LV_STATE_PRESSED);
    return b;
}

static lv_obj_t *toggle(lv_obj_t *parent, int x, int y, const char *text, lv_obj_t **lbl_out)
{
    lv_obj_t *b = button(parent, x, y, 114, 56);
    lv_obj_add_event_cb(b, on_toggle, LV_EVENT_CLICKED, NULL);
    lv_obj_t *l = label(b, &lv_font_montserrat_20, C_FG);
    lv_label_set_text(l, text);
    lv_obj_center(l);
    if (lbl_out) {
        *lbl_out = l;
    }
    return b;
}

static void set_on(lv_obj_t *btn, bool on, uint32_t on_color)
{
    lv_obj_set_style_bg_color(btn, lv_color_hex(on ? on_color : C_CARD), 0);
}


// ---------------------------------------------------------------- settings panel

#define RESET_CONFIRM_US 3000000

static void reset_disarm(void)
{
    s_reset_armed_until = 0;
    lv_label_set_text(s_lbl_reset, "RESET");
    lv_obj_set_style_bg_color(s_btn_reset, lv_color_hex(C_CARD), 0);
}

static void settings_render(void)
{
    net_info_t ni;
    net_info(&ni);
    const esp_app_desc_t *app = esp_app_get_description();
    char bat[16] = "-";
    if (s_bat_mv >= 0) {
        snprintf(bat, sizeof(bat), "%d.%02d V", s_bat_mv / 1000, (s_bat_mv % 1000) / 10);
    }
    char light[32] = "-";
    if (s_light_mv >= 0) {
        snprintf(light, sizeof(light), "%d mV -> %d%%", s_light_mv, s_light_pct);
    }
    char sig[24] = "-";
    if (ni.rssi) {
        snprintf(sig, sizeof(sig), "%d dBm, ch %d", ni.rssi, ni.channel);
    }
    lv_label_set_text_fmt(s_set_info,
                          "Wi-Fi     %s\n"
                          "IP        %s\n"
                          "Signal    %s\n"
                          "Pi        %s:%d\n"
                          "Battery   %s\n"
                          "Light     %s\n"
                          "Firmware  %s\n"
                          "Built     %s %s",
                          ni.ssid[0] ? ni.ssid : "(not connected)",
                          ni.ip[0] ? ni.ip : "-", sig,
                          CONFIG_REMOTE_PI_HOST[0] ? CONFIG_REMOTE_PI_HOST : "(not set)",
                          CONFIG_REMOTE_PI_PORT, bat, light, app->version, app->date, app->time);
}

static void on_settings_open(lv_event_t *e)
{
    reset_disarm();
    settings_render();
    lv_obj_remove_flag(s_set, LV_OBJ_FLAG_HIDDEN);
    lv_obj_move_foreground(s_set);
    input();
}

static void on_settings_back(lv_event_t *e)
{
    lv_obj_add_flag(s_set, LV_OBJ_FLAG_HIDDEN);
    input();
}

static void restart_now(void)
{
    lv_refr_now(NULL);      // show the last label before the screen goes away
    esp_restart();
}

static void on_restart(lv_event_t *e)
{
    remote_state_t v;
    net_status_t st;
    net_view(&v, &st);
    if (v.valid) {
        state_save(&v);
    }
    lv_label_set_text(s_set_info, "Restarting...");
    restart_now();
}

static void on_reset(lv_event_t *e)
{
    input();
    int64_t now = esp_timer_get_time();
    if (now >= s_reset_armed_until) {
        s_reset_armed_until = now + RESET_CONFIRM_US;
        lv_label_set_text(s_lbl_reset, "TAP AGAIN");
        lv_obj_set_style_bg_color(s_btn_reset, lv_color_hex(C_BAD), 0);
        return;
    }
    net_forget();
    lv_label_set_text(s_set_info, "Saved Wi-Fi AP and\nlast state erased.\n\nRestarting...");
    restart_now();
}

static lv_obj_t *button(lv_obj_t *parent, int x, int y, int w, int h);
static lv_obj_t *label(lv_obj_t *parent, const lv_font_t *font, uint32_t color);

static lv_obj_t *text_button(lv_obj_t *parent, int x, int y, int w, const char *text,
                             lv_event_cb_t cb, lv_obj_t **lbl_out)
{
    lv_obj_t *b = button(parent, x, y, w, 52);
    lv_obj_add_event_cb(b, cb, LV_EVENT_CLICKED, NULL);
    lv_obj_t *l = label(b, &lv_font_montserrat_20, C_FG);
    lv_label_set_text(l, text);
    lv_obj_center(l);
    if (lbl_out) {
        *lbl_out = l;
    }
    return b;
}

static void settings_build(lv_obj_t *scr)
{
    s_set = lv_obj_create(scr);
    lv_obj_set_size(s_set, BOARD_LCD_W, BOARD_LCD_H);
    lv_obj_set_pos(s_set, 0, 0);
    lv_obj_set_style_bg_color(s_set, lv_color_hex(C_BG), 0);
    lv_obj_set_style_bg_opa(s_set, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_set, 0, 0);
    lv_obj_set_style_radius(s_set, 0, 0);
    lv_obj_set_style_pad_all(s_set, 0, 0);
    lv_obj_remove_flag(s_set, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *title = label(s_set, &lv_font_montserrat_20, C_FG);
    lv_label_set_text(title, LV_SYMBOL_SETTINGS "  SETTINGS");
    lv_obj_set_pos(title, 10, 8);

    s_set_info = label(s_set, &lv_font_montserrat_14, C_FG);
    lv_obj_set_pos(s_set_info, 10, 42);
    lv_obj_set_width(s_set_info, BOARD_LCD_W - 20);
    lv_label_set_long_mode(s_set_info, LV_LABEL_LONG_CLIP);

    lv_obj_t *hint = label(s_set, &lv_font_montserrat_14, C_MUT);
    lv_label_set_text(hint, "RESET forgets the saved Wi-Fi AP\nand the last Pi state.");
    lv_obj_set_pos(hint, 10, 166);

    text_button(s_set, 4, 204, 114, "RESTART", on_restart, NULL);
    s_btn_reset = text_button(s_set, 122, 204, 114, "RESET", on_reset, &s_lbl_reset);
    text_button(s_set, 4, 262, 232, LV_SYMBOL_LEFT "  BACK", on_settings_back, NULL);

    lv_obj_add_flag(s_set, LV_OBJ_FLAG_HIDDEN);
}

static void settings_tick(void)
{
    static int64_t next;
    if (lv_obj_has_flag(s_set, LV_OBJ_FLAG_HIDDEN)) {
        return;
    }
    int64_t now = esp_timer_get_time();
    if (s_reset_armed_until && now >= s_reset_armed_until) {
        reset_disarm();
    }
    if (now >= next) {
        next = now + 1000000;
        settings_render();
    }
}

// ---------------------------------------------------------------- refresh

static uint32_t badge_color(const char *fmt)
{
    if (strncmp(fmt, "Dolby", 5) == 0) return 0x1e5bd8;
    if (strncmp(fmt, "DTS", 3) == 0) return 0xd8771e;
    if (strncmp(fmt, "PCM", 3) == 0) return 0x2e8b57;
    return 0x3a3a46;
}

static void render(net_status_t st)
{
    const remote_state_t *v = &s_view;

    static const char *const NET_TEXT[] = {
        [NET_CONNECTING] = "Wi-Fi...",
        [NET_WIFI_UP] = "Pi...",
        [NET_ONLINE] = "Online",
        [NET_PI_ERROR] = "Pi offline",
        [NET_NO_CONFIG] = "Not configured",
        [NET_NO_AP] = "AP not found",
    };
    static const uint32_t NET_COLOR[] = {
        [NET_CONNECTING] = C_WARN, [NET_WIFI_UP] = C_WARN, [NET_ONLINE] = C_OK,
        [NET_PI_ERROR] = C_BAD, [NET_NO_CONFIG] = C_BAD, [NET_NO_AP] = C_BAD,
    };
    char buf[64];
    snprintf(buf, sizeof(buf), "%s%s", NET_TEXT[st],
             st != NET_ONLINE && net_busy() ? "  (queued)" : "");
    lv_label_set_text(s_net, buf);
    lv_obj_set_style_bg_color(s_dot, lv_color_hex(NET_COLOR[st]), 0);

    bool streaming = strcmp(v->link, "streaming") == 0;
    if (!v->valid) {
        lv_label_set_text(s_badge_lbl, "-");
    } else if (v->format[0] && streaming) {
        lv_label_set_text(s_badge_lbl, v->format);
    } else {
        lv_label_set_text(s_badge_lbl, v->link[0] ? v->link : "no signal");
    }
    lv_obj_set_style_bg_color(s_badge, lv_color_hex(streaming ? badge_color(v->format) : 0x3a3a46), 0);
    if (streaming && v->rate[0]) {
        snprintf(buf, sizeof(buf), "%.15s  |  %d ms", v->rate, (int)v->latency_ms);
    } else if (streaming) {
        snprintf(buf, sizeof(buf), "%d ms", (int)v->latency_ms);
    } else {
        buf[0] = 0;
    }
    lv_label_set_text(s_info, buf);

    if (v->valid) {
        snprintf(buf, sizeof(buf), "%.1f", (double)v->volume_db);
    } else {
        strcpy(buf, "--");
    }
    lv_label_set_text(s_vol, buf);
    lv_obj_set_style_text_color(s_vol, lv_color_hex(v->mute ? C_BAD : C_FG), 0);
    lv_label_set_text(s_db, v->mute ? "MUTED" : "dB");
    lv_obj_set_style_text_color(s_db, lv_color_hex(v->mute ? C_BAD : C_MUT), 0);

    set_on(s_btn_mute, v->mute, C_BAD);
    set_on(s_btn_night, v->night, C_ACC);
    set_on(s_btn_mode, v->stereo, C_ACC);
    lv_label_set_text(s_lbl_mode, v->stereo ? "2.0" : "5.1");
    set_on(s_btn_upmix, v->upmix, C_ACC);
    for (int i = 0; i < NUM_CH; i++) {
        // snprintf, not lv_label_set_text_fmt: LVGL's own printf is built without
        // float support (LV_USE_FLOAT off) and would print no number at all
        char t[12];
        snprintf(t, sizeof(t), "%+.1f", (double)v->ch[i].trim_db);
        lv_label_set_text(s_ch_val[i], t);
        lv_obj_set_style_text_color(s_ch_val[i], lv_color_hex(v->ch[i].mute ? C_MUT : C_FG), 0);
        set_on(s_ch_name[i], v->ch[i].mute, C_BAD);
    }
    // Up-MixWow only acts on stereo sources in 5.1 mode
    lv_label_set_text(s_sub_upmix, !v->upmix ? "" :
                      v->stereo ? "needs 5.1" :
                      strcmp(v->upmix_state, "bypass") == 0 ? "bypass" : "");
}

static void render_battery(void)
{
    if (s_bat_mv < 0) {
        lv_label_set_text(s_bat, "");
        return;
    }
    lv_label_set_text_fmt(s_bat, "%d.%02d V", s_bat_mv / 1000, (s_bat_mv % 1000) / 10);
    lv_obj_set_style_text_color(s_bat, lv_color_hex(s_bat_mv < CONFIG_REMOTE_BAT_LOW_MV ? C_BAD : C_MUT), 0);
}

static void render_ha(const ha_view_t *v)
{
    for (int i = 0; i < v->n; i++) {
        uint32_t bg = v->btn[i].busy ? 0x3a3a46 : v->btn[i].on == 1 ? C_ACC : C_CARD;
        lv_obj_set_style_bg_color(s_ha_btn[i], lv_color_hex(bg), 0);
        bool unknown = v->btn[i].toggle && v->btn[i].on < 0 && !v->btn[i].busy;
        lv_obj_set_style_text_color(s_ha_lbl[i], lv_color_hex(unknown ? C_MUT : C_FG), 0);
    }
    for (int i = 0; i < v->ns; i++) {
        lv_label_set_text(s_ha_sens[i], v->sens[i].value[0] ? v->sens[i].value : "...");
    }
    if (s_ha_card) {
        const char *st = v->media.state;
        int on = ha_state_on(st);
        lv_label_set_text(s_ha_icon, strcmp(st, "playing") == 0 ? LV_SYMBOL_PLAY :
                                     strcmp(st, "paused") == 0  ? LV_SYMBOL_PAUSE :
                                     on == 0                    ? LV_SYMBOL_POWER : LV_SYMBOL_STOP);
        lv_label_set_text(s_ha_title, v->media.title[0] ? v->media.title :
                                      on == 0 ? "Off" : st[0] ? st : "-");
        lv_label_set_text(s_ha_artist, v->media.artist);
    }
    static const char *const TEXT[] = {
        [HA_OFF] = "", [HA_WAIT] = "HA: waiting for Wi-Fi", [HA_OK] = "",
        [HA_UNREACHABLE] = "HA not reachable", [HA_AUTH] = "HA token rejected",
    };
    lv_label_set_text(s_ha_status, TEXT[v->status]);
    lv_obj_set_style_text_color(s_ha_status, lv_color_hex(v->status == HA_WAIT ? C_MUT : C_BAD), 0);
}

static void build_ha_page(lv_obj_t *pg)
{
    ha_view_t v;
    ha_view(&v);
    int y = 4;
    if (v.has_media) {
        s_ha_card = button(pg, 4, 2, 232, 84);
        lv_obj_set_style_pad_all(s_ha_card, 8, 0);
        lv_obj_add_event_cb(s_ha_card, on_ha_media, LV_EVENT_CLICKED, NULL);
        s_ha_icon = label(s_ha_card, &lv_font_montserrat_20, C_MUT);
        lv_obj_align(s_ha_icon, LV_ALIGN_LEFT_MID, 0, 0);
        // title on up to two lines, "..." after that
        s_ha_title = label(s_ha_card, &font_kr_18, C_FG);
        lv_obj_set_size(s_ha_title, 184, 2 * font_kr_18.line_height);
        lv_label_set_long_mode(s_ha_title, LV_LABEL_LONG_DOT);
        lv_obj_align(s_ha_title, LV_ALIGN_TOP_LEFT, 28, -2);
        s_ha_artist = label(s_ha_card, &font_kr_14, C_MUT);
        lv_obj_set_width(s_ha_artist, 184);
        lv_label_set_long_mode(s_ha_artist, LV_LABEL_LONG_DOT);
        lv_obj_align(s_ha_artist, LV_ALIGN_TOP_LEFT, 28, 2 * font_kr_18.line_height + 2);
        y = 94;
    }
    if (v.ns) {
        // one column per sensor: name above, value below
        lv_obj_t *strip = lv_obj_create(pg);
        lv_obj_set_pos(strip, 4, y);
        lv_obj_set_size(strip, 232, 48);
        lv_obj_set_style_radius(strip, 12, 0);
        lv_obj_set_style_border_width(strip, 0, 0);
        lv_obj_set_style_pad_all(strip, 0, 0);
        lv_obj_set_style_bg_color(strip, lv_color_hex(C_CARD), 0);
        lv_obj_remove_flag(strip, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_remove_flag(strip, LV_OBJ_FLAG_CLICKABLE);
        int cw = 232 / v.ns;
        for (int i = 0; i < v.ns; i++) {
            lv_obj_t *n = label(strip, &font_kr_14, C_MUT);
            lv_obj_set_width(n, cw);
            lv_obj_set_style_text_align(n, LV_TEXT_ALIGN_CENTER, 0);
            lv_label_set_long_mode(n, LV_LABEL_LONG_CLIP);
            lv_label_set_text(n, v.sens[i].label);
            lv_obj_set_pos(n, i * cw, 3);
            s_ha_sens[i] = label(strip, &font_kr_18, C_FG);
            lv_obj_set_width(s_ha_sens[i], cw);
            lv_obj_set_style_text_align(s_ha_sens[i], LV_TEXT_ALIGN_CENTER, 0);
            lv_label_set_long_mode(s_ha_sens[i], LV_LABEL_LONG_CLIP);
            lv_obj_set_pos(s_ha_sens[i], i * cw, 22);
        }
        y += 54;
    }
    // button rows share what is left above the page dots (3 rows: shorter buttons)
    int rows = (v.n + 1) / 2;
    int pitch = rows ? (BOARD_LCD_H - TOP_H - 28 - y) / rows : 60;
    pitch = pitch > 60 ? 60 : pitch;
    for (int i = 0; i < v.n; i++) {
        lv_obj_t *b = button(pg, 4 + (i % 2) * 118, y + (i / 2) * pitch, 114, pitch - 4);
        lv_obj_set_style_pad_all(b, 4, 0);
        lv_obj_add_event_cb(b, on_ha, LV_EVENT_CLICKED, (void *)(intptr_t)i);
        lv_obj_t *l = label(b, &font_kr_18, C_FG);
        lv_obj_set_width(l, 106);
        lv_obj_set_style_text_align(l, LV_TEXT_ALIGN_CENTER, 0);
        lv_label_set_long_mode(l, LV_LABEL_LONG_DOT);
        lv_label_set_text(l, v.btn[i].label);
        lv_obj_center(l);
        s_ha_btn[i] = b;
        s_ha_lbl[i] = l;
    }
    s_ha_status = label(pg, &lv_font_montserrat_14, C_MUT);
    lv_obj_align(s_ha_status, LV_ALIGN_TOP_MID, 0, y + rows * pitch + 2);
    render_ha(&v);
}

static void refresh(lv_timer_t *t)
{
    static uint32_t last_ver = UINT32_MAX;
    static bool last_busy;
    net_status_t st;
    uint32_t ver = net_view(&s_view, &st);
    bool busy = net_busy();
    if (ver != last_ver || busy != last_busy) {
        last_ver = ver;
        last_busy = busy;
        render(st);
    }
    if (s_tile_ha) {
        static uint32_t last_ha = UINT32_MAX;
        ha_view_t hv;
        uint32_t hver = ha_view(&hv);
        if (hver != last_ha) {
            last_ha = hver;
            render_ha(&hv);
        }
    }
    if (s_bat_dirty) {
        s_bat_dirty = false;
        render_battery();
    }
    settings_tick();
}

void ui_set_light(int mv, int pct)
{
    s_light_mv = mv;
    s_light_pct = pct;
}

void ui_set_battery(int mv)
{
    // called from the main loop, which also runs LVGL: no locking needed
    if (mv != s_bat_mv) {
        s_bat_mv = mv;
        s_bat_dirty = true;
    }
}

void ui_init(void (*on_input)(void))
{
    s_on_input = on_input;
    lv_obj_t *scr = lv_screen_active();
    lv_obj_set_style_bg_color(scr, lv_color_hex(C_BG), 0);
    lv_obj_remove_flag(scr, LV_OBJ_FLAG_SCROLLABLE);

    // status bar
    s_dot = lv_obj_create(scr);
    lv_obj_set_size(s_dot, 10, 10);
    lv_obj_set_pos(s_dot, 8, 8);
    lv_obj_set_style_radius(s_dot, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_border_width(s_dot, 0, 0);
    s_net = label(scr, &lv_font_montserrat_14, C_MUT);
    lv_obj_set_pos(s_net, 24, 4);
    s_bat = label(scr, &lv_font_montserrat_14, C_MUT);
    lv_obj_align(s_bat, LV_ALIGN_TOP_RIGHT, -44, 4);
    // settings gear: a wider touch area than the icon itself
    lv_obj_t *gear = lv_button_create(scr);
    lv_obj_set_size(gear, 40, 26);
    lv_obj_align(gear, LV_ALIGN_TOP_RIGHT, 0, 0);
    lv_obj_set_style_bg_opa(gear, LV_OPA_TRANSP, 0);
    lv_obj_set_style_bg_opa(gear, LV_OPA_50, LV_STATE_PRESSED);
    lv_obj_set_style_bg_color(gear, lv_color_hex(0x3a3a46), LV_STATE_PRESSED);
    lv_obj_set_style_shadow_width(gear, 0, 0);
    lv_obj_add_event_cb(gear, on_settings_open, LV_EVENT_CLICKED, NULL);
    lv_obj_t *gl = label(gear, &lv_font_montserrat_20, C_MUT);
    lv_label_set_text(gl, LV_SYMBOL_SETTINGS);
    lv_obj_center(gl);

    // pages: swipe left/right
    s_tv = lv_tileview_create(scr);
    lv_obj_set_size(s_tv, BOARD_LCD_W, BOARD_LCD_H - TOP_H);
    lv_obj_set_pos(s_tv, 0, TOP_H);
    lv_obj_set_style_bg_opa(s_tv, LV_OPA_TRANSP, 0);
    lv_obj_set_scrollbar_mode(s_tv, LV_SCROLLBAR_MODE_OFF);
    s_tile_main = lv_tileview_add_tile(s_tv, 0, 0, LV_DIR_RIGHT);
    bool ha = ha_enabled();
    s_tile_ch = lv_tileview_add_tile(s_tv, 1, 0, ha ? LV_DIR_LEFT | LV_DIR_RIGHT : LV_DIR_LEFT);
    if (ha) {
        s_tile_ha = lv_tileview_add_tile(s_tv, 2, 0, LV_DIR_LEFT);
        lv_obj_remove_flag(s_tile_ha, LV_OBJ_FLAG_SCROLLABLE);
    }
    lv_obj_add_event_cb(s_tv, on_page, LV_EVENT_VALUE_CHANGED, NULL);
    // the tiles themselves do not scroll: a drag goes to the tileview (page change)
    lv_obj_remove_flag(s_tile_main, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_remove_flag(s_tile_ch, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_t *pg = s_tile_main;

    // format badge
    s_badge = lv_obj_create(pg);
    lv_obj_set_size(s_badge, 224, 40);
    lv_obj_align(s_badge, LV_ALIGN_TOP_MID, 0, 2);
    lv_obj_set_style_radius(s_badge, 20, 0);
    lv_obj_set_style_border_width(s_badge, 0, 0);
    lv_obj_remove_flag(s_badge, LV_OBJ_FLAG_SCROLLABLE);
    s_badge_lbl = label(s_badge, &lv_font_montserrat_20, 0xffffff);
    lv_obj_center(s_badge_lbl);
    s_info = label(pg, &lv_font_montserrat_14, C_MUT);
    lv_obj_align(s_info, LV_ALIGN_TOP_MID, 0, 46);

    // volume
    lv_obj_t *minus = button(pg, 6, 70, 58, 84);
    lv_obj_t *plus = button(pg, 176, 70, 58, 84);
    lv_obj_t *lm = label(minus, &lv_font_montserrat_28, C_FG);
    lv_label_set_text(lm, LV_SYMBOL_MINUS);
    lv_obj_center(lm);
    lv_obj_t *lp = label(plus, &lv_font_montserrat_28, C_FG);
    lv_label_set_text(lp, LV_SYMBOL_PLUS);
    lv_obj_center(lp);
    // the touch panel reads presses near the side edges as x = 0..5 / 238..239,
    // just outside these buttons: stretch their touch area to the screen edge
    lv_obj_set_ext_click_area(minus, 8);
    lv_obj_set_ext_click_area(plus, 8);
    lv_obj_add_event_cb(minus, on_vol, LV_EVENT_ALL, (void *)(intptr_t)-1);
    lv_obj_add_event_cb(plus, on_vol, LV_EVENT_ALL, (void *)(intptr_t)1);
    s_vol = label(pg, &lv_font_montserrat_48, C_FG);
    lv_obj_align(s_vol, LV_ALIGN_TOP_MID, 0, 80);
    s_db = label(pg, &lv_font_montserrat_14, C_MUT);
    lv_obj_align(s_db, LV_ALIGN_TOP_MID, 0, 134);

    // toggles
    s_btn_mute = toggle(pg, 4, 166, "MUTE", NULL);
    s_btn_night = toggle(pg, 122, 166, "NIGHT", NULL);
    s_btn_mode = toggle(pg, 4, 222, "5.1", &s_lbl_mode);
    s_btn_upmix = toggle(pg, 122, 222, "UP-MIX", NULL);
    lv_obj_t *l = lv_obj_get_child(s_btn_upmix, 0);
    lv_obj_align(l, LV_ALIGN_CENTER, 0, -6);
    s_sub_upmix = label(s_btn_upmix, &lv_font_montserrat_14, C_FG);
    lv_obj_align(s_sub_upmix, LV_ALIGN_CENTER, 0, 13);

    // channel page
    pg = s_tile_ch;
    lv_obj_t *hdr = label(pg, &lv_font_montserrat_14, C_MUT);
    lv_label_set_text(hdr, "CHANNEL TRIM   (tap name = mute)");
    lv_obj_set_pos(hdr, 8, 2);
    for (int i = 0; i < NUM_CH; i++) {
        int y = 24 + i * 42;
        s_ch_name[i] = button(pg, 4, y, 54, 38);
        lv_obj_add_event_cb(s_ch_name[i], on_ch_mute, LV_EVENT_CLICKED, (void *)(intptr_t)i);
        lv_obj_t *nl = label(s_ch_name[i], &lv_font_montserrat_20, C_FG);
        lv_label_set_text(nl, CH_NAMES[i]);
        lv_obj_center(nl);
        lv_obj_t *dn = button(pg, 62, y, 54, 38);
        lv_obj_t *up = button(pg, 180, y, 54, 38);
        lv_obj_set_ext_click_area(s_ch_name[i], 6);     // edge buttons: see the volume buttons
        lv_obj_set_ext_click_area(up, 6);
        lv_obj_add_event_cb(dn, on_trim, LV_EVENT_ALL, (void *)(intptr_t)(i * 2));
        lv_obj_add_event_cb(up, on_trim, LV_EVENT_ALL, (void *)(intptr_t)(i * 2 + 1));
        lv_obj_t *dl = label(dn, &lv_font_montserrat_20, C_FG);
        lv_label_set_text(dl, LV_SYMBOL_MINUS);
        lv_obj_center(dl);
        lv_obj_t *ul = label(up, &lv_font_montserrat_20, C_FG);
        lv_label_set_text(ul, LV_SYMBOL_PLUS);
        lv_obj_center(ul);
        s_ch_val[i] = label(pg, &lv_font_montserrat_20, C_FG);
        lv_obj_set_width(s_ch_val[i], 60);
        lv_obj_set_style_text_align(s_ch_val[i], LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_pos(s_ch_val[i], 118, y + 9);
    }

    if (s_tile_ha) {
        build_ha_page(s_tile_ha);
    }

    // page dots
    s_ndots = s_tile_ha ? 3 : 2;
    for (int i = 0; i < s_ndots; i++) {
        s_dots[i] = lv_obj_create(scr);
        lv_obj_set_size(s_dots[i], 6, 6);
        lv_obj_set_pos(s_dots[i], BOARD_LCD_W / 2 - 3 - (s_ndots - 1) * 6 + i * 12, BOARD_LCD_H - 9);
        lv_obj_set_style_radius(s_dots[i], LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_border_width(s_dots[i], 0, 0);
        lv_obj_remove_flag(s_dots[i], LV_OBJ_FLAG_CLICKABLE);
    }
    on_page(NULL);

    settings_build(scr);
    s_refresh_timer = lv_timer_create(refresh, 20, NULL);
    refresh(NULL);
}
