#include "spdif_analyze.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

#define HIST_BINS 1024u

static uint32_t hist[HIST_BINS];

static const uint32_t std_rates[] = {32000, 44100, 48000, 88200, 96000, 176400, 192000};

// ---------------------------------------------------------------------------
// Run-length iterator over the packed bitstream.

typedef struct {
    const uint32_t *buf;
    uint32_t nwords;
    uint32_t word_idx;
    uint32_t pending; // transition mask of the current word not yet consumed
    uint32_t prev_bit;
    uint32_t first_pos, last_pos;
    bool have_last;
} run_iter_t;

static void run_iter_init(run_iter_t *it, const uint32_t *buf, uint32_t nwords) {
    memset(it, 0, sizeof(*it));
    it->buf = buf;
    it->nwords = nwords;
    it->prev_bit = buf[0] & 1u; // no transition before the first sample
}

// Returns the next complete run (samples between two transitions). The partial
// runs before the first and after the last transition are never returned.
static bool run_iter_next(run_iter_t *it, uint32_t *len) {
    for (;;) {
        while (it->pending) {
            uint32_t pos = (it->word_idx - 1u) * 32u + (uint32_t)__builtin_ctz(it->pending);
            it->pending &= it->pending - 1u;
            if (it->have_last) {
                *len = pos - it->last_pos;
                it->last_pos = pos;
                return true;
            }
            it->have_last = true;
            it->first_pos = it->last_pos = pos;
        }
        if (it->word_idx >= it->nwords)
            return false;
        uint32_t w = it->buf[it->word_idx++];
        it->pending = w ^ ((w << 1) | it->prev_bit);
        it->prev_bit = w >> 31;
    }
}

// ---------------------------------------------------------------------------

static uint32_t hist_percentile(uint32_t total, uint32_t long_runs, uint32_t permille) {
    uint64_t target = ((uint64_t)total * permille + 999u) / 1000u;
    if (target == 0)
        target = 1;
    uint64_t acc = 0;
    for (uint32_t i = 0; i < HIST_BINS; i++) {
        acc += hist[i];
        if (acc >= target)
            return i;
    }
    (void)long_runs;
    return HIST_BINS; // falls into the overflow bucket
}

static inline uint32_t classify(uint32_t len, float inv_t) {
    uint32_t k = (uint32_t)((float)len * inv_t + 0.5f);
    return (k >= 1u && k <= 3u) ? k : 0u;
}

// BMC run patterns of the three preambles (polarity independent).
enum { PRE_B = 0, PRE_M = 1, PRE_W = 2, PRE_NONE = 3 };
static const uint8_t pre_pat[3][4] = {{3, 1, 1, 3}, {3, 3, 1, 1}, {3, 2, 1, 2}};

typedef enum { ST_HUNT, ST_PRE, ST_DATA, ST_EXPECT_PRE } dec_state_t;

typedef struct {
    dec_state_t st;
    uint8_t pre[4];
    uint32_t pre_n, pre_cells;
    bool contiguous; // current subframe started right after the previous one
    uint32_t value, nbits;
    bool half;       // got the first 1T of a '1' bit
    int type;

    int prev_type;
    uint32_t frame_idx;
    int32_t last_b;
    bool cs_collect;
    uint32_t cs_n;
    uint8_t cs[24];
} decoder_t;

static void dec_start_preamble(decoder_t *d, bool contiguous) {
    d->st = ST_PRE;
    d->pre[0] = 3;
    d->pre_n = 1;
    d->pre_cells = 3;
    d->contiguous = contiguous;
}

static void dec_subframe_done(decoder_t *d, spdif_result_t *r) {
    uint32_t v = d->value;
    bool parity_ok = (__builtin_popcount(v >> 4) & 1) == 0;
    int t = d->type;

    r->subframes++;
    if (t == PRE_B) r->n_b++;
    else if (t == PRE_M) r->n_m++;
    else r->n_w++;
    if (!parity_ok)
        r->parity_err++;

    if (!d->contiguous) {
        d->frame_idx = 0;
        d->last_b = -1;
        d->cs_collect = false;
    } else {
        bool prev_a = d->prev_type == PRE_B || d->prev_type == PRE_M;
        bool cur_a = t == PRE_B || t == PRE_M;
        if (prev_a == cur_a)
            r->seq_err++;
    }

    if (t == PRE_B || t == PRE_M) {
        d->frame_idx++;
        if (t == PRE_B) {
            if (d->last_b >= 0) {
                if (d->frame_idx - (uint32_t)d->last_b == 192u) r->block_ok++;
                else r->block_bad++;
            }
            d->last_b = (int32_t)d->frame_idx;
            d->cs_collect = true;
            d->cs_n = 0;
            memset(d->cs, 0, sizeof(d->cs));
        }
        if (d->cs_collect) {
            if ((v >> 30) & 1u)
                d->cs[d->cs_n >> 3] |= (uint8_t)(1u << (d->cs_n & 7u));
            if (++d->cs_n == 192u) {
                memcpy(r->cs, d->cs, sizeof(r->cs));
                r->cs_valid = true;
                d->cs_collect = false;
            }
        }
    }

    if (parity_ok) {
        int ch = (t == PRE_W) ? 1 : 0;
        int32_t s = ((int32_t)(v << 4)) >> 8; // slots 4..27, LSB first
        uint32_t a = (uint32_t)(s < 0 ? -s : s);
        if (a > r->peak[ch]) r->peak[ch] = a;
        if (s != 0) r->nonzero[ch]++;
        if ((v >> 28) & 1u) r->v_set++;
    }

    d->prev_type = t;
    d->st = ST_EXPECT_PRE;
}

