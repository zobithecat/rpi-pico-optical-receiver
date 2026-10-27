// Pico 2 (RP2350) + TORX147L optical input diagnostic and S/PDIF streamer.
//
// TORX147L OUT -> GP2.
//
// Diagnostic mode (default): a PIO state machine samples GP2 once per clk_sys
// cycle (200 MHz, 5 ns) and DMA stores a contiguous 2,097,152-sample window
// (10.49 ms). The window is analysed for BMC timing, preambles, parity and
// 192-frame block structure. Only a capture passing all checks is reported as
// "VALID S/PDIF"; anything else with edges is "INPUT ACTIVITY".
//
// Stream mode ('s'): the cell length is measured with one diagnostic capture,
// then bmc_runlen.pio measures every run at 8 PIO cycles per cell, DMA writes
// the run codes into a 32 KiB ring, core 1 decodes subframes, and core 0 sends
// one little-endian uint32 per frame (16-bit word A | word B << 16, i.e. raw
// s16le stereo) over USB CDC until 'x' is received. The binary data follows a
// "STREAM START ...\n" line and is followed by "\nSTREAM END ...\n".
//
// USB serial commands: 'h' = print run-length histogram of the last capture,
//                      'p' = pause/resume periodic capture,
//                      's' = start streaming, 'x' = stop streaming,
//                      't' / 'T' = 10 s / 60 s USB throughput test.
//
// Hang diagnostics: the hardware watchdog reboots the chip if the main loop
// stalls for 4 s. The current loop stage, capture number and edge count are
// kept in watchdog scratch registers (they survive a watchdog reboot) and
// printed after the reboot. The on-board LED toggles once per capture.

#include <stdio.h>

#include "hardware/clocks.h"
#include "hardware/dma.h"
#include "hardware/pio.h"
#include "hardware/watchdog.h"
#include "pico/multicore.h"
#include "pico/stdio/driver.h"
#include "pico/stdio_usb.h"
#include "pico/stdlib.h"
#include "tusb.h"

#include "bmc_runlen.pio.h"
#include "sampler.pio.h"
#include "spdif_analyze.h"
#include "spdif_stream.h"

#define INPUT_PIN 2u
#define SYS_CLOCK_KHZ 200000u
#define CAPTURE_WORDS 65536u // 2,097,152 samples, 256 KiB
#define CAPTURE_PERIOD_MS 1000u
#define WATCHDOG_MS 4000u

#define RUN_RING_BITS 15u                        // 32 KiB, DMA ring wrap
#define RUN_RING_WORDS (1u << (RUN_RING_BITS - 2)) // 8192 words = 49,152 runs (~12.8 ms at 48 kHz)
#define FRAME_RING_LEN 16384u                    // ~341 ms at 48 kHz
#define CYCLES_PER_CELL 8.0

#define STAGE_MAGIC 0x5d1f0000u
enum { STAGE_IDLE = 1, STAGE_CAPTURE, STAGE_ANALYZE, STAGE_PRINT, STAGE_STREAM };
static const char *const stage_names[] = {"?", "idle", "capture", "analyze", "print", "stream"};

static uint32_t capture_buf[CAPTURE_WORDS];
static uint32_t run_ring[RUN_RING_WORDS] __attribute__((aligned(1u << RUN_RING_BITS)));
static uint32_t frame_ring[FRAME_RING_LEN];

static PIO pio = pio0;
static uint sm;
static int dma_chan;

static uint sm_run;
static uint run_offset;
static int run_dma;
static sstream_t ss;
static volatile uint32_t dma_laps;
static volatile bool stream_active;
static volatile bool core1_running;
static volatile uint32_t run_overruns;
static volatile uint64_t core1_busy_us;

static inline void set_stage(uint32_t stage) {
    watchdog_hw->scratch[0] = STAGE_MAGIC | stage;
}

static void report_previous_reset(void) {
    uint32_t s0 = watchdog_hw->scratch[0];
    if (watchdog_enable_caused_reboot() && (s0 & 0xffff0000u) == STAGE_MAGIC) {
        uint32_t st = s0 & 0xffffu;
        printf("!! WATCHDOG RESET: main loop stalled in stage '%s' at capture #%lu "
               "(previous capture: edges=%lu, analyze %lu ms, print %lu ms)\n",
               st < 6 ? stage_names[st] : "?", (unsigned long)watchdog_hw->scratch[1],
               (unsigned long)watchdog_hw->scratch[2], (unsigned long)watchdog_hw->scratch[3] >> 16,
               (unsigned long)watchdog_hw->scratch[3] & 0xffffu);
    }
    for (int i = 0; i < 4; i++) watchdog_hw->scratch[i] = 0;
}

