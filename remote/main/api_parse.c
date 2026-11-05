// JSON replies of the Pi's web API (pi_pipeline/web.py) -> remote_state_t.
// No ESP-IDF dependencies besides cJSON, so test/host_test.c can run it on the Mac.

#include "api_parse.h"

#include <string.h>

const char *const CH_NAMES[NUM_CH] = {"FL", "FR", "FC", "LFE", "RL", "RR"};

static void copy_str(char *dst, size_t n, const cJSON *item)
{
    if (cJSON_IsString(item)) {
        strlcpy(dst, item->valuestring, n);
    }
}

// config: the "config" object of a POST reply or dsp.config of /api/status
void parse_config(const cJSON *cfg, remote_state_t *s)
{
    const cJSON *v = cJSON_GetObjectItem(cfg, "volume_db");
    if (cJSON_IsNumber(v)) {
        s->volume_db = (float)v->valuedouble;
    }
    s->mute = cJSON_IsTrue(cJSON_GetObjectItem(cfg, "mute"));
    s->night = cJSON_IsTrue(cJSON_GetObjectItem(cfg, "night_mode"));
    const cJSON *mode = cJSON_GetObjectItem(cfg, "output_mode");
    if (cJSON_IsString(mode)) {
        s->stereo = strcmp(mode->valuestring, "stereo") == 0;
    }
    s->upmix = cJSON_IsTrue(cJSON_GetObjectItem(cJSON_GetObjectItem(cfg, "upmix"), "enabled"));
    const cJSON *chs = cJSON_GetObjectItem(cfg, "channels");
    for (int i = 0; i < NUM_CH; i++) {
        const cJSON *c = cJSON_GetObjectItem(chs, CH_NAMES[i]);
        if (!cJSON_IsObject(c)) {
            continue;
        }
        const cJSON *t = cJSON_GetObjectItem(c, "trim_db");
        if (cJSON_IsNumber(t)) {
            s->ch[i].trim_db = (float)t->valuedouble;
        }
        s->ch[i].mute = cJSON_IsTrue(cJSON_GetObjectItem(c, "mute"));
    }
    s->valid = true;
}

void parse_status(const cJSON *root, remote_state_t *s)
{
    const cJSON *pl = cJSON_GetObjectItem(root, "pipeline");
    const cJSON *fmt = cJSON_GetObjectItem(pl, "format");
    if (cJSON_IsString(fmt)) {
        // "Dolby Digital 5.1 · 640 kbps" -> "Dolby Digital 5.1" + "640 kbps"
        const char *sep = strstr(fmt->valuestring, " \xc2\xb7 ");
        size_t n = sep ? (size_t)(sep - fmt->valuestring) : strlen(fmt->valuestring);
        if (n >= sizeof(s->format)) {
            n = sizeof(s->format) - 1;
        }
        memcpy(s->format, fmt->valuestring, n);
        s->format[n] = 0;
        strlcpy(s->rate, sep ? sep + 4 : "", sizeof(s->rate));
    }
    copy_str(s->link, sizeof(s->link), cJSON_GetObjectItem(pl, "link"));
    const cJSON *lat = cJSON_GetObjectItem(pl, "latency_ms");
    if (cJSON_IsNumber(lat)) {
        s->latency_ms = (float)lat->valuedouble;
    }
    const cJSON *dsp = cJSON_GetObjectItem(root, "dsp");
    copy_str(s->upmix_state, sizeof(s->upmix_state), cJSON_GetObjectItem(dsp, "upmix_state"));
    parse_config(cJSON_GetObjectItem(dsp, "config"), s);
}
