# Design — Redis Failure-Mode Lab

## Thesis under test

Under common/default configurations Redis **acknowledges writes (returns success to the
client) that are subsequently lost**, in two independent failure classes:

1. **Failover / split-brain** (distributed): asynchronous replication means a write acked
   by a master that is then deposed during a network partition is discarded on resync.
2. **Single-node crash / power loss** (durability): with AOF `everysec` (the default) or
   RDB-only, acked writes sitting in the OS page cache but not yet `fsync`'d are lost on
   power loss.

We do not assume this — we measure it. Headline metric: **count of acknowledged-but-lost
writes**.

## Why this is the right experiment

Acked-write loss is the cleanest, least arguable definition of "unreliable as a KV store":
the client was told *success*, the data is gone. The **set workload** (each writer adds
globally-unique members) turns this into an exact integer:

```
lost = {members the client saw acked}  −  {members present after the fault heals}
```

No last-write-wins ambiguity, and it maps onto every store identically.

## Fault model (identical across all stores)

- **Network partition** — clean bidirectional packet drop between groups of nodes, injected
  with `iptables` inside each container's network namespace via `nsenter`. The host (where
  the workload client runs) stays connected to *every* node, modelling clients stranded on
  both sides of the partition.
- **Process crash** — `docker kill -SIGKILL`; restart with `docker start`.
- **Power loss** (durability tests only) — `dm-log-writes` records every block write and
  every flush/FUA (`fsync`) boundary. We replay the log up to the last flush before the
  crash instant, reconstructing exactly the on-disk state a real power cut would leave. This
  correctly **keeps `fsync`'d data and drops only the un-persisted tail**, which is what
  distinguishes `appendfsync always` (safe) from `everysec`/RDB (lossy).
  A naive `kill -9` is **not** used for durability claims: the OS page cache survives process
  death and would falsely show no loss.

## The comparison contract (honest framing)

"Other stores don't have this problem" is made precise as: **under the identical fault model,
do they lose acknowledged writes?**

For consensus stores (etcd, ZooKeeper, Consul — Raft/ZAB), a client pinned to the partitioned
old leader cannot get a write committed (no quorum), so the write is **never acknowledged** —
it is not counted as loss. The majority side keeps serving. The difference is not magic; it is
the **acknowledgement contract**: these systems refuse to ack what they cannot durably and
consistently commit, whereas Redis acks optimistically.

Caveats we state rather than hide:

- Redis is an AP-leaning, latency-optimised store; etcd/ZooKeeper/Consul are CP coordination
  stores optimised for safety. The comparison is fair *for the property under test* (a durable
  acked write survives a single fault), not a claim the systems are interchangeable.
- We config-match where meaningful and report the latency cost of safety.
- Valkey and KeyDB share Redis's architecture; we expect them to inherit the same failover
  loss — the test verifies whether the fork changed anything (it should not).
- Redis `WAIT` and `min-replicas-to-write` narrow the window but do not close it; we test these
  variants explicitly rather than asserting.

## Set-workload mapping per store

| store              | "add member m"          | "read set"                  |
|--------------------|-------------------------|-----------------------------|
| Redis/Valkey/KeyDB | `SADD key m`            | `SMEMBERS key` on master    |
| etcd               | `Put set/m = ""`        | range over `set/` prefix    |
| ZooKeeper          | create znode `/set/m`   | `getChildren /set`          |
| Consul             | `PUT v1/kv/set/m`       | list keys under `set/`      |

"Acked" = the operation returned success to the client.

## Architecture

| module            | responsibility                                                              |
|-------------------|-----------------------------------------------------------------------------|
| `lab.py`          | docker network + container control (static IPs on `rfm-net` 172.30.0.0/24)  |
| `nemesis.py`      | partition/heal/kill/pause via `nsenter`+`iptables`; store-agnostic          |
| `adapters/`       | one `StoreAdapter` per system: lifecycle, leader detection, writer/reader   |
| `workload.py`     | concurrent threaded writers (leader-pinned and routed), JSONL history       |
| `checker.py`      | computes acked-write loss from history + final read                         |
| `crash.py`        | `dm-log-writes` orchestration for durability tests                          |
| `runner.py`       | runs a scenario, writes `results/<ts>/`                                     |

## Reproducibility

Every run writes, under `results/<timestamp>-<scenario>/`: the scenario config, the full
operation history (`history.jsonl`), the nemesis event log (`events.jsonl`), the final store
state, and `summary.json` (the loss counts). `analysis/` turns these into plots and tables.
