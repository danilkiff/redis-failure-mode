#!/usr/bin/env bash
# Privileged device-mapper plumbing for the honest power-loss test. Run via sudo.
#
#   sudo crashdev.sh setup  [data_mb] [log_mb]   create loop devs + dm-log-writes + ext4 + mount
#   sudo crashdev.sh mark   <name>               insert a mark into the log at this instant
#   sudo crashdev.sh replay <mark|last-flush> <markname>   reconstruct crash state onto a fresh dev
#   sudo crashdev.sh teardown                    unmount, remove dm, detach loops, delete images
#
# The live filesystem is mounted at $WORK/mnt; the reconstructed crash image at $WORK/replay.
set -euo pipefail

WORK=/var/tmp/rfm-crash
DM=rfm-lw
REPO="$(cd "$(dirname "$0")/.." && pwd)"

sub="${1:-}"; shift || true

case "$sub" in
setup)
  data_mb="${1:-1024}"; log_mb="${2:-3072}"
  mkdir -p "$WORK"
  rm -f "$WORK"/*.img "$WORK"/*.loop
  truncate -s "${data_mb}M" "$WORK/data.img"
  truncate -s "${log_mb}M"  "$WORK/log.img"
  DATA=$(losetup --find --show "$WORK/data.img")
  LOG=$(losetup --find --show "$WORK/log.img")
  echo "$DATA" > "$WORK/data.loop"; echo "$LOG" > "$WORK/log.loop"
  echo "$data_mb" > "$WORK/data.mb"
  sectors=$(( data_mb * 1024 * 1024 / 512 ))
  dmsetup create "$DM" --table "0 $sectors log-writes $DATA $LOG"
  mkfs.ext4 -q -F "/dev/mapper/$DM"
  mkdir -p "$WORK/mnt"
  mount "/dev/mapper/$DM" "$WORK/mnt"
  chmod 777 "$WORK/mnt"
  echo "READY mnt=$WORK/mnt"
  ;;

mark)
  name="${1:?mark name}"
  dmsetup message "$DM" 0 mark "$name"
  echo "MARKED $name"
  ;;

replay)
  upto="${1:-mark}"; mark="${2:-CRASH}"
  # quiesce the live fs first: any remaining dirty (un-fsynced) pages flush *after* the mark
  # and are therefore excluded from the replay — exactly what a power cut would drop.
  umount "$WORK/mnt" 2>/dev/null || true
  data_mb=$(cat "$WORK/data.mb")
  rm -f "$WORK/replay.img"
  truncate -s "${data_mb}M" "$WORK/replay.img"   # sparse zeros
  REPLAY=$(losetup --find --show "$WORK/replay.img")
  echo "$REPLAY" > "$WORK/replay.loop"
  LOG=$(cat "$WORK/log.loop")
  SS=$(blockdev --getss "$(cat "$WORK/data.loop")" 2>/dev/null || echo 512)
  python3 "$REPO/harness/replay_log.py" --log "$LOG" --replay "$REPLAY" --end-mark "$mark" --upto "$upto" --sectorsize "$SS"
  mkdir -p "$WORK/replay"
  mount "$REPLAY" "$WORK/replay"        # triggers ext4 journal recovery, like a real reboot
  chmod 777 "$WORK/replay"
  echo "REPLAYED mnt=$WORK/replay"
  ;;

teardown)
  umount "$WORK/mnt" 2>/dev/null || true
  umount "$WORK/replay" 2>/dev/null || true
  dmsetup remove "$DM" 2>/dev/null || true
  for l in data.loop log.loop replay.loop; do
    [ -f "$WORK/$l" ] && losetup -d "$(cat "$WORK/$l")" 2>/dev/null || true
  done
  rm -rf "$WORK"
  echo "TORN DOWN"
  ;;

*)
  echo "usage: $0 {setup|mark|replay|teardown} ..." >&2; exit 2;;
esac
