"""Fail-closed network and egress-policy provisioning (Inc 3e).

The evaluator attaches only to a dedicated internal bridge. A dual-homed gateway
is the single path to the inference upstream, and its network namespace gets a
default-deny egress policy before the evaluator is allowed to start.

All commands are injected, so the sequence is testable without a daemon or root.
Every created resource is labeled with the run, and rollback removes only the
resources this call created.
"""

from __future__ import annotations

import ipaddress
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from skillkit.evals.runner.gateway import GatewayConfig, GatewayConfigError
from skillkit.evals.runner.isolation import BUILTIN_NETWORKS
from skillkit.evals.runner.types import LOCAL_MODEL

OWNER_LABEL = "skillkit.owner=skillkit"
GATEWAY_IMAGE_USER = "65534:65534"
DEFAULT_GATEWAY_MODEL = LOCAL_MODEL.partition("/")[2]


class NetworkError(RuntimeError):
    """Raised when the isolated network or its egress policy is not verified."""


@dataclass(frozen=True)
class NetworkPlan:
    """The three run-scoped resources that make up one isolated network."""

    internal: str
    external: str
    gateway: str
    internal_subnet: str
    external_subnet: str
    run_id: str = ""

    def __post_init__(self) -> None:
        for name in (self.internal, self.external, self.gateway):
            if not name or name in BUILTIN_NETWORKS:
                raise NetworkError(f"network resource must be a dedicated name, not {name!r}")
        if not self.run_id:
            object.__setattr__(self, "run_id", self.internal.rsplit("-", 1)[0])

    def label(self) -> str:
        return f"skillkit.run={self.run_id}"


def validate_upstream(ip: str, port: int) -> tuple[str, int]:
    """Accept only a literal IPv4 address and a non-privileged port."""
    try:
        parsed = ipaddress.IPv4Address(ip)
    except ValueError as err:
        raise NetworkError(f"upstream must be a literal IPv4 address: {ip!r}") from err
    if not 0 < port < 65536:
        raise NetworkError(f"upstream port is out of range: {port}")
    return str(parsed), port


def _call(argv: list[str], runner: Callable[..., subprocess.CompletedProcess]) -> subprocess.CompletedProcess:
    try:
        return runner(argv, capture_output=True, text=True, check=False)
    except OSError as err:
        raise NetworkError(f"command failed to start: {argv[0]}: {err}") from err


