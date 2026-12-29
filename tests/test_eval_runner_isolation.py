"""Tests for skillkit.evals.runner.isolation: typed config and hardened Docker argv.

Every test here is pure: no Docker daemon call, no container launch, no network.
"""

from __future__ import annotations

import os
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from model_constants import (
    FALLBACK_MODEL_REF,
    FREE_HOSTED_MODEL_REF,
    LOCAL_MODEL_REF,
    LOCAL_NAME,
    LOCAL_PROVIDER,
)

from skillkit.evals.runner import isolation
from skillkit.evals.runner.isolation import (
    BindMount,
    DockerRuntime,
    ImageRef,
    IsolationConfig,
    IsolationError,
    IsolationMode,
    ModelRef,
    ResourceLimits,
    TmpfsMount,
)

DOCKER = "/usr/bin/docker"
DIGEST = "sha256:" + "a" * 64
AUDIT_KEY = "b" * 64
EVAL_IMAGE = ImageRef(repository="skillkit-eval", tag="0.1.0")


def layout(tmp_path: Path) -> dict[str, Path]:
    """Create a trusted agent root with the four required mount sources."""
    trusted = tmp_path / "agent"
    workspace = trusted / "workspace"
    skills = workspace / ".opencode" / "skills"
    home = trusted / "home"
    config = trusted / "opencode-config"
    for path in (skills, home, config):
        path.mkdir(parents=True, exist_ok=True)
    return {
        "trusted": trusted,
        "workspace": workspace,
        "skills": skills,
        "home": home,
        "config": config,
    }


def required_mounts(paths: dict[str, Path]) -> tuple[BindMount, ...]:
    return (
        BindMount(paths["workspace"], "/workspace"),
        BindMount(paths["home"], "/home/evaluator"),
        BindMount(paths["skills"], "/workspace/.opencode/skills", read_only=True),
        BindMount(paths["config"], "/home/evaluator/.config/opencode", read_only=True),
    )


def make_config(tmp_path: Path, **overrides: object) -> IsolationConfig:
    paths = layout(tmp_path)
    config = IsolationConfig(
        mode=IsolationMode.CONTAINER,
        image=EVAL_IMAGE,
        runtime=DockerRuntime(executable=Path(DOCKER)),
        network="skillkit-internal-7617",
        mounts=required_mounts(paths),
        trusted_roots=(paths["trusted"],),
        model=ModelRef(provider=LOCAL_PROVIDER, name=LOCAL_NAME),
        expected_image_id=DIGEST,
        audit_key=AUDIT_KEY,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/evaluator"},
        labels={"skillkit.run": "R1"},
        name="skillkit-eval-R1",
    )
    return replace(config, **overrides)


def test_builds_hardened_docker_argv(tmp_path: Path) -> None:
    paths = layout(tmp_path)
    config = make_config(tmp_path)

    argv = isolation.build_evaluator_argv(config, "do the task")

    expected = [
        DOCKER,
        "--host",
        "unix:///var/run/docker.sock",
        "run",
        "--pull=never",
        "--name",
        "skillkit-eval-R1",
        "--network",
        "skillkit-internal-7617",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
        "--pids-limit",
        "128",
        "--memory",
        "1g",
        "--cpus",
        "2",
        "--user",
        "10001:10001",
        "--workdir",
        "/workspace",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,mode=1777,size=128m",
        "--mount",
        f"type=bind,src={paths['home']},dst=/home/evaluator",
        "--mount",
        f"type=bind,src={paths['config']},dst=/home/evaluator/.config/opencode,readonly",
        "--mount",
        f"type=bind,src={paths['workspace']},dst=/workspace",
        "--mount",
        f"type=bind,src={paths['skills']},dst=/workspace/.opencode/skills,readonly",
        "--env",
        "HOME=/home/evaluator",
        "--env",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "--env",
        f"SKILLKIT_AUDIT_KEY={AUDIT_KEY}",
        "--label",
        "skillkit.run=R1",
        "skillkit-eval:0.1.0",
        "python",
        "-I",
        "/home/evaluator/.config/opencode/skillkit-audit-wrapper.py",
        "--",
        "opencode",
        "run",
        "--format",
        "json",
        "--standalone",
        "-m",
        LOCAL_MODEL_REF,
        "--",
        "do the task",
    ]
    assert argv == expected