static void dec_run(decoder_t *d, spdif_result_t *r, uint32_t k) {
    switch (d->st) {
    case ST_HUNT:
        if (k == 3)
            dec_start_preamble(d, false);
        return;

    case ST_EXPECT_PRE:
        if (k == 3) {
            dec_start_preamble(d, true);
        } else {
            r->sync_loss++;
            d->st = ST_HUNT;
        }
        return;

    // A mismatch on a preamble found while hunting is only alignment (e.g. the
    // capture started inside a B/M preamble and the first 3T seen was its
    // second one), so it is counted as an error only when in sync.
    case ST_PRE:
        if (k == 0) {
            if (d->contiguous) r->preamble_err++;
            d->st = ST_HUNT;
            return;
        }
        d->pre[d->pre_n++] = (uint8_t)k;
        d->pre_cells += k;
        if (d->pre_cells < 8 && d->pre_n < 4)
            return;
        d->type = PRE_NONE;
        if (d->pre_cells == 8 && d->pre_n == 4) {
            for (int p = 0; p < 3; p++)
                if (memcmp(d->pre, pre_pat[p], 4) == 0)
                    d->type = p;
        }
        if (d->type == PRE_NONE) {
            if (d->contiguous) r->preamble_err++;
            d->st = ST_HUNT;
            return;
        }
        d->st = ST_DATA;
        d->value = 0;
        d->nbits = 0;
        d->half = false;
        return;

    case ST_DATA: {
        int bit;
        if (d->half) {
            if (k != 1) goto bit_error;
            d->half = false;
            bit = 1;
        } else if (k == 2) {
            bit = 0;
        } else if (k == 1) {
            d->half = true;
            return;
        } else {
            goto bit_error;
        }
        d->value |= (uint32_t)bit << (4u + d->nbits);
        if (++d->nbits == 28u)
            dec_subframe_done(d, r);
        return;
    bit_error:
        r->bit_err++;
        if (k == 3) dec_start_preamble(d, false);
        else d->st = ST_HUNT;
        return;
    }
    }
}

// ---------------------------------------------------------------------------

