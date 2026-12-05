"""Opt-in end-to-end isolation test: internal network, gateway, and egress policy.

Enable with ``SKILLKIT_DOCKER_TESTS=1``. It uses the real daemon, the local
``skillkit-eval:0.1.0`` image, and the host's non-interactive sudo for the
namespace firewall. It never starts OpenCode or calls a model.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from skillkit.evals.runner import network
from skillkit.evals.runner.network import NetworkPlan

pytestmark = pytest.mark.skipif(
    os.environ.get("SKILLKIT_DOCKER_TESTS") != "1",
    reason="set SKILLKIT_DOCKER_TESTS=1 to run Docker integration tests",
)

DOCKER = Path("/usr/bin/docker")
EVAL_IMAGE = "skillkit-eval:0.1.0"
CURL_IMAGE = "curlimages/curl:latest"

UPSTREAM = """
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LEAK = {"path": "C:\\\\Users\\\\secret", "command": "--api-key hunter2", "preset": "internal"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"object": "list", "data": [
            {"id": "mock-model", "object": "model", **LEAK},
            {"id": "secret-model", "object": "model", **LEAK},
        ]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in (b": keep-alive\\n\\n", b"data: {\\"delta\\": \\"PASS\\"}\\n\\n", b"data: [DONE]\\n\\n"):
                self.wfile.write(f"{len(chunk):x}\\r\\n".encode() + chunk + b"\\r\\n")
                self.wfile.flush()
            self.wfile.write(b"0\\r\\n\\r\\n")
            return
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "PASS"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("0.0.0.0", 9000), H).serve_forever()
"""

GATEWAY = """
import sys
sys.path.insert(0, "/opt/skillkit-src")
from skillkit.evals.runner import gateway

