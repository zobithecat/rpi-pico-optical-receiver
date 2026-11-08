// Wi-Fi (fast reconnect to the saved AP), the Pi's HTTP API, and the queue of user actions
// that waits for the connection.

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#include "cJSON.h"
#include "esp_event.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"
#include "sdkconfig.h"
#include "api_parse.h"
#include "state.h"

static const char *TAG = "net";

#define NVS_NS "remote"
#define MAX_BODY (64 * 1024)
#define BIT_KICK BIT0

typedef struct {
    float vol;      // accumulated volume change, dB
    int8_t mute;    // -1 = no change, else wanted value
    int8_t night;
    int8_t stereo;
    int8_t upmix;
    float ch_trim[NUM_CH];      // accumulated trim change per channel, dB
    int8_t ch_mute[NUM_CH];
} actions_t;

static const actions_t NO_ACTIONS = {
    .vol = 0.0f, .mute = -1, .night = -1, .stereo = -1, .upmix = -1,
    .ch_trim = {0}, .ch_mute = {-1, -1, -1, -1, -1, -1},
};
_Static_assert(NUM_CH == 6, "NO_ACTIONS.ch_mute has 6 entries");

typedef struct {
    uint8_t bssid[6];
    uint8_t channel;
} saved_ap_t;

static SemaphoreHandle_t s_lock;
static EventGroupHandle_t s_events;
static remote_state_t s_server;          // as last reported by the Pi (or the cache)
static actions_t s_pending, s_inflight;  // queued / being sent
static net_status_t s_status = NET_CONNECTING;
static uint32_t s_version;
static volatile bool s_active = true;

static volatile bool s_link_up;
static volatile bool s_fast;             // trying the saved channel/BSSID
static volatile bool s_scan_diag;        // AP not found: list what is visible (once)
static bool s_scan_done;
static saved_ap_t s_ap;
static bool s_have_ap;
static esp_netif_t *s_netif;
static char s_base_url[96];

static bool has_actions(const actions_t *a)
{
    if (a->vol != 0.0f || a->mute >= 0 || a->night >= 0 || a->stereo >= 0 || a->upmix >= 0) {
        return true;
    }
    for (int i = 0; i < NUM_CH; i++) {
        if (a->ch_trim[i] != 0.0f || a->ch_mute[i] >= 0) {
            return true;
        }
    }
    return false;
}

static void kick(void)
{
    xEventGroupSetBits(s_events, BIT_KICK);
}

static void set_status(net_status_t st)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_status != st) {
        s_status = st;
        s_version++;
    }
    xSemaphoreGive(s_lock);
}

// ---------------------------------------------------------------- user actions

void net_volume_delta(float db)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_pending.vol += db;
    s_version++;
    xSemaphoreGive(s_lock);
    kick();
}

static void set_flag(int8_t *field, bool on)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    *field = on ? 1 : 0;
    s_version++;
    xSemaphoreGive(s_lock);
    kick();
}

void net_set_mute(bool on) { set_flag(&s_pending.mute, on); }
void net_set_night(bool on) { set_flag(&s_pending.night, on); }
void net_set_stereo(bool on) { set_flag(&s_pending.stereo, on); }
void net_set_upmix(bool on) { set_flag(&s_pending.upmix, on); }

void net_channel_delta(int ch, float db)
{
    if (ch < 0 || ch >= NUM_CH) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_pending.ch_trim[ch] += db;
    float queued = s_pending.ch_trim[ch];
    s_version++;
    xSemaphoreGive(s_lock);
    ESP_LOGI(TAG, "trim %s %+.1f dB (queued %+.1f)", CH_NAMES[ch], (double)db, (double)queued);
    kick();
}

void net_set_channel_mute(int ch, bool on)
{
    if (ch >= 0 && ch < NUM_CH) {
        ESP_LOGI(TAG, "mute %s %s", CH_NAMES[ch], on ? "on" : "off");
        set_flag(&s_pending.ch_mute[ch], on);
    }
}

static void apply_flag(bool *dst, int8_t pending, int8_t inflight)
{
    if (pending >= 0) {
        *dst = pending;
    } else if (inflight >= 0) {
        *dst = inflight;
    }
}

