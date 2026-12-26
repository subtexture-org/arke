#!/usr/bin/env bash
# Keep a Colab forge node running while Horae has pictures to render, and stop it when
# it has none.
#   1. Wait until horaed reports pictures queued (GET $HORAE/horae/health, images.queued).
#   2. Ask Colab for a card, in $CARDS order, again every $RETRY_S seconds until one is
#      free. Colab answers 503 at once when a card type is full.
#   3. Run one kernel cell in the background (make_cell.py): setup.sh, then hold the
#      kernel busy while Forge runs.
#   4. Every minute read Arke ($ARKE/arke/health) and horaed. After IDLE_MIN minutes with
#      no pictures queued: colab stop, back to 1. If Colab ends the session itself, or
#      the node leaves Arke's pool for 5 minutes: back to 1.
# Kernel cells only: `colab ssh` is refused (HTTP 403) on GPU runtimes.
# SLOT=N lets several supervisors run at once: each names its sessions and its node with
# -sN and watches only its own node. Without SLOT the names carry no suffix.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
export COLAB_CLI_ASSIGN_RETRIES=0
C="${COLAB:-colab} --auth=adc"
HORAE="${HORAE:-http://127.0.0.1:7405}"
ARKE="${ARKE:-http://127.0.0.1:7407}"
STATE="${STATE:-$HOME/.local/state/arke/colab-forge}"
IDLE_MIN="${IDLE_MIN:-20}"
RETRY_S="${RETRY_S:-120}"
CARDS="${CARDS:-G4;H100;A100 --high-mem;A100;L4}"
NODE_SUFFIX="${SLOT:+s$SLOT}"
export FORGE_API_AUTH_FILE TS_AUTHKEY_FILE NODE_SUFFIX
: "${FORGE_API_AUTH_FILE:?}" "${TS_AUTHKEY_FILE:?}"
mkdir -p "$STATE"; chmod 700 "$STATE"
ts() { date '+%F %T'; }
queued() { curl -s -m 10 "$HORAE/horae/health" | python3 -c 'import json,sys; print(json.load(sys.stdin)["images"]["queued"])' 2>/dev/null || echo "?"; }
# This supervisor's node: a colab node whose name ends in -sN for SLOT=N, or one with no
# -sN suffix when SLOT is unset.
in_pool() { curl -s -m 10 "$ARKE/arke/health" | python3 -c '
import json, os, re, sys
suf = os.environ.get("NODE_SUFFIX", "")
mine = lambda n: "colab" in n and (n.endswith("-" + suf) if suf else not re.search(r"-s[0-9]+$", n))
print(sum(1 for n in json.load(sys.stdin)["pool"] if mine(n)))' 2>/dev/null || echo "?"; }
active() { $C usage 2>&1 | grep -o 'Active assignments: [0-9]*' | tr -dc 0-9; }
name_of() { echo "forge-$(echo "$1" | tr -d ' -' | tr 'A-Z' 'a-z')${NODE_SUFFIX:+-$NODE_SUFFIX}"; }

while true; do
    said=0
    while true; do
        q=$(queued); [ "$q" != "?" ] && [ "$q" -gt 0 ] && break
        [ $said -eq 0 ] && { echo "$(ts) no pictures queued in horae; waiting"; said=1; }
        sleep 60
    done
    echo "$(ts) horae has $q pictures queued; asking for a card"
    IFS=';' read -ra tries <<< "$CARDS"
    for t in "${tries[@]}"; do $C stop -s "$(name_of "$t")" >/dev/null 2>&1; done

    S=; n=0
    while [ -z "$S" ]; do
        for t in "${tries[@]}"; do
            set -- $t
            if $C new -s "$(name_of "$t")" --gpu "$@" 2>&1 | grep -q 'Session READY'; then
                S=$(name_of "$t"); echo "$(ts) assigned: $t ($($C usage 2>&1 | grep -o 'Usage rate: [0-9.]*/hr'))"; break
            fi
        done
        [ -n "$S" ] && break
        n=$((n+1)); [ $((n % 15)) -eq 1 ] && echo "$(ts) no card free yet (round $n); asking every ${RETRY_S}s"
        sleep "$RETRY_S"
    done

    LOG="$STATE/cell-$S-$(date +%m%d-%H%M).log"
    CELLPY="$STATE/cell-$S.py"
    python3 "$HERE/make_cell.py" "$CELLPY"
    $C exec -s "$S" --timeout 0 -f "$CELLPY" > "$LOG" 2>&1 &
    CELL=$!
    sleep 20; rm -f "$CELLPY"
    echo "$(ts) setup running on $S (log $LOG)"

    up=0
    for i in $(seq 1 60); do
        sleep 30
        [ "$(in_pool)" = 1 ] && { up=1; break; }
        grep -q '^STOP' "$LOG" && break
    done
    grep -a -E '^stage: (hardware|torch|tailnet|models ready|ready)' "$LOG" | sed "s/^/$(ts) /"
    if [ $up -eq 0 ]; then
        echo "$(ts) $S did not join Arke's pool in 30 min; stopping it. $(grep -a '^STOP' "$LOG" | tail -1)"
        $C stop -s "$S" >/dev/null 2>&1; kill $CELL 2>/dev/null
        sleep "$RETRY_S"; continue
    fi
    echo "$(ts) $S is in Arke's pool"

    idle=0; gone=0
    while true; do
        sleep 60
        p=$(in_pool); q=$(queued)
        if [ "$p" = 1 ]; then gone=0; else gone=$((gone+1)); fi
        if [ $gone -ge 5 ]; then
            echo "$(ts) $S left Arke's pool; stopping it. $(grep -a -E '^(heartbeat|STOP)' "$LOG" | tail -1)"
            [ "$(active)" != 0 ] && $C stop -s "$S" >/dev/null 2>&1
            kill $CELL 2>/dev/null; break
        fi
        if [ "$q" = 0 ]; then idle=$((idle+1)); else idle=0; fi
        if [ $idle -ge $IDLE_MIN ]; then
            echo "$(ts) no pictures queued for $IDLE_MIN min; stopping $S"
            $C stop -s "$S" 2>&1 | grep -v -E 'new version|colab update|silence'
            kill $CELL 2>/dev/null
            break
        fi
    done
done