def test_argv_is_deterministic_under_input_reordering(tmp_path: Path) -> None:
    paths = layout(tmp_path)
    forward = make_config(
        tmp_path,
        mounts=required_mounts(paths),
        env={"HOME": "/home/evaluator", "PATH": "/usr/bin:/bin"},
        labels={"skillkit.case": "B98", "skillkit.run": "R1"},
    )
    reversed_mounts = tuple(reversed(required_mounts(paths)))

    backward = replace(
        forward,
        mounts=reversed_mounts,
        env={"PATH": "/usr/bin:/bin", "HOME": "/home/evaluator"},
        labels={"skillkit.run": "R1", "skillkit.case": "B98"},
    )

    assert isolation.build_evaluator_argv(forward, "p") == isolation.build_evaluator_argv(backward, "p")


def test_unpinned_image_is_rejected(tmp_path: Path) -> None:
    digest = "sha256:" + "d" * 64
    pinned = make_config(tmp_path, image=ImageRef(repository="skillkit-eval", digest=digest))
    id_verified = make_config(tmp_path, expected_image_id=digest)
    unpinned = make_config(tmp_path, expected_image_id=None)

    assert (
        isolation.build_evaluator_argv(pinned, "p")[isolation.build_evaluator_argv(pinned, "p").index("python") - 1]
        == f"skillkit-eval@{digest}"
    )
    assert (
        isolation.build_evaluator_argv(id_verified, "p")[
            isolation.build_evaluator_argv(id_verified, "p").index("python") - 1
        ]
        == "skillkit-eval:0.1.0"
    )

    with pytest.raises(IsolationError, match="pinned"):
        isolation.build_evaluator_argv(unpinned, "p")


def test_docker_runtime_must_be_trusted(tmp_path: Path) -> None:
    impostor = tmp_path / "docker"
    impostor.write_text("#!/bin/sh\n", encoding="utf-8")

    with pytest.raises(IsolationError, match="Docker executable"):
        isolation.build_evaluator_argv(make_config(tmp_path, runtime=DockerRuntime(executable=Path("docker"))), "p")
    with pytest.raises(IsolationError, match="Docker executable"):
        isolation.build_evaluator_argv(make_config(tmp_path, runtime=DockerRuntime(executable=impostor)), "p")
    with pytest.raises(IsolationError, match="Docker host"):
        isolation.build_evaluator_argv(
            make_config(tmp_path, runtime=DockerRuntime(executable=Path(DOCKER), host="tcp://evil:2375")),
            "p",
        )


def test_docker_client_env_drops_proxy_and_credentials(tmp_path: Path) -> None:
    runtime = DockerRuntime(executable=Path(DOCKER))
    config_dir = tmp_path / "docker-config"
    base = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HTTP_PROXY": "http://proxy:3128",
        "HTTPS_PROXY": "http://proxy:3128",
        "NO_PROXY": "localhost",
        "DOCKER_AUTH_CONFIG": '{"auths":{}}',
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": "/home/vscode/.docker",
        "SECRET_TOKEN": "synthetic",
    }

    env = isolation.docker_client_env(runtime, base, config_dir=config_dir)

    assert env == {"PATH": "/usr/local/bin:/usr/bin:/bin", "DOCKER_CONFIG": str(config_dir)}

    with pytest.raises(IsolationError, match="DOCKER_CONTEXT"):
        isolation.docker_client_env(runtime, {**base, "DOCKER_CONTEXT": "remote"}, config_dir=config_dir)
    with pytest.raises(IsolationError, match="DOCKER_HOST"):
        isolation.docker_client_env(runtime, {**base, "DOCKER_HOST": "unix:///tmp/other.sock"}, config_dir=config_dir)

    matching = isolation.docker_client_env(runtime, {**base, "DOCKER_HOST": runtime.host}, config_dir=config_dir)
    assert "DOCKER_HOST" not in matching


@pytest.mark.parametrize(
    "name",
    ["", "host", "bridge", "none", "default", "-rf", "a b", "net;rm", "x" * 64, "net\nname"],
)
def test_network_must_be_a_dedicated_non_builtin_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(IsolationError, match="network"):
        isolation.build_evaluator_argv(make_config(tmp_path, network=name), "p")

    assert "--network" in isolation.build_evaluator_argv(make_config(tmp_path, network="skillkit-internal-7617"), "p")


