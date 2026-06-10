# Findings: acknowledged-write loss under failure

Measured on the lab in this repository; method and fault model in [DESIGN.md](DESIGN.md).
Raw per-run data in `results/`; every table below regenerates from it via
`analysis/tables.sh`.

---

## Verdict

Under typical configurations Redis **acknowledges writes (`OK` to the client) that are
subsequently lost**, in two independent failure classes. Under the identical fault model
the strongly consistent stores (etcd, ZooKeeper, Consul) **lose zero acknowledged
writes**; the Redis forks (Valkey, KeyDB) inherit the loss in full.

| failure class | Redis (typical config) | etcd / ZooKeeper / Consul |
|---|---|---|
| failover during a network partition | loses **~45,000** acked writes (**35%**) | **0** |
| node crash / power loss (`everysec`) | loses **~8,400** writes (**≈0.5 s**) | **0** |
| node crash, RDB with no snapshot | loses **100%** of acked writes | **0** |

The difference is the **acknowledgement contract**, not implementation quality: the
consensus stores refuse to acknowledge what they cannot durably commit, Redis
acknowledges optimistically. They pay for the contract in throughput (§4–5).

---

## 1. What is measured

**Thesis under test:** the client receives `OK`, the data is gone afterwards.

**The single metric:** the count of **acknowledged-but-lost writes** — members the store
positively acknowledged that are absent from the final state after the fault heals. The
strongest definition of unreliability: success was promised, the data is missing.

**The set model.** Each writer adds globally-unique members, so loss reduces to an exact
integer:

```
lost = {members acked to a client} − {members present after the fault heals}
```

The model maps onto every store identically: `SADD`/`SMEMBERS` for Redis; a unique key
under a prefix for etcd and Consul; a persistent znode for ZooKeeper.

---

## 2. Testbed and fault model

One Linux box (Ubuntu 24.04, kernel 6.17, 32 CPU / 125 GB). Every cluster node is a
container with a static IP on a dedicated network; the workload client runs on the host
and talks to nodes directly. All fault types apply **identically to every store**.

- **Network partition.** Clean bidirectional packet drop between node groups, `iptables`
  inside each container's network namespace (`nsenter`). The host stays connected to
  *every* node — modelling clients stranded on both sides of the split — and the host
  firewall is untouched.
