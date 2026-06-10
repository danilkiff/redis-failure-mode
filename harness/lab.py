"""Low-level lab primitives: docker network + container control with static IPs.

Everything the harness creates is labelled ``rfm=1`` and lives on the ``rfm-net``
network so it can be torn down without touching unrelated containers on the box.
The host can reach container IPs directly (Linux bridge), so the workload client
runs on the host and talks to ``<container-ip>:<port>``.
"""
from __future__ import annotations

import socket
import subprocess
import time
from dataclasses import dataclass

RFM_LABEL = "rfm=1"
DEFAULT_NETWORK = "rfm-net"
DEFAULT_SUBNET = "172.30.0.0/24"
DEFAULT_GATEWAY = "172.30.0.1"


class CmdError(RuntimeError):
    pass


def run(args, *, check=True, capture=True, timeout=None, stdin=None):
    """Run a command, returning the CompletedProcess. Raises CmdError on failure."""
    proc = subprocess.run(
        list(args),
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        timeout=timeout,
        input=stdin,
    )
    if check and proc.returncode != 0:
        raise CmdError(
            f"command failed (rc={proc.returncode}): {' '.join(map(str, args))}\n"
            f"{(proc.stderr or '').strip()}"
        )
    return proc


def docker(*args, **kw):
    return run(["docker", *args], **kw)


def sudo(*args, **kw):
    return run(["sudo", *args], **kw)


@dataclass
class Node:
    """A cluster member backed by one container."""

    name: str          # logical role-id, e.g. "redis-master"
    container: str      # docker container name, e.g. "rfm-redis-master"
    ip: str             # static IP on rfm-net
    port: int           # primary client port
    role: str = "node"  # hint only; live role is queried via the adapter

    def pid(self) -> int:
        out = docker("inspect", "-f", "{{.State.Pid}}", self.container).stdout.strip()
        return int(out)

    def running(self) -> bool:
        p = docker("inspect", "-f", "{{.State.Running}}", self.container, check=False)
        return p.returncode == 0 and p.stdout.strip() == "true"

    def addr(self) -> str:
        return f"{self.ip}:{self.port}"


# --- network -------------------------------------------------------------------

def network_exists(name=DEFAULT_NETWORK) -> bool:
    return docker("network", "inspect", name, check=False).returncode == 0


def ensure_network(name=DEFAULT_NETWORK, subnet=DEFAULT_SUBNET, gateway=DEFAULT_GATEWAY):
    if network_exists(name):
        return
    docker("network", "create", "--subnet", subnet, "--gateway", gateway,
           "--label", RFM_LABEL, name)


def remove_network(name=DEFAULT_NETWORK):
    docker("network", "rm", name, check=False)


# --- containers ----------------------------------------------------------------

def run_container(name, image, ip, *, network=DEFAULT_NETWORK, command=None,
                  volumes=None, cap_add=None, sysctls=None, env=None,
                  entrypoint=None, extra=None) -> str:
    args = ["run", "-d", "--name", name, "--label", RFM_LABEL,
            "--network", network, "--ip", ip]
    if entrypoint is not None:
        args += ["--entrypoint", entrypoint]
    for v in (volumes or []):
        args += ["-v", v]
    for c in (cap_add or []):
        args += ["--cap-add", c]
    for s in (sysctls or []):
        args += ["--sysctl", s]
    for e in (env or []):
        args += ["-e", e]
    args += (extra or [])
    args += [image]
    if command:
        args += list(command)
    return docker(*args).stdout.strip()


def rm_container(name):
    docker("rm", "-f", name, check=False)


def dexec(container, args, *, check=True, user=None, capture=True):
    a = ["exec"]
    if user:
        a += ["-u", user]
    a += [container, *args]
    return docker(*a, check=check, capture=capture)


def logs(container, tail=50) -> str:
    return docker("logs", "--tail", str(tail), container, check=False).stdout


def cleanup_all(network=DEFAULT_NETWORK):
    """Remove every rfm-labelled container and the rfm network. Safe; idempotent."""
    ids = docker("ps", "-aq", "--filter", f"label={RFM_LABEL}", check=False).stdout.split()
    if ids:
        docker("rm", "-f", *ids, check=False)
    remove_network(network)


# --- waiting -------------------------------------------------------------------

def wait_tcp(ip, port, timeout=30.0, interval=0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((ip, port), timeout=2):
                return True
        except OSError:
            time.sleep(interval)
    return False
