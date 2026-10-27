#ifndef SPDIF_STREAM_H
#define SPDIF_STREAM_H

#include <stdbool.h>
#include <stdint.h>

// Continuous S/PDIF decoder fed by bmc_runlen.pio words (6 x 5-bit run codes).
// Output: one uint32 per frame = (16-bit word of subframe A) | (16-bit word of
// subframe B << 16), the top 16 bits of each 24-bit audio slot (slots 12..27),
// which is where IEC 61937 (AC-3/DTS) and 16-bit PCM data live.
// Pure C, no SDK dependency. Define SSTREAM_FAST (e.g. to a RAM section
// attribute) to place the hot path.

typedef struct {
    uint32_t runs, invalid_runs;
    uint32_t subframes, frames;
    uint32_t n_b;
    uint32_t parity_err, bit_err, preamble_err, sync_loss, seq_err;
    uint32_t frame_overruns; // frame ring full, frame dropped
} sstream_stats_t;

typedef struct {
    // frame ring: producer = decoder, consumer = USB sender
    uint32_t *ring;
    uint32_t mask;
    volatile uint32_t wr;
    volatile uint32_t rd;

    sstream_stats_t st;

    // decoder state: one bit per biphase cell, 1 = transition at the end of that cell
    uint64_t acc;
    uint32_t pos;     // cells since the current subframe start (when synced)
    bool synced;
    bool contiguous;  // current subframe directly follows the previous one
    bool have_prev, prev_a, have_a;
    uint16_t a16;
} sstream_t;

// ring_len must be a power of two.
void sstream_init(sstream_t *s, uint32_t *ring, uint32_t ring_len);
void sstream_feed_word(sstream_t *s, uint32_t w);
// Force re-acquisition (e.g. after lost input words).
void sstream_resync(sstream_t *s);

static inline uint32_t sstream_available(const sstream_t *s) { return s->wr - s->rd; }

#endif
