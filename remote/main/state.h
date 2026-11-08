// What the remote knows about the Pi, and the network task's interface.
#pragma once

#include <stdbool.h>
#include <stdint.h>

// Output channels in the Pi's order (pi_pipeline/dsp.py CH)
#define NUM_CH 6
extern const char *const CH_NAMES[NUM_CH];
#define TRIM_MIN_DB (-30.0f)
#define TRIM_MAX_DB 12.0f

typedef struct {
    float trim_db;
    bool mute;
} ch_state_t;

typedef struct {
    float volume_db;
    bool mute;
    bool night;
    bool stereo;            // output_mode "stereo" (2.0 downmix) instead of "5.1"
    bool upmix;             // Up-MixWow enabled
    char upmix_state[8];    // "off" / "on" / "bypass" (bypass: the source is already multichannel)
    char format[32];        // "Dolby Digital 5.1", "DTS 5.1", "PCM 2.0", "" = none yet
    char rate[16];          // "640 kbps" or ""
    char link[16];          // "streaming", "no signal", "no pico", ...
    float latency_ms;
    ch_state_t ch[NUM_CH];  // per-channel trim and mute
    bool valid;             // filled from the Pi (now or in an earlier session)
} remote_state_t;

typedef enum {
    NET_CONNECTING,         // Wi-Fi not associated yet
    NET_WIFI_UP,            // have an IP, Pi not answered yet
    NET_ONLINE,             // last request to the Pi succeeded
    NET_PI_ERROR,           // Wi-Fi up, Pi not answering
    NET_NO_CONFIG,          // SSID or Pi address missing in the build
    NET_NO_AP,              // the configured SSID is not visible (5 GHz only? typo?)
} net_status_t;

// Starts Wi-Fi and the worker task. `cached` is shown until the Pi answers.
void net_start(const remote_state_t *cached);

// User actions. Applied to the view immediately, sent when the Pi is reachable.
void net_volume_delta(float db);
void net_set_mute(bool on);
void net_set_night(bool on);
void net_set_stereo(bool on);
void net_set_upmix(bool on);
void net_channel_delta(int ch, float db);
void net_set_channel_mute(int ch, bool on);

// Current view: the Pi's last state with not-yet-confirmed user actions applied.
// Returns a counter that changes whenever the view may have changed.
uint32_t net_view(remote_state_t *out, net_status_t *status);

// While inactive (screen off) the status poll stops; queued actions are still sent.
void net_set_active(bool active);

// True while there are actions not yet confirmed by the Pi.
bool net_busy(void);
bool net_wifi_up(void);     // Wi-Fi associated and an address set (for ha.c)

typedef struct {
    char ssid[33];
    char ip[16];
    int rssi;               // dBm, 0 = not associated
    int channel;
} net_info_t;

// Wi-Fi details for the settings screen.
void net_info(net_info_t *out);

// Settings -> RESET: forget the saved AP (channel/BSSID) and the cached state.
// The caller restarts afterwards.
void net_forget(void);

// Last state from the Pi, kept in NVS so the next start can draw it at once.
bool state_load(remote_state_t *out);
void state_save(const remote_state_t *s);
