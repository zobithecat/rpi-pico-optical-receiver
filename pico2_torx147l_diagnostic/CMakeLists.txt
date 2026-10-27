cmake_minimum_required(VERSION 3.13)

set(PICO_BOARD pico2 CACHE STRING "Board type")

include(pico_sdk_import.cmake)

project(pico2_torx147l_diagnostic C CXX ASM)
set(CMAKE_C_STANDARD 11)

pico_sdk_init()

add_executable(pico2_torx147l_diagnostic
    src/main.c
    src/spdif_analyze.c
    src/spdif_stream.c
)

pico_generate_pio_header(pico2_torx147l_diagnostic ${CMAKE_CURRENT_LIST_DIR}/src/sampler.pio)
pico_generate_pio_header(pico2_torx147l_diagnostic ${CMAKE_CURRENT_LIST_DIR}/src/bmc_runlen.pio)

# Larger CDC buffers so the ~192 KB/s s16le stream keeps up. TinyUSB only arms
# the OUT endpoint when the RX FIFO has EP_BUFSIZE free, so RX must be >= EP.
target_compile_definitions(pico2_torx147l_diagnostic PRIVATE
    CFG_TUD_CDC_TX_BUFSIZE=8192
    CFG_TUD_CDC_RX_BUFSIZE=1024
    CFG_TUD_CDC_EP_BUFSIZE=512
    # stream decoder hot path runs from SRAM (core 1 must keep up with ~3.8 M runs/s at 48 kHz)
    "SSTREAM_FAST=__attribute__((section(\".time_critical.sstream\")))"
)

target_link_libraries(pico2_torx147l_diagnostic
    pico_stdlib
    pico_multicore
    hardware_pio
    hardware_dma
    hardware_clocks
)

pico_enable_stdio_usb(pico2_torx147l_diagnostic 1)
pico_enable_stdio_uart(pico2_torx147l_diagnostic 0)

pico_add_extra_outputs(pico2_torx147l_diagnostic)
