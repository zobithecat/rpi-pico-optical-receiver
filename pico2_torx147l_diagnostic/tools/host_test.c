// Host test for spdif_analyze.c: synthesises BMC S/PDIF sampled at 150 MHz and
// non-S/PDIF patterns, then checks the verdict.
// cc -O2 -I../src host_test.c ../src/spdif_analyze.c -lm -o host_test

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "spdif_analyze.h"

#define WORDS 65536u
#define NSAMP (WORDS * 32u)
#define SAMPLE_HZ 150e6

static uint32_t buf[WORDS];
static uint8_t cells[1u << 20];

static void put_sample(uint32_t s, int v) {
    if (v) buf[s >> 5] |= 1u << (s & 31u);
}

static uint32_t build_cells(double fs, double tone_dbfs, uint32_t cs_fs_code) {
    static const uint8_t pat[3][8] = {{1, 1, 1, 0, 1, 0, 0, 0},  // B
                                      {1, 1, 1, 0, 0, 0, 1, 0},  // M
                                      {1, 1, 1, 0, 0, 1, 0, 0}}; // W
    uint32_t n = 0, frame = 0;
    int level = 0;
    double amp = tone_dbfs > -200 ? pow(10, tone_dbfs / 20) * 8388607 : 0;
    while (n + 128 < sizeof(cells)) {
        for (int ch = 0; ch < 2; ch++) {
            int p = ch ? 2 : (frame % 192 == 0 ? 0 : 1);
            int32_t s = (int32_t)(amp * sin(2 * M_PI * 1000 * frame / fs));
            uint32_t v = ((uint32_t)s & 0xffffffu) << 4;
            uint32_t csbit = frame % 192;
            if (csbit >= 24 && csbit < 28 && ((cs_fs_code >> (csbit - 24)) & 1)) v |= 1u << 30;
            if (__builtin_popcount(v >> 4) & 1) v |= 1u << 31;
            for (int i = 0; i < 8; i++) cells[n++] = pat[p][i] ^ level;
            level = cells[n - 1];
            for (int b = 4; b < 32; b++) {
                level ^= 1;
                cells[n++] = level;
                if ((v >> b) & 1) level ^= 1;
                cells[n++] = level;
            }
        }
        frame++;
    }
    return n;
}

static void gen_spdif(double fs, double ppm, double tone_dbfs, uint32_t cs_code) {
    memset(buf, 0, sizeof(buf));
    uint32_t n = build_cells(fs, tone_dbfs, cs_code);
    double cell_samples = SAMPLE_HZ / (fs * (1 + ppm * 1e-6) * 128.0);
    double phase = 1234.567;
    for (uint32_t s = 0; s < NSAMP; s++) {
        uint32_t idx = (uint32_t)((s + phase) / cell_samples);
        if (idx >= n) break;
        put_sample(s, cells[idx]);
    }
}

static void gen_noise(uint32_t min_run, uint32_t max_run) {
    memset(buf, 0, sizeof(buf));
    int v = 0;
    uint32_t s = 0;
    while (s < NSAMP) {
        uint32_t r = min_run + (uint32_t)rand() % (max_run - min_run + 1);
        for (uint32_t i = 0; i < r && s < NSAMP; i++) put_sample(s++, v);
        v ^= 1;
    }
}

static int fails;

static void check(const char *name, spdif_verdict_t want, double want_fs) {
    static spdif_result_t r;
    spdif_analyze(buf, WORDS, SAMPLE_HZ, false, &r);
    bool ok = r.verdict == want && (want_fs == 0 || fabs(r.fs_hz - want_fs) / want_fs < 1e-3);
    printf("[%s] %s: got %s fs=%.1f\n", ok ? "PASS" : "FAIL", name, spdif_verdict_name(r.verdict),
           r.fs_hz);
    if (!ok) { spdif_print(&r, 0); fails++; }
}

int main(void) {
    gen_spdif(48000, 0, -20, 0x2);
    check("48k tone", SPDIF_VALID, 48000);
    gen_spdif(48000, 0, -999, 0x2);
    check("48k digital silence", SPDIF_VALID, 48000);
    gen_spdif(44100, 150, -6, 0x0);
    check("44.1k +150ppm", SPDIF_VALID, 44100 * 1.00015);
    gen_spdif(32000, -300, -6, 0x3);
    check("32k -300ppm", SPDIF_VALID, 32000 * 0.9997);
    gen_spdif(96000, 0, -6, 0xa);
    check("96k", SPDIF_VALID, 96000);
    gen_spdif(192000, 0, -6, 0xe);
    check("192k", SPDIF_VALID, 192000);

    // capture start swept across two frames: alignment must never count as an error
    {
        static spdif_result_t r;
        uint32_t n = build_cells(48000, -51, 0x2);
        double cell = SAMPLE_HZ / (48000 * 128.0);
        int bad = 0;
        for (int k = 0; k < 400; k++) {
            memset(buf, 0, sizeof(buf));
            for (uint32_t s = 0; s < NSAMP; s++) {
                uint32_t idx = (uint32_t)((s + k * 256.0 * cell / 400.0) / cell);
                if (idx >= n) break;
                put_sample(s, cells[idx]);
            }
            spdif_analyze(buf, WORDS, SAMPLE_HZ, false, &r);
            if (r.verdict != SPDIF_VALID) bad++;
        }
        printf("[%s] 48k start-phase sweep: %d/400 not VALID\n", bad ? "FAIL" : "PASS", bad);
        if (bad) fails++;
    }

    // corrupt one cell in the middle of a 48k stream -> errors, not VALID
    gen_spdif(48000, 0, -20, 0x2);
    for (uint32_t s = NSAMP / 2; s < NSAMP / 2 + 6; s++) buf[s >> 5] ^= 1u << (s & 31u);
    check("48k with glitch", SPDIF_WITH_ERRORS, 0);

    memset(buf, 0, sizeof(buf));
    check("constant low", SPDIF_NO_SIGNAL, 0);
    memset(buf, 0xff, sizeof(buf));
    check("constant high", SPDIF_NO_SIGNAL, 0);
    gen_noise(1, 60);
    check("random runs 6.7-400ns", SPDIF_INPUT_ACTIVITY, 0);
    gen_noise(20, 2000);
    check("random runs 0.13-13us", SPDIF_INPUT_ACTIVITY, 0);
    gen_noise(370, 370);
    check("square wave 202 kHz", SPDIF_INPUT_ACTIVITY, 0);

    printf("%s (%d failures)\n", fails ? "FAILED" : "ALL PASS", fails);
    return fails != 0;
}
