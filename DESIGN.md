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
| service through the fault | acks counted before, inside and after the partition window | [`checker.py`](harness/checker.py) |
| failover occurred | leader re-query during and after the partition (auxiliary; one snapshot) | [`runner.py`](harness/runner.py) |
| power loss is honest | block-device log replayed to the crash mark; `fsync`'d data survives, the unflushed tail does not | [`replay_log.py`](harness/replay_log.py) + [`crashdev.sh`](scripts/crashdev.sh) |
| client-type attribution | every op records writer role (pinned / routed) and target | [`workload.py`](harness/workload.py) |
| the run was valid | per-run validity contract; invalid runs marked and excluded | [`runner.py`](harness/runner.py), [`crash_runner.py`](harness/crash_runner.py) |
| the measurement code is right | unit suite against synthetic histories and synthesized dm-log-writes images | [`tests/`](tests/) |
| the assumptions about stores hold | box-marked integration: reader completeness, nemesis connectivity, fsync reference | [`tests/test_box_integration.py`](tests/test_box_integration.py) |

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

## Validity contract

Tested harness code cannot catch a run that failed to exercise the scenario — a
partition shorter than the store's election time, a client whose session silently died,
a replay that missed its mark. These are runtime properties of the system under fault,
so every run asserts them about itself and records the verdict in `summary.json`
(`valid`, `validity_failures`):

| run type | a run is valid only if |
|---|---|
| failover | acks before the partition (warmup worked), acks after heal (cluster recovered, the final read is meaningful), failover confirmed by the control plane |
| crash | the replay found its mark (a missed mark replays the whole log and silently under-reports loss), and at least one write was acked |

[`analysis/tables.sh`](analysis/tables.sh) excludes invalid runs from every aggregate
and lists them in a dedicated section. Runs recorded before the contract existed were
backfilled from their operation histories (failover) or are treated as valid (crash;
their loss numbers are internally consistent with found marks).

## Testing

The trust chain is: unit-tested measurement code → integration-tested store/kernel
assumptions → per-run validity contract. Control-group runs against stores expected to
show zero loss are not part of it (see Scope below).

- **Unit** (`pytest -q`, anywhere, stdlib only): `checker` against synthetic histories
  with known answers, in both error directions — fabricating loss and hiding it — plus
  the phase split and its boundary cases; `workload` bookkeeping against a deterministic
  fake adapter (statuses, global member uniqueness, frozen history after stop);
  `replay_log` against byte-exact synthesized dm-log-writes images (replay to mark,
  `last-flush` cutoff, missing mark, the lazily-written zero superblock region).
- **Integration** (`RFM_BOX=1 pytest -q -m box`, on the lab box): a reader returns
  *every* acked member at scale against a live cluster (a truncating read would
  fabricate losses — a mock would happily encode that assumption wrong); the nemesis
  cuts node↔node links both ways while leaving the majority side and the host↔node path
  intact, and heals back; the power-loss pipeline keeps an `fsync`'d file written before
  the mark and drops an unflushed one.

## Scope: why no AP-vs-CP comparison

The repo also contains adapters and runs for etcd, ZooKeeper and Consul under the
identical nemesis. They are **appendix data, not part of the findings**: a CP store
refusing acks during a partition is its acknowledgement contract working as specified,
so a cross-class loss table ranks design sheets, not implementations. The original
motive for running them — a negative control for the harness — is served better by the
test suite and the validity contract above: tests catch both error directions and run
in seconds, control runs catch one direction and cost cluster time.

What the appendix data shows, for the record (full tables in
[results/analysis/tables.md](results/analysis/tables.md)): zero acked-write loss in
every run, with the majority side serving inside the partition window (etcd 2,559,
ZooKeeper 1,714, Consul 452 acks on average, re-election 3/3). Provenance: etcd 3.5.17,
ZooKeeper 3.9.5, Consul 1.20.6 (image tags pinned in the adapters); Consul runs use
the production-documented `raft_multiplier = 1` — with the dev-oriented default of
5 it does not elect within a 9 s partition (measured: zero in-window acks); the
ZooKeeper client needed session recreation after a failed op (a kazoo session that died
with the old leader otherwise stays silent for the rest of the run). Both earlier
series were replaced; the history is in `results/run_all.log` and git.

Redis-family caveats stated rather than hidden:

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
| `tests/`          | unit suite (run anywhere) + box-marked integration suite                    |

## Reproducibility

Every run writes, under `results/<timestamp>-<scenario>/`: the scenario config, the full
operation history (`history.jsonl`), the nemesis event log (`events.jsonl`), the final
store state, and `summary.json` (the loss counts, phase split and validity verdict).
[`analysis/tables.sh`](analysis/tables.sh) (duckdb) aggregates the valid runs into the
markdown tables embedded in findings.md and lists the excluded ones.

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
