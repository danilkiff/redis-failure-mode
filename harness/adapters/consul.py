"""Consul (Raft, CP for KV with default consistency).

3 server nodes, bootstrap-expect 3. Set workload maps onto KV keys ``<key>/<member>``
(PUT to add, GET ?keys to read). A Consul KV write returns ``true`` only once committed by a
quorum, so a client pinned to an isolated old leader gets an error, never an ack.

Servers run with ``raft_multiplier = 1`` — the production value Consul documents. The
shipped dev-oriented default of 5 stretches Raft timeouts so far that leader election does
not complete within a short partition (measured: zero acked writes in a 9 s window), which
would say nothing about the acknowledgement contract under test.
"""
from __future__ import annotations

import time
from typing import Optional

from ..lab import Node, ensure_network, run_container, wait_tcp
from .base import Reader, StoreAdapter, Writer

IPS = ["172.30.0.10", "172.30.0.11", "172.30.0.12"]
HTTP_PORT = 8500
RPC_PORT = 8300


def _requests():
    import requests
    return requests


def _kv_put(session, ip, key, member, timeout):
    r = session.put(f"http://{ip}:{HTTP_PORT}/v1/kv/{key}/{member}", data=b"", timeout=timeout)
    if r.status_code != 200 or r.text.strip() != "true":
        raise RuntimeError(f"consul put HTTP {r.status_code}: {r.text[:120]}")


class _Pinned(Writer):
    def __init__(self, ip, timeout=3.0):
        self.ip, self.timeout = ip, timeout
        self.s = _requests().Session()

    def add(self, key, member):
        _kv_put(self.s, self.ip, key, member, self.timeout)

    def close(self):
        self.s.close()


class _Routed(Writer):
    def __init__(self, adapter, ttl=0.25, timeout=3.0):
        self.a, self.ttl, self.timeout = adapter, ttl, timeout
        self.s = _requests().Session()
        self._ip, self._ts = None, 0.0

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
            _kv_put(self.s, self._leader_ip(), key, member, self.timeout)
        except Exception:
            self._ip = None
            raise

    def close(self):
        self.s.close()


class _ConsulReader(Reader):
    def __init__(self, adapter):
        self.a = adapter
        self.s = _requests().Session()

    def read_set(self, key):
        node = self.a.leader() or next((n for n in self.a.nodes() if n.running()), None)
        if node is None:
            return set()
        r = self.s.get(f"http://{node.ip}:{HTTP_PORT}/v1/kv/{key}/?keys", timeout=10)
        if r.status_code == 404:
            return set()
        prefix = f"{key}/"
        return {k[len(prefix):] for k in r.json() if k.startswith(prefix)}


class ConsulAdapter(StoreAdapter):
    name = "consul"

    def __init__(self, image="hashicorp/consul:1.20.6", variant="default"):
        super().__init__(variant=variant, display_name="consul")
        self.image = image
        self._nodes = [Node(f"consul-{i+1}", f"rfm-consul-{i+1}", ip, HTTP_PORT, "node")
                       for i, ip in enumerate(IPS)]

    def nodes(self):
        return list(self._nodes)

    def _node_by_ip(self, ip):
        return next((n for n in self._nodes if n.ip == ip), None)

    def start_cluster(self):
        ensure_network()
        for n in self._nodes:
            cmd = ["agent", "-server", "-bootstrap-expect=3",
                   f"-node={n.name}", f"-bind={n.ip}", "-client=0.0.0.0",
                   "-data-dir=/consul/data", "-disable-host-node-id", "-log-level=warn",
                   "-hcl=performance { raft_multiplier = 1 }"]
            for peer in self._nodes:
                cmd.append(f"-retry-join={peer.ip}")
            run_container(n.container, self.image, n.ip, command=cmd)

    def await_ready(self, timeout=60):
        for n in self._nodes:
            if not wait_tcp(n.ip, HTTP_PORT, timeout):
                raise TimeoutError(f"{n.name} http port down")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.leader() is not None:
                return
            time.sleep(0.5)
        raise TimeoutError("consul elected no leader")

    def leader(self) -> Optional[Node]:
        # Majority vote: an isolated old leader keeps self-reporting as leader, so trust the
        # answer the most reachable nodes agree on rather than the first responder.
        from collections import Counter
        req = _requests()
        votes = Counter()
        for n in self._nodes:
            if not n.running():
                continue
            try:
                addr = req.get(f"http://{n.ip}:{HTTP_PORT}/v1/status/leader", timeout=2).json()
                if addr:
                    votes[addr.split(":")[0]] += 1
            except Exception:
                continue
        if not votes:
            return None
        return self._node_by_ip(votes.most_common(1)[0][0])

    def make_writer(self, target):
        return _Routed(self) if target is None else _Pinned(target.ip)

    def make_reader(self):
        return _ConsulReader(self)
