#include "spdif_stream.h"

#include <string.h>

#ifndef SSTREAM_FAST
#define SSTREAM_FAST
#endif

// Run classes from bmc_runlen.pio codes, for clkdiv giving 8 PIO cycles/cell.
// A high run of L cycles is sampled every 2 cycles starting 3 cycles after the
// (detected) rising edge, detection lag d in [0,2): i = ceil((L - d - 3) / 2).
// Low runs start 4 cycles after the edge: i = ceil((L - d - 4) / 2).
// 1T (8 cycles) -> 2..3, 2T (16) -> 6..7, 3T (24) -> 10..11. Class boundaries
// are halfway between, so each class tolerates about +-0.5 cell of jitter.
static uint8_t code_class[32];

// Decoding works on a cell-level transition history: each run of k cells
// shifts k bits into acc with a 1 for the edge that ends it. A subframe is 64
// cells; with the subframe complete, acc bit (63 - c) is the transition at the
// end of cell c. Preamble cells 0..7 give one byte (bit 7 = cell 0):
//   B 3,1,1,3 -> 0x39   M 3,3,1,1 -> 0x27   W 3,2,1,2 -> 0x2d
// Every data bit (slot b, cells 2b and 2b+1) ends with a transition, so the
// odd-cell bits (acc even bits 0..54) must all be set; slot b's value is the
// mid-bit transition, acc bit (63 - 2b).
#define PRE_B_BITS 0x39u
#define PRE_M_BITS 0x27u
#define PRE_W_BITS 0x2du
#define BOUNDARY_MASK 0x0055555555555555ull

enum { PRE_B = 0, PRE_M = 1, PRE_W = 2 };

void sstream_init(sstream_t *s, uint32_t *ring, uint32_t ring_len) {
    memset(s, 0, sizeof(*s));
    s->ring = ring;
    s->mask = ring_len - 1u;
    for (int x = 0; x < 32; x++) {
        int i = 31 - x;
        code_class[x] = (i >= 1 && i <= 4) ? 1 : (i >= 5 && i <= 8) ? 2 : (i >= 9 && i <= 12) ? 3 : 0;
    }
}

void sstream_resync(sstream_t *s) {
    s->synced = false;
    s->acc = 0;
    s->have_a = false;
    s->have_prev = false;
}

static inline uint32_t bit_reverse32(uint32_t x) {
#if defined(__arm__) && defined(__ARM_ARCH) && (__ARM_ARCH >= 7)
    __asm__("rbit %0, %1" : "=r"(x) : "r"(x));
    return x;
#else
    x = ((x >> 1) & 0x55555555u) | ((x & 0x55555555u) << 1);
    x = ((x >> 2) & 0x33333333u) | ((x & 0x33333333u) << 2);
    x = ((x >> 4) & 0x0f0f0f0fu) | ((x & 0x0f0f0f0fu) << 4);
    x = ((x >> 8) & 0x00ff00ffu) | ((x & 0x00ff00ffu) << 8);
    return (x >> 16) | (x << 16);
#endif
}

// Returns false on a framing error (caller drops sync).
static SSTREAM_FAST bool subframe_done(sstream_t *s, uint64_t acc) {
    uint32_t p = (uint32_t)(acc >> 56);
    int type;
    if (p == PRE_M_BITS) type = PRE_M;
    else if (p == PRE_W_BITS) type = PRE_W;
    else if (p == PRE_B_BITS) type = PRE_B;
    else { s->st.preamble_err++; return false; }
    if ((acc & BOUNDARY_MASK) != BOUNDARY_MASK) { s->st.bit_err++; return false; }

    // compress acc odd bits 1..55 into 28 bits (bit i = acc bit 2i+1 = slot 31-i), then reverse
    uint64_t x = (acc >> 1) & BOUNDARY_MASK;
    x = (x | (x >> 1)) & 0x3333333333333333ull;
    x = (x | (x >> 2)) & 0x0f0f0f0f0f0f0f0full;
    x = (x | (x >> 4)) & 0x00ff00ff00ff00ffull;
    x = (x | (x >> 8)) & 0x0000ffff0000ffffull;
    x = (x | (x >> 16)) & 0x00000000ffffffffull;
    uint32_t v = bit_reverse32((uint32_t)x); // bit s = slot s, slots 4..31

    bool is_a = type != PRE_W;
    s->st.subframes++;
    if (type == PRE_B) s->st.n_b++;
    if (__builtin_parity(v >> 4)) s->st.parity_err++;

    if (!s->contiguous) {
        s->have_prev = false;
        s->have_a = false;
    } else if (s->have_prev && s->prev_a == is_a) {
        s->st.seq_err++;
        s->have_a = false;
    }
    s->have_prev = true;
    s->prev_a = is_a;
    s->contiguous = true;

    uint16_t w16 = (uint16_t)(v >> 12);
    if (is_a) {
        s->a16 = w16;
        s->have_a = true;
    } else if (s->have_a) {
        s->have_a = false;
        uint32_t wr = s->wr;
        if (wr - s->rd > s->mask) {
            s->st.frame_overruns++;
        } else {
            s->ring[wr & s->mask] = (uint32_t)s->a16 | ((uint32_t)w16 << 16);
            s->wr = wr + 1u;
            s->st.frames++;
        }
    }
    return true;
}

SSTREAM_FAST void sstream_feed_word(sstream_t *s, uint32_t w) {
    uint64_t acc = s->acc;
    uint32_t pos = s->pos;
    bool synced = s->synced;
    w >>= 2;
    for (int i = 0; i < 6; i++, w >>= 5) {
        uint32_t k = code_class[w & 31u];
        if (!k) {
            s->st.invalid_runs++;
            if (synced) { s->st.sync_loss++; synced = false; }
            acc = 0;
            continue;
        }
        acc = (acc << k) | 1u;
        if (!synced) {
            // a preamble just ended: its 8 cells plus the edge that started it
            uint32_t low = (uint32_t)acc & 0x1ffu;
            if (low == (0x100u | PRE_B_BITS) || low == (0x100u | PRE_M_BITS) ||
                low == (0x100u | PRE_W_BITS)) {
                synced = true;
                pos = 8;
                s->contiguous = false;
            }
            continue;
        }
        pos += k;
        if (pos < 64u) continue;
        if (pos > 64u || !subframe_done(s, acc)) {
            if (pos > 64u) s->st.sync_loss++;
            synced = false;
            continue;
        }
        pos = 0;
    }
    s->acc = acc;
    s->pos = pos;
    s->synced = synced;
    s->st.runs += 6;
}
