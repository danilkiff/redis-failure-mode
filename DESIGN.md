# Design: metric, fault model, choices

The fundamental requirement: every claim in [findings.md](findings.md) must be a measured
count, not an argument. One metric — **acknowledged-but-lost writes** — and the rest of
the design follows from making that count exact, comparable across stores, and honest
under power loss.

## Thesis under test

Under common/default configurations Redis **acknowledges writes (returns success to the
client) that are subsequently lost**, in two independent failure classes:

1. **Failover / split-brain** (distributed): asynchronous replication means a write acked
   by a master that is then deposed during a network partition is discarded on resync.
2. **Single-node crash / power loss** (durability): with AOF `everysec` (the default) or
   RDB-only, acked writes sitting in the OS page cache but not yet `fsync`'d are lost.

Acked-write loss is the least arguable definition of "unreliable as a KV store": the
client was told *success*, the data is gone.

## Method and metrics

The **set workload** turns loss into an exact integer. Each writer adds globally-unique
members; the recorded history plus one final read is the whole measurement:

```
lost = {members the client saw acked}  −  {members present after the fault heals}
```

No last-write-wins ambiguity, and it maps onto every store identically. "Acked" = the
operation returned success to the client; a [`Writer`](harness/adapters/base.py) must
raise on anything else.

| criterion | measurement | enforced in |
|---|---|---|
| acked-write loss | `{acked} − {final state}`, per member | [`checker.py`](harness/checker.py) |
| loss by phase | each lost ack classified against the partition/heal instants | [`checker.py`](harness/checker.py), instants from [`nemesis.py`](harness/nemesis.py) events |
| majority kept serving | count of acks inside the partition window | `acked_in_partition_window` in [`checker.py`](harness/checker.py) |
| failover occurred | leader re-query during and after the partition (auxiliary; one snapshot) | [`runner.py`](harness/runner.py) |
| power loss is honest | block-device log replayed to the crash mark; `fsync`'d data survives, the unflushed tail does not | [`replay_log.py`](harness/replay_log.py) + [`crashdev.sh`](scripts/crashdev.sh) |
| client-type attribution | every op records writer role (pinned / routed) and target | [`workload.py`](harness/workload.py) |

## Fault model (identical across stores)

- **Network partition** — clean bidirectional packet drop between groups of nodes,
  `iptables` inside each container's network namespace via `nsenter`. The host (where the
  workload client runs) stays connected to *every* node, modelling clients stranded on
  both sides of the partition.
- **Process crash** — `docker kill -SIGKILL`; restart with `docker start`.
- **Power loss** (durability tests) — see the primitive choice below.

## Choice: power-loss primitive

> A durability test is valid only if it destroys exactly the state a power cut destroys:
> everything above the last write that reached the block device.

| primitive | what it actually destroys | verdict |
|---|---|---|
| `kill -9` the process | nothing on disk: the OS page cache survives process death and is flushed later | false negative — rejected |
| clean shutdown / `docker stop` | nothing: shutdown paths `fsync` the tail | measures nothing — rejected |
| `dm-log-writes` replay to a mark | every block write after the crash instant; un-flushed page-cache data never reached the log | chosen |

