#include "ha.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "sdkconfig.h"
#include "state.h"

static const char *TAG = "ha";

#define BIT_KICK BIT0
#define MAX_BODY (32 * 1024)
#define WANT_NONE (-1)
#define WANT_TOGGLE 2       // state unknown when pressed: let HA flip it

static SemaphoreHandle_t s_lock;
static EventGroupHandle_t s_events;
static ha_button_t s_btn[HA_MAX_BUTTONS];
static int s_n;
static ha_button_t s_sens[HA_MAX_SENSORS];      // label + entity, from the configuration
static int s_ns;
static bool s_enabled;

// under s_lock
static int8_t s_on[HA_MAX_BUTTONS];         // as last read from HA
static int8_t s_want[HA_MAX_BUTTONS];       // toggles: state asked for, WANT_NONE = nothing
static bool s_run[HA_MAX_BUTTONS];          // actions: pressed, not yet sent
static bool s_sending[HA_MAX_BUTTONS];
static bool s_media_press;
// After a toggle is sent, the screen keeps showing what was asked for until HA reports
// it (or the time runs out): a blind takes ~45 s to travel and reports its position
// only every 10 s, and a half-way reading must not flip the button back.
static int8_t s_hold_on[HA_MAX_BUTTONS];
static int64_t s_hold_until[HA_MAX_BUTTONS];
static ha_entity_t s_media;
static char s_sens_val[HA_MAX_SENSORS][24];
static ha_status_t s_status = HA_OFF;
static uint32_t s_version;

static volatile bool s_visible, s_active = true;
static volatile int64_t s_next_poll;
static char s_auth[300];

static void kick(void)
{
    xEventGroupSetBits(s_events, BIT_KICK);
}

static void changed(void)
{
    s_version++;
}

static void set_status(ha_status_t st)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_status != st) {
        s_status = st;
        changed();
    }
    xSemaphoreGive(s_lock);
}

// ---------------------------------------------------------------- UI side

bool ha_enabled(void)
{
    return s_enabled;
}

void ha_press(int i)
{
    if (!s_enabled || i < 0 || i >= s_n) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_btn[i].kind == HA_TOGGLE) {
        // absolute, from what the screen shows: two quick taps end where they started
        int shown = s_want[i] == 0 || s_want[i] == 1 ? s_want[i] : s_on[i];
        if (shown < 0 && strcmp(s_btn[i].domain, "cover") == 0) {
            shown = 0;      // unknown blind: open it (a cover "toggle" would close it fully)
        }
        s_want[i] = shown == 1 ? 0 : shown == 0 ? 1 : WANT_TOGGLE;
    } else {
        s_run[i] = true;
    }
    changed();
    xSemaphoreGive(s_lock);
    ESP_LOGI(TAG, "press %s", s_btn[i].entity);
    kick();
}

void ha_media_play_pause(void)
{
    if (!s_enabled || !CONFIG_REMOTE_HA_MEDIA[0]) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_media_press = true;
    changed();
    xSemaphoreGive(s_lock);
    kick();
}

void ha_set_visible(bool visible)
{
    if (visible && !s_visible) {
        s_next_poll = 0;        // fresh states as soon as the page is shown
    }
    s_visible = visible;
    if (s_enabled) {
        kick();
    }
}

void ha_set_active(bool screen_on)
{
    if (screen_on && !s_active) {
        s_next_poll = 0;
    }
    s_active = screen_on;
    if (s_enabled) {
        kick();
    }
}

