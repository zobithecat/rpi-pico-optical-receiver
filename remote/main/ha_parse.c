#include "ha_parse.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *const TOGGLE_DOMAINS[] = {
    "light", "switch", "fan", "input_boolean", "media_player", "cover",
};

void utf8_fix_end(char *s)
{
    size_t n = strlen(s);
    size_t i = n;
    while (i > 0 && ((unsigned char)s[i - 1] & 0xC0) == 0x80) {
        i--;        // back over continuation bytes to the lead byte
    }
    if (i == 0) {
        s[0] = n && ((unsigned char)s[0] & 0x80) ? 0 : s[0];
        return;
    }
    unsigned char lead = (unsigned char)s[i - 1];
    size_t need = lead < 0x80 ? 1 : (lead & 0xE0) == 0xC0 ? 2 : (lead & 0xF0) == 0xE0 ? 3 :
                  (lead & 0xF8) == 0xF0 ? 4 : 0;
    if (lead >= 0x80 && n - (i - 1) != need) {
        s[i - 1] = 0;       // incomplete (or a stray continuation byte): drop it
    }
}

static void trim_copy(char *dst, size_t len, const char *src, size_t n)
{
    while (n && isspace((unsigned char)*src)) {
        src++;
        n--;
    }
    while (n && isspace((unsigned char)src[n - 1])) {
        n--;
    }
    if (n >= len) {
        n = len - 1;
    }
    memcpy(dst, src, n);
    dst[n] = 0;
    utf8_fix_end(dst);
}

static bool parse_one(const char *s, size_t n, ha_button_t *b)
{
    memset(b, 0, sizeof(*b));
    b->closed_pos = -1;
    const char *eq = memchr(s, '=', n);
    const char *ent = eq ? eq + 1 : s;
    trim_copy(b->entity, sizeof(b->entity), ent, n - (size_t)(ent - s));
    char *at = strchr(b->entity, '@');
    if (at) {
        *at = 0;
        int pos = atoi(at + 1);
        b->closed_pos = (int8_t)(pos < 0 ? 0 : pos > 99 ? 99 : pos);
        trim_copy(b->entity, sizeof(b->entity), b->entity, strlen(b->entity));
    }
    const char *dot = strchr(b->entity, '.');
    if (!dot || dot == b->entity || !dot[1]) {
        return false;
    }
    size_t dl = (size_t)(dot - b->entity);
    if (dl >= sizeof(b->domain)) {
        return false;
    }
    memcpy(b->domain, b->entity, dl);
    b->domain[dl] = 0;

    if (eq) {
        trim_copy(b->label, sizeof(b->label), s, (size_t)(eq - s));
    }
    if (!b->label[0]) {
        // "media_player.living_room_tv" -> "LIVING ROOM TV" (cut to the field)
        char first[sizeof(b->entity)];
        ha_first_entity(b, first, sizeof(first));
        snprintf(b->label, sizeof(b->label), "%.*s", (int)sizeof(b->label) - 1, first + dl + 1);
        for (char *c = b->label; *c; c++) {
            *c = *c == '_' ? ' ' : (char)toupper((unsigned char)*c);
        }
    }
    b->kind = HA_ACTION;
    for (size_t i = 0; i < sizeof(TOGGLE_DOMAINS) / sizeof(TOGGLE_DOMAINS[0]); i++) {
        if (strcmp(b->domain, TOGGLE_DOMAINS[i]) == 0) {
            b->kind = HA_TOGGLE;
        }
    }
    if (strcmp(b->domain, "cover") != 0) {
        b->closed_pos = -1;
    }
    return true;
}

int ha_parse_buttons(const char *spec, ha_button_t *out, int max)
{
    int n = 0;
    const char *s = spec ? spec : "";
    while (*s && n < max) {
        const char *end = strchr(s, ',');
        size_t len = end ? (size_t)(end - s) : strlen(s);
        if (parse_one(s, len, &out[n])) {
            n++;
        }
        if (!end) {
            break;
        }
        s = end + 1;
    }
    return n;
}

void ha_first_entity(const ha_button_t *b, char *out, size_t len)
{
    snprintf(out, len, "%.*s", (int)strcspn(b->entity, "+"), b->entity);
}

static void copy_str(char *dst, size_t len, const cJSON *item)
{
    dst[0] = 0;
    if (cJSON_IsString(item) && item->valuestring) {
        snprintf(dst, len, "%s", item->valuestring);
        utf8_fix_end(dst);
    }
}

