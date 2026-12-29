"""Tests for skillkit.evals.runner.container: hardened container lifecycle.

All tests use a fake Docker client. No daemon call, container launch, or network
access happens here.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from model_constants import LOCAL_MODEL_REF, LOCAL_NAME, LOCAL_PROVIDER

from skillkit.evals.runner import container, sandbox
from skillkit.evals.runner.container import ContainerError, DockerClient
from skillkit.evals.runner.isolation import (
    BindMount,
    ImageRef,
    IsolationConfig,
    IsolationMode,
    ModelRef,
)

DOCKER = Path("/usr/bin/docker")
IMAGE_ID = "sha256:" + "c" * 64
AUDIT_KEY = "d" * 64
CONTAINER_ID = "f" * 64


def completed(code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, stderr)


class FakeDocker:
    """Record every Docker call and answer by argument prefix."""

    def __init__(self, handlers: dict[tuple[str, ...], object] | None = None) -> None:
        self.handlers = handlers or {}
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if len(argv) > 3 and argv[1] == "--host":
            argv = argv[3:]
        recorded = (list(argv), dict(kwargs))
        self.calls.append(recorded)
        for prefix, handler in self.handlers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                answer = handler(argv, kwargs) if callable(handler) else handler
                if isinstance(answer, BaseException):
                    raise answer
                return answer  # type: ignore[return-value]
        raise AssertionError(f"unexpected docker call: {argv}")

    def subcommands(self) -> list[str]:
        return [str(argv[0]) for argv, _ in self.calls]


def layout(tmp_path: Path) -> dict[str, Path]:
    trusted = tmp_path / "agent"
    workspace = trusted / "workspace"
    skills = workspace / ".opencode" / "skills"
    home = trusted / "home"
    config = home / ".config" / "opencode"
    for path in (skills, config):
        path.mkdir(parents=True, exist_ok=True)
    return {"trusted": trusted, "workspace": workspace, "skills": skills, "home": home, "config": config}


def make_config(tmp_path: Path, **overrides: object) -> IsolationConfig:
    paths = layout(tmp_path)
    config = IsolationConfig(
        mode=IsolationMode.CONTAINER,
        image=ImageRef(repository="skillkit-eval", tag="0.1.0"),
        runtime=container.default_runtime(DOCKER),
        network="skillkit-internal-7617",
        mounts=(
            BindMount(paths["workspace"], "/workspace"),
            BindMount(paths["home"], "/home/evaluator"),
            BindMount(paths["skills"], "/workspace/.opencode/skills", read_only=True),
            BindMount(paths["config"], "/home/evaluator/.config/opencode", read_only=True),
        ),
        trusted_roots=(paths["trusted"],),
        model=ModelRef(provider=LOCAL_PROVIDER, name=LOCAL_NAME),
        name="skillkit-eval-R1",
        expected_image_id=IMAGE_ID,
        audit_key=AUDIT_KEY,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/evaluator"},
        labels={"skillkit.run": "R1"},
    )
    return replace(config, **overrides)


def make_client(fake: FakeDocker) -> DockerClient:
    return DockerClient(executable=DOCKER, env={"PATH": "/usr/bin:/bin"}, runner=fake)


def test_verify_image_requires_matching_id(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    fake = FakeDocker(
        {("image", "inspect"): completed(stdout=IMAGE_ID + "\n")},
    )

    assert container.verify_image(make_client(fake), config) == IMAGE_ID

    mismatch = FakeDocker({("image", "inspect"): completed(stdout="sha256:" + "0" * 64)})
    with pytest.raises(ContainerError, match="image ID"):
        container.verify_image(make_client(mismatch), config)

    missing = FakeDocker({("image", "inspect"): completed(1, stderr="Error: No such image")})
    with pytest.raises(ContainerError, match="not available"):
        container.verify_image(make_client(missing), config)

    unpinned = replace(config, expected_image_id=None)
    with pytest.raises(ContainerError, match="expected image ID"):
        container.verify_image(make_client(fake), unpinned)


def test_verify_network_requires_internal_network(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    internal = FakeDocker({("network", "inspect"): completed(stdout="true\n")})

    container.verify_network(make_client(internal), config.network)

    routed = FakeDocker({("network", "inspect"): completed(stdout="false\n")})
    with pytest.raises(ContainerError, match="internal"):
        container.verify_network(make_client(routed), config.network)

    absent = FakeDocker({("network", "inspect"): completed(1, stderr="Error: No such network")})
    with pytest.raises(ContainerError, match="not available"):
        container.verify_network(make_client(absent), "missing-net")

    with pytest.raises(ContainerError, match="builtin"):
        container.verify_network(make_client(internal), "host")


def test_preflight_failure_creates_no_container(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    fake = FakeDocker({("image", "inspect"): completed(stdout="sha256:" + "0" * 64)})

    with pytest.raises(ContainerError, match="image ID"):
        container.run_turn(
            make_client(fake),
            config,
            prompt="p",
            events_path=tmp_path / "events.jsonl",
            stderr_path=tmp_path / "stderr.log",
            timeout_s=10,
        )

    assert fake.subcommands() == ["image"]


def test_create_container_uses_create_subcommand(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    fake = FakeDocker({("create",): completed(stdout=CONTAINER_ID + "\n")})

    container_id = container.create_container(make_client(fake), config, "do the task")

    assert container_id == CONTAINER_ID
    argv, kwargs = fake.calls[0]
    assert argv[0] == "create"
    assert argv[-2:] == ["--", "do the task"]
    assert "--name" in argv and argv[argv.index("--name") + 1] == "skillkit-eval-R1"
    assert kwargs["capture_output"] is True

    hostile = FakeDocker({("create",): completed(stdout="not-a-container-id")})
    with pytest.raises(ContainerError, match="identifier"):
        container.create_container(make_client(hostile), config, "p")


def test_create_failure_raises_container_error(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    failed = FakeDocker(
        {("create",): completed(125, stderr="docker: Error response from daemon: port is already allocated")}
    )

    with pytest.raises(ContainerError, match="port is already allocated"):
        container.create_container(make_client(failed), config, "p")


def test_start_streams_events_and_stderr(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    stderr = tmp_path / "stderr.log"
    events.write_text("earlier turn\n", encoding="utf-8")
    fake = FakeDocker({("start",): completed(0)})

    exit_code = container.start_and_stream(
        make_client(fake),
        CONTAINER_ID,
        events_path=events,
        stderr_path=stderr,
        timeout_s=42,
        append_events=True,
    )

    assert exit_code == 0
    argv, kwargs = fake.calls[0]
    assert argv == ["start", "-a", CONTAINER_ID]
    assert kwargs["timeout"] == 42
    assert kwargs["stdout"].name == str(events)
    assert kwargs["stderr"].name == str(stderr)
    assert events.read_text(encoding="utf-8") == "earlier turn\n"


def full_handlers(overrides: dict[tuple[str, ...], object] | None = None) -> dict[tuple[str, ...], object]:
    handlers: dict[tuple[str, ...], object] = {
        ("image", "inspect"): completed(stdout=IMAGE_ID + "\n"),
        ("network", "inspect"): completed(stdout="true\n"),
        ("create",): completed(stdout=CONTAINER_ID + "\n"),
        ("start",): completed(0),
        ("inspect",): completed(stdout="0\n"),
        ("rm",): completed(0),
        ("kill",): completed(0),
    }
    handlers.update(overrides or {})
    return handlers


def turn(tmp_path: Path, fake: FakeDocker, config: IsolationConfig | None = None):
    return container.run_turn(
        make_client(fake),
        config or make_config(tmp_path),
        prompt="p",
        events_path=tmp_path / "events.jsonl",
        stderr_path=tmp_path / "stderr.log",
        timeout_s=10,
    )


def test_successful_turn_inspects_and_removes(tmp_path: Path) -> None:
    fake = FakeDocker(full_handlers())

    result = turn(tmp_path, fake)

    assert result.exit_code == 0
    assert result.timed_out is False
    assert fake.subcommands() == ["image", "network", "create", "start", "inspect", "rm"]
    assert fake.calls[-1][0] == ["rm", "-f", CONTAINER_ID]


def test_timeout_kills_and_removes_container(tmp_path: Path) -> None:
    fake = FakeDocker(full_handlers({("start",): subprocess.TimeoutExpired(["start"], 10)}))

    result = turn(tmp_path, fake)

    assert result.timed_out is True
    assert result.exit_code is None
    assert fake.subcommands() == ["image", "network", "create", "start", "kill", "rm"]


def test_cleanup_failure_blocks_result_and_artifact_collection(tmp_path: Path, monkeypatch) -> None:
    log = tmp_path / "container.log"
    fake = FakeDocker(full_handlers({("rm",): completed(1, stderr="removal in progress")}))
    collected: list[bool] = []
    monkeypatch.setattr(container, "_finish_evidence", lambda *args, **kwargs: collected.append(True))

    with pytest.raises(ContainerError, match="remove"):
        container.run_turn(
            make_client(fake),
            make_config(tmp_path),
            prompt="p",
            events_path=tmp_path / "events.jsonl",
            stderr_path=tmp_path / "stderr.log",
            timeout_s=10,
            log_path=log,
        )

    assert collected == []
    events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]
    assert events[-1] == "remove-failed"


def test_lifecycle_log_records_sequence(tmp_path: Path) -> None:
    log = tmp_path / "container.log"
    fake = FakeDocker(full_handlers())

    container.run_turn(
        make_client(fake),
        make_config(tmp_path),
        prompt="p",
        events_path=tmp_path / "events.jsonl",
        stderr_path=tmp_path / "stderr.log",
        timeout_s=10,
        log_path=log,
    )

    events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]
    assert events == ["create", "start", "exit", "inspect", "remove"]
    assert all(json.loads(line)["pid"] for line in log.read_text(encoding="utf-8").splitlines())


def test_session_and_prompt_are_baked_at_create(tmp_path: Path) -> None:
    fake = FakeDocker(full_handlers())

    container.run_turn(
        make_client(fake),
        make_config(tmp_path, session="ses_ABC123"),
        prompt="remember ALPHA-7291",
        events_path=tmp_path / "events.jsonl",
        stderr_path=tmp_path / "stderr.log",
        timeout_s=10,
    )

    create = fake.calls[2][0]
    start = fake.calls[3][0]
    assert create[0] == "create"
    assert create[-2:] == ["--", "remember ALPHA-7291"]
    assert create[create.index("-s") + 1] == "ses_ABC123"
    assert start == ["start", "-a", CONTAINER_ID]


def no_chown(path: Path, uid: int, gid: int) -> None:
    """Tests run unprivileged, so ownership stays with the test process."""


def make_container_executor(tmp_path: Path, fake: FakeDocker, *, capture_gateway: bool = False):
    return container.make_executor(
        image=ImageRef(repository="skillkit-eval", tag="0.1.0"),
        expected_image_id=IMAGE_ID,
        network="skillkit-internal-7617",
        docker=DOCKER,
        client_env={"PATH": "/usr/bin:/bin"},
        prepare=partial(sandbox.prepare_mounts, chown=no_chown),
        runner=fake,
        capture_gateway=capture_gateway,
    )


def execute_turn(tmp_path: Path, fake: FakeDocker, *, capture_gateway: bool = False, **overrides: Any):
    paths = layout(tmp_path)
    execute = make_container_executor(tmp_path, fake, capture_gateway=capture_gateway)
    kwargs: dict[str, Any] = {
        "prompt": "do the task",
        "model": LOCAL_MODEL_REF,
        "cwd": paths["workspace"],
        "env": {"HOME": str(paths["home"]), "PATH": "/home/vscode/.local/bin:/usr/bin"},
        "events_path": paths["trusted"] / "R1" / "events.jsonl",
        "stderr_path": paths["trusted"] / "R1" / "stderr.log",
        "timeout_s": 30,
        "session_id": None,
        "append_events": True,
    }
    kwargs.update(overrides)
    return execute(**kwargs)


def test_executor_maps_mounts_and_fixed_env(tmp_path: Path) -> None:
    fake = FakeDocker(full_handlers())
    paths = layout(tmp_path)

    result = execute_turn(tmp_path, fake)

    assert result.exit_code == 0
    create = fake.calls[2][0]
    mounts = [create[index + 1] for index, token in enumerate(create) if token == "--mount"]
    assert f"type=bind,src={paths['workspace']},dst=/workspace" in mounts
    assert f"type=bind,src={paths['home']},dst=/home/evaluator" in mounts
    assert any("dst=/workspace/.opencode/skills,readonly" in mount for mount in mounts)
    assert any("dst=/home/evaluator/.config/opencode,readonly" in mount for mount in mounts)
    envs = [create[index + 1] for index, token in enumerate(create) if token == "--env"]
    assert "HOME=/home/evaluator" in envs
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in envs
    assert not any("vscode" in value for value in envs)


def test_names_are_unique_and_labels_identify_the_run(tmp_path: Path) -> None:
    fake = FakeDocker(full_handlers())
    execute = make_container_executor(tmp_path, fake)
    paths = layout(tmp_path)
    kwargs = {
        "prompt": "p",
        "model": LOCAL_MODEL_REF,
        "cwd": paths["workspace"],
        "env": {"HOME": str(paths["home"]), "PATH": "/usr/bin"},
        "events_path": paths["trusted"] / "R1" / "events.jsonl",
        "stderr_path": paths["trusted"] / "R1" / "stderr.log",
        "timeout_s": 30,
    }

    execute(**kwargs)
    execute(**kwargs)

    creates = [argv for argv, _ in fake.calls if argv[0] == "create"]
    names = [argv[argv.index("--name") + 1] for argv in creates]
    labels = [[argv[index + 1] for index, token in enumerate(argv) if token == "--label"] for argv in creates]

    assert len(set(names)) == 2
    assert all(len(name) <= 63 for name in names)
    assert all("skillkit.run=R1" in entry for entry in labels)
    assert all("skillkit.component=evaluator" in entry for entry in labels)


def test_capture_gateway_log_strips_timestamps_and_keeps_decisions(tmp_path: Path) -> None:
    output = tmp_path / "gateway.log"
    fake = FakeDocker(
        {
            ("ps",): completed(stdout=CONTAINER_ID + "\n"),
            ("logs",): completed(
                stdout=(
                    '2026-12-29T10:00:00.000000001Z {"event":"gateway","route":"/v1/models","decision":"allow","status":200}\n'
                    '2026-12-29T10:00:01.000000001Z {"event":"noise"}\n'
                )
            ),
        }
    )

    captured = container.capture_gateway_log(
        make_client(fake), "skillkit-int-r1", output, since="2026-12-29T09:59:00.000000Z"
    )

    assert captured is True
    entries = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert entries == [{"decision": "allow", "event": "gateway", "route": "/v1/models", "status": 200}]
    assert fake.calls[0][0][:3] == ["ps", "--filter", "network=skillkit-int-r1"]
    assert fake.calls[1][0][:3] == ["logs", "--timestamps", "--since"]


def test_capture_gateway_log_reads_container_stderr_decisions(tmp_path: Path) -> None:
    output = tmp_path / "gateway.log"
    fake = FakeDocker(
        {
            ("ps",): completed(stdout=CONTAINER_ID + "\n"),
            ("logs",): completed(
                stderr='2026-12-29T10:00:00.000000001Z {"event":"gateway","route":"/v1/chat/completions","decision":"allow","status":200}\n'
            ),
        }
    )

    assert container.capture_gateway_log(make_client(fake), "skillkit-int-r1", output, since="now") is True
    assert json.loads(output.read_text(encoding="utf-8"))["decision"] == "allow"


def test_capture_gateway_log_fails_closed_when_gateway_is_ambiguous(tmp_path: Path) -> None:
    output = tmp_path / "gateway.log"
    fake = FakeDocker({("ps",): completed(stdout=CONTAINER_ID + "\n" + "a" * 64 + "\n")})

    assert container.capture_gateway_log(make_client(fake), "skillkit-int-r1", output, since="now") is False
    assert not output.exists()


def test_executor_captures_gateway_log_when_enabled(tmp_path: Path) -> None:
    fake = FakeDocker(
        full_handlers(
            {
                ("ps",): completed(stdout=CONTAINER_ID + "\n"),
                ("logs",): completed(
                    stdout='2026-12-29T10:00:00.000000001Z {"event":"gateway","route":"/v1/chat/completions","decision":"allow","status":200}\n'
                ),
            }
        )
    )

    execute_turn(tmp_path, fake, capture_gateway=True)

    output = tmp_path / "agent" / "R1" / "gateway.log"
    assert output.is_file()
    assert json.loads(output.read_text(encoding="utf-8").splitlines()[0])["decision"] == "allow"


def test_executor_rejects_unsupported_inputs(tmp_path: Path) -> None:
    fake = FakeDocker(full_handlers())
    execute = make_container_executor(tmp_path, fake)
    paths = layout(tmp_path)
    base = {
        "prompt": "p",
        "model": LOCAL_MODEL_REF,
        "cwd": paths["workspace"],
        "env": {"HOME": str(paths["home"]), "PATH": "/usr/bin"},
        "events_path": paths["trusted"] / "R1" / "events.jsonl",
        "stderr_path": paths["trusted"] / "R1" / "stderr.log",
        "timeout_s": 30,
    }

    with pytest.raises(ContainerError, match="simulated tool environments"):
        execute(**{**base, "env": {**base["env"], "SHIM_STATE": "/run/shim-state"}})
    with pytest.raises(ContainerError, match="provider/model"):
        execute(**{**base, "model": LOCAL_NAME})
    with pytest.raises(ContainerError, match="synthetic HOME"):
        execute(**{**base, "env": {"PATH": "/usr/bin"}})

    assert fake.calls == []


def test_parse_image_reference() -> None:
    tagged = container.parse_image("skillkit-eval:0.1.0")
    assert tagged.repository == "skillkit-eval"
    assert tagged.tag == "0.1.0" and tagged.digest == ""

    registry = container.parse_image("ghcr.io/acme/skillkit-eval:2")
    assert registry.repository == "ghcr.io/acme/skillkit-eval"

    pinned = container.parse_image("skillkit-eval@sha256:" + "a" * 64)
    assert pinned.digest == "sha256:" + "a" * 64 and pinned.tag == ""

    for bad in ("", ":tag", "repo:", "repo@", "Repo:Tag", "repo:tag:extra", "repo with space"):
        with pytest.raises(ContainerError, match="image reference"):
            container.parse_image(bad)


def test_turn_collects_artifacts_after_removal(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    workspace = Path(config.mounts[0].source)
    (workspace / "result.txt").write_text("done\n", encoding="utf-8")
    fake = FakeDocker(full_handlers())
    evidence = tmp_path / "evidence"

    container.run_turn(
        make_client(fake),
        config,
        prompt="p",
        events_path=evidence / "events.jsonl",
        stderr_path=evidence / "stderr.log",
        timeout_s=10,
        collect_into=evidence / "artifacts",
    )

    assert fake.subcommands()[-1] == "rm"
    collected = evidence / "artifacts" / "result.txt"
    assert collected.read_text(encoding="utf-8") == "done\n"
    manifest = json.loads((evidence / "artifacts" / "manifest.json").read_text(encoding="utf-8"))
    assert [entry["path"] for entry in manifest["entries"]] == ["result.txt"]

    with pytest.raises(container.ContainerError, match="evidence"):
        container.run_turn(
            make_client(FakeDocker(full_handlers())),
            config,
            prompt="p",
            events_path=evidence / "events2.jsonl",
            stderr_path=evidence / "stderr2.log",
            timeout_s=10,
            collect_into=workspace / "artifacts",
        )