static bool capture(void) {
    pio_sm_set_enabled(pio, sm, false);
    pio_sm_clear_fifos(pio, sm);
    pio_sm_restart(pio, sm);
    pio->fdebug = 1u << (PIO_FDEBUG_RXSTALL_LSB + sm);

    dma_channel_config c = dma_channel_get_default_config(dma_chan);
    channel_config_set_transfer_data_size(&c, DMA_SIZE_32);
    channel_config_set_read_increment(&c, false);
    channel_config_set_write_increment(&c, true);
    channel_config_set_dreq(&c, pio_get_dreq(pio, sm, false));
    dma_channel_configure(dma_chan, &c, capture_buf, &pio->rxf[sm], CAPTURE_WORDS, true);

    pio_sm_set_enabled(pio, sm, true);
    dma_channel_wait_for_finish_blocking(dma_chan);
    pio_sm_set_enabled(pio, sm, false);

    // RXSTALL is set if the SM tried to push into a full RX FIFO, i.e. samples were dropped.
    return (pio->fdebug & (1u << (PIO_FDEBUG_RXSTALL_LSB + sm))) != 0;
}

// ---------------------------------------------------------------------------
// Stream mode

static void run_dma_irq(void) {
    if (dma_hw->ints1 & (1u << run_dma)) {
        dma_hw->ints1 = 1u << run_dma;
        dma_laps++;
    }
}

// Words written by the self-retriggering ring DMA since stream start.
static uint32_t __not_in_flash_func(run_words_produced)(void) {
    uint32_t laps, rem;
    do {
        laps = dma_laps;
        rem = dma_hw->ch[run_dma].transfer_count & 0x0fffffffu;
    } while (laps != dma_laps);
    return laps * RUN_RING_WORDS + (RUN_RING_WORDS - rem);
}

static void __not_in_flash_func(core1_main)(void) {
    for (;;) {
        while (!stream_active) tight_loop_contents();
        core1_running = true;
        uint32_t consumed = 0;
        while (stream_active) {
            int32_t avail = (int32_t)(run_words_produced() - consumed);
            if (avail <= 0) continue;
            if ((uint32_t)avail > RUN_RING_WORDS - 256u) {
                run_overruns++;
                consumed += (uint32_t)avail;
                sstream_resync(&ss);
                continue;
            }
            uint64_t t0 = time_us_64();
            while (avail--) sstream_feed_word(&ss, run_ring[consumed++ & (RUN_RING_WORDS - 1u)]);
            core1_busy_us += time_us_64() - t0;
        }
        core1_running = false;
    }
}