uint32_t net_view(remote_state_t *out, net_status_t *status)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    *out = s_server;
    float v = s_server.volume_db + s_pending.vol + s_inflight.vol;
    out->volume_db = fminf(0.0f, fmaxf(-90.0f, v));
    apply_flag(&out->mute, s_pending.mute, s_inflight.mute);
    apply_flag(&out->night, s_pending.night, s_inflight.night);
    apply_flag(&out->stereo, s_pending.stereo, s_inflight.stereo);
    apply_flag(&out->upmix, s_pending.upmix, s_inflight.upmix);
    for (int i = 0; i < NUM_CH; i++) {
        float t = s_server.ch[i].trim_db + s_pending.ch_trim[i] + s_inflight.ch_trim[i];
        out->ch[i].trim_db = fminf(TRIM_MAX_DB, fmaxf(TRIM_MIN_DB, t));
        apply_flag(&out->ch[i].mute, s_pending.ch_mute[i], s_inflight.ch_mute[i]);
    }
    *status = s_status;
    uint32_t ver = s_version;
    xSemaphoreGive(s_lock);
    return ver;
}

void net_set_active(bool active)
{
    s_active = active;
    if (active) {
        kick();
    }
}

bool net_busy(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool busy = has_actions(&s_pending) || has_actions(&s_inflight);
    xSemaphoreGive(s_lock);
    return busy;
}

bool net_wifi_up(void)
{
    return s_link_up;
}

// ---------------------------------------------------------------- NVS cache

bool state_load(remote_state_t *out)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        return false;
    }
    size_t len = sizeof(*out);
    bool ok = nvs_get_blob(h, "state", out, &len) == ESP_OK && len == sizeof(*out);
    nvs_close(h);
    return ok;
}

void state_save(const remote_state_t *s)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
        return;
    }
    remote_state_t old;
    size_t len = sizeof(old);
    // skip identical writes: the flash sees one write per change, not per power-off
    if (nvs_get_blob(h, "state", &old, &len) != ESP_OK || len != sizeof(old) ||
        memcmp(&old, s, sizeof(old)) != 0) {
        nvs_set_blob(h, "state", s, sizeof(*s));
        nvs_commit(h);
    }
    nvs_close(h);
}

static void ap_load(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        return;
    }
    size_t len = sizeof(s_ap);
    s_have_ap = nvs_get_blob(h, "ap", &s_ap, &len) == ESP_OK && len == sizeof(s_ap) &&
                s_ap.channel >= 1 && s_ap.channel <= 14;
    nvs_close(h);
}

static void ap_save(void)
{
    wifi_ap_record_t info;
    if (esp_wifi_sta_get_ap_info(&info) != ESP_OK) {
        return;
    }
    saved_ap_t ap = {.channel = info.primary};
    memcpy(ap.bssid, info.bssid, sizeof(ap.bssid));
    if (s_have_ap && memcmp(&ap, &s_ap, sizeof(ap)) == 0) {
        return;
    }
    s_ap = ap;
    s_have_ap = true;
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_blob(h, "ap", &s_ap, sizeof(s_ap));
        nvs_commit(h);
        nvs_close(h);
    }
    ESP_LOGI(TAG, "saved AP " MACSTR " ch %u", MAC2STR(s_ap.bssid), s_ap.channel);
}

void net_forget(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
        nvs_erase_all(h);
        nvs_commit(h);
        nvs_close(h);
    }
    s_have_ap = false;
    ESP_LOGW(TAG, "saved AP and cached state erased");
}

void net_info(net_info_t *out)
{
    memset(out, 0, sizeof(*out));
    wifi_ap_record_t ap;
    if (s_netif && s_link_up && esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        strlcpy(out->ssid, (const char *)ap.ssid, sizeof(out->ssid));
        out->rssi = ap.rssi;
        out->channel = ap.primary;
    }
    esp_netif_ip_info_t ip;
    if (s_netif && s_link_up && esp_netif_get_ip_info(s_netif, &ip) == ESP_OK && ip.ip.addr) {
        snprintf(out->ip, sizeof(out->ip), IPSTR, IP2STR(&ip.ip));
    }
}

// ---------------------------------------------------------------- Wi-Fi

static void wifi_connect(bool fast)
{
    wifi_config_t wc = {0};
    strlcpy((char *)wc.sta.ssid, CONFIG_REMOTE_WIFI_SSID, sizeof(wc.sta.ssid));
    strlcpy((char *)wc.sta.password, CONFIG_REMOTE_WIFI_PASSWORD, sizeof(wc.sta.password));
    s_fast = fast && s_have_ap;
    if (s_fast) {
        // no scan: straight to the AP that worked last time
        wc.sta.channel = s_ap.channel;
        wc.sta.bssid_set = true;
        memcpy(wc.sta.bssid, s_ap.bssid, sizeof(wc.sta.bssid));
        wc.sta.scan_method = WIFI_FAST_SCAN;
    } else {
        wc.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
        wc.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    }
    esp_wifi_set_config(WIFI_IF_STA, &wc);
    esp_wifi_connect();
}