@pytest.mark.parametrize(
    ("provider", "name"),
    [
        ("evil", "m"),
        ("llama-router", ""),
        ("llama-router", "../etc/passwd"),
        ("llama-router", "a b"),
        ("llama-router", "-x"),
        ("llama-router", "bad\nname"),
        ("llama-router", "a/b"),
    ],
)
def test_model_reference_is_validated(tmp_path: Path, provider: str, name: str) -> None:
    with pytest.raises(IsolationError, match="model"):
        isolation.build_evaluator_argv(make_config(tmp_path, model=ModelRef(provider=provider, name=name)), "p")

    for good_provider, good_name in (
        (LOCAL_PROVIDER, LOCAL_NAME),
        FALLBACK_MODEL_REF.split("/", 1),
        FREE_HOSTED_MODEL_REF.split("/", 1),
    ):
        argv = isolation.build_evaluator_argv(
            make_config(tmp_path, model=ModelRef(provider=good_provider, name=good_name)), "p"
        )
        assert argv[argv.index("-m") + 1] == f"{good_provider}/{good_name}"


def test_session_token_is_validated(tmp_path: Path) -> None:
    session = "ses_" + "A" * 64
    argv = isolation.build_evaluator_argv(make_config(tmp_path, session=session), "p")

    assert argv[argv.index("-s") + 1] == session
    assert argv[-2:] == ["--", "p"]
    without_session = isolation.build_evaluator_argv(make_config(tmp_path, session=None), "p")
    assert without_session[-2:] == ["--", "p"]
    assert without_session.count("--") == 2
    assert "-s" not in without_session

    for bad in ("", "ses_", "abc", "ses_a b", "-ses_x", "ses_a\nb", "ses_" + "a" * 65, "ses_a/b"):
        with pytest.raises(IsolationError, match="session"):
            isolation.build_evaluator_argv(make_config(tmp_path, session=bad), "p")


def test_agent_env_is_allowlisted_and_pinned(tmp_path: Path) -> None:
    allowed = {
        "HOME": "/home/evaluator",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "PWD": "/workspace",
        "TMPDIR": "/tmp",
        "XDG_CACHE_HOME": "/home/evaluator/.cache",
        "XDG_CONFIG_HOME": "/home/evaluator/.config",
        "XDG_DATA_HOME": "/home/evaluator/.local/share",
    }
    argv = isolation.build_evaluator_argv(make_config(tmp_path, env=allowed), "p")

    rendered = [argv[index + 1] for index, token in enumerate(argv) if token == "--env"]
    assert f"SKILLKIT_AUDIT_KEY={AUDIT_KEY}" in rendered
    assert sorted(item for item in rendered if not item.startswith("SKILLKIT_AUDIT_KEY=")) == [
        f"{key}={allowed[key]}" for key in sorted(allowed)
    ]

    for bad in (
        {"GITHUB_TOKEN": "synthetic"},
        {"SSH_AUTH_SOCK": "/synthetic/agent.sock"},
        {"HTTP_PROXY": "http://proxy:3128"},
        {"DOCKER_HOST": "unix:///var/run/docker.sock"},
        {"HOME": "/root"},
        {"PWD": "/workspace/.."},
        {"TMPDIR": "/var/tmp"},
        {"XDG_CONFIG_HOME": "/tmp/config"},
        {"HOME": "/home/evaluator\n"},
    ):
        with pytest.raises(IsolationError, match="environment"):
            isolation.build_evaluator_argv(make_config(tmp_path, env=bad), "p")


@pytest.mark.parametrize(
    "path",
    ["", "relative/bin", "/usr/bin:.", "/usr/bin:", "/usr/bin:/tmp/../etc", "/workspace/../bin", "/opt/bin"],
)
def test_agent_path_entries_must_be_absolute_and_trusted(tmp_path: Path, path: str) -> None:
    with pytest.raises(IsolationError, match="PATH"):
        isolation.build_evaluator_argv(make_config(tmp_path, env={"PATH": path}), "p")

    allowed = {"PATH": "/workspace/.shims/bin:/usr/local/bin:/usr/bin:/bin"}
    assert "--env" in isolation.build_evaluator_argv(make_config(tmp_path, env=allowed), "p")


def retarget(mounts: tuple[BindMount, ...], destination: str, source: Path) -> tuple[BindMount, ...]:
    return tuple(replace(mount, source=source) if mount.destination == destination else mount for mount in mounts)


