// Host test for spdif_stream.c: BMC-encodes a s16le stereo file (e.g. an
// IEC 61937 AC-3/DTS wrap from `ffmpeg -f spdif`), models bmc_runlen.pio at
// 8 cycles/cell with random edge jitter and detection lag, feeds the decoder
// and checks the output frames are bit-identical to the input.
//
// cc -O2 -I src tools/stream_test.c src/spdif_stream.c -o stream_test
// ./stream_test file.raw [jitter_cycles] [max_frames]

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "spdif_stream.h"

static uint32_t ring[1u << 22];

// PIO model state
static uint32_t isr, isr_n;
static uint32_t words[1u << 16], nwords;
static sstream_t ss;

static void flush_words(void) {
    for (uint32_t i = 0; i < nwords; i++) sstream_feed_word(&ss, words[i]);
    nwords = 0;
}

static void pio_push_code(uint32_t code) {
    isr = (isr >> 5) | (code << 27);
    if (++isr_n == 6) {
        words[nwords++] = isr;
        isr = 0;
        isr_n = 0;
        if (nwords == sizeof(words) / sizeof(words[0])) flush_words();
    }
}

static double jitter;
static int level;     // level of the run being emitted
static double carry;  // fractional cycles carried between runs

static void emit_run(int cells) {
    double L = cells * 8.0 + carry + ((double)rand() / RAND_MAX * 2 - 1) * jitter;
    double d = (double)rand() / RAND_MAX * 2.0; // detection lag of the starting edge
    double ovh = level ? 3.0 : 4.0;
    double n = (L - d - ovh) / 2.0;
    int i = n <= 0 ? 0 : (int)n + ((n - (int)n) > 0 ? 1 : 0);
    if (i > 31) i = 32;
    pio_push_code((uint32_t)(31 - i) & 31u);
    carry = 0;
    level ^= 1;
}

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s file.raw [jitter] [max_frames]\n", argv[0]); return 2; }
    jitter = argc > 2 ? atof(argv[2]) : 1.0;
    long max_frames = argc > 3 ? atol(argv[3]) : 200000;
    FILE *f = fopen(argv[1], "rb");
    if (!f) { perror(argv[1]); return 2; }
    static uint16_t in[1u << 23];
    size_t nin = fread(in, 2, sizeof(in) / 2, f) / 2 * 2;
    fclose(f);
    long nframes = (long)(nin / 2);
    if (nframes > max_frames) nframes = max_frames;
    srand(1234);
    sstream_init(&ss, ring, sizeof(ring) / sizeof(ring[0]));

    // BMC cell stream -> runs. Start a few cells into frame 0 to exercise hunting.
    static const uint8_t pat[3][8] = {{1,1,1,0,1,0,0,0}, {1,1,1,0,0,0,1,0}, {1,1,1,0,0,1,0,0}};
    int cell_level = 0, run_cells = 0, prev_cell = -1, skip = 37;
    level = 1;
    for (long fr = 0; fr < nframes; fr++) {
        for (int ch = 0; ch < 2; ch++) {
            int p = ch ? 2 : (fr % 192 == 0 ? 0 : 1);
            uint32_t v = (uint32_t)in[fr * 2 + ch] << 12;
            if (__builtin_parity(v >> 4)) v |= 1u << 31;
            uint8_t cells[64];
            int n = 0;
            for (int i = 0; i < 8; i++) cells[n++] = pat[p][i] ^ cell_level;
            cell_level = cells[n - 1];
            for (int b = 4; b < 32; b++) {
                cell_level ^= 1; cells[n++] = (uint8_t)cell_level;
                if ((v >> b) & 1) cell_level ^= 1;
                cells[n++] = (uint8_t)cell_level;
            }
            for (int i = 0; i < 64; i++) {
                if (skip) { skip--; prev_cell = cells[i]; continue; }
                if (cells[i] == prev_cell) { run_cells++; continue; }
                if (run_cells) emit_run(run_cells);
                run_cells = 1;
                prev_cell = cells[i];
            }
        }
    }
    flush_words();

    // compare: find the first decoded frame in the input, then require equality
    uint32_t nout = ss.wr;
    if (nout == 0) { printf("FAIL: no frames decoded\n"); return 1; }
    long start = -1;
    for (long fr = 0; fr < 4; fr++)
        if ((ring[0] & 0xffff) == in[fr * 2] && (ring[0] >> 16) == in[fr * 2 + 1] &&
            (ring[1] & 0xffff) == in[fr * 2 + 2]) { start = fr; break; }
    long mism = 0;
    for (uint32_t i = 0; i < nout && start >= 0; i++) {
        long fr = start + i;
        if (fr >= nframes) break;
        if ((ring[i] & 0xffff) != in[fr * 2] || (ring[i] >> 16) != in[fr * 2 + 1]) mism++;
    }
    const sstream_stats_t *st = &ss.st;
    printf("jitter=+-%.1f cyc: in=%ld frames, out=%u (start offset %ld), mismatched=%ld | runs=%u invalid=%u "
           "parity=%u bit=%u pre=%u sync=%u seq=%u B=%u\n",
           jitter, nframes, nout, start, mism, st->runs, st->invalid_runs, st->parity_err, st->bit_err,
           st->preamble_err, st->sync_loss, st->seq_err, st->n_b);
    bool ok = start >= 0 && mism == 0 && nout >= (uint32_t)(nframes - 3) && st->parity_err == 0 &&
              st->bit_err == 0 && st->sync_loss == 0;
    printf("%s\n", ok ? "PASS" : "FAIL");
    return ok ? 0 : 1;
}
