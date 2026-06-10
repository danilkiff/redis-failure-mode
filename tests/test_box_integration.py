"""Box-only integration: properties of the harness against real stores and the kernel.

Unit tests validate the measurement code; these validate the assumptions mocks would
happily encode wrong — that a reader returns *every* acked member at scale, that the
nemesis cuts node links (and only node links), and that the dm-log-writes pipeline keeps
fsync'd data while dropping the unflushed tail.

Run on the lab box:  RFM_BOX=1 pytest -q -m box
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.box

REPO = Path(__file__).resolve().parents[1]


# --- reader completeness ----------------------------------------------------------
# A truncating read (pagination, range limit) fabricates losses on every store.

CASES = [("redis", 20000), ("etcd", 5000), ("zookeeper", 3000), ("consul", 2000)]


@pytest.mark.parametrize("store,n", CASES, ids=[c[0] for c in CASES])
def test_reader_returns_every_acked_member(store, n):
    from harness.lab import cleanup_all
    from harness.runner import get_adapter

    cleanup_all()
    adapter = get_adapter(store, "default")
    try:
        adapter.start_cluster()
        adapter.await_ready(timeout=120)
        writer = adapter.make_writer(adapter.leader())
        members = {f"m{i}" for i in range(n)}
        for m in sorted(members):
            writer.add("completeness", m)
        writer.close()
        time.sleep(1.0)
        got = adapter.make_reader().read_set("completeness")
        missing = members - got
        assert not missing, f"{len(missing)}/{n} acked members missing from the read"
    finally:
        adapter.teardown()


# --- nemesis connectivity ---------------------------------------------------------
# The partition must cut node<->node links both ways, leave the majority side and the
# host<->node path intact, and heal back to full connectivity.

def _ping(pid, ip):
    from harness.lab import run
    p = run(["sudo", "nsenter", "-t", str(pid), "-n",
             "ping", "-c", "1", "-W", "1", ip], check=False)
    return p.returncode == 0


def test_partition_cuts_node_links_not_host_and_heals():
    from harness.lab import cleanup_all, wait_tcp
    from harness.nemesis import Nemesis
    from harness.runner import get_adapter

    cleanup_all()
    adapter = get_adapter("etcd", "default")
    try:
        adapter.start_cluster()
        adapter.await_ready(timeout=120)
        n1, n2, n3 = adapter.nodes()
        nem = Nemesis(adapter.nodes(), log=lambda *_: None)

        assert _ping(n1.pid(), n2.ip) and _ping(n2.pid(), n3.ip)

        nem.isolate(n1)
        assert not _ping(n1.pid(), n2.ip)        # cut outbound
        assert not _ping(n2.pid(), n1.ip)        # cut inbound
        assert _ping(n2.pid(), n3.ip)            # majority side untouched
        assert wait_tcp(n1.ip, n1.port, 3)       # host still reaches the isolated node

        nem.heal()
        assert _ping(n1.pid(), n2.ip) and _ping(n2.pid(), n1.ip)
    finally:
        adapter.teardown()


# --- power-loss reference workload ------------------------------------------------
# The claim findings.md §2 rests on: an fsync'd file written before the mark survives
# the replay, an unflushed file written after the fsync does not.

def _crashdev(*args):
    return subprocess.run(
        ["sudo", "bash", str(REPO / "scripts" / "crashdev.sh"), *args],
        check=True, capture_output=True, text=True)


def test_power_loss_keeps_fsynced_and_drops_unflushed():
    _crashdev("teardown")
    _crashdev("setup", "256", "1024")
    try:
        mnt = "/var/tmp/rfm-crash/mnt"
        with open(f"{mnt}/durable", "w") as f:
            f.write("D" * 4096)
            f.flush()
            os.fsync(f.fileno())
        dirfd = os.open(mnt, os.O_RDONLY)
        os.fsync(dirfd)
        os.close(dirfd)
        with open(f"{mnt}/volatile", "w") as f:
            f.write("V" * 4096)
            f.flush()                            # page cache only, no fsync

        _crashdev("mark", "CRASH")
        _crashdev("replay", "mark", "CRASH")

        rep = "/var/tmp/rfm-crash/replay"
        assert Path(f"{rep}/durable").read_text() == "D" * 4096
        volatile = Path(f"{rep}/volatile")
        assert (not volatile.exists()) or volatile.read_text() == ""
    finally:
        _crashdev("teardown")