- **Process crash.** `docker kill -SIGKILL`.
- **Power loss** (durability tests). `dm-log-writes`: the kernel logs every block write
  and every flush/FUA (`fsync`) boundary; the log is **replayed up to a mark at the crash
  instant**, reconstructing exactly the on-disk state a power cut would leave. Data that
  never reached the block layer (e.g. the un-`fsync`'d AOF tail in the page cache) is
  absent from the log and therefore from the replayed image. **`kill -9` is unfit for
  durability claims**: the page cache survives process death and no loss would show. The
  primitive is validated on a reference workload: an `fsync`'d write before the mark
  survives, a write after it is gone, the replayed filesystem passes `fsck`
  ([`harness/replay_log.py`](harness/replay_log.py), pure stdlib).

"Acked" = the operation returned success to the client. Every run stores the full
operation history, the nemesis event log, the final state and `summary.json` under
`results/<...>/`.

---

## 3. Failure class 1 — failover / split-brain

Redis topology: 1 master + 2 replicas + 3 Sentinels (quorum 2). The consensus stores run
3-node clusters; Consul with the production `raft_multiplier = 1` (§6). Scenario: isolate
the current leader, let the cluster elect a new one, heal, read. One nemesis for every
store. The column `acked in partition` counts writes acknowledged inside the partition
window: for the consensus stores it is the per-operation evidence that the majority side
elected a leader and kept serving; `failover` reports in how many runs the control-plane
leader query confirmed re-election as well.

|     store      | runs | acked (mean) | lost acked (mean) | lost min..max | loss rate | acked in partition | failover |
|----------------|-----:|-------------:|------------------:|---------------|-----------|-------------------:|----------|
| valkey         | 3    | 127007       | 44975             | 44909..45094  | 35.4%     | 41104              | 3/3      |
| redis          | 3    | 127167       | 44936             | 44756..45105  | 35.3%     | 41201              | 3/3      |
| keydb          | 3    | 127141       | 44842             | 44777..44955  | 35.3%     | 41179              | 3/3      |
| redis/minrepl1 | 3    | 92690        | 29405             | 28822..30459  | 31.7%     | 41267              | 3/3      |
| zookeeper      | 3    | 12327        | 0                 | 0..0          | 0.0%      | 1714               | 3/3      |
| etcd           | 3    | 10144        | 0                 | 0..0          | 0.0%      | 2559               | 3/3      |
| consul         | 3    | 2064         | 0                 | 0..0          | 0.0%      | 452                | 3/3      |

What the numbers say:

- **Redis loses ~35% of what it acknowledged.** Replication is asynchronous: the master
  acks before a replica has the write. During the partition Sentinel promotes a replica;
  the deposed master keeps accepting and acking writes **until Sentinel reconfigures it
  into a replica**, at which point a full resync from the new leader **discards all of
  them** — every one acknowledged to a client.
- **Both client types lose.** Losses split between clients stranded on the old master
  (classic split-brain) and clients that *correctly follow Sentinel*: in a typical run
  ~11,000 lost writes belong to follow-the-leader clients, written before Sentinel had
  announced the new master. The defect reaches well-behaved clients.
- **`min-replicas-to-write 1` shrinks only the post-heal tail.** Total loss drops to
  ~29,400 from ~45,000, and the phase split below shows where: losses inside the
  partition window match the default (~24,200 vs ~24,100), because the master keeps
  acking until `min-replicas-max-lag` detects the replicas are gone. Once it does, it
  refuses writes (hence the higher failed-op count) and the post-heal tail shrinks from
  ~18,700 to ~3,000, the last loss at +1.8 s after heal instead of +10.9 s. A shorter
  window, not a guarantee.
- **Valkey and KeyDB lose the same.** The loss is architectural — asynchronous
  replication plus optimistic acknowledgement — not an old-Redis bug a fork fixes.
- **etcd / ZooKeeper / Consul lose zero, with re-election confirmed.** A client pinned to
  the isolated old leader cannot commit without quorum, so the write is **never
  acknowledged** — a *failed* op, not a *lost* one. The majority side keeps serving:
  on average 2,559 (etcd), 1,714 (zookeeper) and 452 (consul) acks inside the partition
  window, re-election in 3 runs of 3 for each.

Where the Redis losses fall, by phase (mean per run):

|     store      | lost before partition | lost in partition | lost after heal | last loss after heal, s |
|----------------|----------------------:|------------------:|----------------:|------------------------:|
| redis/minrepl1 | 2173                  | 24228             | 3004            | 1.8                     |
| valkey         | 2193                  | 24111             | 18671           | 10.9                    |
| redis          | 2187                  | 24085             | 18665           | 10.9                    |
| keydb          | 2201                  | 24072             | 18570           | 10.8                    |

Loss begins **before the fault**: ~2,200 writes acked up to ~0.4 s before the partition
die to replication lag — the master answered `OK`, the replicas never received the data.
Then ~24,000 inside the partition window and ~18,700 **after it healed**, up to +11 s:
the stale master keeps acknowledging doomed writes from its pinned clients until
Sentinel reconfigures it into a replica.

---

## 4. Failure class 2 — node crash / power loss

One node, data directory on a `dm-log-writes` device. Write a stream of unique members,
place a mark and `kill -9` (no clean shutdown, no extra `fsync`), replay the log to the
mark, start a fresh instance on the reconstructed image, count survivors.

|  store/config  | runs | acked pre-crash | survivors | lost acked (mean) | lost min..max  | ≈ seconds lost | ops/s |
|----------------|-----:|----------------:|----------:|------------------:|----------------|---------------:|------:|
| redis/rdb      | 3    | 213467          | 0         | 213467            | 211110..215114 | 12.0           | 17787 |
| redis/everysec | 3    | 213633          | 205198    | 8435              | 5257..10312    | 0.47           | 17802 |
| redis/always   | 3    | 2781            | 2783      | 0                 | 0..0           | 0.0            | 232   |
| etcd/wal       | 3    | 4694            | 4699      | 0                 | 0..0           | 0.0            | 391   |

For `redis/always` and `etcd/wal` survivors exceed the acked count by 2–5: writes
acknowledged in the short gap between the mark and `kill -9` are excluded from
"acked pre-crash" but did reach the disk — conservative in the same direction as the
primitive itself.

What the numbers say:

- **`everysec` (the de-facto durability default) loses ~0.5 s of acknowledged writes.**
  Redis `fsync`s the AOF once per second; everything acked between fsyncs lives in the
  page cache and dies with the power. ~8,400 acked writes vanished; the per-run spread
  5,257..10,312 (0.30–0.58 s) is the crash instant landing at a random point of the
  one-second fsync cycle.
- **`always` is safe and ~77× slower** (232 vs 17,802 ops/s). The price of actual
  durability in Redis.
- **RDB with no snapshot loses 100%.** No snapshot fires within a short window, so
  recovery restores nothing — every acknowledged write is gone.
- **etcd loses zero** because it `fsync`s the WAL before acknowledging (391 ops/s —
  the same durability price).

---

## 5. The acknowledgement contract

"Other stores don't have this problem" means, precisely: **under the same fault model
they lose zero acknowledged writes.** The mechanism:

- **They refuse to acknowledge what they cannot durably commit.** Writes addressed to
  the isolated old leader are **rejected** (the `failed_ops` counter grows), not lost.
  Redis acknowledges optimistically.
- **Indeterminate writes fail toward safety.** A few etcd/Consul operations timed out at
  the client yet were in fact committed (`failed_but_present`): the client saw an error
  on a successful write — a *false negative*. The opposite of loss, repairable by an
  idempotent retry; an acknowledged write is never lost.
- **The apples-to-oranges caveat.** Redis is an AP-leaning, latency-optimised store;
  etcd/ZooKeeper/Consul are CP coordination stores. The comparison is fair *for the
  property under test* — whether a durably acknowledged write survives one fault — not a
  claim of interchangeability. The price of the contract is throughput: in the same
  window the consensus stores process 1–2 orders of magnitude fewer operations (columns
  "acked (mean)" and "ops/s").

---

## 6. Threats to validity

- **One box, containers.** The partition is a clean netns-level cut; it models the
  protocol-level fault exactly, but not asymmetric/partial splits or packet delay
  (extensible via `tc/netem`).
- **The crash primitive is conservative.** Replay-to-mark = the *block device* state at
  the crash instant; the stricter `--upto last-flush` mode (up to the last `fsync`
  boundary) also exists. Linux's lazy writeback guarantees the un-`fsync`'d `everysec`
  tail is genuinely absent at the block level — the loss is not staged.
- **Throughput here is not a benchmark.** Absolute ops/s depend on the Python client;
  the loss metric and the order-of-magnitude ratios (`always`/`everysec`, etcd/Redis)
  are what matter, as the price-of-safety indicator.
- **Re-election is measured by operations, not by a flag.** `acked in partition` is
  computed from each run's operation history; the control-plane leader query
  (`failover`, N/M runs) is a single snapshot at the end of the window and is not, by
  itself, evidence.
- **Consul and ZooKeeper were re-run; the initial series were discarded** (visible in
  `run_all.log` and the git history). Consul with the default `raft_multiplier = 5` — a
  value sized for development — does not elect a leader within a 9 s partition: zero
  in-window acks in every run, with the same zero losses; the series in `results/` uses
  the production `raft_multiplier = 1`. The ZooKeeper kazoo session that died with the
  old leader was never recreated, so writers stayed silent to the end of the run; with
  the client fixed, the majority side acks ~1,700 writes per window. Both replacements
  change only the observability of re-election: losses are zero before and after.
- **Loss rate depends on run shape.** 35% is ~45,000 losses with an 8 s partition in a
  ~26 s run; stretch the run and the percentage drops while the losses stay. The
  invariants are the absolute loss, its phase attribution, and the mechanism.
- **Timings are not fully identical.** ZooKeeper and Consul get the partition at the
  6 s mark for 9 s (slower ensemble start-up); the rest at 5 s for 8 s. Writers are the
  same everywhere (2 pinned + 4 leader-following).
- **Versions:** redis 7.4, valkey 8, keydb 6.3.4, etcd 3.5.17, zookeeper 3.9,
  consul 1.20 (`raft_multiplier = 1`).

---

## 7. Reproducing

```bash
# on the Linux box (Docker, iptables, nsenter, device-mapper, passwordless sudo)
cd ~/Github/redis-failure-mode
bash scripts/setup_box.sh all          # venv, deps, kernel modules, images
source .venv/bin/activate

# one failover scenario
python -m harness.runner --store redis  --pinned 2 --routed 4 --partition-secs 8
python -m harness.runner --store etcd   --pinned 2 --routed 4 --partition-secs 8

# one power-loss scenario
python -m harness.crash_runner --store redis --config everysec --duration 12
python -m harness.crash_runner --store redis --config always   --duration 12

# the full batch (all stores × all scenarios × repeats) + aggregation
bash scripts/run_all.sh 3
bash analysis/tables.sh                # -> results/analysis/tables.md (needs duckdb CLI)
```

## 8. Artifacts

```
harness/        lab.py, nemesis.py, workload.py, checker.py, runner.py,
                crash_runner.py, replay_log.py, adapters/{redis_sentinel,etcd,consul,zookeeper}.py
scripts/        setup_box.sh, crashdev.sh (device-mapper), run_all.sh
analysis/       tables.sh (duckdb aggregation: summary.json -> tables.md)
results/        per-run summary.json + config.json + events.jsonl + final_state.json
                (op histories history.jsonl.gz stay on disk, out of git)
results/analysis/  tables.md
```

**Adding a store** = implementing `StoreAdapter` ([harness/adapters/base.py](harness/adapters/base.py)):
cluster lifecycle, `leader()`, and a `make_writer`/`make_reader` pair for the set model.
The nemesis and the checker already work with any adapter.
