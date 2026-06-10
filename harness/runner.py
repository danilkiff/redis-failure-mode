"""Run a failover/split-brain data-loss scenario and write a results directory.

Timeline:
  warmup  ->  isolate current leader  ->  (cluster fails over)  ->  heal  ->  settle  ->  read

Usage:
  python -m harness.runner --store redis --pinned 2 --routed 4 --partition-secs 8
"""
from __future__ import annotations

import argparse
import json
import os
import time

from . import checker
from .lab import cleanup_all
from .nemesis import Nemesis
from .workload import Workload


def get_adapter(store, variant, min_replicas=0):
    if store in ("redis", "valkey", "keydb"):
        from .adapters.redis_sentinel import RedisSentinelAdapter
        cfg = {
            "redis":  dict(image="redis:7.4.9-alpine",            server_bin="redis-server",  sentinel_bin="redis-sentinel"),
            "valkey": dict(image="valkey/valkey:8.1.8-alpine",    server_bin="valkey-server", sentinel_bin="valkey-sentinel"),
            "keydb":  dict(image="eqalpha/keydb:x86_64_v6.3.4",   server_bin="keydb-server",  sentinel_bin="keydb-sentinel"),
        }[store]
        return RedisSentinelAdapter(display_name=store, variant=variant,
                                    min_replicas_to_write=min_replicas, **cfg)
    if store == "etcd":
        from .adapters.etcd import EtcdAdapter
        return EtcdAdapter(variant=variant)
    if store == "consul":
        from .adapters.consul import ConsulAdapter
        return ConsulAdapter(variant=variant)
    if store == "zookeeper":
        from .adapters.zookeeper import ZooKeeperAdapter
        return ZooKeeperAdapter(variant=variant)
    raise SystemExit(f"unknown / not-yet-implemented store: {store}")


def make_logger(events_sink):
    t0 = time.monotonic()

    def log(msg):
        dt = time.monotonic() - t0
        line = f"[{dt:6.1f}s] {msg}"
        print(line, flush=True)
        events_sink.append((time.time(), "log", msg))

    return log


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="redis")
    ap.add_argument("--variant", default="default")
    ap.add_argument("--min-replicas", type=int, default=0,
                    help="Redis min-replicas-to-write (0 = default/unsafe)")
    ap.add_argument("--key", default="theset")
    ap.add_argument("--pinned", type=int, default=2, help="writers stranded on the old leader")
    ap.add_argument("--routed", type=int, default=4, help="leader-following writers")
    ap.add_argument("--rate-ms", type=float, default=1.0)
    ap.add_argument("--partition-after", type=float, default=5.0)
    ap.add_argument("--partition-secs", type=float, default=8.0)
    ap.add_argument("--post-heal-settle", type=float, default=12.0)
    ap.add_argument("--ready-timeout", type=float, default=60.0)
    ap.add_argument("--results-dir", default="results")
    ap.add_argument("--keep", action="store_true", help="leave the cluster running afterwards")
    args = ap.parse_args()

    scenario = f"{args.store}-failover-{args.variant}"
    ts = time.strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(args.results_dir, f"{ts}-{scenario}")
    os.makedirs(outdir, exist_ok=True)

    log_sink = []
    log = make_logger(log_sink)
    log(f"scenario={scenario} outdir={outdir}")

    cleanup_all()
    adapter = get_adapter(args.store, args.variant, args.min_replicas)
    nem = None
    try:
        log("starting cluster ...")
        adapter.start_cluster()
        adapter.await_ready(timeout=args.ready_timeout)
        log("cluster ready")

        nem = Nemesis(adapter.nodes(), log=log)
        master = adapter.leader()
        if master is None:
            raise RuntimeError("could not determine initial leader")
        log(f"initial leader = {master.name} @ {master.ip}")

        wl = Workload(adapter, args.key, rate_ms=args.rate_ms, log=log)
        wl.start(pin_target=master, n_pinned=args.pinned, n_routed=args.routed)

        time.sleep(args.partition_after)
        log(f">>> isolating leader {master.name}")
        nem.isolate(master)

        time.sleep(args.partition_secs)
        mid = adapter.leader()
        log(f"leader during partition (per control plane) = "
            f"{mid.name if mid else '??'} (was {master.name})")

        log(">>> healing partition")
        nem.heal()
        time.sleep(args.post_heal_settle)
        wl.stop()

        final_master = adapter.leader()
        final_set = adapter.make_reader().read_set(args.key)
        t_partition = next((t for t, k, _ in nem.events if k == "partition"), None)
        t_heal = next((t for t, k, _ in reversed(nem.events) if k == "heal"), None)
        summary = checker.analyze(wl.records, final_set,
                                  t_partition=t_partition, t_heal=t_heal)
        summary.update({
            "scenario": scenario,
            "store": adapter.name,
            "variant": adapter.variant,
            "initial_leader": master.name,
            "leader_during_partition": mid.name if mid else None,
            "final_leader": final_master.name if final_master else None,
            "failover_happened": bool((mid and mid.name != master.name)
                                      or (final_master and final_master.name != master.name)),
        })

        # Validity contract: a run that did not exercise the scenario must not enter the
        # aggregates as if it had. Tested harness code cannot catch these — they are
        # runtime properties of the system under fault.
        checks = {
            "warmup-acked": summary.get("acked_pre_partition", 0) > 0,
            "post-heal-acked": summary.get("acked_post_heal", 0) > 0,
            "failover-confirmed": summary["failover_happened"],
        }
        summary["valid"] = all(checks.values())
        summary["validity_failures"] = sorted(k for k, ok in checks.items() if not ok)
        if not summary["valid"]:
            log(f"!! RUN INVALID ({', '.join(summary['validity_failures'])}); "
                f"excluded from aggregation")

        wl.dump(os.path.join(outdir, "history.jsonl"))
        with open(os.path.join(outdir, "events.jsonl"), "w") as f:
            for t, kind, detail in nem.events + [(t, k, d) for (t, k, d) in log_sink]:
                f.write(json.dumps({"t": round(t, 4), "kind": kind, "detail": detail}) + "\n")
        with open(os.path.join(outdir, "final_state.json"), "w") as f:
            json.dump(sorted(final_set), f)
        with open(os.path.join(outdir, "config.json"), "w") as f:
            json.dump(vars(args), f, indent=2)
        with open(os.path.join(outdir, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2)

        print("\n=== SUMMARY ===")
        print(json.dumps(summary, indent=2))
        print(f"\nresults: {outdir}")
    finally:
        if not args.keep:
            adapter.teardown()
            log("cluster torn down")
        else:
            log("cluster left running (--keep)")


if __name__ == "__main__":
    main()
