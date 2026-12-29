"""Opt-in integration tests against a real Docker daemon (Inc 3b).

These tests never start the evaluator, so no model call and no network traffic
occurs: they create a hardened container, inspect its effective settings, and
remove it. Enable with ``SKILLKIT_DOCKER_TESTS=1`` and name a dedicated internal
network in ``SKILLKIT_TEST_NETWORK``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from model_constants import LOCAL_NAME, LOCAL_PROVIDER

from skillkit.evals.runner import container
from skillkit.evals.runner.isolation import (
    BindMount,
    ImageRef,
    IsolationConfig,
    IsolationMode,
    ModelRef,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("SKILLKIT_DOCKER_TESTS") != "1",
    reason="set SKILLKIT_DOCKER_TESTS=1 to run Docker integration tests",
)

DOCKER = Path("/usr/bin/docker")
TAG = "skillkit-eval:0.1.0"


def layout(tmp_path: Path) -> dict[str, Path]:
    trusted = tmp_path / "agent"
    workspace = trusted / "workspace"
    skills = workspace / ".opencode" / "skills"
    home = trusted / "home"
    config = home / ".config" / "opencode"
    for path in (skills, config):
        path.mkdir(parents=True, exist_ok=True)
    return {"trusted": trusted, "workspace": workspace, "skills": skills, "home": home, "config": config}


def image_id(client: container.DockerClient, reference: ImageRef) -> str:
    completed = client.invoke(
        ["image", "inspect", "--format", "{{.Id}}", reference.reference()],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"image {reference.reference()} is not available locally")
    return completed.stdout.strip()


def test_created_container_is_hardened(tmp_path: Path) -> None:
    network = os.environ.get("SKILLKIT_TEST_NETWORK")
    if not network:
        pytest.skip("set SKILLKIT_TEST_NETWORK to a dedicated internal network")

    paths = layout(tmp_path)
    client = container.DockerClient(executable=DOCKER, env={"PATH": "/usr/bin:/bin"})
    image = container.parse_image(TAG)
    config = IsolationConfig(
        audit_key="e" * 64,
        mode=IsolationMode.CONTAINER,
        image=image,
        runtime=container.default_runtime(DOCKER),
        network=network,
        mounts=(
            BindMount(paths["workspace"], "/workspace"),
            BindMount(paths["home"], "/home/evaluator"),
            BindMount(paths["skills"], "/workspace/.opencode/skills", read_only=True),
            BindMount(paths["config"], "/home/evaluator/.config/opencode", read_only=True),
        ),
        trusted_roots=(paths["trusted"],),
        model=ModelRef(provider=LOCAL_PROVIDER, name=LOCAL_NAME),
        name="skillkit-eval-integration",
        expected_image_id=image_id(client, image),
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/evaluator"},
        labels={"skillkit.run": "integration"},
    )

    container.verify_image(client, config)
    container.verify_network(client, config.network)
    container_id = container.create_container(client, config, "PASS")
    inspect_format = (
        "{{json .HostConfig.ReadonlyRootfs}}"
        "|{{json .HostConfig.CapDrop}}"
        "|{{.Config.User}}"
        "|{{.Config.WorkingDir}}"
        "|{{json .HostConfig.SecurityOpt}}"
    )
    try:
        completed = client.invoke(
            ["inspect", "--format", inspect_format, container_id],
            capture_output=True,
            text=True,
            check=False,
        )
        fields = completed.stdout.strip().split("|")
    finally:
        assert container.remove_container(client, container_id) is True

    readonly, cap_drop, user, workdir, security_opt = fields
    assert readonly == "true"
    assert cap_drop == '["ALL"]'
    assert user == "10001:10001"
    assert workdir == "/workspace"
    assert "no-new-privileges:true" in security_opt
