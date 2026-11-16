#!/bin/sh
# Discovery probe for both powerline tool families. READ-ONLY: it never runs
# reset / restart / set-nmk / set-hfid.
#
# Usage: probe.sh [interface] [adapter-MAC]
#   interface    host interface (default: $PLC_IFACE or br0)
#   adapter-MAC  optional. Query one specific adapter instead of broadcast/closest.
#
# Output is raw so we can see exactly what your adapters return.

IFACE="${1:-${PLC_IFACE:-br0}}"
MAC="$2"

run() {
    echo
    echo "=================================================="
    echo "\$ $*"
    echo "=================================================="
    "$@" 2>&1
    echo "[exit code: $?]"
}

echo "Interface: $IFACE    Target adapter: ${MAC:-<broadcast / closest>}"
run ip -br link show "$IFACE"

# ------------------------------------------------------------------
# A. Broadcom adapters (pla-util)
# ------------------------------------------------------------------
PLA="pla-util --interface=$IFACE --timeout=2000"
[ -n "$MAC" ] && PLA="$PLA --pla=$MAC"

run pla-util --version
run $PLA discover                  # find adapters on the segment
run $PLA get-discover-list         # adapters and networks found
run $PLA get-network-info any      # stations, incl. other networks seen
run $PLA get-network-stats         # average PHY data rates
run $PLA get-station-info          # adapter details
run $PLA get-id-info
run $PLA get-hfid manufacturer
run $PLA get-hfid user
run $PLA get-capabilities

# ------------------------------------------------------------------
# B. Qualcomm adapters (open-plc-utils)
# ------------------------------------------------------------------
TARGET="${MAC:-broadcast}"
run plcID   -i "$IFACE" -t 2000 -A -S -U -N "$TARGET"
run plcstat -i "$IFACE" -t "$TARGET"
run plcstat -i "$IFACE" -m "$TARGET"
run plcrate -i "$IFACE" -n "$TARGET"
