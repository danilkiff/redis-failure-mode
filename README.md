# redis-failure-mode

A reproducible lab that measures **acknowledged-write loss** — the store returns `OK`,
the data is gone after the fault heals — in Redis and its forks (Valkey, KeyDB) under
two failure classes: failover during a network partition, and node crash / power loss.

## Problem

> How many writes does Redis acknowledge and then lose under each failure class, where
> in the fault timeline do they fall, and what do the mitigations actually buy?

## Goals

- Measure acked-write loss as an exact integer, not argue it from CAP.
- Attribute every lost write to a fault phase (before / during / after the partition)
  and to a client type (pinned to the old master vs following Sentinel).
- Verify whether the forks inherit the loss and what `min-replicas-to-write` /
  `appendfsync` settings change.
- Trust the instrument through its test suite and a per-run validity contract — not
  through control runs against stores expected to show zero.

## TLDR: results

| failure class | typical config | mitigation |
|---|---|---|
| failover during a partition | **~45,000** acked writes lost (**35%**) | `min-replicas-to-write 1`: **~29,400** — trims only the post-heal tail |
| power loss, AOF `everysec` | **~8,400** lost (**≈0.5 s**) | `appendfsync always`: **0** lost, **~77× slower** |
| power loss, RDB only | **100%** lost | — |

- Loss starts **before** the fault: ~2,200 of the lost writes were acked up to ~0.4 s
  before the partition (replication lag), and ~18,700 more after it healed — until
  Sentinel demoted the stale master, 11 s later.
- Valkey and KeyDB lose the same amount: the loss is architectural (asynchronous
  replication + optimistic acks), not a bug a fork fixes.
- Every run self-checks (warmup acks, post-heal acks, confirmed failover; replay mark
  found): invalid runs are excluded from aggregates and listed. The measurement code is
  covered by unit tests; store and kernel assumptions by box-marked integration tests.
- `results/` also holds etcd/ZooKeeper/Consul runs under the identical nemesis (zero
  acked-write loss) — appendix data, out of the report's scope;
  [DESIGN.md](DESIGN.md) explains why no cross-class comparison is drawn.

Full analysis with per-phase tables: **[findings.md](findings.md)**. Method, fault
model, validity contract and scope decisions: **[DESIGN.md](DESIGN.md)**. Every table
regenerates from committed run summaries via `analysis/tables.sh` (duckdb CLI).

## Quickstart (on the Linux box)

```bash
cd ~/Github/redis-failure-mode
bash scripts/setup_box.sh           # venv + deps + kernel modules + pull core images
source .venv/bin/activate

pytest -q                           # harness unit tests (run anywhere)
RFM_BOX=1 pytest -q -m box          # integration: readers, nemesis, power-loss reference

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
tests/          unit suite + box-marked integration (RFM_BOX=1 pytest -m box)
analysis/       tables.sh — aggregate result tables from results/ (duckdb)
results/        per-run summary/config/events/final state (committed; raw histories gitignored)
```