uint32_t ha_view(ha_view_t *out)
{
    memset(out, 0, sizeof(*out));
    if (!s_enabled) {
        return 0;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    out->n = s_n;
    for (int i = 0; i < s_n; i++) {
        _Static_assert(sizeof(out->btn[i].label) == sizeof(s_btn[i].label), "same label size");
        memcpy(out->btn[i].label, s_btn[i].label, sizeof(out->btn[i].label));
        out->btn[i].toggle = s_btn[i].kind == HA_TOGGLE;
        bool asked = s_want[i] == 0 || s_want[i] == 1;
        out->btn[i].on = out->btn[i].toggle ? (asked ? s_want[i] : s_on[i]) : -1;
        out->btn[i].busy = s_sending[i] || s_run[i] || s_want[i] == WANT_TOGGLE;
    }
    out->ns = s_ns;
    for (int i = 0; i < s_ns; i++) {
        memcpy(out->sens[i].label, s_sens[i].label, sizeof(out->sens[i].label));
        memcpy(out->sens[i].value, s_sens_val[i], sizeof(out->sens[i].value));
    }
    out->has_media = CONFIG_REMOTE_HA_MEDIA[0] != 0;
    out->media = s_media;
    out->status = s_status;
    uint32_t v = s_version;
    xSemaphoreGive(s_lock);
    return v;
}

static bool busy_locked(void)
{
    if (s_media_press) {
        return true;
    }
    for (int i = 0; i < s_n; i++) {
        if (s_run[i] || s_want[i] != WANT_NONE) {
            return true;
        }
    }
    return false;
}

bool ha_busy(void)
{
    if (!s_enabled) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool b = busy_locked();
    xSemaphoreGive(s_lock);
    return b;
}

// ---------------------------------------------------------------- HTTP

// One request to HA. Returns the HTTP status (0 = no reply); with `json_out` the reply
// body is parsed into it (caller frees).
static int request(const char *path, const char *body, cJSON **json_out)
{
    if (json_out) {
        *json_out = NULL;
    }
    char url[192];
    snprintf(url, sizeof(url), "%s%s", CONFIG_REMOTE_HA_URL, path);
    esp_http_client_config_t cfg = {
        .url = url,
        .method = body ? HTTP_METHOD_POST : HTTP_METHOD_GET,
        .timeout_ms = 3000,
        .disable_auto_redirect = true,
    };
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (!c) {
        return 0;
    }
    esp_http_client_set_header(c, "Authorization", s_auth);
    if (body) {
        esp_http_client_set_header(c, "Content-Type", "application/json");
    }
    int code = 0;
    char *buf = NULL;
    int blen = body ? (int)strlen(body) : 0;
    if (esp_http_client_open(c, blen) != ESP_OK ||
        (blen && esp_http_client_write(c, body, blen) != blen)) {
        goto out;
    }
    int64_t len = esp_http_client_fetch_headers(c);
    code = esp_http_client_get_status_code(c);
    if (!json_out || code != 200) {
        goto out;       // the reply body is not needed (service calls list changed states)
    }
    // HA may answer without a length (chunked): read until the end or the limit
    int cap = len > 0 && len <= MAX_BODY ? (int)len : MAX_BODY;
    buf = malloc(cap + 1);
    if (!buf) {
        goto out;
    }
    int got = 0;
    while (got < cap) {
        int r = esp_http_client_read(c, buf + got, cap - got);
        if (r <= 0) {
            break;
        }
        got += r;
    }
    buf[got] = 0;
    *json_out = cJSON_Parse(buf);
out:
    free(buf);
    esp_http_client_cleanup(c);
    return code;
}

// Maps an HTTP status onto the HA status. Returns true if the request went through.
static bool account(int code, const char *what)
{
    if (code >= 200 && code < 300) {
        set_status(HA_OK);
        return true;
    }
    if (code == 401 || code == 403) {
        ESP_LOGW(TAG, "%s: HTTP %d, check the HA token", what, code);
        set_status(HA_AUTH);
    } else if (code == 0) {
        set_status(HA_UNREACHABLE);
    } else {
        ESP_LOGW(TAG, "%s: HTTP %d", what, code);     // e.g. 400/404: unknown entity
        set_status(HA_OK);
    }
    return false;
}

static int call(const char *service, const char *body)
{
    char path[64];
    snprintf(path, sizeof(path), "/api/services/%s", service);
    int code = request(path, body, NULL);
    ESP_LOGI(TAG, "%s %s -> %d", service, body, code);
    return code;
}

static bool read_state(const char *entity, ha_entity_t *out)
{
    char path[160];
    snprintf(path, sizeof(path), "/api/states/%s", entity);
    cJSON *root;
    int code = request(path, NULL, &root);
    bool ok = account(code, entity) && root && ha_parse_state(root, out);
    cJSON_Delete(root);
    return ok;
}

// ---------------------------------------------------------------- worker

// Sends the queued presses. False if HA did not answer (presses stay queued).
static bool send_presses(void)
{
    for (int i = 0; i < s_n; i++) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        int want = s_want[i];
        bool run = s_run[i];
        if (want != WANT_NONE || run) {
            s_sending[i] = true;
            s_want[i] = WANT_NONE;
            s_run[i] = false;
            changed();
        }
        xSemaphoreGive(s_lock);
        if (want == WANT_NONE && !run) {
            continue;
        }
        char svc[48], body[320];
        ha_service_for(&s_btn[i], want, svc, sizeof(svc));
        ha_body_for(&s_btn[i], want, body, sizeof(body));
        int code = call(svc, body);
        bool sent = account(code, s_btn[i].entity);
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_sending[i] = false;
        if (sent && (want == 0 || want == 1)) {
            s_on[i] = (int8_t)want;
            s_hold_on[i] = (int8_t)want;
            bool cover = strcmp(s_btn[i].domain, "cover") == 0;
            s_hold_until[i] = esp_timer_get_time() + (cover ? 90000000LL : 10000000LL);
        } else if (code == 0) {
            // no reply: put it back unless a newer press replaced it
            if (s_btn[i].kind == HA_TOGGLE && s_want[i] == WANT_NONE) {
                s_want[i] = (int8_t)want;
            } else if (run) {
                s_run[i] = true;
            }
        }       // any other answer (token rejected, unknown entity): dropped
        changed();
        xSemaphoreGive(s_lock);
        if (code == 0) {
            return false;
        }
    }

    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool media = s_media_press;
    s_media_press = false;
    xSemaphoreGive(s_lock);
    if (media) {
        char body[160];
        snprintf(body, sizeof(body), "{\"entity_id\": \"%s\"}", CONFIG_REMOTE_HA_MEDIA);
        int code = call("media_player/media_play_pause", body);
        if (!account(code, CONFIG_REMOTE_HA_MEDIA) && code == 0) {
            xSemaphoreTake(s_lock, portMAX_DELAY);
            s_media_press = true;
            xSemaphoreGive(s_lock);
            return false;
        }
    }
    return true;
}

