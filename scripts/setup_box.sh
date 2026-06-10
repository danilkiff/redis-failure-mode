#!/usr/bin/env bash
# Idempotent setup for the failure-mode lab. Run from the repo root on the Linux box.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"

echo "== repo: $ROOT =="

# --- python venv ---------------------------------------------------------------
if [[ ! -d .venv ]]; then
  echo "== creating venv =="
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt
echo "== python deps installed: $(python --version) =="

# --- kernel modules for the crash primitive ------------------------------------
echo "== loading device-mapper modules =="
sudo modprobe dm-log-writes
sudo modprobe dm-flakey
sudo modprobe brd rd_nr=0 2>/dev/null || sudo modprobe brd || true   # ramdisk for fast loop backing

# --- container images ----------------------------------------------------------
# Pulled lazily by adapters too; pre-pull the common ones to make first runs fast.
PULL="${1:-core}"
pull() { echo "  pull $1"; docker pull -q "$1" >/dev/null 2>&1 || echo "  WARN: pull failed for $1"; }
case "$PULL" in
  core)
    pull redis:7.4.9-alpine
    pull valkey/valkey:8.1.8-alpine
    ;;
  all)
    pull redis:7.4.9-alpine
    pull valkey/valkey:8.1.8-alpine
    pull eqalpha/keydb:x86_64_v6.3.4
    pull quay.io/coreos/etcd:v3.5.17
    pull zookeeper:3.9.5
    pull hashicorp/consul:1.20.6
    ;;
  none) : ;;
esac

echo "== setup complete =="
echo "   activate with: source $ROOT/.venv/bin/activate"
