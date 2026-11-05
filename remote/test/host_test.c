// Host test of the Pi API parsing (no board needed):
//   ./test/run_host_test.sh [status.json]
// With a file argument (e.g. `curl http://PI:8080/api/status > status.json`) it also
// parses a real reply and prints what the remote would show.

#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "api_parse.h"

static remote_state_t status_of(const char *json)
{
    remote_state_t s;
    memset(&s, 0, sizeof(s));
    cJSON *root = cJSON_Parse(json);
    assert(root);
    parse_status(root, &s);
    cJSON_Delete(root);
    return s;
}

static void show(const remote_state_t *s)
{
    printf("  format='%s' rate='%s' link='%s' latency=%.1f ms\n", s->format, s->rate, s->link,
           (double)s->latency_ms);
    printf("  volume=%.1f dB mute=%d night=%d stereo=%d upmix=%d (%s) valid=%d\n",
           (double)s->volume_db, s->mute, s->night, s->stereo, s->upmix, s->upmix_state, s->valid);
    printf("  channels:");
    for (int i = 0; i < NUM_CH; i++) {
        printf(" %s %+.1f%s", CH_NAMES[i], (double)s->ch[i].trim_db, s->ch[i].mute ? "(M)" : "");
    }
    printf("\n");
}

int main(int argc, char **argv)
{
    // AC-3: the " · " (U+00B7) separator splits name and bit rate
    remote_state_t s = status_of(
        "{\"pipeline\":{\"link\":\"streaming\",\"format\":\"Dolby Digital 5.1 \xc2\xb7 640 kbps\","
        "\"latency_ms\":47.1},\"dsp\":{\"upmix_state\":\"bypass\",\"config\":{\"volume_db\":-9.5,"
        "\"mute\":false,\"night_mode\":true,\"output_mode\":\"5.1\",\"upmix\":{\"enabled\":true}}}}");
    assert(strcmp(s.format, "Dolby Digital 5.1") == 0);
    assert(strcmp(s.rate, "640 kbps") == 0);
    assert(strcmp(s.link, "streaming") == 0);
    assert(fabsf(s.volume_db + 9.5f) < 1e-4f && !s.mute && s.night && !s.stereo && s.upmix);
    assert(strcmp(s.upmix_state, "bypass") == 0 && s.valid);

    // PCM: no bit rate; stereo output; mute; upmix off
    s = status_of(
        "{\"pipeline\":{\"link\":\"streaming\",\"format\":\"PCM 2.0\",\"latency_ms\":30},"
        "\"dsp\":{\"upmix_state\":\"off\",\"config\":{\"volume_db\":-90,\"mute\":true,"
        "\"night_mode\":false,\"output_mode\":\"stereo\",\"upmix\":{\"enabled\":false}}}}");
    assert(strcmp(s.format, "PCM 2.0") == 0 && s.rate[0] == 0);
    assert(s.volume_db == -90.0f && s.mute && s.stereo && !s.upmix);

    // DTS, and a name longer than the field is cut, not overflowed
    s = status_of("{\"pipeline\":{\"format\":\"DTS 5.1 \xc2\xb7 1509 kbps\"},\"dsp\":{\"config\":{}}}");
    assert(strcmp(s.format, "DTS 5.1") == 0 && strcmp(s.rate, "1509 kbps") == 0);
    s = status_of("{\"pipeline\":{\"format\":\"0123456789012345678901234567890123456789\"},\"dsp\":{}}");
    assert(strlen(s.format) == sizeof(s.format) - 1);

    // channel trims and mutes, in the Pi's channel order; unknown names ignored
    s = status_of("{\"pipeline\":{},\"dsp\":{\"config\":{\"channels\":{"
                  "\"FC\":{\"trim_db\":2.5,\"mute\":false},\"LFE\":{\"trim_db\":-4,\"mute\":true},"
                  "\"XX\":{\"trim_db\":9}}}}}");
    assert(strcmp(CH_NAMES[2], "FC") == 0 && strcmp(CH_NAMES[3], "LFE") == 0);
    assert(s.ch[2].trim_db == 2.5f && !s.ch[2].mute);
    assert(s.ch[3].trim_db == -4.0f && s.ch[3].mute);
    assert(s.ch[0].trim_db == 0.0f && !s.ch[0].mute);

    // POST reply: {"ok": true, "config": {...}} updates only the config part
    remote_state_t p = s;
    strcpy(p.format, "DTS 5.1");
    cJSON *root = cJSON_Parse("{\"ok\":true,\"config\":{\"volume_db\":-20,\"mute\":false,"
                              "\"night_mode\":false,\"output_mode\":\"5.1\",\"upmix\":{\"enabled\":true}}}");
    parse_config(cJSON_GetObjectItem(root, "config"), &p);
    cJSON_Delete(root);
    assert(p.volume_db == -20.0f && p.upmix && !p.stereo && strcmp(p.format, "DTS 5.1") == 0);

    // missing / wrong types leave the old values and do not crash
    s = status_of("{\"pipeline\":null,\"dsp\":{\"config\":{\"volume_db\":\"x\"}}}");
    assert(s.volume_db == 0.0f);
    printf("built-in cases: ok\n");

    for (int i = 1; i < argc; i++) {
        FILE *f = fopen(argv[i], "rb");
        assert(f);
        fseek(f, 0, SEEK_END);
        long n = ftell(f);
        fseek(f, 0, SEEK_SET);
        char *buf = malloc(n + 1);
        assert(fread(buf, 1, n, f) == (size_t)n);
        buf[n] = 0;
        fclose(f);
        printf("%s (%ld bytes):\n", argv[i], n);
        s = status_of(buf);
        show(&s);
        free(buf);
    }
    return 0;
}
