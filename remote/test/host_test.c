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
#include "ha_parse.h"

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

    // Home Assistant: button list from the configuration string
    ha_button_t b[HA_MAX_BUTTONS];
    int nb = ha_parse_buttons(" Movie=scene.movie , light.living_room_lamp,TV=media_player.tv,"
                              "bad entry,=,Go=script.goodnight,Bell=button.door,A=automation.x,"
                              "Seventh=switch.x", b, HA_MAX_BUTTONS);
    assert(nb == 6);
    assert(strcmp(b[0].label, "Movie") == 0 && strcmp(b[0].entity, "scene.movie") == 0);
    assert(strcmp(b[0].domain, "scene") == 0 && b[0].kind == HA_ACTION);
    assert(strcmp(b[1].label, "LIVING ROOM LAMP") == 0 && b[1].kind == HA_TOGGLE);
    assert(strcmp(b[2].label, "TV") == 0 && b[2].kind == HA_TOGGLE);
    assert(strcmp(b[3].entity, "script.goodnight") == 0);
    // Korean labels: kept whole, or cut before a character, never inside one
    nb = ha_parse_buttons("\xea\xb1\xb0\xec\x8b\xa4=switch.a,"                   // 거실
                          "\xea\xb0\x80\xea\xb0\x80\xea\xb0\x80\xea\xb0\x80\xea\xb0\x80"
                          "\xea\xb0\x80\xea\xb0\x80\xea\xb0\x80=scene.b", b, HA_MAX_BUTTONS);   // 가 x 8
    assert(nb == 2 && strcmp(b[0].label, "\xea\xb1\xb0\xec\x8b\xa4") == 0);
    assert(strlen(b[1].label) == 21);       // 7 of 8 syllables fit in 23 bytes
    char u[8];
    strcpy(u, "ab\xea\xb0");                // cut inside 가
    utf8_fix_end(u);
    assert(strcmp(u, "ab") == 0);
    strcpy(u, "a\xea\xb0\x80");            // complete
    utf8_fix_end(u);
    assert(strcmp(u, "a\xea\xb0\x80") == 0);
    assert(ha_parse_buttons("", b, HA_MAX_BUTTONS) == 0 && ha_parse_buttons(NULL, b, 6) == 0);

    char svc[48];
    ha_parse_buttons("scene.a,script.b,button.c,automation.d,light.e,climate.f", b, HA_MAX_BUTTONS);
    const char *want_svc[] = {"scene/turn_on", "script/turn_on", "button/press",
                              "automation/trigger", "light/turn_off", "homeassistant/toggle"};
    for (int i = 0; i < 6; i++) {
        ha_service_for(&b[i], 0, svc, sizeof(svc));
        assert(strcmp(svc, want_svc[i]) == 0);
    }
    ha_service_for(&b[4], 1, svc, sizeof(svc));
    assert(strcmp(svc, "light/turn_on") == 0);
    ha_service_for(&b[4], -1, svc, sizeof(svc));
    assert(strcmp(svc, "light/toggle") == 0);

    // covers: several entities, closed position, position-based on/off
    nb = ha_parse_buttons("Blind=cover.a+cover.b@33,cover.c,Lamp=light.x@50", b, HA_MAX_BUTTONS);
    assert(nb == 3);
    assert(strcmp(b[0].entity, "cover.a+cover.b") == 0 && b[0].closed_pos == 33 && b[0].kind == HA_TOGGLE);
    assert(strcmp(b[1].label, "C") == 0 && b[1].closed_pos == -1);
    assert(strcmp(b[2].entity, "light.x") == 0 && b[2].closed_pos == -1);     // '@' only for covers
    char first[64], body[160];
    ha_first_entity(&b[0], first, sizeof(first));
    assert(strcmp(first, "cover.a") == 0);
    ha_service_for(&b[0], 0, svc, sizeof(svc));
    ha_body_for(&b[0], 0, body, sizeof(body));
    assert(strcmp(svc, "cover/set_cover_position") == 0);
    assert(strcmp(body, "{\"entity_id\": [\"cover.a\", \"cover.b\"], \"position\": 33}") == 0);
    ha_body_for(&b[0], 1, body, sizeof(body));
    assert(strcmp(body, "{\"entity_id\": [\"cover.a\", \"cover.b\"], \"position\": 100}") == 0);
    ha_service_for(&b[1], 1, svc, sizeof(svc));
    ha_body_for(&b[1], 1, body, sizeof(body));
    assert(strcmp(svc, "cover/open_cover") == 0 && strcmp(body, "{\"entity_id\": [\"cover.c\"]}") == 0);
    ha_service_for(&b[2], 0, svc, sizeof(svc));
    assert(strcmp(svc, "light/turn_off") == 0);
    ha_entity_t ce = {.state = "open", .position = 49};
    assert(ha_button_on(&b[0], &ce) == 0);     // 49 is nearer 33 than 100: shown closed
    ce.position = 67;
    assert(ha_button_on(&b[0], &ce) == 1);
    ce.position = -1;
    assert(ha_button_on(&b[1], &ce) == 1);     // no position: from the state
    strcpy(ce.state, "closing");
    assert(ha_button_on(&b[1], &ce) == 0);
    root = cJSON_Parse("{\"state\":\"open\",\"attributes\":{\"current_position\":100.0}}");
    assert(ha_parse_state(root, &ce) && ce.position == 100);
    cJSON_Delete(root);

    // sensors: state + unit
    root = cJSON_Parse("{\"state\":\"22.5\",\"attributes\":{\"unit_of_measurement\":\"\xc2\xb0" "C\"}}");
    assert(ha_parse_state(root, &ce));
    cJSON_Delete(root);
    char sv[24];
    ha_sensor_text(&ce, sv, sizeof(sv));
    assert(strcmp(sv, "22.5\xc2\xb0" "C") == 0);
    strcpy(ce.state, "unavailable");
    ha_sensor_text(&ce, sv, sizeof(sv));
    assert(strcmp(sv, "-") == 0);

    // entity states
    assert(ha_state_on("on") == 1 && ha_state_on("off") == 0 && ha_state_on("playing") == 1);
    assert(ha_state_on("standby") == 0 && ha_state_on("unavailable") == -1 && ha_state_on("") == -1);
    ha_entity_t he;
    root = cJSON_Parse("{\"entity_id\":\"media_player.lr\",\"state\":\"playing\",\"attributes\":"
                       "{\"media_title\":\"Song\",\"media_artist\":\"Band\",\"volume_level\":0.3}}");
    assert(ha_parse_state(root, &he));
    cJSON_Delete(root);
    assert(strcmp(he.state, "playing") == 0 && strcmp(he.title, "Song") == 0 && strcmp(he.artist, "Band") == 0);
    root = cJSON_Parse("{\"state\":\"on\",\"attributes\":{\"app_name\":\"Netflix\"}}");
    assert(ha_parse_state(root, &he) && strcmp(he.artist, "Netflix") == 0 && he.title[0] == 0);
    cJSON_Delete(root);
    // a long Korean title is cut at a character boundary (title[160]: 159 bytes of text)
    char js[512];
    for (int lead = 0; lead < 2; lead++) {
        int n = snprintf(js, sizeof(js), "{\"state\":\"playing\",\"attributes\":{\"media_title\":\"%s",
                         lead ? "x" : "");
        for (int k = 0; k < 60; k++) {
            n += snprintf(js + n, sizeof(js) - n, "\xeb\x8f\x84");     // 도
        }
        snprintf(js + n, sizeof(js) - n, "\"}}");
        root = cJSON_Parse(js);
        assert(ha_parse_state(root, &he));
        cJSON_Delete(root);
        assert(strlen(he.title) == (lead ? 1 + 52 * 3 : 53 * 3));     // whole syllables only
    }
    root = cJSON_Parse("{\"message\":\"Entity not found.\"}");
    assert(!ha_parse_state(root, &he));
    cJSON_Delete(root);
    printf("Home Assistant cases: ok\n");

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