def test_mount_source_must_live_under_a_trusted_root(tmp_path: Path) -> None:
    paths = layout(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    mounts = required_mounts(paths)

    for source in (
        Path("relative/workspace"),
        outside,
        paths["trusted"],
        paths["trusted"] / "workspace" / "..",
        paths["trusted"] / "missing",
    ):
        with pytest.raises(IsolationError, match="mount source"):
            isolation.build_evaluator_argv(make_config(tmp_path, mounts=retarget(mounts, "/workspace", source)), "p")

    assert isolation.validate_mount_source(paths["workspace"], (paths["trusted"],)) == paths["workspace"].resolve()


def test_mount_source_rejects_hostile_file_types(tmp_path: Path) -> None:
    paths = layout(tmp_path)
    trusted = paths["trusted"]
    real = trusted / "real.txt"
    real.write_text("data\n", encoding="utf-8")
    plain = trusted / "plain.txt"
    plain.write_text("data\n", encoding="utf-8")
    link = trusted / "link.txt"
    link.symlink_to(real)
    fifo = trusted / "pipe"
    os.mkfifo(fifo)
    sock = trusted / "socket"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(sock))
        hard = trusted / "hard.txt"
        os.link(real, hard)

        for source in (link, fifo, sock, hard):
            with pytest.raises(IsolationError, match="mount source"):
                isolation.validate_mount_source(source, (trusted,))
        with pytest.raises(IsolationError, match="mount source"):
            isolation.validate_mount_source(Path("/dev/null"), (Path("/dev"),))
    finally:
        server.close()

    assert isolation.validate_mount_source(plain, (trusted,)) == plain.resolve()


def test_mount_destinations_are_allowlisted_and_read_only(tmp_path: Path) -> None:
    paths = layout(tmp_path)
    mounts = required_mounts(paths)

    def config_for(candidate: tuple[BindMount, ...]):
        return make_config(tmp_path, mounts=candidate)

    with pytest.raises(IsolationError, match="mount destination"):
        isolation.build_evaluator_argv(config_for((*mounts, BindMount(paths["config"], "/etc"))), "p")
    with pytest.raises(IsolationError, match="mount destination"):
        isolation.build_evaluator_argv(config_for((*mounts, mounts[0])), "p")
    with pytest.raises(IsolationError, match="mount destination"):
        isolation.build_evaluator_argv(
            config_for(tuple(replace(m, read_only=True) if m.destination == "/workspace" else m for m in mounts)),
            "p",
        )
    with pytest.raises(IsolationError, match="mount destination"):
        isolation.build_evaluator_argv(
            config_for(tuple(replace(m, read_only=False) if m.destination.endswith("skills") else m for m in mounts)),
            "p",
        )
    with pytest.raises(IsolationError, match="mount destination"):
        isolation.build_evaluator_argv(config_for(mounts[:-1]), "p")


@pytest.mark.parametrize(
    "tmpfs",
    [
        TmpfsMount(destination="/var/tmp"),
        TmpfsMount(size="0m"),
        TmpfsMount(size="2g"),
        TmpfsMount(size="128m,exec"),
        TmpfsMount(size="abc"),
        TmpfsMount(mode="0777"),
        TmpfsMount(mode="1777,exec"),
    ],
)
def test_tmpfs_is_bounded(tmp_path: Path, tmpfs: TmpfsMount) -> None:
    with pytest.raises(IsolationError, match="tmpfs"):
        isolation.build_evaluator_argv(make_config(tmp_path, tmpfs=tmpfs), "p")

    argv = isolation.build_evaluator_argv(make_config(tmp_path, tmpfs=TmpfsMount(size="64M")), "p")
    assert argv[argv.index("--tmpfs") + 1] == "/tmp:rw,nosuid,nodev,mode=1777,size=64m"