static void stream(double sample_hz, spdif_result_t *res) {
    // 1. measure the cell length with the diagnostic sampler
    bool ok = false;
    for (int i = 0; i < 20 && !ok; i++) {
        watchdog_update();
        bool ov = capture();
        spdif_analyze(capture_buf, CAPTURE_WORDS, sample_hz, ov, res);
        ok = res->t_ok && res->fs_std && res->subframes > 0;
        if (!ok) sleep_ms(250);
    }
    if (!ok) {
        printf("STREAM FAIL: no S/PDIF found (%s)\n", spdif_verdict_name(res->verdict));
        return;
    }
    float clkdiv = (float)(res->t_samples / CYCLES_PER_CELL);
    if (clkdiv < 1.0f) {
        printf("STREAM FAIL: cell %.2f clk_sys cycles is too short for 8 cycles/cell\n", res->t_samples);
        return;
    }

    // 2. start PIO run counter + ring DMA + core 1 decoder
    sstream_init(&ss, frame_ring, FRAME_RING_LEN);
    dma_laps = 0;
    run_overruns = 0;
    core1_busy_us = 0;
    bmc_runlen_program_init(pio, sm_run, run_offset, INPUT_PIN, clkdiv);
    pio_sm_clear_fifos(pio, sm_run);

    dma_channel_config c = dma_channel_get_default_config(run_dma);
    channel_config_set_transfer_data_size(&c, DMA_SIZE_32);
    channel_config_set_read_increment(&c, false);
    channel_config_set_write_increment(&c, true);
    channel_config_set_ring(&c, true, RUN_RING_BITS);
    channel_config_set_dreq(&c, pio_get_dreq(pio, sm_run, false));
    dma_channel_configure(run_dma, &c, run_ring, &pio->rxf[sm_run],
                          dma_encode_transfer_count_with_self_trigger(RUN_RING_WORDS), true);
    dma_channel_set_irq1_enabled(run_dma, true);
    irq_set_enabled(DMA_IRQ_1, true);

    pio->fdebug = 1u << (PIO_FDEBUG_RXSTALL_LSB + sm_run);
    stream_active = true;
    pio_sm_set_enabled(pio, sm_run, true);

    printf("STREAM START fs=%.1f std=%lu T=%.3f ns clkdiv=%.4f format=s16le-stereo\n", res->fs_hz,
           (unsigned long)res->fs_std, res->t_samples * 1e9 / sample_hz, clkdiv);
    stdio_flush();

    // 3. drain decoded frames to USB until 'x'
    uint64_t t_start = time_us_64();
    uint32_t sent = 0, led = 0;
    set_stage(STAGE_STREAM);
    for (;;) {
        watchdog_update();
        if (getchar_timeout_us(0) == 'x') break;
        uint32_t n = sstream_available(&ss);
        if (!n) continue;
        uint32_t rd = ss.rd & (FRAME_RING_LEN - 1u);
        uint32_t contig = FRAME_RING_LEN - rd;
        uint32_t space = tud_cdc_write_available() / 4u;
        if (n > contig) n = contig;
        if (n > space) n = space;
        if (!n) continue;
        stdio_usb.out_chars((const char *)&frame_ring[rd], (int)(n * 4u));
        ss.rd += n;
        sent += n;
        if (sent - led >= 48000u) { led = sent; gpio_xor_mask(1u << PICO_DEFAULT_LED_PIN); }
    }

    // 4. stop and report
    stream_active = false;
    while (core1_running) tight_loop_contents();
    pio_sm_set_enabled(pio, sm_run, false);
    dma_channel_set_irq1_enabled(run_dma, false);
    dma_channel_abort(run_dma);
    bool rx_stall = (pio->fdebug & (1u << (PIO_FDEBUG_RXSTALL_LSB + sm_run))) != 0;
    double secs = (time_us_64() - t_start) / 1e6;
    const sstream_stats_t *st = &ss.st;
    stdio_flush();
    printf("\nSTREAM END secs=%.2f frames_sent=%lu frames=%lu subframes=%lu B=%lu runs=%lu invalid=%lu "
           "parity_err=%lu bit_err=%lu pre_err=%lu sync_loss=%lu seq_err=%lu frame_overruns=%lu "
           "run_overruns=%lu pio_rxstall=%d core1_busy=%.1f%%\n",
           secs, (unsigned long)sent, (unsigned long)st->frames, (unsigned long)st->subframes,
           (unsigned long)st->n_b, (unsigned long)st->runs, (unsigned long)st->invalid_runs,
           (unsigned long)st->parity_err, (unsigned long)st->bit_err,
           (unsigned long)st->preamble_err, (unsigned long)st->sync_loss,
           (unsigned long)st->seq_err, (unsigned long)st->frame_overruns,
           (unsigned long)run_overruns, rx_stall ? 1 : 0, 100.0 * core1_busy_us / 1e6 / secs);
}

// ---------------------------------------------------------------------------
// USB throughput test: an incrementing uint32 counter is sent as fast as the CDC
// FIFO accepts it, through the same out_chars path as stream mode, so the host
// can measure the link ceiling and check for loss. Binary data follows
// "TPUT START ...\n" and is followed by "\nTPUT END ...\n".

static void throughput_test(uint32_t seconds) {
    static uint32_t buf[256];
    uint32_t ctr = 0;
    uint64_t bytes = 0, max_stall_us = 0;
    printf("TPUT START seconds=%lu\n", (unsigned long)seconds);
    stdio_flush();
    set_stage(STAGE_STREAM);
    uint64_t t0 = time_us_64(), last = t0, end = t0 + (uint64_t)seconds * 1000000u;
    for (;;) {
        watchdog_update();
        uint64_t now = time_us_64();
        if (now >= end) break;
        uint32_t n = tud_cdc_write_available() / 4u;
        if (!n) {
            if (now - last > max_stall_us) max_stall_us = now - last;
            continue;
        }
        if (n > 256u) n = 256u;
        for (uint32_t i = 0; i < n; i++) buf[i] = ctr++;
        stdio_usb.out_chars((const char *)buf, (int)(n * 4u));
        bytes += n * 4u;
        last = time_us_64();
    }
    double secs = (time_us_64() - t0) / 1e6;
    stdio_flush();
    printf("\nTPUT END bytes=%llu words=%lu secs=%.3f rate=%.1f KB/s (%.0f s16-stereo frames/s) "
           "max_stall_ms=%.1f\n",
           (unsigned long long)bytes, (unsigned long)ctr, secs, bytes / secs / 1000.0,
           bytes / 4.0 / secs, max_stall_us / 1000.0);
}