void spdif_analyze(const uint32_t *buf, uint32_t nwords, double sample_hz, bool overflow,
                   spdif_result_t *r) {
    memset(r, 0, sizeof(*r));
    memset(hist, 0, sizeof(hist));
    r->sample_hz = sample_hz;
    r->nsamples = nwords * 32u;
    r->overflow = overflow;
    r->first_level = buf[0] & 1u;
    r->run_min = UINT32_MAX;

    // Pass 1: run-length histogram.
    run_iter_t it;
    run_iter_init(&it, buf, nwords);
    uint32_t len;
    while (run_iter_next(&it, &len)) {
        r->runs++;
        if (len < r->run_min) r->run_min = len;
        if (len > r->run_max) r->run_max = len;
        if (len < HIST_BINS) hist[len]++;
        else r->long_runs++;
    }
    r->transitions = it.have_last ? r->runs + 1u : 0u;
    uint32_t span = it.last_pos - it.first_pos;

    if (overflow) {
        r->verdict = SPDIF_CAPTURE_OVERFLOW;
        r->reason = "PIO RX FIFO stalled; capture is not contiguous";
        return;
    }
    if (r->transitions == 0) {
        r->run_min = 0;
        r->verdict = SPDIF_NO_SIGNAL;
        r->reason = r->first_level ? "line constant HIGH" : "line constant LOW";
        return;
    }
    if (r->runs < 64u) {
        if (r->runs == 0) r->run_min = 0;
        r->verdict = SPDIF_INPUT_ACTIVITY;
        r->reason = "too few edges in window";
        return;
    }
    r->run_p01 = hist_percentile(r->runs, r->long_runs, 10);
    r->run_p50 = hist_percentile(r->runs, r->long_runs, 500);
    r->run_p99 = hist_percentile(r->runs, r->long_runs, 990);

    // BMC cell estimate. In valid S/PDIF every subframe holds one or two 3T runs
    // (>= ~2.5% of all runs) and nothing longer, so p99 falls in the 3T cluster.
    if (r->run_p99 >= HIST_BINS) {
        r->t_reason = "p99 run length beyond histogram range";
    } else {
        uint32_t lo = (r->run_p99 * 4u) / 5u, hi = (r->run_p99 * 6u) / 5u + 1u;
        if (hi > HIST_BINS) hi = HIST_BINS;
        uint64_t s = 0, n = 0;
        for (uint32_t l = lo; l < hi; l++) { s += (uint64_t)l * hist[l]; n += hist[l]; }
        double t = n ? (double)s / (double)n / 3.0 : 0.0;
        if (t < 3.0) {
            r->t_reason = "estimated cell < 3 samples (too short to classify)";
        } else {
            // classify with the estimate, then refine T over all classified runs
            uint64_t sl = 0, sk = 0;
            for (uint32_t l = 1; l < HIST_BINS; l++) {
                if (!hist[l]) continue;
                uint32_t k = (uint32_t)floor((double)l / t + 0.5);
                if (k >= 1 && k <= 3) { sl += (uint64_t)l * hist[l]; sk += (uint64_t)k * hist[l]; }
            }
            if (sk) {
                r->t_samples = (double)sl / (double)sk;
                r->t_ok = true;
            } else {
                r->t_reason = "no runs near 1T/2T/3T";
            }
        }
    }

    if (r->t_ok) {
        double t = r->t_samples;
        for (uint32_t l = 1; l < HIST_BINS; l++) {
            if (!hist[l]) continue;
            uint32_t k = (uint32_t)floor((double)l / t + 0.5);
            if (k < 1 || k > 3) k = 0;
            r->cls[k] += hist[l];
            if (k && fabs((double)l - k * t) > 0.25 * t) r->marginal += hist[l];
        }
        r->cls[0] += r->long_runs + hist[0];
        r->fs_hz = sample_hz / (128.0 * t);
        for (unsigned i = 0; i < sizeof(std_rates) / sizeof(std_rates[0]); i++) {
            double ppm = (r->fs_hz - std_rates[i]) / std_rates[i] * 1e6;
            if (fabs(ppm) <= 20000.0) { r->fs_std = std_rates[i]; r->fs_ppm = ppm; }
        }

        // Pass 2: BMC / subframe decode.
        decoder_t d;
        memset(&d, 0, sizeof(d));
        d.st = ST_HUNT;
        d.prev_type = PRE_NONE;
        d.last_b = -1;
        float inv_t = (float)(1.0 / t);
        run_iter_init(&it, buf, nwords);
        while (run_iter_next(&it, &len))
            dec_run(&d, r, classify(len, inv_t));
        if (span)
            r->coverage = (double)r->subframes * 64.0 * t / (double)span;
    }

    uint32_t errors = r->parity_err + r->bit_err + r->preamble_err + r->sync_loss + r->seq_err +
                      r->block_bad;
    if (!r->t_ok) {
        r->verdict = SPDIF_INPUT_ACTIVITY;
        r->reason = r->t_reason;
    } else if (r->subframes == 0 || r->coverage < 0.5) {
        r->verdict = SPDIF_INPUT_ACTIVITY;
        r->reason = "edges do not form S/PDIF subframes";
    } else if (errors == 0 && r->fs_std && r->coverage >= 0.95 && r->n_b >= 2 && r->block_ok >= 1) {
        r->verdict = SPDIF_VALID;
        r->reason = "BMC 1T/2T/3T, B/M/W preambles, parity, 192-frame blocks OK";
    } else {
        r->verdict = SPDIF_WITH_ERRORS;
        if (!r->fs_std) r->reason = "frame rate not near a standard rate";
        else if (errors) r->reason = "framing/parity errors present";
        else if (r->coverage < 0.95) r->reason = "decoded coverage < 95%";
        else r->reason = "no complete 192-frame block in window";
    }
}

const char *spdif_verdict_name(spdif_verdict_t v) {
    switch (v) {
    case SPDIF_NO_SIGNAL: return "NO SIGNAL";
    case SPDIF_CAPTURE_OVERFLOW: return "CAPTURE OVERFLOW";
    case SPDIF_INPUT_ACTIVITY: return "INPUT ACTIVITY";
    case SPDIF_WITH_ERRORS: return "S/PDIF WITH ERRORS";
    case SPDIF_VALID: return "VALID S/PDIF";
    }
    return "?";
}

static double to_ns(const spdif_result_t *r, double samples) {
    return samples * 1e9 / r->sample_hz;
}