def create_internal_network(
    docker: Path,
    plan: NetworkPlan,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> None:
    """Create the evaluator-only bridge with no external route."""
    argv = [
        *sudo,
        str(docker),
        "network",
        "create",
        "--driver",
        "bridge",
        "--internal",
        "--subnet",
        plan.internal_subnet,
        "--opt",
        "com.docker.network.bridge.gateway_mode_ipv4=isolated",
        "--label",
        OWNER_LABEL,
        "--label",
        plan.label(),
        plan.internal,
    ]
    result = _call(argv, runner)
    if result.returncode != 0:
        raise NetworkError(f"could not create the internal network: {(result.stderr or '').strip()}")


def create_external_network(
    docker: Path,
    plan: NetworkPlan,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> None:
    """Create the ordinary bridge the gateway uses to reach the upstream."""
    argv = [
        *sudo,
        str(docker),
        "network",
        "create",
        "--driver",
        "bridge",
        "--subnet",
        plan.external_subnet,
        "--label",
        OWNER_LABEL,
        "--label",
        plan.label(),
        plan.external,
    ]
    result = _call(argv, runner)
    if result.returncode != 0:
        raise NetworkError(f"could not create the external network: {(result.stderr or '').strip()}")


def start_gateway(
    docker: Path,
    plan: NetworkPlan,
    *,
    image: str,
    upstream_ip: str,
    upstream_port: int,
    model: str,
    container_id_file: Path | None,
    privileged: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> str:
    """Start the dual-homed gateway container; it never receives NET_ADMIN."""
    if privileged:
        raise NetworkError("the gateway must never be privileged")
    argv = [
        *sudo,
        str(docker),
        "run",
        "-d",
        "--name",
        plan.gateway,
        "--pull=never",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
        "--user",
        GATEWAY_IMAGE_USER,
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,mode=1777,size=16m",
        "--network",
        f"name={plan.external}",
        "--network",
        f"name={plan.internal},alias=inference",
        "--label",
        OWNER_LABEL,
        "--label",
        plan.label(),
        image,
        "--upstream-ip",
        upstream_ip,
        "--upstream-port",
        str(upstream_port),
        "--model",
        model,
    ]
    result = _call(argv, runner)
    if result.returncode != 0:
        raise NetworkError(f"could not start the gateway: {(result.stderr or '').strip()}")
    container_id = (result.stdout or "").strip() or plan.gateway
    if container_id_file is not None:
        container_id_file.write_text(container_id + "\n", encoding="utf-8")
    return container_id


def gateway_namespace_pid(
    container: str,
    *,
    docker: Path,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> int:
    """Resolve the gateway's namespace identity once, immediately before use."""
    result = _call([*sudo, str(docker), "inspect", "-f", "{{.State.Pid}}", container], runner)
    if result.returncode != 0:
        raise NetworkError(f"could not resolve the gateway namespace: {(result.stderr or '').strip()}")
    try:
        pid = int((result.stdout or "").strip())
    except ValueError as err:
        raise NetworkError("gateway namespace identity is not a pid") from err
    if pid <= 0:
        raise NetworkError("gateway namespace identity is not running")
    return pid


def _iptables(pid: int, sudo: Sequence[str], *args: str) -> list[str]:
    return [*sudo, "nsenter", "-t", str(pid), "-n", "iptables", *args]


def _ip6tables(pid: int, sudo: Sequence[str], *args: str) -> list[str]:
    return [*sudo, "nsenter", "-t", str(pid), "-n", "ip6tables", *args]


def policy_commands(pid: int, upstream_ip: str, upstream_port: int, sudo: Sequence[str]) -> list[list[str]]:
    """The exact default-deny policy, applied in a fixed order."""
    return [
        _iptables(pid, sudo, "-A", "OUTPUT", "-m", "conntrack", "--ctstate", "ESTABLISHED", "-j", "ACCEPT"),
        _iptables(
            pid,
            sudo,
            "-A",
            "OUTPUT",
            "-p",
            "tcp",
            "-d",
            upstream_ip,
            "--dport",
            str(upstream_port),
            "-m",
            "conntrack",
            "--ctstate",
            "NEW",
            "-j",
            "ACCEPT",
        ),
        _iptables(pid, sudo, "-P", "OUTPUT", "DROP"),
        _ip6tables(pid, sudo, "-P", "OUTPUT", "DROP"),
    ]


def install_egress_policy(
    *,
    namespace_pid: int,
    upstream_ip: str,
    upstream_port: int,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> None:
    """Install the default-deny egress policy inside the gateway namespace."""
    upstream_ip, upstream_port = validate_upstream(upstream_ip, upstream_port)
    for argv in policy_commands(namespace_pid, upstream_ip, upstream_port, sudo):
        result = _call(argv, runner)
        if result.returncode != 0:
            raise NetworkError(f"could not apply the egress policy: {(result.stderr or '').strip()}")


def verify_egress_policy(
    *,
    namespace_pid: int,
    upstream_ip: str,
    upstream_port: int,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> None:
    """Read the effective rules back; anything but the expected policy fails."""
    upstream_ip, upstream_port = validate_upstream(upstream_ip, upstream_port)
    v4 = _call(_iptables(namespace_pid, sudo, "-S"), runner)
    v6 = _call(_ip6tables(namespace_pid, sudo, "-S"), runner)
    if v4.returncode != 0 or v6.returncode != 0:
        raise NetworkError("could not verify the egress policy")

    def output_lines(output: str) -> list[list[str]]:
        return [line.split() for line in output.splitlines() if line.startswith(("-P OUTPUT ", "-A OUTPUT "))]

    rules4 = output_lines(v4.stdout or "")
    rules6 = output_lines(v6.stdout or "")
    expected4 = [
        ["-P", "OUTPUT", "DROP"],
        ["-A", "OUTPUT", "-m", "conntrack", "--ctstate", "ESTABLISHED", "-j", "ACCEPT"],
        [
            "-A",
            "OUTPUT",
            "-d",
            f"{upstream_ip}/32",
            "-p",
            "tcp",
            "--dport",
            str(upstream_port),
            "-m",
            "conntrack",
            "--ctstate",
            "NEW",
            "-j",
            "ACCEPT",
        ],
    ]
    for rule in rules4:
        if "-m" in rule:
            for index in range(len(rule) - 1):
                if rule[index : index + 2] == ["-m", "tcp"]:
                    del rule[index : index + 2]
                    break
    if len(rules4) != len(expected4) or any(
        Counter(actual) != Counter(expected) for actual, expected in zip(rules4, expected4, strict=True)
    ):
        raise NetworkError("the IPv4 egress policy does not match the configured upstream")
    if rules6 != [["-P", "OUTPUT", "DROP"]]:
        raise NetworkError("the IPv6 egress policy is not default-deny")


def container_ip(
    container: str,
    network_name: str,
    *,
    docker: Path,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> str:
    """Resolve a container's address on one network."""
    template = f'{{{{(index .NetworkSettings.Networks "{network_name}").IPAddress}}}}'
    result = _call([*sudo, str(docker), "inspect", "-f", template, container], runner)
    address = (result.stdout or "").strip()
    if result.returncode != 0 or not address:
        raise NetworkError(f"could not resolve the address of {container} on {network_name}")
    return validate_upstream(address, 1)[0]


def wait_for_gateway(
    container: str,
    *,
    docker: Path,
    timeout_s: float,
    probe: Callable[[], bool] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Block until the gateway answers healthy, or fail closed.

    The default probe runs inside the gateway: an isolated bridge assigns the
    first endpoint the bridge address, so a host-side probe would loop back to
    the host instead of reaching the container.
    """
    check = probe if probe is not None else lambda: _exec_probe(docker, container, runner, sudo)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        sleep(0.05)
    raise NetworkError(f"gateway {container} did not become healthy within {timeout_s}s")


def _exec_probe(
    docker: Path,
    container: str,
    runner: Callable[..., subprocess.CompletedProcess],
    sudo: Sequence[str],
) -> bool:
    code = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)"
    result = _call([*sudo, str(docker), "exec", container, "python", "-c", code], runner)
    return result.returncode == 0


@dataclass(frozen=True)
class Provisioned:
    """Verified handles for one isolated network."""

    internal_network: str
    gateway_container: str
    upstream_ip: str
    upstream_port: int


def plan_for(run_id: str) -> NetworkPlan:
    """Derive bounded, run-scoped network names and unique subnets from a run id."""
    import hashlib

    if not run_id or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for char in run_id.lower()):
        raise NetworkError(f"run id must be a safe lowercase token: {run_id!r}")
    slug = run_id.lower().replace("_", "-")[:40].strip("-") or "run"
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    octet_a = int(digest[0:2], 16) % 200 + 20
    octet_b = int(digest[2:4], 16) % 200 + 20
    return NetworkPlan(
        internal=f"skillkit-int-{slug}-{digest[:6]}",
        external=f"skillkit-ext-{slug}-{digest[:6]}",
        gateway=f"skillkit-gw-{slug}-{digest[:6]}",
        internal_subnet=f"172.{octet_a}.0.0/16",
        external_subnet=f"172.{octet_b}.0.0/16",
        run_id=run_id,
    )


def teardown(
    docker: Path,
    plan: NetworkPlan,
    *,
    gateway_container: str,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
) -> None:
    """Remove only the resources named by this plan."""
    _call([*sudo, str(docker), "rm", "-f", gateway_container], runner)
    _call([*sudo, str(docker), "network", "rm", plan.internal], runner)
    _call([*sudo, str(docker), "network", "rm", plan.external], runner)


def provision(
    docker: Path,
    plan: NetworkPlan,
    *,
    image: str,
    upstream_ip: str,
    upstream_port: int,
    model: str = DEFAULT_GATEWAY_MODEL,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sudo: Sequence[str] = ("sudo", "-n"),
    probe: Callable[[], bool] | None = None,
    gateway_timeout_s: float = 30.0,
    on_created: Callable[[str], None] | None = None,
) -> Provisioned:
    """Provision, gate, and verify; roll back everything this call created on failure."""
    upstream_ip, upstream_port = validate_upstream(upstream_ip, upstream_port)
    try:
        GatewayConfig(allowed_models=(model,), upstream_url=f"http://{upstream_ip}:{upstream_port}/v1").validated()
    except GatewayConfigError as err:
        raise NetworkError(f"invalid gateway configuration: {err}") from err
    created: list[str] = []
    gateway_container = ""

    def remember(kind: str, name: str) -> None:
        created.append(f"{kind}:{name}")
        if on_created is not None:
            on_created(f"{kind}:{name}")

    try:
        create_internal_network(docker, plan, runner=runner, sudo=sudo)
        remember("network", plan.internal)
        create_external_network(docker, plan, runner=runner, sudo=sudo)
        remember("network", plan.external)
        gateway_container = start_gateway(
            docker,
            plan,
            image=image,
            upstream_ip=upstream_ip,
            upstream_port=upstream_port,
            model=model,
            container_id_file=None,
            runner=runner,
            sudo=sudo,
        )
        remember("gateway", plan.gateway)
        wait_for_gateway(
            gateway_container,
            docker=docker,
            timeout_s=gateway_timeout_s,
            probe=probe,
            runner=runner,
            sudo=sudo,
        )
        pid = gateway_namespace_pid(gateway_container, docker=docker, runner=runner, sudo=sudo)
        install_egress_policy(
            namespace_pid=pid,
            upstream_ip=upstream_ip,
            upstream_port=upstream_port,
            runner=runner,
            sudo=sudo,
        )
        verify_egress_policy(
            namespace_pid=pid,
            upstream_ip=upstream_ip,
            upstream_port=upstream_port,
            runner=runner,
            sudo=sudo,
        )
    except Exception as err:
        if gateway_container:
            _call([*sudo, str(docker), "rm", "-f", gateway_container], runner)
        for entry in reversed(created):
            kind, _, name = entry.partition(":")
            if kind == "network":
                _call([*sudo, str(docker), "network", "rm", name], runner)
        if isinstance(err, NetworkError):
            raise
        raise NetworkError(f"network provisioning failed: {err}") from err

    return Provisioned(
        internal_network=plan.internal,
        gateway_container=gateway_container,
        upstream_ip=upstream_ip,
        upstream_port=upstream_port,
    )


def main(argv: Sequence[str] | None = None, *, runner=subprocess.run, sudo: Sequence[str] = ("sudo", "-n")) -> int:
    """Provision or tear down one isolated network from the command line."""
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(prog="skillkit-isolation-network")
    subcommands = parser.add_subparsers(dest="command", required=True)
    up = subcommands.add_parser("up", help="provision and verify an isolated network")
    up.add_argument("--run-id", required=True)
    up.add_argument("--image", required=True, help="gateway image reference")
    up.add_argument("--upstream-ip", dest="upstream_ip", required=True)
    up.add_argument("--upstream-port", dest="upstream_port", type=int, required=True)
    up.add_argument("--model", default=DEFAULT_GATEWAY_MODEL, help="provider-free allowed local model ID")
    up.add_argument("--docker", type=Path, default=Path("/usr/bin/docker"))
    up.add_argument("--gateway-timeout", dest="gateway_timeout", type=float, default=30.0)
    down = subcommands.add_parser("down", help="remove an isolated network")
    down.add_argument("--run-id", required=True)
    down.add_argument("--docker", type=Path, default=Path("/usr/bin/docker"))
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        plan = plan_for(args.run_id)
    except NetworkError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    try:
        if args.command == "up":
            provisioned = provision(
                args.docker,
                plan,
                image=args.image,
                upstream_ip=args.upstream_ip,
                upstream_port=args.upstream_port,
                model=args.model,
                runner=runner,
                sudo=sudo,
                gateway_timeout_s=args.gateway_timeout,
            )
            print(json.dumps(provisioned.__dict__, sort_keys=True))
            return 0
        teardown(args.docker, plan, gateway_container=plan.gateway, runner=runner, sudo=sudo)
        print(json.dumps({"removed": plan.run_id}, sort_keys=True))
        return 0
    except NetworkError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