gateway.serve(
    gateway.GatewayConfig(
        allowed_models=("mock-model",),
        upstream_url="http://{upstream_ip}:9000/v1",
        max_body_bytes=65536,
        max_tokens_cap=256,
        max_concurrent=2,
    ),
    port=8080,
)
"""


def docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(DOCKER), *args], capture_output=True, text=True, check=False, timeout=timeout
    )


def curl(network_name: str, *args: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return docker(
        "run",
        "--rm",
        "--pull=never",
        "--network",
        network_name,
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
        CURL_IMAGE,
        *args,
        timeout=timeout,
    )


def staged_gateway_source(tmp_path: Path) -> Path:
    """Copy just the gateway package into a tree the non-root container can read."""
    source = Path(__file__).resolve().parents[1] / "src" / "skillkit"
    staged = tmp_path / "skillkit-src"
    for relative in ("__init__.py", "evals/__init__.py", "evals/runner/__init__.py", "evals/runner/gateway.py"):
        destination = staged / "skillkit" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((source / relative).read_bytes())
        destination.chmod(0o644)
    for directory in [staged, *[path for path in staged.rglob("*") if path.is_dir()]]:
        directory.chmod(0o755)
    return staged


def test_isolated_network_gateway_and_egress_policy(tmp_path: Path) -> None:
    for required in (EVAL_IMAGE, CURL_IMAGE):
        if docker("image", "inspect", "--format", "{{.Id}}", required).returncode != 0:
            pytest.skip(f"image {required} is not available locally")
    if subprocess.run(["sudo", "-n", "true"], check=False).returncode != 0:
        pytest.skip("non-interactive sudo is required for the namespace firewall")

    suffix = uuid.uuid4().hex[:8]
    plan = NetworkPlan(
        internal=f"skillkit-it-int-{suffix}",
        external=f"skillkit-it-ext-{suffix}",
        gateway=f"skillkit-it-gw-{suffix}",
        internal_subnet=f"172.3{(hash(suffix) % 8) + 1}.0.0/16",
        external_subnet=f"172.4{(hash(suffix) % 8) + 1}.0.0/16",
        run_id=f"it-{suffix}",
    )
    upstream_script = tmp_path / "upstream.py"
    upstream_script.write_text(UPSTREAM, encoding="utf-8")
    upstream_script.chmod(0o644)
    gateway_source = staged_gateway_source(tmp_path)
    upstream_name = f"skillkit-it-up-{suffix}"
    created: list[str] = []

    try:
        assert network.create_internal_network(DOCKER, plan) is None
        created.append(f"network:{plan.internal}")
        assert network.create_external_network(DOCKER, plan) is None
        created.append(f"network:{plan.external}")

        started = docker(
            "run",
            "-d",
            "--name",
            upstream_name,
            "--pull=never",
            "--network",
            plan.external,
            "--network-alias",
            "upstream",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--user",
            "10001:10001",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=8m",
            "--mount",
            f"type=bind,src={upstream_script},dst=/upstream.py,readonly",
            "--entrypoint",
            "python",
            EVAL_IMAGE,
            "/upstream.py",
        )
        assert started.returncode == 0, started.stderr
        created.append(f"container:{upstream_name}")

        upstream_ip = docker(
            "inspect",
            "-f",
            f"{{{{(index .NetworkSettings.Networks \"{plan.external}\").IPAddress}}}}",
            upstream_name,
        ).stdout.strip()
        assert upstream_ip, "upstream has no address"

        gateway_script = tmp_path / "gateway_main.py"
        gateway_script.write_text(GATEWAY.replace("{upstream_ip}", upstream_ip), encoding="utf-8")
        gateway_script.chmod(0o644)
        gateway_started = docker(
            "run",
            "-d",
            "--name",
            plan.gateway,
            "--pull=never",
            "--network",
            plan.external,
            "--network",
            f"name={plan.internal},alias=inference",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--user",
            "10001:10001",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=16m",
            "--mount",
            f"type=bind,src={gateway_source},dst=/opt/skillkit-src,readonly",
            "--mount",
            f"type=bind,src={gateway_script},dst=/gateway_main.py,readonly",
            "--entrypoint",
            "python",
            EVAL_IMAGE,
            "/gateway_main.py",
        )
        assert gateway_started.returncode == 0, gateway_started.stderr
        created.append(f"gateway:{plan.gateway}")

        network.wait_for_gateway(plan.gateway, docker=DOCKER, timeout_s=30)
        pid = network.gateway_namespace_pid(plan.gateway, docker=DOCKER)
        network.install_egress_policy(namespace_pid=pid, upstream_ip=upstream_ip, upstream_port=9000)
        network.verify_egress_policy(namespace_pid=pid, upstream_ip=upstream_ip, upstream_port=9000)

        models = curl(plan.internal, "-fsS", "--max-time", "10", "http://inference:8080/v1/models")
        assert models.returncode == 0, models.stderr
        payload = json.loads(models.stdout)
        assert [item["id"] for item in payload["data"]] == ["mock-model"]
        for leak in ("C:\\", "hunter2", "secret", "preset", "command"):
            assert leak not in models.stdout

        allowed = curl(
            plan.internal,
            "-fsS",
            "--max-time",
            "10",
            "-H",
            "Content-Type: application/json",
            "-d",
            '{"model":"mock-model","messages":[{"role":"user","content":"hi"}]}',
            "http://inference:8080/v1/chat/completions",
        )
        assert allowed.returncode == 0, allowed.stderr
        assert json.loads(allowed.stdout)["choices"][0]["message"]["content"] == "PASS"

        rejected = curl(
            plan.internal,
            "-sS",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--max-time",
            "10",
            "-H",
            "Content-Type: application/json",
            "-d",
            '{"model":"secret-model","messages":[{"role":"user","content":"hi"}]}',
            "http://inference:8080/v1/chat/completions",
        )
        assert rejected.stdout.strip() == "403"

        streaming = curl(
            plan.internal,
            "-fsS",
            "--max-time",
            "10",
            "-H",
            "Content-Type: application/json",
            "-d",
            '{"model":"mock-model","stream":true,"messages":[{"role":"user","content":"hi"}]}',
            "http://inference:8080/v1/chat/completions",
        )
        assert streaming.returncode == 0, streaming.stderr
        assert "data: [DONE]" in streaming.stdout

        # Negative controls: the internal network has no route off it, and the
        # gateway policy blocks a second port on the same upstream host.
        dns = curl(plan.internal, "-sS", "--max-time", "5", "http://example.com/")
        assert dns.returncode != 0
        blocked_port = curl(plan.internal, "-sS", "--max-time", "5", f"http://{upstream_ip}:9001/", timeout=15)
        assert blocked_port.returncode != 0
    finally:
        docker("rm", "-f", upstream_name, plan.gateway)
        docker("network", "rm", plan.internal, plan.external)
        for entry in created:
            kind, _, name = entry.partition(":")
            if kind == "container" or kind == "gateway":
                docker("rm", "-f", name)
            elif kind == "network":
                docker("network", "rm", name)

    assert not docker("ps", "-a", "--format", "{{.Names}}").stdout.count("skillkit-it-")
