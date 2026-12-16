#!/usr/bin/env bash
# Reads an exported run with tshark and compares it with the lab's own numbers.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$here/rudp.lua" "$work"  # Ubuntu does not let tshark read from a home folder
cd "$work"

netlab run --profile lossy --window 16 --save run.json --json > summary.json
netlab export run.json run.pcapng
number() { python3 -c "import json; print(json.load(open('summary.json'))['$1'])"; }
read_with() { tshark -X "lua_script:$work/rudp.lua" -r run.pcapng "$@"; }

packets=$(read_with | wc -l)
data=$(read_with -Y 'nlrudp.type == 3' | wc -l)
lost=$(read_with -Y 'frame.comment contains "Lost on the link"' | wc -l)
bad=$(read_with -o udp.check_checksum:TRUE -o ip.check_checksum:TRUE \
  -Y '_ws.malformed || udp.checksum.status == 0 || ip.checksum.status == 0 || !nlrudp' | wc -l)
hash=$(read_with -Y 'nlrudp.type == 5' -T fields -e nlrudp.sha256 | head -1 | tr -d ':')

echo "tshark: $packets packets, $data with data, $lost lost, $bad malformed, hash $hash"
[ "$packets" = "$(number packets)" ]
[ "$data" = "$(number data_packets)" ]
[ "$lost" = "$(number dropped)" ]
[ "$bad" = 0 ]
[ "$hash" = "$(number sha256)" ]
echo "tshark agrees with the lab."
