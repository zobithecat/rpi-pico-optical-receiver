#!/bin/sh
# Builds and runs the API parsing test on the host, with ESP-IDF's copy of cJSON.
set -e
here=$(cd "$(dirname "$0")" && pwd)
idf=${IDF_PATH:-$HOME/esp/esp-idf}
out=${TMPDIR:-/tmp}/remote_host_test
cc -std=gnu17 -Wall -Wextra -Werror -I"$here/../main" -I"$idf/components/json/cJSON" \
   "$here/host_test.c" "$here/../main/api_parse.c" "$here/../main/ha_parse.c" "$idf/components/json/cJSON/cJSON.c" -lm -o "$out"
"$out" "$@"
