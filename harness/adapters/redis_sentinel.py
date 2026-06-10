"""Redis (and Redis-compatible forks) under Sentinel-managed replication.

Topology: 1 master + 2 replicas + 3 sentinels (quorum 2), static IPs on rfm-net.
The set workload uses a single key holding a Redis set: SADD to add, SMEMBERS to read.

This same adapter drives Valkey and KeyDB by swapping the image (they speak the same
protocol and ship the same `redis-server`/`redis-sentinel` binaries), which is exactly how
we test whether the forks inherit Redis's failover data-loss.
"""
from __future__ import annotations

import time
from typing import Optional

from ..lab import Node, ensure_network, run_container
from .base import Reader, StoreAdapter, Writer

MASTER_IP = "172.30.0.10"
REPLICA_IPS = ["172.30.0.11", "172.30.0.12"]
SENTINEL_IPS = ["172.30.0.21", "172.30.0.22", "172.30.0.23"]


def _redis():
    import redis  # imported lazily so the module loads without the dep present
    return redis


def _decode(x):
    return x.decode() if isinstance(x, (bytes, bytearray)) else x


class _PinnedWriter(Writer):
    """Always talks to one fixed node — used to strand a client on the old master."""

    def __init__(self, ip, port, timeout=2.0):
        self.c = _redis().Redis(host=ip, port=port, socket_timeout=timeout,
                                socket_connect_timeout=timeout, retry_on_timeout=False)

    def add(self, key, member):
        self.c.sadd(key, member)  # raises on any non-ack

    def close(self):
        try:
            self.c.close()
        except Exception:
            pass


class _RoutedWriter(Writer):
    """Re-resolves the current master via Sentinel — a leader-following client."""

    def __init__(self, adapter, ttl=0.25, timeout=2.0):
        self.adapter = adapter
        self.ttl = ttl
        self.timeout = timeout
        self._client = None
        self._addr = None
        self._ts = 0.0

    def _client_now(self):
        now = time.monotonic()
        if self._client is None or now - self._ts > self.ttl:
            m = self.adapter.leader()
            if m is None:
                raise RuntimeError("no master")
            addr = (m.ip, m.port)
            if self._client is None or addr != self._addr:
                if self._client is not None:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                self._client = _redis().Redis(host=m.ip, port=m.port,
                                              socket_timeout=self.timeout,
                                              socket_connect_timeout=self.timeout)
                self._addr = addr
            self._ts = now
        return self._client

    def add(self, key, member):
        c = self._client_now()
        try:
            c.sadd(key, member)
        except Exception:
            self._client = None  # force re-resolve next time
            raise

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass


class _SentinelReader(Reader):
    def __init__(self, adapter):
        self.adapter = adapter

    def read_set(self, key):
        m = self.adapter.leader()
        if m is None:
            return set()
        c = _redis().Redis(host=m.ip, port=m.port, socket_timeout=5, socket_connect_timeout=5)
        try:
            return {_decode(x) for x in c.smembers(key)}
        finally:
            try:
                c.close()
            except Exception:
                pass


