#ifndef SPDIF_ANALYZE_H
#define SPDIF_ANALYZE_H

#include <stdbool.h>
#include <stdint.h>

// Analyzer for a 1-bit capture of the TORX147L output.
// Input: words of 32 samples, bit 0 = oldest sample, constant sample rate.
// Pure C, no SDK dependency, so it can also be tested on the host.

typedef enum {
    SPDIF_NO_SIGNAL = 0,    // zero transitions in the capture window
    SPDIF_CAPTURE_OVERFLOW, // PIO RX FIFO stalled: samples were lost, result invalid
    SPDIF_INPUT_ACTIVITY,   // edges present but not decodable as S/PDIF
    SPDIF_WITH_ERRORS,      // S/PDIF structure found but with framing/parity errors
    SPDIF_VALID,            // BMC timing, preambles, parity, frame/block structure all OK
} spdif_verdict_t;

typedef struct {
    // capture
    double sample_hz;
    uint32_t nsamples;
    bool overflow;
    uint32_t first_level;

    // edges and run lengths (in samples)
    uint32_t transitions;
    uint32_t runs;
    uint32_t run_min, run_p01, run_p50, run_p99, run_max;
    uint32_t long_runs; // runs >= histogram range

    // BMC timing
    bool t_ok;
    const char *t_reason;
    double t_samples;   // one biphase cell (half a data bit) in samples
    double fs_hz;       // derived frame rate = 1 / (128 * T)
    uint32_t fs_std;    // nearest standard rate, 0 if none within tolerance
    double fs_ppm;
    uint32_t cls[4];    // runs classified as [0]=invalid, [1]=1T, [2]=2T, [3]=3T
    uint32_t marginal;  // runs further than 0.25 T from the nearest k*T

    // framing
    uint32_t subframes;
    uint32_t n_b, n_m, n_w;
    uint32_t parity_err, bit_err, preamble_err, sync_loss, seq_err;
    uint32_t block_ok, block_bad; // B-to-B spacing == 192 frames / != 192
    double coverage;              // fraction of the edge span covered by decoded subframes

    // payload
    uint32_t peak[2];     // max |sample| (24-bit) for channel A / B, parity-OK subframes
    uint32_t nonzero[2];
    uint32_t v_set;       // subframes with the validity bit set (V=1: not suitable for conversion)
    bool cs_valid;
    uint8_t cs[24];       // channel status, channel A, 192 bits, byte n bit k = CS bit 8n+k

    spdif_verdict_t verdict;
    const char *reason;
} spdif_result_t;

void spdif_analyze(const uint32_t *buf, uint32_t nwords, double sample_hz, bool overflow,
                   spdif_result_t *r);
const char *spdif_verdict_name(spdif_verdict_t v);
void spdif_print(const spdif_result_t *r, uint32_t seq);
void spdif_print_histogram(const spdif_result_t *r);

#endif
