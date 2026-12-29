"""Tests for skillkit.evals.runner.network: isolated network and egress policy.

All Docker and firewall commands are injected, so no daemon, namespace, or root
privilege is used.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from skillkit.evals.runner import network
from skillkit.evals.runner.network import NetworkPlan

DOCKER = Path("/usr/bin/docker")
UPSTREAM_IP = "192.168.65.254"
UPSTREAM_PORT = 1235
GOOD_RULES = (
    "-P OUTPUT DROP\n"
    "-A OUTPUT -m conntrack --ctstate ESTABLISHED -j ACCEPT\n"
    f"-A OUTPUT -d {UPSTREAM_IP}/32 -p tcp -m tcp --dport {UPSTREAM_PORT} "
    "-m conntrack --ctstate NEW -j ACCEPT\n"
)


def completed(code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def plan(**overrides: object) -> NetworkPlan:
    base = NetworkPlan(
        internal="skillkit-internal-R1",
        external="skillkit-external-R1",
        gateway="skillkit-gateway-R1",
        internal_subnet="172.28.0.0/16",
        external_subnet="172.29.0.0/16",
        run_id="R1",
    )
    return NetworkPlan(**{**base.__dict__, **overrides})


class FakeRun:
    """Answer commands by matcher; record argv with the privilege prefix."""

    def __init__(self, answers: list[tuple[tuple[str, ...], object]] | None = None) -> None:
        self.answers = answers or []
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        for needle, answer in self.answers:
            joined = " ".join(argv)
            if all(token in joined for token in needle):
                if isinstance(answer, BaseException):
                    raise answer
                return answer  # type: ignore[return-value]
        return completed(0)

    def joined(self) -> list[str]:
        return [" ".join(call) for call in self.calls]


def test_internal_network_is_isolated_and_labeled() -> None:
    run = FakeRun()

    network.create_internal_network(DOCKER, plan(), runner=run, sudo=[])

    command = run.joined()[0]
    assert "--internal" in command
    assert "com.docker.network.bridge.gateway_mode_ipv4=isolated" in command
    assert "--subnet 172.28.0.0/16" in command
    assert "skillkit.owner=skillkit" in command
    assert "skillkit.run=R1" in command
    assert "skillkit-internal-R1" in command


def test_network_and_gateway_arguments_are_hardened() -> None:
    run = FakeRun([(("network", "inspect"), completed(stdout="172.28.0.1\n"))])

    network.create_external_network(DOCKER, plan(), runner=run, sudo=[])
    network.start_gateway(
        DOCKER,
        plan(),
        image="skillkit-gateway:0.1.0",
        upstream_ip=UPSTREAM_IP,
        upstream_port=UPSTREAM_PORT,
        model="mock-model",
        container_id_file=None,
        runner=run,
        sudo=[],
    )

    external = run.joined()[0]
    assert "--internal" not in external
    assert "skillkit-external-R1" in external

    gateway = " ".join(run.calls[-1])
    assert "--cap-drop=ALL" in gateway
    assert "--security-opt=no-new-privileges:true" in gateway
    assert "--read-only" in gateway
    assert "--user 65534:65534" in gateway
    assert "name=skillkit-external-R1" in gateway
    assert "name=skillkit-internal-R1,alias=inference" in gateway
    assert "NET_ADMIN" not in gateway
    assert "/var/run/docker.sock" not in gateway

    with pytest.raises(network.NetworkError, match="privileged"):
        network.start_gateway(
            DOCKER,
            plan(),
            image="x:1",
            upstream_ip=UPSTREAM_IP,
            upstream_port=UPSTREAM_PORT,
            model="mock-model",
            container_id_file=None,
            privileged=True,
            runner=run,
            sudo=[],
        )


def test_egress_policy_denies_by_default() -> None:
    run = FakeRun()

    network.install_egress_policy(
        namespace_pid=4242,
        upstream_ip=UPSTREAM_IP,
        upstream_port=UPSTREAM_PORT,
        runner=run,
        sudo=["sudo", "-n"],
    )

    joined = run.joined()
    assert joined[0].startswith("sudo -n nsenter -t 4242 -n ")
    assert "conntrack --ctstate ESTABLISHED -j ACCEPT" in " ".join(joined)
    assert f"-p tcp -d {UPSTREAM_IP} --dport {UPSTREAM_PORT}" in " ".join(joined)
    assert "-P OUTPUT DROP" in " ".join(joined)
    assert any("ip6tables -P OUTPUT DROP" in command for command in joined)
    assert joined[-1].endswith("iptables -P OUTPUT DROP") or any(
        command.endswith("-P OUTPUT DROP") for command in joined
    )

    with pytest.raises(network.NetworkError, match="upstream"):
        network.install_egress_policy(namespace_pid=4242, upstream_ip="not-an-ip", upstream_port=0, runner=run, sudo=[])


def test_policy_verification_fails_closed() -> None:
    good = FakeRun(
        [
            (
                ("iptables -S",),
                completed(stdout=GOOD_RULES),
            ),
            (("ip6tables -S",), completed(stdout="-P OUTPUT DROP\n")),
        ]
    )
    network.verify_egress_policy(
        namespace_pid=1, upstream_ip=UPSTREAM_IP, upstream_port=UPSTREAM_PORT, runner=good, sudo=[]
    )

    permissive = FakeRun([(("iptables -S",), completed(stdout="-P OUTPUT ACCEPT\n"))])
    with pytest.raises(network.NetworkError, match="policy"):
        network.verify_egress_policy(
            namespace_pid=1, upstream_ip=UPSTREAM_IP, upstream_port=UPSTREAM_PORT, runner=permissive, sudo=[]
        )

    unreadable = FakeRun([(("iptables -S",), completed(4, stderr="can't initialize iptables"))])
    with pytest.raises(network.NetworkError, match="verify"):
        network.verify_egress_policy(
            namespace_pid=1, upstream_ip=UPSTREAM_IP, upstream_port=UPSTREAM_PORT, runner=unreadable, sudo=[]
        )


@pytest.mark.parametrize(
    "rules",
    [
        GOOD_RULES.replace(UPSTREAM_IP, "203.0.113.1"),
        GOOD_RULES + "-A OUTPUT -j ACCEPT\n",
    ],
)
def test_policy_verification_rejects_wrong_or_unrestricted_egress(rules: str) -> None:
    run = FakeRun(
        [
            (("iptables -S",), completed(stdout=rules)),
            (("ip6tables -S",), completed(stdout="-P OUTPUT DROP\n")),
        ]
    )

    with pytest.raises(network.NetworkError, match="policy"):
        network.verify_egress_policy(
            namespace_pid=1, upstream_ip=UPSTREAM_IP, upstream_port=UPSTREAM_PORT, runner=run, sudo=[]
        )


def test_policy_verification_rejects_ipv6_allow_rule() -> None:
    run = FakeRun(
        [
            (("iptables -S",), completed(stdout=GOOD_RULES)),
            (("ip6tables -S",), completed(stdout="-P OUTPUT DROP\n-A OUTPUT -j ACCEPT\n")),
        ]
    )

    with pytest.raises(network.NetworkError, match="IPv6 egress policy"):
        network.verify_egress_policy(
            namespace_pid=1, upstream_ip=UPSTREAM_IP, upstream_port=UPSTREAM_PORT, runner=run, sudo=[]
        )


def test_gateway_health_gates_evaluator_access() -> None:
    run = FakeRun()
    probes: list[str] = []

    network.wait_for_gateway(
        "skillkit-gateway-R1",
        docker=DOCKER,
        timeout_s=5.0,
        probe=lambda: probes.append("probe") or len(probes) >= 3,
        runner=run,
        sudo=[],
    )
    assert len(probes) == 3

    with pytest.raises(network.NetworkError, match="healthy"):
        network.wait_for_gateway(
            "skillkit-gateway-R1",
            docker=DOCKER,
            timeout_s=0.05,
            probe=lambda: False,
            sleep=lambda _s: None,
            runner=run,
            sudo=[],
        )


def test_provision_rolls_back_when_rules_fail() -> None:
    run = FakeRun(
        [
            (("iptables -S",), completed(stdout="-P OUTPUT ACCEPT\n")),
            (("inspect -f",), completed(stdout="4242\n")),
        ]
    )
    created: list[str] = []

    with pytest.raises(network.NetworkError, match="policy"):
        network.provision(
            DOCKER,
            plan(),
            image="skillkit-gateway:0.1.0",
            upstream_ip=UPSTREAM_IP,
            upstream_port=UPSTREAM_PORT,
            runner=run,
            sudo=[],
            probe=lambda: True,
            on_created=created.append,
        )

    assert created == ["network:skillkit-internal-R1", "network:skillkit-external-R1", "gateway:skillkit-gateway-R1"]
    joined = " ".join(run.joined())
    assert "network rm skillkit-internal-R1" in joined
    assert "network rm skillkit-external-R1" in joined
    assert "rm -f" in joined


def test_provision_returns_verified_handles() -> None:
    run = FakeRun(
        [
            (
                ("iptables -S",),
                completed(stdout=GOOD_RULES),
            ),
            (("ip6tables -S",), completed(stdout="-P OUTPUT DROP\n")),
            (("inspect -f",), completed(stdout="4242\n")),
        ]
    )
    created: list[str] = []

    provisioned = network.provision(
        DOCKER,
        plan(),
        image="skillkit-gateway:0.1.0",
        upstream_ip=UPSTREAM_IP,
        upstream_port=UPSTREAM_PORT,
        runner=run,
        sudo=[],
        probe=lambda: True,
        on_created=created.append,
    )

    assert provisioned.internal_network == "skillkit-internal-R1"
    assert provisioned.gateway_container == "skillkit-gateway-R1"
    assert provisioned.upstream_ip == UPSTREAM_IP
    assert len(created) == 3


def test_provision_configures_gateway_for_the_firewall_upstream() -> None:
    run = FakeRun(
        [
            (
                ("iptables -S",),
                completed(stdout=GOOD_RULES),
            ),
            (("ip6tables -S",), completed(stdout="-P OUTPUT DROP\n")),
            (("inspect -f",), completed(stdout="4242\n")),
        ]
    )

    network.provision(
        DOCKER,
        plan(),
        image="skillkit-gateway:0.1.0",
        upstream_ip=UPSTREAM_IP,
        upstream_port=UPSTREAM_PORT,
        runner=run,
        sudo=[],
        probe=lambda: True,
    )

    gateway = next(call for call in run.calls if "skillkit-gateway:0.1.0" in call)
    assert gateway[gateway.index("--upstream-ip") + 1] == UPSTREAM_IP
    assert gateway[gateway.index("--upstream-port") + 1] == str(UPSTREAM_PORT)
    assert gateway[gateway.index("--model") + 1] == "qwen4-35b-a3b-ud@q6_k"


def test_provision_rejects_invalid_model_before_creating_resources() -> None:
    run = FakeRun()

    with pytest.raises(network.NetworkError, match="invalid gateway configuration"):
        network.provision(
            DOCKER,
            plan(),
            image="skillkit-gateway:0.1.0",
            upstream_ip=UPSTREAM_IP,
            upstream_port=UPSTREAM_PORT,
            model="../not-a-model",
            runner=run,
            sudo=[],
        )

    assert run.calls == []


def test_cleanup_only_removes_owned_resources() -> None:
    run = FakeRun()

    network.teardown(
        DOCKER,
        plan(),
        gateway_container="skillkit-gateway-R1",
        runner=run,
        sudo=[],
    )

    joined = " ".join(run.joined())
    assert "rm -f skillkit-gateway-R1" in joined
    assert "network rm skillkit-internal-R1" in joined
    assert "network rm skillkit-external-R1" in joined
    assert "bridge" not in joined and "host" not in joined


def test_resolve_upstream_requires_exact_ip() -> None:
    assert network.validate_upstream(UPSTREAM_IP, UPSTREAM_PORT) == (UPSTREAM_IP, UPSTREAM_PORT)
    for bad in ("inference", "http://192.168.65.254", "192.168.65.254/32"):
        with pytest.raises(network.NetworkError, match="IPv4"):
            network.validate_upstream(bad, UPSTREAM_PORT)
    for bad_port in (0, 70000):
        with pytest.raises(network.NetworkError, match="port"):
            network.validate_upstream(UPSTREAM_IP, bad_port)


def plan_for(run_id: str) -> NetworkPlan:
    return network.plan_for(run_id)


def test_plan_names_are_bounded_and_run_scoped() -> None:
    first = plan_for("2026-12-05-T10-00-00-CST-B98")
    second = plan_for("2026-12-05-T10-00-01-CST-B98")

    assert first.internal != second.internal
    assert all(len(name) <= 63 for name in (first.internal, first.external, first.gateway))
    assert first.run_id != second.run_id
    assert network.plan_for("R1") == network.plan_for("R1")


def test_cli_provisions_and_tears_down(monkeypatch, capsys) -> None:
    seen: dict[str, tuple[Path, NetworkPlan]] = {}

    def fake_provision(docker, plan, **kwargs):
        seen["provision"] = (docker, plan)
        return network.Provisioned(plan.internal, plan.gateway, "10.0.0.1", 1235)

    def fake_teardown(docker, plan, **kwargs):
        seen["teardown"] = (docker, plan)

    monkeypatch.setattr(network, "provision", fake_provision)
    monkeypatch.setattr(network, "teardown", fake_teardown)

    code = network.main(
        [
            "up",
            "--run-id",
            "R1",
            "--image",
            "skillkit-gateway:0.1.0",
            "--upstream-ip",
            "10.0.0.1",
            "--upstream-port",
            "1235",
        ]
    )
    assert code == 0
    assert seen["provision"][1].internal == plan_for("R1").internal
    assert '"internal_network"' in capsys.readouterr().out

    code = network.main(["down", "--run-id", "R1"])
    assert code == 0
    assert seen["teardown"][1].gateway == plan_for("R1").gateway


def test_cli_reports_configuration_errors(capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        network.main(["up", "--run-id", "R1"])

    assert exit_info.value.code == 2
    assert "--image" in capsys.readouterr().err


def test_cli_reports_network_errors(monkeypatch, capsys) -> None:
    def failing(*args: object, **kwargs: object):
        raise network.NetworkError("policy unverified")

    monkeypatch.setattr(network, "provision", failing)

    code = network.main(
        ["up", "--run-id", "R1", "--image", "x:1", "--upstream-ip", "10.0.0.1", "--upstream-port", "1235"]
    )

    assert code == 1
    assert "policy unverified" in capsys.readouterr().err