// ---------------------------------------------------------------------------

int main(void) {
    // 200 MHz gives the core 1 decoder headroom for DTS-density streams at 48 kHz
    // (~88% busy at 150 MHz with AC-3); the diagnostic sampler follows clk_sys.
    set_sys_clock_khz(SYS_CLOCK_KHZ, true);
    stdio_init_all();

    gpio_init(INPUT_PIN);
    gpio_set_dir(INPUT_PIN, GPIO_IN);
    gpio_disable_pulls(INPUT_PIN); // TORX147L drives the line; no pull
    pio_gpio_init(pio, INPUT_PIN);

    sm = pio_claim_unused_sm(pio, true);
    uint offset = pio_add_program(pio, &sampler_program);
    sampler_program_init(pio, sm, offset, INPUT_PIN);
    dma_chan = dma_claim_unused_channel(true);

    sm_run = pio_claim_unused_sm(pio, true);
    run_offset = pio_add_program(pio, &bmc_runlen_program);
    run_dma = dma_claim_unused_channel(true);
    irq_set_exclusive_handler(DMA_IRQ_1, run_dma_irq);
    multicore_launch_core1(core1_main);

    double sample_hz = (double)clock_get_hz(clk_sys); // clkdiv = 1

    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);

    sleep_ms(1500);
    printf("\npico2_torx147l_diagnostic v3.1 (PIO+DMA, stream, tput) | GP%u | clk_sys=%.3f MHz | "
           "window=%u samples\n",
           INPUT_PIN, sample_hz / 1e6, CAPTURE_WORDS * 32u);
    report_previous_reset();
    watchdog_enable(WATCHDOG_MS, true);

    static spdif_result_t res;
    uint32_t seq = 0;
    uint32_t counts[5] = {0};
    uint32_t analyze_ms = 0, print_ms = 0;
    bool paused = false;
    absolute_time_t next = get_absolute_time();

    for (;;) {
        watchdog_update();
        set_stage(STAGE_IDLE);
        int ch = getchar_timeout_us(0);
        if (ch == 'h') spdif_print_histogram(&res);
        else if (ch == 'p') { paused = !paused; printf(paused ? "paused\n" : "resumed\n"); }
        else if (ch == 's') { stream(sample_hz, &res); next = get_absolute_time(); }
        else if (ch == 't' || ch == 'T') { throughput_test(ch == 't' ? 10u : 60u); next = get_absolute_time(); }

        if (paused || absolute_time_diff_us(get_absolute_time(), next) > 0) {
            sleep_ms(5);
            continue;
        }
        next = delayed_by_ms(next, CAPTURE_PERIOD_MS);
        gpio_xor_mask(1u << PICO_DEFAULT_LED_PIN);
        watchdog_hw->scratch[1] = ++seq;

        set_stage(STAGE_CAPTURE);
        bool overflow = capture();

        set_stage(STAGE_ANALYZE);
        absolute_time_t t0 = get_absolute_time();
        spdif_analyze(capture_buf, CAPTURE_WORDS, sample_hz, overflow, &res);
        absolute_time_t t1 = get_absolute_time();
        analyze_ms = (uint32_t)(absolute_time_diff_us(t0, t1) / 1000);
        watchdog_hw->scratch[2] = res.transitions;
        counts[res.verdict]++;
        watchdog_update();

        set_stage(STAGE_PRINT);
        spdif_print(&res, seq);
        printf("  totals: valid=%lu errors=%lu activity=%lu nosignal=%lu overflow=%lu | "
               "analyze %lu ms, prev print %lu ms\n",
               (unsigned long)counts[SPDIF_VALID], (unsigned long)counts[SPDIF_WITH_ERRORS],
               (unsigned long)counts[SPDIF_INPUT_ACTIVITY], (unsigned long)counts[SPDIF_NO_SIGNAL],
               (unsigned long)counts[SPDIF_CAPTURE_OVERFLOW], (unsigned long)analyze_ms,
               (unsigned long)print_ms);
        print_ms = (uint32_t)(absolute_time_diff_us(t1, get_absolute_time()) / 1000);
        watchdog_hw->scratch[3] = (analyze_ms << 16) | (print_ms & 0xffffu);
    }
}