class RedisSentinelAdapter(StoreAdapter):
    name = "redis"

    def __init__(self, image="redis:7.4.9-alpine", variant="default", display_name=None,
                 quorum=2, down_after_ms=1500, failover_timeout_ms=6000,
                 min_replicas_to_write=0, server_bin="redis-server",
                 sentinel_bin="redis-sentinel"):
        super().__init__(variant=variant, display_name=display_name or "redis")
        self.image = image
        self.quorum = quorum
        self.down_after_ms = down_after_ms
        self.failover_timeout_ms = failover_timeout_ms
        self.min_replicas_to_write = min_replicas_to_write
        self.server_bin = server_bin
        self.sentinel_bin = sentinel_bin

        self._master = Node("redis-master", "rfm-redis-master", MASTER_IP, 6379, "master")
        self._replicas = [
            Node(f"redis-replica-{i+1}", f"rfm-redis-replica-{i+1}", ip, 6379, "replica")
            for i, ip in enumerate(REPLICA_IPS)
        ]
        self._sentinels = [
            Node(f"redis-sentinel-{i+1}", f"rfm-redis-sentinel-{i+1}", ip, 26379, "sentinel")
            for i, ip in enumerate(SENTINEL_IPS)
        ]

    # -- topology ----------------------------------------------------------------
    def data_nodes(self):
        return [self._master, *self._replicas]

    def nodes(self):
        return [self._master, *self._replicas, *self._sentinels]

    def _node_by_ip(self, ip):
        for n in self.data_nodes():
            if n.ip == ip:
                return n
        return None

    # -- lifecycle ---------------------------------------------------------------
    def _common_args(self):
        a = [self.server_bin, "--port", "6379", "--bind", "0.0.0.0",
             "--protected-mode", "no", "--appendonly", "no", "--save", ""]
        if self.min_replicas_to_write:
            a += ["--min-replicas-to-write", str(self.min_replicas_to_write),
                  "--min-replicas-max-lag", "10"]
        return a

    def start_cluster(self):
        ensure_network()
        run_container(self._master.container, self.image, self._master.ip,
                      command=self._common_args())
        for r in self._replicas:
            run_container(r.container, self.image, r.ip,
                          command=self._common_args() + [
                              "--replicaof", self._master.ip, "6379",
                              "--replica-announce-ip", r.ip])
        for s in self._sentinels:
            conf = "\n".join([
                "port 26379",
                "sentinel resolve-hostnames yes",
                f"sentinel monitor mymaster {self._master.ip} 6379 {self.quorum}",
                f"sentinel down-after-milliseconds mymaster {self.down_after_ms}",
                f"sentinel failover-timeout mymaster {self.failover_timeout_ms}",
                "sentinel parallel-syncs mymaster 1",
            ]) + "\n"
            cmd = ["sh", "-c",
                   'printf "%s" "$CONF" > /data/sentinel.conf && '
                   f'exec {self.sentinel_bin} /data/sentinel.conf']
            run_container(s.container, self.image, s.ip, command=cmd, env=[f"CONF={conf}"])

    def await_ready(self, timeout=60):
        from ..lab import wait_tcp
        if not wait_tcp(self._master.ip, 6379, timeout):
            raise TimeoutError("master not listening")
        for s in self._sentinels:
            if not wait_tcp(s.ip, 26379, timeout):
                raise TimeoutError(f"{s.name} not listening")
        redis = _redis()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                c = redis.Redis(host=self._master.ip, port=6379, socket_timeout=2)
                info = c.info("replication")
                c.close()
                if info.get("connected_slaves", 0) >= len(self._replicas):
                    sc = redis.Redis(host=self._sentinels[0].ip, port=26379, socket_timeout=2)
                    addr = sc.execute_command("SENTINEL", "get-master-addr-by-name", "mymaster")
                    sc.close()
                    if addr:
                        return
            except Exception:
                pass
            time.sleep(0.5)
        raise TimeoutError("redis cluster did not become ready")

    # -- live role ---------------------------------------------------------------
    def leader(self) -> Optional[Node]:
        redis = _redis()
        for s in self._sentinels:
            if not s.running():
                continue
            try:
                c = redis.Redis(host=s.ip, port=26379, socket_timeout=2, socket_connect_timeout=2)
                addr = c.execute_command("SENTINEL", "get-master-addr-by-name", "mymaster")
                c.close()
                if addr:
                    return self._node_by_ip(_decode(addr[0]))
            except Exception:
                continue
        return None

    # -- workload ----------------------------------------------------------------
    def make_writer(self, target):
        if target is None:
            return _RoutedWriter(self)
        return _PinnedWriter(target.ip, target.port)

    def make_reader(self):
        return _SentinelReader(self)
