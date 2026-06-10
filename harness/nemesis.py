"""Store-agnostic fault injection.

Network partitions are enforced with iptables *inside each container's network
namespace* (entered via ``nsenter`` as root). This keeps the host's own firewall
untouched and isolated from other containers on the box. A dedicated chain ``RFM``
is hooked into INPUT/OUTPUT so heal() is a single flush.

The host is never partitioned from any node — only node<->node links are cut — so
the workload client (running on the host) keeps talking to nodes on *both* sides of
the partition, exactly like clients stranded on either side of a real network split.
"""
from __future__ import annotations

import time

from .lab import Node, docker, sudo

CHAIN = "RFM"


class Nemesis:
    def __init__(self, nodes, log=print):
        self.nodes = list(nodes)
        self.log = log
        self._partitioned = False
        self.events = []  # list of (t_wall, kind, detail)

    def _record(self, kind, detail):
        self.events.append((time.time(), kind, detail))

    # -- iptables plumbing ------------------------------------------------------
    def _ipt(self, pid, args, check=True):
        return sudo("nsenter", "-t", str(pid), "-n", "iptables", *args, check=check)

    def _ensure_chain(self, node) -> int:
        pid = node.pid()
        self._ipt(pid, ["-N", CHAIN], check=False)
        if self._ipt(pid, ["-C", "INPUT", "-j", CHAIN], check=False).returncode != 0:
            self._ipt(pid, ["-I", "INPUT", "-j", CHAIN])
        if self._ipt(pid, ["-C", "OUTPUT", "-j", CHAIN], check=False).returncode != 0:
            self._ipt(pid, ["-I", "OUTPUT", "-j", CHAIN])
        return pid

    # -- partitions -------------------------------------------------------------
    def partition(self, groups):
        """Fully isolate each group of Nodes from every other group."""
        self.heal()
        for i, grp in enumerate(groups):
            others = [n for j, g in enumerate(groups) if j != i for n in g]
            for node in grp:
                pid = self._ensure_chain(node)
                for peer in others:
                    self._ipt(pid, ["-A", CHAIN, "-s", peer.ip, "-j", "DROP"])
                    self._ipt(pid, ["-A", CHAIN, "-d", peer.ip, "-j", "DROP"])
        self._partitioned = True
        desc = "  |  ".join(",".join(n.name for n in g) for g in groups)
        self._record("partition", desc)
        self.log(f"[nemesis] partition: {desc}")

    def isolate(self, node):
        """Cut one node off from all the others (minority of one)."""
        rest = [n for n in self.nodes if n.name != node.name]
        self.partition([[node], rest])

    def heal(self):
        for node in self.nodes:
            if not node.running():
                continue
            try:
                pid = node.pid()
            except Exception:
                continue
            self._ipt(pid, ["-F", CHAIN], check=False)
        if self._partitioned:
            self._record("heal", "")
            self.log("[nemesis] healed")
        self._partitioned = False

    # -- process faults ---------------------------------------------------------
    def kill(self, node, signal="KILL"):
        docker("kill", f"--signal={signal}", node.container, check=False)
        self._record("kill", f"{node.name}/{signal}")
        self.log(f"[nemesis] kill {node.name} ({signal})")

    def stop(self, node, t=0):
        docker("stop", "-t", str(t), node.container, check=False)
        self._record("stop", node.name)

    def start(self, node):
        docker("start", node.container, check=False)
        self._record("start", node.name)
        self.log(f"[nemesis] start {node.name}")

    def pause(self, node):
        docker("pause", node.container, check=False)
        self._record("pause", node.name)
        self.log(f"[nemesis] pause {node.name}")

    def resume(self, node):
        docker("unpause", node.container, check=False)
        self._record("resume", node.name)
        self.log(f"[nemesis] resume {node.name}")
