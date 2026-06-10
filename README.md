# redis-failure-mode

A reproducible lab that measures **acknowledged-write loss** — the store returns `OK`,
the data is gone after the fault heals — in Redis under two failure classes, and runs
the identical fault model against Valkey, KeyDB, etcd, ZooKeeper and Consul.

## Problem

> Under identical faults, which KV stores acknowledge writes they then lose, how many
> exactly, and what does refusing to acknowledge them cost in throughput?

## Goals

- Measure acked-write loss in Redis as an exact integer, not argue it from CAP.
- Apply the same fault model to the Redis forks (do they inherit the loss?) and to
  consensus stores (does the stricter acknowledgement contract hold under the same
  partition?).
- Attribute every lost write to a fault phase (before / during / after the partition)
  and to a client type (pinned to the old leader vs following the control plane).
- Keep every claim regenerable from committed per-run artifacts.

## TLDR: results

| failure class | Redis (typical config) | etcd / ZooKeeper / Consul |
|---|---|---|
| failover during a network partition | loses **~45,000** acked writes (**35%**) | **0** |
| node crash / power loss (`everysec`) | loses **~8,400** writes (**≈0.5 s**) | **0** |
| node crash, RDB with no snapshot | loses **100%** of acked writes | **0** |

- Loss starts **before** the fault: ~2,200 of the lost writes were acked up to ~0.4 s
  before the partition (replication lag), and ~18,700 more after it healed — until
  Sentinel demoted the stale master, 11 s later.
- Valkey and KeyDB lose the same amount: the loss is architectural (asynchronous
  replication + optimistic acks), not a bug a fork fixes.
- The consensus stores lose zero while their majority side keeps serving — measured as
  acks inside the partition window (etcd 2,559, ZooKeeper 1,714, Consul 452 per run on
  average) — at 1–2 orders of magnitude lower throughput on this client.
- `min-replicas-to-write 1` shrinks only the post-heal tail (~29,400 still lost);
  `appendfsync always` is safe and ~77× slower (232 vs 17,802 ops/s).

Full analysis with per-phase tables: **[findings.md](findings.md)**. Method, fault
model and the choices behind them: **[DESIGN.md](DESIGN.md)**. Every table regenerates
from committed run summaries via `analysis/tables.sh` (duckdb CLI).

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

Linux with Docker, `iptables`, `nsenter`, device-mapper (`dm-log-writes`), and
passwordless `sudo` for the network/crash fault injection (`scripts/setup_box.sh`).
Table regeneration needs the duckdb CLI.

## Layout

```
harness/        the lab: lab.py, nemesis.py, workload.py, checker.py, runner.py, adapters/
analysis/       tables.sh — aggregate result tables from results/ (duckdb)
results/        per-run summary/config/events/final state (committed; raw histories gitignored)
```