The kernel logs every block write and every flush/FUA boundary; replay reconstructs the
device as of the mark ([`replay_log.py`](harness/replay_log.py), a stdlib equivalent of
xfstests' `replay-log`, which distros do not package). Replay-to-mark models a disk whose
write cache survives (conservative, in Redis's favour); `--upto last-flush` additionally
drops block writes after the last `fsync` boundary. The primitive is validated on a
reference workload: an `fsync`'d write before the mark survives, a write after it is
gone, and the replayed filesystem passes `fsck`.

## The comparison contract

"Other stores don't have this problem" is made precise as: **under the identical fault
model, do they lose acknowledged writes?**

For consensus stores (etcd, ZooKeeper, Consul — Raft/ZAB), a client pinned to the
partitioned old leader cannot get a write committed without quorum, so the write is
**never acknowledged** — a failed op, not a lost one. The majority side keeps serving,
and the harness measures that directly: acks counted inside the partition window, per
run. The difference is the **acknowledgement contract** — these systems refuse to ack
what they cannot durably commit; Redis acks optimistically.

Stated caveats rather than hidden ones:

- Redis is an AP-leaning, latency-optimised store; etcd/ZooKeeper/Consul are CP
  coordination stores. The comparison is fair *for the property under test* (a durably
  acked write survives a single fault), not a claim of interchangeability; the throughput
  cost of safety is reported alongside.
- Config is matched where it affects the property. Consul runs with the
  production-documented `raft_multiplier = 1`: the dev-oriented default of 5 stretches
  election timeouts past the partition window (measured: zero in-window acks), which
  would test the demo config rather than the contract.
- Valkey and KeyDB share Redis's architecture; the test verifies whether the forks
  changed the failover loss (they did not).
- Redis `WAIT` and `min-replicas-to-write` narrow the window but do not close it; the
  `min-replicas` variant is tested explicitly rather than asserted.

## Set-workload mapping per store

| store              | "add member m"          | "read set"                  |
|--------------------|-------------------------|-----------------------------|
| Redis/Valkey/KeyDB | `SADD key m`            | `SMEMBERS key` on master    |
| etcd               | `Put set/m = ""`        | range over `set/` prefix    |
| ZooKeeper          | create znode `/set/m`   | `getChildren /set`          |
| Consul             | `PUT v1/kv/set/m`       | list keys under `set/`      |

## Architecture

| module            | responsibility                                                              |
|-------------------|-----------------------------------------------------------------------------|
| `lab.py`          | docker network + container control (static IPs on `rfm-net` 172.30.0.0/24)  |
| `nemesis.py`      | partition/isolate/heal via `nsenter`+`iptables`; store-agnostic             |
| `adapters/`       | one `StoreAdapter` per system: lifecycle, leader detection, writer/reader   |
| `workload.py`     | concurrent threaded writers (leader-pinned and routed), JSONL history       |
| `checker.py`      | acked-write loss from history + final read, split by partition phase        |
| `crash_runner.py` | single-node power-loss scenario on a `dm-log-writes` device                 |
| `replay_log.py`   | replays a dm-log-writes log up to a mark                                    |
| `runner.py`       | runs a failover scenario, writes `results/<ts>/`                            |

## Reproducibility

Every run writes, under `results/<timestamp>-<scenario>/`: the scenario config, the full
operation history (`history.jsonl`), the nemesis event log (`events.jsonl`), the final
store state, and `summary.json` (the loss counts and phase split).
[`analysis/tables.sh`](analysis/tables.sh) (duckdb) aggregates the summaries into the
markdown tables embedded in findings.md.

## Sources

- Kingsbury — Call me maybe: Redis (2013): <https://aphyr.com/posts/283-call-me-maybe-redis>;
  Jepsen redis-raft report (2023): <https://jepsen.io/analyses/redis-raft-1b3fbf6>.
  The set workload and the acked-write-loss framing follow Jepsen's set test.
- Redis documents both loss modes: replication is asynchronous ("it is possible to lose
  writes") — <https://redis.io/docs/latest/operate/oss_and_stack/management/replication/>;
  `everysec` "may lose one second of writes" —
  <https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/>;
  `WAIT` narrows but does not close the window —
  <https://redis.io/docs/latest/commands/wait/>. This lab measures the size of the
  documented windows.
- dm-log-writes kernel documentation:
  <https://docs.kernel.org/admin-guide/device-mapper/log-writes.html>; xfstests
  `replay-log` (reference implementation):
  <https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git/tree/src/log-writes>.
- Consul `raft_multiplier` guidance (5 = dev default, 1 = production):
  <https://developer.hashicorp.com/consul/docs/reference/agent/configuration-file/general#raft_multiplier>.
