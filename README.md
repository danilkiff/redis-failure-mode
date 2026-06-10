# redis-failure-mode

A reproducible lab that demonstrates **acknowledged-write loss** in Redis under two failure
classes — network-partition failover and single-node power loss — and runs the *same* fault
model against other KV stores (etcd, Valkey, KeyDB, ZooKeeper, Consul) to show how their
acknowledgement contract differs.

The methodology, fault model, and honesty caveats are in **[DESIGN.md](DESIGN.md)**.
Results and conclusions land in **findings.md** (generated from `results/`).

## Quickstart (on the Linux box)

```bash
cd ~/Github/redis-failure-mode
bash scripts/setup_box.sh           # venv + deps + kernel modules + pull core images
source .venv/bin/activate

# Phase 1 — Redis failover / split-brain data loss
python -m harness.runner --store redis --pinned 2 --routed 4 --partition-secs 8
```

A run prints a summary and writes `results/<timestamp>-<scenario>/` containing the full
operation history, the nemesis event log, the final store state, and `summary.json`.

The headline number is `lost_acked_writes`: members the store said `OK` to that are gone.

## Requirements

Linux with Docker, `iptables`, `nsenter`, device-mapper (`dm-log-writes`, `dm-flakey`), and
passwordless `sudo` for the network/crash fault injection. See `scripts/setup_box.sh`.

## Layout

```
harness/        the lab: lab.py, nemesis.py, workload.py, checker.py, runner.py, adapters/
analysis/       tables.sh — aggregate result tables from results/ (needs the duckdb CLI)
results/        per-run summary/config/events/final state (committed; raw histories gitignored)
```
