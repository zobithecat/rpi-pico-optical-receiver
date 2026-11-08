// Home Assistant over its REST API: buttons for scenes, scripts, lights, switches,
// blinds and media players, a row of sensor values, and the "now playing" of one media
// player. Runs in its own task, so a
// slow or absent HA never holds up the Pi.
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "ha_parse.h"

typedef enum {
    HA_OFF,         // not configured: no HA page
    HA_WAIT,        // waiting for Wi-Fi
    HA_OK,
    HA_UNREACHABLE, // no reply from HA
    HA_AUTH,        // token rejected (HTTP 401/403)
} ha_status_t;

typedef struct {
    int n;
    struct {
        char label[24];
        int8_t on;          // 1 / 0, -1 unknown or not a toggle
        bool toggle;
        bool busy;          // press not yet acknowledged by HA
    } btn[HA_MAX_BUTTONS];
    int ns;
    struct {
        char label[24];
        char value[24];     // "22.5°C", "-" = unavailable, "" = not read yet
    } sens[HA_MAX_SENSORS];
    bool has_media;
    ha_entity_t media;
    ha_status_t status;
} ha_view_t;

void ha_start(void);
bool ha_enabled(void);

void ha_press(int i);
void ha_media_play_pause(void);

// Polling runs only while the HA page is on a lit screen.
void ha_set_visible(bool visible);
void ha_set_active(bool screen_on);

// Copies the current state; the return value changes whenever it does.
uint32_t ha_view(ha_view_t *out);
bool ha_busy(void);