static volatile int64_t s_connect_started_us;
static volatile int64_t s_retry_at_us;

static void on_wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        s_connect_started_us = esp_timer_get_time();
        wifi_connect(true);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_CONNECTED) {
        ap_save();
        if (CONFIG_REMOTE_STATIC_IP[0]) {      // static address: usable right away, no DHCP
            s_link_up = true;
            set_status(NET_WIFI_UP);
            kick();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = data;
        ESP_LOGW(TAG, "disconnected, reason %d%s", d->reason, s_fast ? " (fast connect)" : "");
        s_link_up = false;
        bool no_ap = d->reason == WIFI_REASON_NO_AP_FOUND && !s_fast;
        set_status(no_ap ? NET_NO_AP : NET_CONNECTING);
        if (no_ap && !s_scan_done) {
            s_scan_diag = true;
        }
        // a failed fast attempt goes straight to a full scan; otherwise wait a little
        s_retry_at_us = esp_timer_get_time() + (s_fast ? 0 : 1000000);
        s_fast = false;
        kick();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = data;
        ESP_LOGI(TAG, "got IP " IPSTR " after %lld ms", IP2STR(&e->ip_info.ip),
                 (esp_timer_get_time() - s_connect_started_us) / 1000);
        s_link_up = true;
        set_status(NET_WIFI_UP);
        kick();
    }
}

static void wifi_init(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    s_netif = esp_netif_create_default_wifi_sta();

    if (CONFIG_REMOTE_STATIC_IP[0]) {
        esp_netif_ip_info_t ip = {0};
        if (esp_netif_str_to_ip4(CONFIG_REMOTE_STATIC_IP, &ip.ip) != ESP_OK ||
            esp_netif_str_to_ip4(CONFIG_REMOTE_STATIC_NETMASK, &ip.netmask) != ESP_OK) {
            ESP_LOGE(TAG, "bad static IP or netmask in the configuration, using DHCP");
        } else {
            if (CONFIG_REMOTE_STATIC_GATEWAY[0]) {
                esp_netif_str_to_ip4(CONFIG_REMOTE_STATIC_GATEWAY, &ip.gw);
            }
            esp_netif_dhcpc_stop(s_netif);
            esp_netif_set_ip_info(s_netif, &ip);
            if (ip.gw.addr) {      // lets a host name work for the Pi address
                esp_netif_dns_info_t dns = {.ip.type = ESP_IPADDR_TYPE_V4};
                dns.ip.u_addr.ip4 = ip.gw;
                esp_netif_set_dns_info(s_netif, ESP_NETIF_DNS_MAIN, &dns);
            }
        }
    }

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi_event, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());
    esp_wifi_set_ps(WIFI_PS_NONE);      // lowest latency; the remote is only on for a minute
}

// ---------------------------------------------------------------- HTTP + JSON

// Returns the parsed JSON response, or NULL; *code is the HTTP status (0 = no reply).
static cJSON *http_json(const char *path, const char *body, int *code_out)
{
    *code_out = 0;
    char url[160];
    snprintf(url, sizeof(url), "%s%s", s_base_url, path);
    esp_http_client_config_t cfg = {
        .url = url,
        .method = body ? HTTP_METHOD_POST : HTTP_METHOD_GET,
        .timeout_ms = 2000,
        .disable_auto_redirect = true,
    };
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (!c) {
        return NULL;
    }
    cJSON *json = NULL;
    char *buf = NULL;
    int blen = body ? (int)strlen(body) : 0;
    if (body) {
        esp_http_client_set_header(c, "Content-Type", "application/json");
    }
    if (esp_http_client_open(c, blen) != ESP_OK) {
        goto out;
    }
    if (blen && esp_http_client_write(c, body, blen) != blen) {
        goto out;
    }
    int64_t len = esp_http_client_fetch_headers(c);
    int code = esp_http_client_get_status_code(c);
    *code_out = code;
    if (len <= 0 || len > MAX_BODY) {
        ESP_LOGW(TAG, "%s: HTTP %d, length %lld", path, code, len);
        goto out;
    }
    buf = malloc(len + 1);
    if (!buf) {
        goto out;
    }
    int got = 0;
    while (got < len) {
        int r = esp_http_client_read(c, buf + got, len - got);
        if (r <= 0) {
            break;
        }
        got += r;
    }
    buf[got] = 0;
    if (got != len) {
        goto out;
    }
    if (code != 200) {
        ESP_LOGW(TAG, "%s: HTTP %d %s", path, code, buf);
        goto out;
    }
    json = cJSON_Parse(buf);
out:
    free(buf);
    esp_http_client_cleanup(c);
    return json;
}