static void poll_states(void)
{
    for (int i = 0; i < s_n; i++) {
        if (s_btn[i].kind != HA_TOGGLE) {
            continue;
        }
        ha_entity_t e;
        char first[sizeof(s_btn[i].entity)];
        ha_first_entity(&s_btn[i], first, sizeof(first));
        bool ok = read_state(first, &e);
        if (!ok && s_status != HA_OK) {
            return;     // HA down or token wrong: no point asking for the rest
        }
        xSemaphoreTake(s_lock, portMAX_DELAY);
        int8_t on = ok ? (int8_t)ha_button_on(&s_btn[i], &e) : -1;
        if (s_hold_on[i] >= 0) {
            if (on == s_hold_on[i] || esp_timer_get_time() >= s_hold_until[i]) {
                s_hold_on[i] = -1;      // HA caught up (or gave up): show what it reports
            } else {
                on = s_on[i];           // still on its way: keep showing the request
            }
        }
        if (on != s_on[i]) {
            s_on[i] = on;
            changed();
        }
        xSemaphoreGive(s_lock);
    }
    for (int i = 0; i < s_ns; i++) {
        ha_entity_t e;
        char v[sizeof(s_sens_val[i])] = "-";
        if (read_state(s_sens[i].entity, &e)) {
            ha_sensor_text(&e, v, sizeof(v));
        } else if (s_status != HA_OK) {
            return;
        }
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (strcmp(v, s_sens_val[i]) != 0) {
            memcpy(s_sens_val[i], v, sizeof(v));
            changed();
        }
        xSemaphoreGive(s_lock);
    }
    if (CONFIG_REMOTE_HA_MEDIA[0]) {
        ha_entity_t e;
        if (!read_state(CONFIG_REMOTE_HA_MEDIA, &e)) {
            memset(&e, 0, sizeof(e));
        }
        xSemaphoreTake(s_lock, portMAX_DELAY);
        if (memcmp(&e, &s_media, sizeof(e)) != 0) {
            s_media = e;
            changed();
        }
        xSemaphoreGive(s_lock);
    }
}

static void ha_task(void *arg)
{
    for (;;) {
        xEventGroupWaitBits(s_events, BIT_KICK, pdTRUE, pdFALSE, pdMS_TO_TICKS(100));
        if (!net_wifi_up()) {
            set_status(HA_WAIT);
            continue;
        }
        if (s_status == HA_WAIT) {
            set_status(HA_UNREACHABLE);     // until the first answer
        }
        if (ha_busy()) {
            if (!send_presses()) {
                vTaskDelay(pdMS_TO_TICKS(1000));
                continue;
            }
            // HA updates states a moment after the call returns: look again shortly
            s_next_poll = esp_timer_get_time() + 400000;
            continue;
        }
        int64_t now = esp_timer_get_time();
        if (s_visible && s_active && now >= s_next_poll) {
            poll_states();
            s_next_poll = esp_timer_get_time() + CONFIG_REMOTE_HA_POLL_MS * 1000LL;
        }
    }
}

void ha_start(void)
{
    s_n = ha_parse_buttons(CONFIG_REMOTE_HA_BUTTONS, s_btn, HA_MAX_BUTTONS);
    s_ns = ha_parse_buttons(CONFIG_REMOTE_HA_SENSORS, s_sens, HA_MAX_SENSORS);
    if (!CONFIG_REMOTE_HA_URL[0] || !CONFIG_REMOTE_HA_TOKEN[0] ||
        (s_n == 0 && s_ns == 0 && !CONFIG_REMOTE_HA_MEDIA[0])) {
        if (CONFIG_REMOTE_HA_URL[0]) {
            ESP_LOGW(TAG, "HA address set but no token, buttons, sensors or media player: HA page off");
        }
        return;
    }
    s_lock = xSemaphoreCreateMutex();
    s_events = xEventGroupCreate();
    for (int i = 0; i < HA_MAX_BUTTONS; i++) {
        s_on[i] = -1;
        s_want[i] = WANT_NONE;
        s_hold_on[i] = -1;
    }
    snprintf(s_auth, sizeof(s_auth), "Bearer %s", CONFIG_REMOTE_HA_TOKEN);
    s_status = HA_WAIT;
    s_enabled = true;
    ESP_LOGI(TAG, "%d buttons, %d sensors%s", s_n, s_ns, CONFIG_REMOTE_HA_MEDIA[0] ? " + now playing" : "");
    xTaskCreatePinnedToCore(ha_task, "ha", 6144, NULL, 4, NULL, 0);
}