static void print_dbfs(uint32_t peak) {
    if (peak == 0) printf("-inf");
    else printf("%.1f", 20.0 * log10((double)peak / 8388608.0));
}

// IEC 60958-3 consumer sampling-frequency code, CS bits 24..27 in transmission order.
static const char *cs_fs_name(const uint8_t *cs) {
    unsigned code = cs[3] & 0x0fu; // bit 24 = LSB of byte 3
    switch (code) {
    case 0x0: return "44100";
    case 0x1: return "not indicated";
    case 0x2: return "48000";
    case 0x3: return "32000";
    case 0x8: return "88200";
    case 0xa: return "96000";
    case 0xc: return "176400";
    case 0xe: return "192000";
    default: return "other";
    }
}

void spdif_print(const spdif_result_t *r, uint32_t seq) {
    double window = r->nsamples / r->sample_hz;
    printf("#%lu %s | %s\n", (unsigned long)seq, spdif_verdict_name(r->verdict),
           r->reason ? r->reason : "");
    printf("  capture: %lu samples @ %.3f MHz (%.2f ns/sample), window %.3f ms, overflow=%d, "
           "edges=%lu (%.0f/s)\n",
           (unsigned long)r->nsamples, r->sample_hz / 1e6, 1e9 / r->sample_hz, window * 1e3,
           r->overflow ? 1 : 0, (unsigned long)r->transitions, r->transitions / window);
    if (r->runs == 0)
        return;
    printf("  run ns: min=%.1f p1=%.1f p50=%.1f p99=%.1f max=%.1f long(>=%u smp)=%lu\n",
           to_ns(r, r->run_min), to_ns(r, r->run_p01), to_ns(r, r->run_p50),
           to_ns(r, r->run_p99), to_ns(r, r->run_max), HIST_BINS, (unsigned long)r->long_runs);
    if (!r->t_ok)
        return;
    double n = (double)r->runs;
    printf("  bmc: T=%.2f ns (%.2f smp) -> fs=%.1f Hz", to_ns(r, r->t_samples), r->t_samples,
           r->fs_hz);
    if (r->fs_std) printf(" (std %lu, %+.0f ppm)", (unsigned long)r->fs_std, r->fs_ppm);
    else printf(" (no standard rate within 2%%)");
    printf(" | 1T=%.1f%% 2T=%.1f%% 3T=%.1f%% bad=%.2f%% marginal(>0.25T)=%.2f%%\n",
           100 * r->cls[1] / n, 100 * r->cls[2] / n, 100 * r->cls[3] / n, 100 * r->cls[0] / n,
           100 * r->marginal / n);
    printf("  frames: subframes=%lu B=%lu M=%lu W=%lu coverage=%.1f%% | parity_err=%lu bit_err=%lu "
           "pre_err=%lu sync_loss=%lu seq_err=%lu block192 ok=%lu bad=%lu\n",
           (unsigned long)r->subframes, (unsigned long)r->n_b, (unsigned long)r->n_m,
           (unsigned long)r->n_w, 100 * r->coverage, (unsigned long)r->parity_err,
           (unsigned long)r->bit_err, (unsigned long)r->preamble_err,
           (unsigned long)r->sync_loss, (unsigned long)r->seq_err, (unsigned long)r->block_ok,
           (unsigned long)r->block_bad);
    if (r->subframes == 0)
        return;
    printf("  audio: peakA=");
    print_dbfs(r->peak[0]);
    printf(" dBFS peakB=");
    print_dbfs(r->peak[1]);
    printf(" dBFS nonzeroA=%lu nonzeroB=%lu V=1:%lu\n", (unsigned long)r->nonzero[0],
           (unsigned long)r->nonzero[1], (unsigned long)r->v_set);
    if (r->cs_valid) {
        bool pro = r->cs[0] & 1u;
        printf("  chstat(A): %s %s", pro ? "professional" : "consumer",
               (r->cs[0] & 2u) ? "non-audio" : "PCM");
        if (!pro) printf(" fs_code=%s", cs_fs_name(r->cs));
        printf(" bytes0-4=%02x %02x %02x %02x %02x\n", r->cs[0], r->cs[1], r->cs[2], r->cs[3],
               r->cs[4]);
    }
}

void spdif_print_histogram(const spdif_result_t *r) {
    printf("run-length histogram (samples: count, ns), runs=%lu long=%lu\n",
           (unsigned long)r->runs, (unsigned long)r->long_runs);
    for (uint32_t i = 0; i < HIST_BINS; i++)
        if (hist[i])
            printf("  %4lu: %8lu  (%.1f ns)\n", (unsigned long)i, (unsigned long)hist[i],
                   to_ns(r, i));
}
