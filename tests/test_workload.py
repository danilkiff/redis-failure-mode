"""Workload bookkeeping against a deterministic fake adapter.

The properties the loss metric rests on: every attempt is recorded with the right
status, members are globally unique (loss reduces to set difference), an ack is recorded
only when the writer returned, and stop() freezes the history.
"""
import json
import time

from harness.workload import Workload


class FlakyWriter:
    def __init__(self, fail_every):
        self.fail_every = fail_every
        self.n = 0
        self.closed = False

    def add(self, key, member):
        self.n += 1
        if self.fail_every and self.n % self.fail_every == 0:
            raise RuntimeError("injected")

    def close(self):
        self.closed = True


class FakeAdapter:
    def __init__(self, fail_every=0):
        self.fail_every = fail_every
        self.writers = []

    def make_writer(self, target):
        w = FlakyWriter(self.fail_every)
        self.writers.append(w)
        return w


class Target:
    name = "node-1"


def run_workload(adapter, n_pinned=1, n_routed=2, secs=0.15):
    wl = Workload(adapter, "k", rate_ms=0.2, log=lambda *_: None)
    wl.start(pin_target=Target(), n_pinned=n_pinned, n_routed=n_routed)
    time.sleep(secs)
    wl.stop()
    return wl


def test_statuses_and_errors_recorded():
    wl = run_workload(FakeAdapter(fail_every=3))
    assert {r["status"] for r in wl.records} == {"ok", "fail"}
    assert all(r["err"] == "RuntimeError" for r in wl.records if r["status"] == "fail")
    assert all(r["t1"] >= r["t0"] for r in wl.records)


def test_members_globally_unique():
    wl = run_workload(FakeAdapter(fail_every=3), n_pinned=2, n_routed=2)
    members = [r["member"] for r in wl.records]
    assert len(members) == len(set(members))


def test_roles_and_targets_attributed():
    wl = run_workload(FakeAdapter(), n_pinned=2, n_routed=1)
    seen = {(r["role"], r["target"]) for r in wl.records}
    assert ("pinned", "node-1") in seen
    assert ("routed", "routed") in seen


def test_stop_joins_writers_and_freezes_history():
    adapter = FakeAdapter()
    wl = run_workload(adapter)
    n = len(wl.records)
    time.sleep(0.05)
    assert len(wl.records) == n
    assert all(w.closed for w in adapter.writers)


def test_acked_matches_ok_records():
    wl = run_workload(FakeAdapter(fail_every=2))
    assert wl.acked() == {r["member"] for r in wl.records if r["status"] == "ok"}


def test_dump_is_jsonl_of_every_record(tmp_path):
    wl = run_workload(FakeAdapter())
    path = tmp_path / "history.jsonl"
    wl.dump(str(path))
    lines = [json.loads(l) for l in path.read_text().splitlines()]
    assert lines == wl.records
