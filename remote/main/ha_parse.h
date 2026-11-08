// Home Assistant pieces that need no network: the button list from the configuration,
// entity states from the REST API, and which service a press calls. Host-tested.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "cJSON.h"

#define HA_MAX_BUTTONS 6
#define HA_MAX_SENSORS 3

typedef enum {
    HA_ACTION,      // scene, script, button, automation: a press runs it, no on/off state
    HA_TOGGLE,      // light, switch, fan, input_boolean, media_player, cover: on/off shown
} ha_kind_t;

typedef struct {
    char label[24];     // UTF-8: 7 Hangul syllables or 23 Latin letters
    char entity[128];   // one entity, or several of one domain joined by '+'
    char domain[24];
    ha_kind_t kind;
    int8_t closed_pos;  // cover only: position for "closed" ("@33"), -1 = fully closed
} ha_button_t;

// "Movie=scene.movie, Lights=light.living_room, media_player.tv" -> buttons, at most
// `max`. A missing label becomes the object id in capitals ("TV"). Entries without a
// "domain.object" entity are skipped. Returns the number of buttons.
// Covers: "Blind=cover.a+cover.b@33" moves both, open = 100, closed = 33.
// Every text field is cut at a UTF-8 character boundary, never inside a character.
int ha_parse_buttons(const char *spec, ha_button_t *out, int max);

typedef struct {
    char state[16];     // "on", "off", "playing", "open", "unavailable", ...
    char title[160];    // media_player only (YouTube titles run long)
    char artist[48];
    char unit[12];      // unit_of_measurement (sensors)
    int16_t position;   // cover current_position, -1 = none
} ha_entity_t;

// "22.5" + "°C" -> "22.5°C"; "-" when the sensor is unavailable.
void ha_sensor_text(const ha_entity_t *e, char *out, size_t len);

// Drops a UTF-8 sequence left incomplete at the end of `s` (after cutting it short).
void utf8_fix_end(char *s);

// `root`: the reply of GET /api/states/<entity>. False if it is not an entity state.
bool ha_parse_state(const cJSON *root, ha_entity_t *out);

// 1 = on, 0 = off, -1 = unknown or unavailable. Any media player state other than
// off/standby counts as on (idle, playing, paused...).
int ha_state_on(const char *state);

// On/off of a toggle button from its (first) entity. A cover is "on" (open) when it
// is nearer the open position than the closed one.
int ha_button_on(const ha_button_t *b, const ha_entity_t *e);

// The entity whose state the button shows: the first of a '+' list.
void ha_first_entity(const ha_button_t *b, char *out, size_t len);

// "domain/service" and the JSON body for a press. For a toggle, `want` is the state
// asked for: 1 = on/open, 0 = off/closed, anything else = toggle.
void ha_service_for(const ha_button_t *b, int want, char *out, size_t len);
void ha_body_for(const ha_button_t *b, int want, char *out, size_t len);
