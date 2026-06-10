"""Single-node crash / power-loss durability test.

Runs a store with its data directory on a dm-log-writes device, drives a set-add workload,
then simulates power loss at a chosen instant by marking the log and `kill -9`-ing the process
(no clean shutdown, no extra fsync). We replay the log up to the mark onto a fresh device —
reconstructing exactly the on-disk state a power cut would leave — mount it, start a fresh
instance, and count how many *acknowledged* writes survived.

The crash instant is the mark timestamp; only writes acknowledged at or before it count, so the
tiny mark->kill window never inflates the loss number.

Usage:
  python -m harness.crash_runner --store redis --config everysec --duration 12 --writers 6
  python -m harness.crash_runner --store etcd  --config wal      --duration 12 --writers 6
"""
from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time

from .lab import cleanup_all, docker, ensure_network, run, run_container, wait_tcp

SCRIPT = "scripts/crashdev.sh"
MNT = "/var/tmp/rfm-crash/mnt"
REPLAY_MNT = "/var/tmp/rfm-crash/replay"
IP = "172.30.0.10"
KEY = "theset"

REDIS_CFG = {
    "everysec": ["--appendonly", "yes", "--appendfsync", "everysec"],
    "always":   ["--appendonly", "yes", "--appendfsync", "always"],
    "rdb":      ["--appendonly", "no", "--save", "3600 1"],   # no snapshot during a short run
    "rdb-10s":  ["--appendonly", "no", "--save", "10 1"],     # snapshot every >=10s w/ >=1 change
}


def crashdev(*args):
    return run(["sudo", "bash", SCRIPT, *args])


# --------------------------------------------------------------------------- redis
def redis_writer(ip, wid, stop, recs, lock):
    import redis
    c = redis.Redis(host=ip, port=6379, socket_timeout=2, socket_connect_timeout=2)
    seq = 0
    while not stop.is_set():
        m = f"w{wid}-{seq}"
        seq += 1
        try:
            c.sadd(KEY, m)
            t = time.time()
            with lock:
                recs.append((m, t))
        except Exception:
            pass


def redis_start(image, container, mnt, config):
    cmd = ["redis-server", "--dir", "/data", "--bind", "0.0.0.0", "--protected-mode", "no"] \
          + REDIS_CFG[config]
    run_container(container, image, IP, command=cmd, volumes=[f"{mnt}:/data"])
    if not wait_tcp(IP, 6379, 30):
        raise TimeoutError("redis not up")
    import redis
    for _ in range(60):
        try:
            if redis.Redis(host=IP, port=6379, socket_timeout=2).ping():
                return
        except Exception:
            time.sleep(0.5)
    raise TimeoutError("redis not ready")


def redis_survivors():
    import redis
    c = redis.Redis(host=IP, port=6379, socket_timeout=10)
    return {x.decode() if isinstance(x, bytes) else x for x in c.smembers(KEY)}


# --------------------------------------------------------------------------- etcd
def etcd_writer(ip, wid, stop, recs, lock):
    import requests
    from .adapters.etcd import _put
    s = requests.Session()
    seq = 0
    while not stop.is_set():
        m = f"w{wid}-{seq}"
        seq += 1
        try:
            _put(s, ip, KEY, m, 2.0)
            t = time.time()
            with lock:
                recs.append((m, t))
        except Exception:
            pass


def etcd_start(image, container, mnt, config):
    flags = ["--name", "n1", "--data-dir", "/etcd-data",
             "--listen-client-urls", "http://0.0.0.0:2379",
             "--advertise-client-urls", f"http://{IP}:2379",
             "--listen-peer-urls", "http://0.0.0.0:2380",
             "--initial-advertise-peer-urls", f"http://{IP}:2380",
             "--initial-cluster", f"n1=http://{IP}:2380",
             "--initial-cluster-state", "new", "--initial-cluster-token", "rfm-crash",
             "--log-level", "error"]
    run_container(container, image, IP, entrypoint="/usr/local/bin/etcd",
                  command=flags, volumes=[f"{mnt}:/etcd-data"])
    if not wait_tcp(IP, 2379, 40):
        raise TimeoutError("etcd not up")
    import requests
    for _ in range(80):
        try:
            r = requests.post(f"http://{IP}:2379/v3/maintenance/status", json={}, timeout=2)
            if r.status_code == 200 and r.json().get("leader", "0") not in ("", "0"):
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise TimeoutError("etcd not ready")


