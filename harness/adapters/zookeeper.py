"""ZooKeeper (ZAB consensus).

3-node ensemble. The set workload maps onto persistent znodes ``/<key>/<member>`` (create to
add, getChildren to read). A client pinned to a leader that gets isolated loses quorum and the
ensemble stops serving on that side, so create() errors out — the write is never acknowledged.

Leader detection uses the ``srvr`` four-letter word (whitelisted via env).
"""
from __future__ import annotations

import logging
import socket
import time
from typing import Optional

from ..lab import Node, ensure_network, run_container, wait_tcp
from .base import Reader, StoreAdapter, Writer

# kazoo is intentionally noisy on connection loss; we expect that during partitions.
logging.getLogger("kazoo").setLevel(logging.CRITICAL)

IPS = ["172.30.0.10", "172.30.0.11", "172.30.0.12"]
CLIENT_PORT = 2181


def _new_client(hosts, timeout=2.0):
    from kazoo.client import KazooClient
    from kazoo.retry import KazooRetry
    kr = KazooRetry(max_tries=1, delay=0.0, ignore_expire=False)
    return KazooClient(hosts=hosts, timeout=timeout, connection_retry=kr, command_retry=kr)


def _fourletter(ip, port, cmd, timeout=2.0) -> str:
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            s.sendall(cmd.encode())
            s.shutdown(socket.SHUT_WR)
            s.settimeout(timeout)
            data = b""
            while True:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
            return data.decode("utf-8", "replace")
    except OSError:
        return ""


class _ZkWriter(Writer):
    """One kazoo session; never retries an op (an add either acks or raises), but a failed
    op tears the session down so the next attempt starts a fresh one — otherwise a session
    that died with the old leader stays dead and the writer goes silent for the whole run."""

    def __init__(self, hosts):
        self.hosts = hosts
        self.zk = None
        self._root = None

    def _ensure(self, key):
        if self.zk is None:
            self.zk = _new_client(self.hosts)
            self.zk.start(timeout=5)
        root = f"/{key}"
        if self._root != root:
            self.zk.ensure_path(root)
            self._root = root

    def add(self, key, member):
        try:
            self._ensure(key)
            self.zk.create(f"/{key}/{member}", b"")
        except Exception:
            self.close()
            self.zk = None
            self._root = None
            raise

    def close(self):
        if self.zk is not None:
            try:
                self.zk.stop()
                self.zk.close()
            except Exception:
                pass


class _ZkReader(Reader):
    def __init__(self, hosts):
        self.hosts = hosts

    def read_set(self, key):
        zk = _new_client(self.hosts, timeout=5.0)
        zk.start(timeout=10)
        try:
            root = f"/{key}"
            zk.ensure_path(root)
            return set(zk.get_children(root))
        finally:
            zk.stop()
            zk.close()


class ZooKeeperAdapter(StoreAdapter):
    name = "zookeeper"

    def __init__(self, image="zookeeper:3.9.5", variant="default"):
        super().__init__(variant=variant, display_name="zookeeper")
        self.image = image
        self._nodes = [Node(f"zk-{i+1}", f"rfm-zk-{i+1}", ip, CLIENT_PORT, "node")
                       for i, ip in enumerate(IPS)]

    def nodes(self):
        return list(self._nodes)

    def _hosts(self):
        return ",".join(f"{n.ip}:{CLIENT_PORT}" for n in self._nodes if n.running())

    def start_cluster(self):
        ensure_network()
        for idx, node in enumerate(self._nodes, start=1):
            servers = " ".join(
                f"server.{j}={'0.0.0.0' if j == idx else peer.ip}:2888:3888;2181"
                for j, peer in enumerate(self._nodes, start=1)
            )
            env = [
                f"ZOO_MY_ID={idx}",
                f"ZOO_SERVERS={servers}",
                "ZOO_4LW_COMMANDS_WHITELIST=srvr,mntr,stat,ruok,conf,isro",
                "ZOO_STANDALONE_ENABLED=false",
                "JVMFLAGS=-Djute.maxbuffer=67108864",
            ]
            run_container(node.container, self.image, node.ip, env=env)

    def await_ready(self, timeout=90):
        for n in self._nodes:
            if not wait_tcp(n.ip, CLIENT_PORT, timeout):
                raise TimeoutError(f"{n.name} client port down")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            modes = [self._mode(n) for n in self._nodes if n.running()]
            if modes.count("leader") == 1 and modes.count("follower") >= 1:
                return
            time.sleep(1.0)
        raise TimeoutError("zookeeper ensemble not healthy")

    def _mode(self, node) -> Optional[str]:
        resp = _fourletter(node.ip, CLIENT_PORT, "srvr")
        for line in resp.splitlines():
            if line.startswith("Mode:"):
                return line.split(":", 1)[1].strip()
        return None

    def leader(self) -> Optional[Node]:
        for n in self._nodes:
            if n.running() and self._mode(n) == "leader":
                return n
        return None

    def make_writer(self, target):
        if target is None:
            return _ZkWriter(self._hosts())
        return _ZkWriter(f"{target.ip}:{CLIENT_PORT}")

    def make_reader(self):
        return _ZkReader(self._hosts())
