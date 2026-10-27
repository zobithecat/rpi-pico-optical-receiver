#!/bin/sh
# Root part of the S/PDIF pipeline setup. Run on the Pi:  sudo sh ~/pi_pipeline/deploy/install.sh
# (The WirePlumber rule that keeps PipeWire off the MAYA is a user file and is
#  installed separately without sudo: ~/.config/wireplumber/wireplumber.conf.d/51-disable-maya.conf)
set -e
here=$(cd "$(dirname "$0")" && pwd)

echo "== 1/3 python3-alsaaudio (system package, replaces the unpacked copy in ~/tools/pyalsa)"
apt-get install -y python3-alsaaudio

echo "== 2/3 systemd unit (User=pi, SCHED_FIFO 40, LimitRTPRIO=95, restart forever)"
install -m 0644 "$here/spdif-pipeline.service" /etc/systemd/system/spdif-pipeline.service
systemctl daemon-reload

echo "== 3/3 enable at boot and start now"
systemctl enable --now spdif-pipeline.service
sleep 3
systemctl --no-pager --lines=8 status spdif-pipeline.service || true
