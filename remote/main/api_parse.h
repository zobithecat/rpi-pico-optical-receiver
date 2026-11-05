#pragma once

#include "cJSON.h"
#include "state.h"

// `cfg`: the "config" object of a POST reply, or dsp.config of /api/status.
void parse_config(const cJSON *cfg, remote_state_t *s);
// `root`: the whole /api/status reply.
void parse_status(const cJSON *root, remote_state_t *s);
