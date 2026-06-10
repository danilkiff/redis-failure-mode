"""Adapter interface shared by every store under test.

The workload only knows about three things, so any new store needs only these:
  * a cluster lifecycle (start / await / teardown),
  * a live ``leader()`` query (so the nemesis can isolate it and routed writers can follow it),
  * a ``make_writer`` / ``make_reader`` pair implementing the *set workload*
    ("add a globally-unique member", "read all members").

A writer pinned to a given node keeps talking to that node no matter what (this is how we
strand a client on the old leader). A writer with ``target=None`` re-resolves the current
leader before writing (a leader-following client).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..lab import Node, cleanup_all


class Writer(ABC):
    @abstractmethod
    def add(self, key: str, member: str) -> None:
        """Add one member. Must raise on anything other than a positive acknowledgement."""

    def close(self) -> None:
        pass


class Reader(ABC):
    @abstractmethod
    def read_set(self, key: str) -> set[str]:
        """Return all members currently in the set, read from the current leader."""

    def close(self) -> None:
        pass


class StoreAdapter(ABC):
    name = "store"

    def __init__(self, variant: str = "default", display_name: Optional[str] = None):
        self.variant = variant
        if display_name:
            self.name = display_name

    @abstractmethod
    def start_cluster(self) -> None: ...

    @abstractmethod
    def await_ready(self, timeout: float = 60) -> None: ...

    @abstractmethod
    def nodes(self) -> list[Node]:
        """All nodes the nemesis may act on (data + control plane)."""

    @abstractmethod
    def leader(self) -> Optional[Node]:
        """The node that currently accepts writes (master / Raft leader), live-queried."""

    @abstractmethod
    def make_writer(self, target: Optional[Node]) -> Writer: ...

    @abstractmethod
    def make_reader(self) -> Reader: ...

    def teardown(self) -> None:
        cleanup_all()

    def describe(self) -> dict:
        return {"store": self.name, "variant": self.variant}
