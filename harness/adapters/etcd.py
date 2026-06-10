"""etcd (Raft, strongly consistent) — the headline contrast to Redis.

3-node cluster, quorum 2. The set workload maps onto keys ``<key>/<member>`` (Put to add,
range-over-prefix to read). Driven entirely through etcd's gRPC-gateway HTTP/JSON API so we
need no native client library.

Under the identical nemesis (isolate the leader, keep writing to it), a client pinned to the
deposed leader cannot get a Put committed without quorum, so the write is never acknowledged —
it is a *failed* op, not a lost one. That is the whole point of the comparison.
"""
from __future__ import annotations

import base64
import time
from typing import Optional

from ..lab import Node, ensure_network, run_container, wait_tcp
from .base import Reader, StoreAdapter, Writer

IPS = ["172.30.0.10", "172.30.0.11", "172.30.0.12"]
CLIENT_PORT = 2379
PEER_PORT = 2380


def _requests():
    import requests
    return requests


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def _prefix_end(prefix: bytes) -> bytes:
    end = bytearray(prefix)
    for i in range(len(end) - 1, -1, -1):
        if end[i] < 0xFF:
            end[i] += 1
            return bytes(end[: i + 1])
    return b"\x00"


def _put(session, ip, key, member, timeout):
    r = session.post(f"http://{ip}:{CLIENT_PORT}/v3/kv/put",
                     json={"key": _b64(f"{key}/{member}"), "value": _b64("")},
                     timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"etcd put HTTP {r.status_code}: {r.text[:120]}")


class _Pinned(Writer):
    def __init__(self, ip, timeout=2.0):
        self.ip = ip
        self.timeout = timeout
        self.s = _requests().Session()

    def add(self, key, member):
        _put(self.s, self.ip, key, member, self.timeout)

    def close(self):
        self.s.close()


class _Routed(Writer):
    def __init__(self, adapter, ttl=0.25, timeout=2.0):
        self.a = adapter
        self.ttl = ttl
        self.timeout = timeout
        self.s = _requests().Session()
        self._ip = None
        self._ts = 0.0

    def _leader_ip(self):
        now = time.monotonic()
        if self._ip is None or now - self._ts > self.ttl:
            l = self.a.leader()
            if l is None:
                raise RuntimeError("no leader")
            self._ip, self._ts = l.ip, now
        return self._ip

    def add(self, key, member):
        try:
            _put(self.s, self._leader_ip(), key, member, self.timeout)
        except Exception:
            self._ip = None
            raise

    def close(self):
        self.s.close()


class _EtcdReader(Reader):
    def __init__(self, adapter):
        self.a = adapter
        self.s = _requests().Session()

    def read_set(self, key):
        node = self.a.leader() or next((n for n in self.a.nodes() if n.running()), None)
        if node is None:
            return set()
        prefix = f"{key}/"
        r = self.s.post(f"http://{node.ip}:{CLIENT_PORT}/v3/kv/range",
                        json={"key": _b64(prefix),
                              "range_end": base64.b64encode(_prefix_end(prefix.encode())).decode()},
                        timeout=10)
        out = set()
        for kv in r.json().get("kvs", []):
            k = base64.b64decode(kv["key"]).decode()
            out.add(k[len(prefix):])
        return out


class EtcdAdapter(StoreAdapter):
    name = "etcd"

    def __init__(self, image="quay.io/coreos/etcd:v3.5.17", variant="default"):
        super().__init__(variant=variant, display_name="etcd")
        self.image = image
        self._nodes = [Node(f"etcd-{i+1}", f"rfm-etcd-{i+1}", ip, CLIENT_PORT, "node")
                       for i, ip in enumerate(IPS)]

    def nodes(self):
        return list(self._nodes)

    def _node_by_ip(self, ip):
        return next((n for n in self._nodes if n.ip == ip), None)

    def start_cluster(self):
        ensure_network()
        cluster = ",".join(f"{n.name}=http://{n.ip}:{PEER_PORT}" for n in self._nodes)
        for n in self._nodes:
            flags = [
                "--name", n.name, "--data-dir", "/etcd-data",
                "--listen-client-urls", f"http://0.0.0.0:{CLIENT_PORT}",
                "--advertise-client-urls", f"http://{n.ip}:{CLIENT_PORT}",
                "--listen-peer-urls", f"http://0.0.0.0:{PEER_PORT}",
                "--initial-advertise-peer-urls", f"http://{n.ip}:{PEER_PORT}",
                "--initial-cluster", cluster,
                "--initial-cluster-state", "new",
                "--initial-cluster-token", "rfm-etcd",
                "--log-level", "warn",
            ]
            run_container(n.container, self.image, n.ip,
                          entrypoint="/usr/local/bin/etcd", command=flags)

    def await_ready(self, timeout=60):
        for n in self._nodes:
            if not wait_tcp(n.ip, CLIENT_PORT, timeout):
                raise TimeoutError(f"{n.name} client port down")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.leader() is not None:
                return
            time.sleep(0.5)
        raise TimeoutError("etcd elected no leader")

    def leader(self) -> Optional[Node]:
        req = _requests()
        for n in self._nodes:
            if not n.running():
                continue
            try:
                st = req.post(f"http://{n.ip}:{CLIENT_PORT}/v3/maintenance/status",
                              json={}, timeout=2).json()
                lid = str(st.get("leader", "0"))
                if lid in ("", "0"):
                    continue
                members = req.post(f"http://{n.ip}:{CLIENT_PORT}/v3/cluster/member/list",
                                   json={}, timeout=2).json().get("members", [])
                for m in members:
                    if str(m.get("ID")) == lid:
                        for u in m.get("clientURLs", []):
                            ip = u.split("//")[1].split(":")[0]
                            node = self._node_by_ip(ip)
                            if node:
                                return node
            except Exception:
                continue
        return None

    def make_writer(self, target):
        return _Routed(self) if target is None else _Pinned(target.ip)

    def make_reader(self):
        return _EtcdReader(self)