def etcd_survivors():
    import base64
    import requests
    from .adapters.etcd import _b64, _prefix_end
    prefix = f"{KEY}/"
    r = requests.post(f"http://{IP}:2379/v3/kv/range",
                      json={"key": _b64(prefix),
                            "range_end": base64.b64encode(_prefix_end(prefix.encode())).decode()},
                      timeout=10)
    out = set()
    for kv in r.json().get("kvs", []):
        out.add(base64.b64decode(kv["key"]).decode()[len(prefix):])
    return out


STORES = {
    "redis":  dict(image="redis:7.4.9-alpine", writer=redis_writer, start=redis_start,
                   survivors=redis_survivors, configs=list(REDIS_CFG)),
    "etcd":   dict(image="quay.io/coreos/etcd:v3.5.17", writer=etcd_writer, start=etcd_start,
                   survivors=etcd_survivors, configs=["wal"]),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="redis", choices=list(STORES))
    ap.add_argument("--config", default="everysec")
    ap.add_argument("--duration", type=float, default=12.0)
    ap.add_argument("--writers", type=int, default=6)
    ap.add_argument("--data-mb", type=int, default=1024)
    ap.add_argument("--log-mb", type=int, default=4096)
    ap.add_argument("--upto", choices=["mark", "last-flush"], default="mark")
    ap.add_argument("--results-dir", default="results")
    args = ap.parse_args()

    store = STORES[args.store]
    scenario = f"{args.store}-crash-{args.config}"
    ts = time.strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(args.results_dir, f"{ts}-{scenario}")
    os.makedirs(outdir, exist_ok=True)
    print(f"scenario={scenario} outdir={outdir}", flush=True)

    cleanup_all()
    crashdev("teardown")
    crashdev("setup", str(args.data_mb), str(args.log_mb))
    ensure_network()

    primary, recover = "rfm-crash-primary", "rfm-crash-recover"
    recs, lock, stop = [], threading.Lock(), threading.Event()
    threads = []
    try:
        store["start"](store["image"], primary, MNT, args.config)
        print("primary up; writing ...", flush=True)
        for wid in range(args.writers):
            t = threading.Thread(target=store["writer"], args=(IP, wid, stop, recs, lock), daemon=True)
            threads.append(t)
            t.start()
        time.sleep(args.duration)

        t_mark = time.time()
        crashdev("mark", "CRASH")
        docker("kill", "--signal=KILL", primary, check=False)
        stop.set()
        for t in threads:
            t.join(timeout=10)
        with lock:
            all_recs = list(recs)
        print(f"crash: {len(all_recs)} acks total; mark at {t_mark:.3f}", flush=True)

        acked_before = {m for (m, t) in all_recs if t <= t_mark}
        t_first = min((t for _, t in all_recs), default=t_mark)
        window = max(1e-6, t_mark - t_first)
        thr = len(acked_before) / window

        rep = crashdev("replay", args.upto, "CRASH")
        m = re.search(r"\{.*\}", rep.stdout or "", re.S)
        replay_info = json.loads(m.group(0)) if m else {}
        store["start"](store["image"], recover, REPLAY_MNT, args.config)
        survivors = store["survivors"]()

        # Validity contract: a replay that missed the mark replays the whole log and
        # silently under-reports loss; a run with no acks measured nothing.
        checks = {
            "mark-found": bool(replay_info.get("mark_found")),
            "writes-acked": len(acked_before) > 0,
        }
        lost = acked_before - survivors
        summary = {
            "scenario": scenario, "store": args.store, "config": args.config, "upto": args.upto,
            "acked_total": len(all_recs),
            "acked_before_crash": len(acked_before),
            "survivors": len(survivors),
            "lost_acked_writes": len(lost),
            "loss_rate": round(len(lost) / max(1, len(acked_before)), 4),
            "throughput_ops_s": round(thr, 1),
            "est_seconds_lost": round(len(lost) / max(1e-6, thr), 3),
            "write_window_s": round(window, 2),
            "replay": {k: replay_info.get(k) for k in
                       ("writes_applied", "cutoff_index", "last_flush_index", "mark_found")},
            "valid": all(checks.values()),
            "validity_failures": sorted(k for k, ok in checks.items() if not ok),
            "lost_sample": sorted(lost)[:15],
        }
        if not summary["valid"]:
            print(f"!! RUN INVALID ({', '.join(summary['validity_failures'])}); "
                  f"excluded from aggregation", flush=True)
        with open(os.path.join(outdir, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2)
        with open(os.path.join(outdir, "config.json"), "w") as f:
            json.dump(vars(args), f, indent=2)
        print("\n=== SUMMARY ===")
        print(json.dumps(summary, indent=2))
        print(f"\nresults: {outdir}")
    finally:
        docker("rm", "-f", primary, recover, check=False)
        crashdev("teardown")
        cleanup_all()


if __name__ == "__main__":
    main()
