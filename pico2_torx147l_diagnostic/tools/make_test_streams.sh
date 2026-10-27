#!/bin/sh
# Regenerate the round-trip test material in roundtrip/:
#   src51.wav      20 s 5.1(side) sines at 48 kHz (note: the join filter puts
#                  input 0 (440 Hz) on FC, so FL=554 FR=659 FC=440 LFE=60 SL=880 SR=1046)
#   orig.ac3       AC-3 5.1 448 kb/s
#   orig.dts       DTS 5.1 (ffmpeg dca encoder, 1411.2 kb/s, 512-sample frames)
#   *_spdif.raw    IEC 61937 wraps (s16le stereo 48 kHz) to play on the optical output
set -e
cd "$(dirname "$0")/../roundtrip"
ff="ffmpeg -hide_banner -loglevel error -y"
$ff -f lavfi -i "sine=f=440:r=48000:d=20" -f lavfi -i "sine=f=554:r=48000:d=20" \
    -f lavfi -i "sine=f=659:r=48000:d=20" -f lavfi -i "sine=f=60:r=48000:d=20" \
    -f lavfi -i "sine=f=880:r=48000:d=20" -f lavfi -i "sine=f=1046:r=48000:d=20" \
    -filter_complex "[0][1][2][3][4][5]join=inputs=6:channel_layout=5.1(side)[a]" -map "[a]" src51.wav
$ff -i src51.wav -c:a ac3 -b:a 448k orig.ac3
$ff -i src51.wav -c:a dca -strict -2 orig.dts
$ff -i orig.ac3 -c copy -f spdif ac3_spdif.raw
$ff -i orig.dts -c copy -f spdif dts_spdif.raw
ls -l src51.wav orig.ac3 orig.dts ac3_spdif.raw dts_spdif.raw
