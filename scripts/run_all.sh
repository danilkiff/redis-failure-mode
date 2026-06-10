#!/usr/bin/env bash
# Report-grade batch: every failover and crash scenario, repeated, into results/.
# Sequential by necessity (shared static IPs / single rfm-net). Tolerant of individual failures.
#   bash scripts/run_all.sh [repeats]
set -uo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
REPEATS="${1:-3}"
LOG="results/run_all.log"
mkdir -p results
echo "=== run_all start $(date -u +%FT%TZ) repeats=$REPEATS ===" | tee -a "$LOG"

lost() { python3 -c "import json,sys;print('lost_acked_writes =', json.load(open(sys.argv[1]))['lost_acked_writes'])" "$1" 2>/dev/null || true; }
latest() { ls -dt results/*/ 2>/dev/null | head -1; }

runf() {  # failover: label + runner args
  local label="$1"; shift
  for i in $(seq 1 "$REPEATS"); do
    echo ">>> failover $label  (rep $i/$REPEATS)  $(date -u +%T)" | tee -a "$LOG"
    if python -m harness.runner "$@" >/dev/null 2>>"$LOG"; then
      d="$(latest)"; echo "    $(lost "$d/summary.json")  -> $d" | tee -a "$LOG"
    else
      echo "    FAILED (see $LOG)" | tee -a "$LOG"
    fi
  done
}

runc() {  # crash: store + config + extra
  local store="$1" config="$2"; shift 2
  for i in $(seq 1 "$REPEATS"); do
    echo ">>> crash $store/$config  (rep $i/$REPEATS)  $(date -u +%T)" | tee -a "$LOG"
    if python -m harness.crash_runner --store "$store" --config "$config" "$@" >/dev/null 2>>"$LOG"; then
      d="$(latest)"; echo "    $(lost "$d/summary.json")  -> $d" | tee -a "$LOG"
    else
      echo "    FAILED (see $LOG)" | tee -a "$LOG"
    fi
  done
}

FO="--pinned 2 --routed 4 --partition-after 5 --partition-secs 8 --post-heal-settle 12"

# --- failover / split-brain ----------------------------------------------------
runf redis-default    --store redis  $FO
runf redis-minrepl1   --store redis  $FO --min-replicas 1 --variant minrepl1
runf valkey           --store valkey $FO
runf keydb            --store keydb  $FO
runf etcd             --store etcd   $FO --ready-timeout 60
runf zookeeper        --store zookeeper --pinned 2 --routed 4 --partition-after 6 --partition-secs 9 --post-heal-settle 10 --ready-timeout 100
runf consul           --store consul    --pinned 2 --routed 4 --partition-after 6 --partition-secs 9 --post-heal-settle 12 --ready-timeout 80

# --- single-node crash / power loss --------------------------------------------
runc redis everysec --duration 12 --writers 6
runc redis always   --duration 12 --writers 6
runc redis rdb      --duration 12 --writers 6
runc etcd  wal      --duration 12 --writers 6

echo "=== run_all done $(date -u +%FT%TZ) ===" | tee -a "$LOG"
