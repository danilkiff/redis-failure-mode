"""Concurrent set-add workload with a full operation history.

Each writer thread repeatedly adds a globally-unique member and records whether the store
acknowledged it. "pinned" writers stay on one node (the soon-to-be-deposed leader); "routed"
writers follow the current leader. The recorded history + a final read is all the checker
needs to count acknowledged-but-lost writes.
"""
from __future__ import annotations

import json
import threading
import time


class Workload:
    def __init__(self, adapter, key, rate_ms=1.0, log=print):
        self.adapter = adapter
        self.key = key
        self.rate = rate_ms / 1000.0
        self.log = log
        self.records = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads = []
        self.t_start = None

    def _loop(self, wid, role, target):
        writer = self.adapter.make_writer(target)
        tgt = target.name if target is not None else "routed"
        seq = 0
        while not self._stop.is_set():
            member = f"w{wid}-{seq}"
            seq += 1
            t0 = time.time()
            status, err = "ok", None
            try:
                writer.add(self.key, member)
            except Exception as e:
                status, err = "fail", type(e).__name__
            t1 = time.time()
            rec = {"wid": wid, "role": role, "target": tgt, "member": member,
                   "t0": round(t0, 4), "t1": round(t1, 4), "status": status}
            if err:
                rec["err"] = err
            with self._lock:
                self.records.append(rec)
            if self.rate:
                time.sleep(self.rate)
        writer.close()

    def start(self, pin_target, n_pinned, n_routed):
        self.t_start = time.time()
        wid = 0
        specs = [("pinned", pin_target)] * n_pinned + [("routed", None)] * n_routed
        for role, target in specs:
            t = threading.Thread(target=self._loop, args=(wid, role, target), daemon=True)
            self._threads.append(t)
            wid += 1
        for t in self._threads:
            t.start()
        self.log(f"[workload] {n_pinned} pinned (-> {getattr(pin_target,'name','?')}) "
                 f"+ {n_routed} routed writers")

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=15)
        with self._lock:
            n = len(self.records)
        self.log(f"[workload] stopped; {n} ops recorded")

    def acked(self):
        with self._lock:
            return {r["member"] for r in self.records if r["status"] == "ok"}

    def dump(self, path):
        with self._lock, open(path, "w") as f:
            for r in self.records:
                f.write(json.dumps(r) + "\n")