@pytest.mark.parametrize(
    "resources",
    [
        ResourceLimits(pids=8),
        ResourceLimits(pids=2048),
        ResourceLimits(pids=True),
        ResourceLimits(memory="64m"),
        ResourceLimits(memory="8g"),
        ResourceLimits(memory="lots"),
        ResourceLimits(cpus=0.05),
        ResourceLimits(cpus=9.0),
    ],
)
def test_resource_limits_and_timeout_are_bounded(tmp_path: Path, resources: ResourceLimits) -> None:
    with pytest.raises(IsolationError, match="resource"):
        isolation.build_evaluator_argv(make_config(tmp_path, resources=resources), "p")

    for timeout in (0, -1, 3601, True):
        with pytest.raises(IsolationError, match="timeout"):
            isolation.build_evaluator_argv(make_config(tmp_path, timeout_s=timeout), "p")

    argv = isolation.build_evaluator_argv(
        make_config(tmp_path, resources=ResourceLimits(memory="1024M", cpus=0.5)), "p"
    )
    assert argv[argv.index("--memory") + 1] == "1024m"
    assert argv[argv.index("--cpus") + 1] == "0.5"


@pytest.mark.parametrize("name", ["", "-bad", "a b", "x" * 64, "bad\nname", "bad;name"])
def test_name_and_labels_are_validated(tmp_path: Path, name: str) -> None:
    with pytest.raises(IsolationError, match="container name"):
        isolation.build_evaluator_argv(make_config(tmp_path, name=name), "p")

    for labels in (
        {"": "value"},
        {"bad key": "value"},
        {"skillkit.run": "bad\nvalue"},
        {"other": "value"},
        {"skillkit.run": "x" * 300},
    ):
        with pytest.raises(IsolationError, match="label"):
            isolation.build_evaluator_argv(make_config(tmp_path, labels=labels), "p")

    argv = isolation.build_evaluator_argv(
        make_config(tmp_path, name="skillkit-eval.B_1", labels={"skillkit.run": "R1", "skillkit.case": "B98"}),
        "p",
    )
    assert argv[argv.index("--name") + 1] == "skillkit-eval.B_1"
    assert [argv[index + 1] for index, token in enumerate(argv) if token == "--label"] == [
        "skillkit.case=B98",
        "skillkit.run=R1",
    ]


def test_legacy_mode_does_not_build_container_argv(tmp_path: Path) -> None:
    legacy = make_config(tmp_path, mode=IsolationMode.HOST_LEGACY)

    with pytest.raises(IsolationError, match="host-legacy"):
        isolation.build_evaluator_argv(legacy, "p")


def test_assert_safe_argv_rejects_unsafe_options(tmp_path: Path) -> None:
    good = isolation.build_evaluator_argv(make_config(tmp_path), "p")
    isolation.assert_safe_argv(good)

    for token in (
        "--privileged",
        "--cap-add",
        "--device",
        "--volume",
        "-v",
        "--pid",
        "--ipc",
        "--userns",
        "--uts",
        "--env-file",
        "--add-host",
        "--publish",
        "-p",
        "--link",
    ):
        with pytest.raises(IsolationError, match="unsafe"):
            isolation.assert_safe_argv([*good[:-2], token, "--", "p"])

    for required in (
        "--pull=never",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
    ):
        with pytest.raises(IsolationError, match="unsafe"):
            isolation.assert_safe_argv([token for token in good if token != required])

    host_network = list(good)
    host_network[host_network.index("--network") + 1] = "host"
    with pytest.raises(IsolationError, match="unsafe"):
        isolation.assert_safe_argv(host_network)

    with pytest.raises(IsolationError, match="unsafe"):
        isolation.assert_safe_argv([*good[:-2], "p"])


def test_prompt_is_bounded_and_control_free(tmp_path: Path) -> None:
    config = make_config(tmp_path)

    with pytest.raises(IsolationError, match="prompt"):
        isolation.build_evaluator_argv(config, "bad\x00prompt")
    with pytest.raises(IsolationError, match="prompt"):
        isolation.build_evaluator_argv(config, "x" * 1_000_001)

    multiline = isolation.build_evaluator_argv(config, "line one\nline two")
    assert multiline[-1] == "line one\nline two"


def test_build_evaluator_args_supports_create_subcommand(tmp_path: Path) -> None:
    config = make_config(tmp_path)

    run_args = isolation.build_evaluator_args(config, "p")
    create_args = isolation.build_evaluator_args(config, "p", subcommand="create")

    assert run_args[0] == "run"
    assert create_args == ["create", *run_args[1:]]
    assert isolation.build_evaluator_argv(config, "p")[3:] == run_args

    with pytest.raises(IsolationError, match="subcommand"):
        isolation.build_evaluator_args(config, "p", subcommand="exec")
