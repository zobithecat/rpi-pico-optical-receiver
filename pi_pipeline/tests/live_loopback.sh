#!/bin/sh
# Live test on the Pi: the MAYA optical output carries an IEC 61937 file on
# FL/FR (looped back into the TORX/Pico), while the pipeline plays its decoded
# output on the same MAYA through dmix with FL/FR muted, so the bitstream stays
# intact. The pipeline output is also tapped to a file and checked against a
# reference decode.
#
# usage: live_loopback.sh <spdif.raw> <orig.ac3|orig.dts> <seconds> [sim_drift_ppm]
# env: SKIP=<s> analysis start, DSPCFG=<file> DSP config (default /tmp/live_dsp.json, created with defaults)
# The decode check uses the pre-DSP tap; the post-DSP tap is left in /tmp/pipeline_tap_post.f32.
# needs: pcm.mayamix (dmix on the MAYA, 6ch S24_3LE) in ~/.asoundrc
set -e
here=$(cd "$(dirname "$0")" && pwd)
spdif=$1; orig=$2; secs=$3; drift=${4:-0}
export PYTHONPATH="$(dirname "$(find "$HOME/tools/pyalsa" -name 'alsaaudio*.so' | head -1)")${PYTHONPATH:+:$PYTHONPATH}"
tap=/tmp/pipeline_tap.f32
rm -f "$tap"

# the dmix definition lives in ~/.asoundrc, which has been seen to disappear
# (desktop session); (re)create it if missing
if ! aplay -L 2>/dev/null | grep -qx mayamix; then
    cat >> "$HOME/.asoundrc" <<'ASOUND'
# added by pi_pipeline/tests/live_loopback.sh: dmix on the MAYA for loopback tests
pcm.mayamix {
    type dmix
    ipc_key 52107
    ipc_perm 0660
    slave {
        pcm "hw:CARD=U5,DEV=0"
        channels 6
        rate 48000
        format S24_3LE
        period_size 240
        buffer_size 1440
    }
}
ASOUND
    echo "created pcm.mayamix in ~/.asoundrc"
fi

# source: 6ch S24_3LE, FL/FR = IEC 61937 words, other channels silent, looped
python3 - "$spdif" "$((secs + 15))" <<'EOF' | aplay -q -D mayamix -c 6 -r 48000 -f S24_3LE -t raw &
import sys, array
d = open(sys.argv[1], "rb").read(); d = d[: len(d) // 4 * 4]
w = array.array("h"); w.frombytes(d); n = len(w) // 2
blk = bytearray(n * 18)
b = w.tobytes()
for c in (0, 1):
    blk[c * 3 + 1::18] = b[c * 2::4]
    blk[c * 3 + 2::18] = b[c * 2 + 1::4]
need = int(sys.argv[2]) * 48000 * 18
out = sys.stdout.buffer
while need > 0:
    out.write(blk[: min(len(blk), need)]); need -= len(blk)
EOF
src=$!
sleep 2
if ! kill -0 "$src" 2>/dev/null; then echo "source player failed to start" >&2; exit 1; fi
python3 "$here/../pipeline.py" --device mayamix --format S24_3LE --mute-out FL,FR --http off --open-timeout 10 \
    --dsp-config "${DSPCFG:-/tmp/live_dsp.json}" --tap-post /tmp/pipeline_tap_post.f32 \
    --tap "$tap" --seconds "$secs" --sim-drift-ppm "$drift" --status-every 5
kill $src 2>/dev/null || true
wait 2>/dev/null || true
loop_s=$(python3 -c "import os,sys; print(os.path.getsize(sys.argv[1]) // 4 / 48000)" "$spdif")
python3 "$here/analyze_tap.py" "$tap" "$orig" --skip-s "${SKIP:-3}" --loop-s "$loop_s"