static bool poll_status(void)
{
    int code;
    cJSON *root = http_json("/api/status", NULL, &code);
    if (!root) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    remote_state_t s = s_server;
    parse_status(root, &s);
    if (memcmp(&s, &s_server, sizeof(s)) != 0) {
        s_server = s;
        s_version++;
    }
    xSemaphoreGive(s_lock);
    cJSON_Delete(root);
    return true;
}

// One POST; on success the reply's config becomes the server state and `done` is cleared
// from the in-flight set.
static bool post(const char *path, const char *body, void (*done)(actions_t *, int), int arg)
{
    int code;
    cJSON *root = http_json(path, body, &code);
    if (!root && code >= 400 && code < 500) {
        // the Pi rejected it (e.g. an older pipeline without this endpoint): drop the
        // action instead of resending it forever
        ESP_LOGW(TAG, "%s %s rejected (HTTP %d), dropped", path, body, code);
        xSemaphoreTake(s_lock, portMAX_DELAY);
        done(&s_inflight, arg);
        s_version++;
        xSemaphoreGive(s_lock);
        return true;
    }
    if (!root) {
        return false;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    const cJSON *cfg = cJSON_GetObjectItem(root, "config");
    if (cJSON_IsObject(cfg)) {
        parse_config(cfg, &s_server);
    }
    done(&s_inflight, arg);
    s_version++;
    xSemaphoreGive(s_lock);
    cJSON_Delete(root);
    return true;
}

static void done_vol(actions_t *a, int i) { a->vol = 0.0f; }
static void done_mute(actions_t *a, int i) { a->mute = -1; }
static void done_night(actions_t *a, int i) { a->night = -1; }
static void done_stereo(actions_t *a, int i) { a->stereo = -1; }
static void done_upmix(actions_t *a, int i) { a->upmix = -1; }
static void done_channel(actions_t *a, int i)
{
    a->ch_trim[i] = 0.0f;
    a->ch_mute[i] = -1;
}

static bool send_actions(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_inflight = s_pending;
    s_pending = NO_ACTIONS;
    actions_t a = s_inflight;
    xSemaphoreGive(s_lock);

    char body[96];
    bool ok = true;
    if (ok && a.vol != 0.0f) {
        snprintf(body, sizeof(body), "{\"delta\": %.2f}", (double)a.vol);
        ok = post("/api/volume", body, done_vol, 0);
    }
    // absolute values, not "toggle": the result is what the screen showed when tapped,
    // even if the cached state was stale or a tap was repeated before the reply
    if (ok && a.mute >= 0) {
        ok = post("/api/mute", a.mute ? "{\"mute\": true}" : "{\"mute\": false}", done_mute, 0);
    }
    if (ok && a.night >= 0) {
        ok = post("/api/night", a.night ? "{\"on\": true}" : "{\"on\": false}", done_night, 0);
    }
    if (ok && a.stereo >= 0) {
        ok = post("/api/config",
                  a.stereo ? "{\"output_mode\": \"stereo\"}" : "{\"output_mode\": \"5.1\"}",
                  done_stereo, 0);
    }
    if (ok && a.upmix >= 0) {
        ok = post("/api/upmix", a.upmix ? "{\"enabled\": true}" : "{\"enabled\": false}",
                  done_upmix, 0);
    }
    // per channel: trim change and mute in one request
    for (int i = 0; ok && i < NUM_CH; i++) {
        if (a.ch_trim[i] == 0.0f && a.ch_mute[i] < 0) {
            continue;
        }
        int n = snprintf(body, sizeof(body), "{\"channel\": \"%s\"", CH_NAMES[i]);
        if (a.ch_trim[i] != 0.0f) {
            n += snprintf(body + n, sizeof(body) - n, ", \"delta\": %.2f", (double)a.ch_trim[i]);
        }
        if (a.ch_mute[i] >= 0) {
            n += snprintf(body + n, sizeof(body) - n, ", \"mute\": %s", a.ch_mute[i] ? "true" : "false");
        }
        snprintf(body + n, sizeof(body) - n, "}");
        ok = post("/api/channel", body, done_channel, i);
        ESP_LOGI(TAG, "POST /api/channel %s -> %s", body, ok ? "ok" : "failed");
    }

    // whatever is left in flight goes back in front of newer actions
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_pending.vol += s_inflight.vol;
    if (s_pending.mute < 0) s_pending.mute = s_inflight.mute;
    if (s_pending.night < 0) s_pending.night = s_inflight.night;
    if (s_pending.stereo < 0) s_pending.stereo = s_inflight.stereo;
    if (s_pending.upmix < 0) s_pending.upmix = s_inflight.upmix;
    for (int i = 0; i < NUM_CH; i++) {
        s_pending.ch_trim[i] += s_inflight.ch_trim[i];
        if (s_pending.ch_mute[i] < 0) s_pending.ch_mute[i] = s_inflight.ch_mute[i];
    }
    s_inflight = NO_ACTIONS;
    xSemaphoreGive(s_lock);
    return ok;
}

// Logs the 2.4 GHz networks the board can see, once, when the configured SSID is not
// found: the usual causes are a 5 GHz-only network, a typo or upper/lower case.
static void scan_diag(void)
{
    s_scan_done = true;
    wifi_scan_config_t sc = {.show_hidden = false};
    if (esp_wifi_scan_start(&sc, true) != ESP_OK) {
        return;
    }
    uint16_t n = 20;
    wifi_ap_record_t *aps = calloc(n, sizeof(*aps));
    if (!aps) {
        esp_wifi_clear_ap_list();
        return;
    }
    esp_wifi_scan_get_ap_records(&n, aps);
    ESP_LOGW(TAG, "SSID \"%s\" not found; %u networks visible on 2.4 GHz:", CONFIG_REMOTE_WIFI_SSID, n);
    for (int i = 0; i < n; i++) {
        const char *ssid = (const char *)aps[i].ssid;
        const char *note = strcmp(ssid, CONFIG_REMOTE_WIFI_SSID) == 0       ? "  <- configured"
                           : strcasecmp(ssid, CONFIG_REMOTE_WIFI_SSID) == 0 ? "  <- differs only in case"
                                                                            : "";
        ESP_LOGW(TAG, "  ch %2u  %4d dBm  auth %d  \"%s\"%s", aps[i].primary, aps[i].rssi,
                 aps[i].authmode, ssid, note);
    }
    free(aps);
}

// ---------------------------------------------------------------- worker

static void net_task(void *arg)
{
    wifi_init();
    int64_t next_poll = 0;
    for (;;) {
        xEventGroupWaitBits(s_events, BIT_KICK, pdTRUE, pdFALSE, pdMS_TO_TICKS(100));
        int64_t now = esp_timer_get_time();

        if (!s_link_up) {
            if (s_scan_diag) {
                s_scan_diag = false;
                scan_diag();
            }
            if (s_fast && now - s_connect_started_us > CONFIG_REMOTE_FAST_CONNECT_TIMEOUT_MS * 1000LL) {
                ESP_LOGW(TAG, "fast connect timed out, scanning");
                s_retry_at_us = now + 200000;  // the DISCONNECTED event normally moves this to now
                esp_wifi_disconnect();
                s_fast = false;
            } else if (s_retry_at_us && now >= s_retry_at_us) {
                s_retry_at_us = 0;
                wifi_connect(false);
            }
            continue;
        }

        bool ok = true;
        if (net_busy()) {
            ok = send_actions();
            next_poll = 0;      // refresh format/upmix state right after a change
        } else if (s_active && now >= next_poll) {
            ok = poll_status();
            next_poll = now + CONFIG_REMOTE_POLL_MS * 1000LL;
        } else {
            continue;
        }
        set_status(ok ? NET_ONLINE : NET_PI_ERROR);
        if (!ok) {
            vTaskDelay(pdMS_TO_TICKS(500));
            next_poll = 0;
        }
    }
}

void net_start(const remote_state_t *cached)
{
    s_lock = xSemaphoreCreateMutex();
    s_events = xEventGroupCreate();
    s_pending = s_inflight = NO_ACTIONS;
    if (cached) {
        s_server = *cached;
    }
    if (!CONFIG_REMOTE_WIFI_SSID[0] || !CONFIG_REMOTE_PI_HOST[0]) {
        ESP_LOGE(TAG, "Wi-Fi SSID or Pi address not configured (sdkconfig.secrets)");
        s_status = NET_NO_CONFIG;
        return;
    }
    snprintf(s_base_url, sizeof(s_base_url), "http://%s:%d", CONFIG_REMOTE_PI_HOST,
             CONFIG_REMOTE_PI_PORT);
    ap_load();
    xTaskCreatePinnedToCore(net_task, "net", 6144, NULL, 5, NULL, 0);
}