bool ha_parse_state(const cJSON *root, ha_entity_t *out)
{
    memset(out, 0, sizeof(*out));
    out->position = -1;
    const cJSON *st = cJSON_GetObjectItem(root, "state");
    if (!cJSON_IsString(st)) {
        return false;
    }
    copy_str(out->state, sizeof(out->state), st);
    const cJSON *attr = cJSON_GetObjectItem(root, "attributes");
    if (cJSON_IsObject(attr)) {
        copy_str(out->title, sizeof(out->title), cJSON_GetObjectItem(attr, "media_title"));
        copy_str(out->artist, sizeof(out->artist), cJSON_GetObjectItem(attr, "media_artist"));
        if (!out->artist[0]) {      // e.g. a TV app: show the app or source instead
            copy_str(out->artist, sizeof(out->artist), cJSON_GetObjectItem(attr, "app_name"));
        }
        if (!out->artist[0]) {
            copy_str(out->artist, sizeof(out->artist), cJSON_GetObjectItem(attr, "source"));
        }
        copy_str(out->unit, sizeof(out->unit), cJSON_GetObjectItem(attr, "unit_of_measurement"));
        const cJSON *pos = cJSON_GetObjectItem(attr, "current_position");
        if (cJSON_IsNumber(pos)) {
            double p = pos->valuedouble;
            out->position = (int16_t)(p < 0 ? 0 : p > 100 ? 100 : p + 0.5);
        }
    }
    return true;
}

int ha_state_on(const char *state)
{
    if (!state[0] || strcmp(state, "unavailable") == 0 || strcmp(state, "unknown") == 0) {
        return -1;
    }
    if (strcmp(state, "off") == 0 || strcmp(state, "standby") == 0) {
        return 0;
    }
    return 1;
}

void ha_sensor_text(const ha_entity_t *e, char *out, size_t len)
{
    if (ha_state_on(e->state) < 0) {
        snprintf(out, len, "-");
        return;
    }
    snprintf(out, len, "%s%s", e->state, e->unit);
    utf8_fix_end(out);
}

int ha_button_on(const ha_button_t *b, const ha_entity_t *e)
{
    if (strcmp(b->domain, "cover") != 0) {
        return ha_state_on(e->state);
    }
    if (e->position >= 0) {
        int closed = b->closed_pos >= 0 ? b->closed_pos : 0;
        return 2 * e->position > closed + 100;      // nearer open (100) than closed
    }
    if (strcmp(e->state, "open") == 0 || strcmp(e->state, "opening") == 0) {
        return 1;
    }
    if (strcmp(e->state, "closed") == 0 || strcmp(e->state, "closing") == 0) {
        return 0;
    }
    return -1;
}

void ha_service_for(const ha_button_t *b, int want, char *out, size_t len)
{
    const char *svc;
    if (strcmp(b->domain, "cover") == 0) {
        svc = (want == 0 || want == 1) && b->closed_pos >= 0 ? "set_cover_position" :
              want == 1 ? "open_cover" : want == 0 ? "close_cover" : "toggle";
    } else if (b->kind == HA_TOGGLE) {
        svc = want == 1 ? "turn_on" : want == 0 ? "turn_off" : "toggle";
    } else if (strcmp(b->domain, "button") == 0 || strcmp(b->domain, "input_button") == 0) {
        svc = "press";
    } else if (strcmp(b->domain, "automation") == 0) {
        svc = "trigger";
    } else if (strcmp(b->domain, "scene") == 0 || strcmp(b->domain, "script") == 0) {
        svc = "turn_on";
    } else {
        snprintf(out, len, "homeassistant/toggle");     // any other domain
        return;
    }
    snprintf(out, len, "%s/%s", b->domain, svc);
}

void ha_body_for(const ha_button_t *b, int want, char *out, size_t len)
{
    // {"entity_id": ["cover.a", "cover.b"], "position": 33}
    int n = snprintf(out, len, "{\"entity_id\": [");
    const char *s = b->entity;
    while (*s && n > 0 && (size_t)n < len) {
        size_t l = strcspn(s, "+");
        n += snprintf(out + n, len - n, "%s\"%.*s\"", s == b->entity ? "" : ", ", (int)l, s);
        s += l;
        s += *s == '+';
    }
    if ((size_t)n < len && strcmp(b->domain, "cover") == 0 && b->closed_pos >= 0 &&
        (want == 0 || want == 1)) {
        n += snprintf(out + n, len - n, "], \"position\": %d}", want ? 100 : b->closed_pos);
    } else if ((size_t)n < len) {
        snprintf(out + n, len - n, "]}");
    }
}
