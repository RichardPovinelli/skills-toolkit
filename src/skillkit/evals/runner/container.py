"""Hardened container lifecycle for one evaluation turn (Inc 3b).

A trusted controller drives Docker explicitly: verify the image ID and network,
create the container with the pre-validated argument vector, attach and stream,
inspect the final state, then remove. Killing the client alone never suffices,
so timeouts kill and remove by container ID. No step silently falls back to a
host subprocess.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import secrets
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from skillkit.evals.runner import artifacts, isolation, sandbox
from skillkit.evals.runner.driver import DriverResult
from skillkit.evals.runner.isolation import (
    BUILTIN_NETWORKS,
    BindMount,
    DockerRuntime,
    ImageRef,
    IsolationConfig,
)


class ContainerError(RuntimeError):
    """Raised when the container infrastructure cannot be trusted or driven."""


class ContainerCleanupError(ContainerError):
    """Raised when an evaluator container could not be removed."""


def default_runtime(executable: Path = Path("/usr/bin/docker")) -> DockerRuntime:
    """The default trusted Docker client runtime."""
    return DockerRuntime(executable=executable)


_IMAGE_REPO_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,199}$")
_IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")


def parse_image(reference: str) -> ImageRef:
    """Parse ``repo:tag`` or ``repo@digest`` into an :class:`ImageRef`."""
    if not reference:
        raise ContainerError("image reference must not be empty")
    if "@" in reference:
        repository, _, digest = reference.partition("@")
        if ":" in repository or not _IMAGE_DIGEST_RE.fullmatch(digest):
            raise ContainerError(f"image reference must be repo@sha256:<64 hex>: {reference!r}")
        if not _IMAGE_REPO_RE.fullmatch(repository):
            raise ContainerError(f"image reference repository is not a valid name: {reference!r}")
        return ImageRef(repository=repository, digest=digest)
    repository, _, tag = reference.partition(":")
    if not _IMAGE_REPO_RE.fullmatch(repository) or ":" in tag:
        raise ContainerError(f"image reference must be repo or repo:tag: {reference!r}")
    if not tag:
        raise ContainerError(f"image reference must include a tag: {reference!r}")
    if not _IMAGE_TAG_RE.fullmatch(tag):
        raise ContainerError(f"image reference tag is not valid: {reference!r}")
    return ImageRef(repository=repository, tag=tag)


@dataclass(frozen=True)
class DockerClient:
    """A Docker client bound to a trusted executable, host, and environment."""

    executable: Path
    env: Mapping[str, str] = field(default_factory=dict)
    host: str = "unix:///var/run/docker.sock"
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run

    def invoke(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        argv = [str(self.executable), "--host", self.host, *args]
        try:
            return self.runner(argv, env=dict(self.env), **kwargs)
        except OSError as err:
            raise ContainerError(f"Docker client is unavailable: {err}") from err


def verify_image(client: DockerClient, config: IsolationConfig) -> str:
    """Confirm the configured image resolves to the expected content ID."""
    if not config.expected_image_id:
        raise ContainerError("an expected image ID is required before launching the evaluator")
    completed = client.invoke(
        ["image", "inspect", "--format", "{{.Id}}", config.image.reference()],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise ContainerError(
            f"evaluator image is not available locally: {config.image.reference()} ({(completed.stderr or '').strip()})"
        )
    actual = (completed.stdout or "").strip()
    if actual != config.expected_image_id:
        raise ContainerError(
            f"evaluator image ID mismatch: expected {config.expected_image_id}, found {actual or 'nothing'}"
        )
    return actual


def verify_network(client: DockerClient, name: str) -> None:
    """Confirm the evaluator network exists and is an internal bridge."""
    if name in BUILTIN_NETWORKS:
        raise ContainerError(f"evaluator network must not be a builtin network: {name}")
    completed = client.invoke(
        ["network", "inspect", "--format", "{{.Internal}}", name],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise ContainerError(f"evaluator network is not available: {name}")
    if (completed.stdout or "").strip() != "true":
        raise ContainerError(f"evaluator network must be internal, not externally routed: {name}")


def run_turn(
    client: DockerClient,
    config: IsolationConfig,
    *,
    prompt: str,
    events_path: Path,
    stderr_path: Path,
    timeout_s: int,
    append_events: bool = False,
    log_path: Path | None = None,
    collect_into: Path | None = None,
) -> DriverResult:
    """Verify, create, attach, inspect, remove, and optionally collect artifacts."""
    verify_image(client, config)
    verify_network(client, config.network)
    if collect_into is not None:
        try:
            sandbox.assert_evidence_disjoint(collect_into, config.mounts)
        except sandbox.SandboxError as err:
            raise ContainerError(str(err)) from err
    container_id = create_container(client, config, prompt, log_path=log_path)
    timed_out = False
    exit_code: int | None = None
    try:
        exit_code = start_and_stream(
            client,
            container_id,
            events_path=events_path,
            stderr_path=stderr_path,
            timeout_s=timeout_s,
            append_events=append_events,
            log_path=log_path,
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_container(client, container_id, log_path=log_path)
    finally:
        if not timed_out:
            inspect_exit_code(client, container_id, log_path=log_path)
        if not remove_container(client, container_id, log_path=log_path):
            raise ContainerCleanupError(f"could not remove evaluator container {container_id}")
        _finish_evidence(config, collect_into, log_path=log_path)
    if timed_out:
        return DriverResult(exit_code=None, timed_out=True)
    assert exit_code is not None
    return DriverResult(exit_code=exit_code, timed_out=False)


def _finish_evidence(config: IsolationConfig, collect_into: Path | None, *, log_path: Path | None = None) -> None:
    """Collect artifacts only after the container is removed, so no writer races."""
    if collect_into is None:
        return
    try:
        workspace = sandbox.to_host("/workspace", config.mounts)
        artifacts.collect(workspace, collect_into)
    except (sandbox.SandboxError, OSError) as err:
        record(log_path, "collect-failed", str(err))


def record(log_path: Path | None, event: str, detail: str = "") -> None:
    """Append one lifecycle event to the trusted controller's log."""
    if log_path is None:
        return
    line = json.dumps({"event": event, "detail": detail, "pid": os.getpid()})
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def create_container(
    client: DockerClient,
    config: IsolationConfig,
    prompt: str,
    *,
    log_path: Path | None = None,
) -> str:
    """Create the evaluator container and return its validated identifier."""
    args = isolation.build_evaluator_args(config, prompt, subcommand="create")
    completed = client.invoke(args, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise ContainerError(
            f"could not create the evaluator container ({completed.returncode}): {(completed.stderr or '').strip()}"
        )
    container_id = (completed.stdout or "").strip()
    if not container_id or any(char not in "0123456789abcdef" for char in container_id):
        raise ContainerError(f"Docker returned an unexpected container identifier: {container_id!r}")
    record(log_path, "create", container_id)
    return container_id


def start_and_stream(
    client: DockerClient,
    container_id: str,
    *,
    events_path: Path,
    stderr_path: Path,
    timeout_s: int,
    append_events: bool = False,
    log_path: Path | None = None,
) -> int:
    """Attach to the container and stream its output into the run evidence files.

    ``subprocess.TimeoutExpired`` propagates so the caller can kill and remove
    the container; a killed client alone does not stop it.
    """
    events_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if append_events else "wb"
    record(log_path, "start", container_id)
    with events_path.open(mode) as events_file, stderr_path.open(mode) as stderr_file:
        completed = client.invoke(
            ["start", "-a", container_id],
            stdout=events_file,
            stderr=stderr_file,
            timeout=timeout_s,
            check=False,
        )
    record(log_path, "exit", str(completed.returncode))
    return completed.returncode


def inspect_exit_code(client: DockerClient, container_id: str, *, log_path: Path | None = None) -> int | None:
    """Read the recorded exit code; absence is logged, never fatal."""
    completed = client.invoke(
        ["inspect", "--format", "{{.State.ExitCode}}", container_id],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        record(log_path, "inspect-unavailable", (completed.stderr or "").strip())
        return None
    try:
        code = int((completed.stdout or "").strip())
    except ValueError:
        record(log_path, "inspect-unavailable", "non-integer exit code")
        return None
    record(log_path, "inspect", str(code))
    return code


def kill_container(client: DockerClient, container_id: str, *, log_path: Path | None = None) -> None:
    """Stop the running container; a missing container is already stopped."""
    completed = client.invoke(["kill", container_id], capture_output=True, text=True, check=False)
    record(log_path, "kill" if completed.returncode == 0 else "kill-failed", container_id)


def remove_container(client: DockerClient, container_id: str, *, log_path: Path | None = None) -> bool:
    """Force-remove the container; a failure is logged, not raised."""
    completed = client.invoke(["rm", "-f", container_id], capture_output=True, text=True, check=False)
    removed = completed.returncode == 0
    record(log_path, "remove" if removed else "remove-failed", container_id)
    return removed


# The evaluator sees only synthetic, container-local values; host paths never
# cross into the container environment.
CONTAINER_ENV = {
    "HOME": "/home/evaluator",
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "PWD": "/workspace",
    "TMPDIR": "/tmp",
    "PYTHONDONTWRITEBYTECODE": "1",
}

COMPONENT_LABEL = "evaluator"
GATEWAY_OWNER_LABEL = "skillkit.owner=skillkit"


def capture_gateway_log(
    client: DockerClient,
    network: str,
    output: Path,
    *,
    since: str,
) -> bool:
    """Append gateway decision records after ``since`` to trusted run evidence.

    The gateway is the only controller-owned container on the isolated network;
    an ambiguous or unavailable lookup fails closed so audit coverage stays
    incomplete rather than guessed.
    """
    listed = client.invoke(
        [
            "ps",
            "--filter",
            f"network={network}",
            "--filter",
            f"label={GATEWAY_OWNER_LABEL}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        return False
    identifiers = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
    if len(identifiers) != 1:
        return False
    logged = client.invoke(
        ["logs", "--timestamps", "--since", since, identifiers[0]],
        capture_output=True,
        text=True,
        check=False,
    )
    if logged.returncode != 0:
        return False
    records: list[str] = []
    combined = "\n".join(part for part in (logged.stdout or "", logged.stderr or "") if part)
    for line in combined.splitlines():
        _, _, rest = line.partition(" ")
        candidate = rest.strip() if rest else line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            entry = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("event") == "gateway":
            records.append(json.dumps(entry, sort_keys=True))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("a", encoding="utf-8") as stream:
        for record in records:
            stream.write(record + "\n")
    return True


def make_executor(
    *,
    image: ImageRef,
    expected_image_id: str,
    network: str,
    docker: Path = Path("/usr/bin/docker"),
    client_env: Mapping[str, str] | None = None,
    resources: isolation.ResourceLimits | None = None,
    tmpfs: isolation.TmpfsMount | None = None,
    prepare: Callable[[Path], tuple[BindMount, ...]] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    capture_gateway: bool = False,
):
    """Build an ``execute(**kwargs)`` callable that runs each turn in a container.

    The signature matches :func:`skillkit.evals.runner.driver.run_opencode`, so
    the orchestrator can select this executor without changing its contract.
    ``prepare`` provisions the disposable mount sources; the default hands them
    to the evaluator account and refuses unsafe layouts.
    """
    runtime = default_runtime(docker)
    prepare_mounts = prepare if prepare is not None else sandbox.prepare_mounts
    base_env = dict(client_env if client_env is not None else os.environ)
    docker_env = isolation.docker_client_env(runtime, base_env)
    client = DockerClient(executable=docker, env=docker_env, runner=runner)
    counter = itertools.count(1)

    def execute(
        *,
        prompt: str,
        model: str,
        cwd: Path,
        env: Mapping[str, str],
        events_path: Path,
        stderr_path: Path,
        timeout_s: int,
        session_id: str | None = None,
        append_events: bool = False,
        audit_key: str = "",
    ) -> DriverResult:
        cwd = Path(cwd)
        key = audit_key or secrets.token_hex(32)
        events_path = Path(events_path)
        try:
            mounts = prepare_mounts(cwd.parent)
            sandbox.validate_topology(mounts)
            sandbox.assert_evidence_disjoint(events_path.parent, mounts)
            mounted_home = sandbox.to_host("/home/evaluator", mounts)
        except sandbox.SandboxError as err:
            raise ContainerError(str(err)) from err
        home_value = env.get("HOME")
        if not home_value or Path(home_value).resolve() != mounted_home.resolve():
            raise ContainerError(f"the run environment must provide the synthetic HOME {mounted_home}")
        config = _config_for_turn(
            image=image,
            expected_image_id=expected_image_id,
            network=network,
            runtime=runtime,
            resources=resources or isolation.ResourceLimits(),
            tmpfs=tmpfs or isolation.TmpfsMount(),
            mounts=mounts,
            model=model,
            cwd=cwd,
            host_env=env,
            events_path=events_path,
            timeout_s=timeout_s,
            session_id=session_id,
            audit_key=key,
            turn=next(counter),
        )
        turn_started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        result = run_turn(
            client,
            config,
            prompt=prompt,
            events_path=events_path,
            stderr_path=Path(stderr_path),
            timeout_s=timeout_s,
            append_events=append_events,
            log_path=events_path.parent / "container.log",
            collect_into=events_path.parent / "artifacts",
        )
        if capture_gateway:
            capture_gateway_log(client, network, events_path.parent / "gateway.log", since=turn_started)
        return result

    return execute


def _config_for_turn(
    *,
    image: ImageRef,
    expected_image_id: str,
    network: str,
    runtime: DockerRuntime,
    resources: isolation.ResourceLimits,
    tmpfs: isolation.TmpfsMount,
    mounts: tuple[BindMount, ...],
    model: str,
    cwd: Path,
    host_env: Mapping[str, str],
    events_path: Path,
    timeout_s: int,
    session_id: str | None,
    audit_key: str,
    turn: int,
) -> IsolationConfig:
    """Derive one turn's validated container configuration from prepared mounts."""
    if "SHIM_STATE" in host_env or "SHIM_BIN" in host_env:
        raise ContainerError(
            "simulated tool environments are not supported in container mode yet; "
            "run this case on the host executor or provision container shims first"
        )
    run_root = cwd.parent
    provider, _, name = model.partition("/")
    if not provider or not name:
        raise ContainerError(f"model must be provider/model, got {model!r}")
    run_id = events_path.parent.name
    config = IsolationConfig(
        mode=isolation.IsolationMode.CONTAINER,
        image=image,
        runtime=runtime,
        network=network,
        mounts=mounts,
        trusted_roots=(run_root,),
        model=isolation.ModelRef(provider=provider, name=name),
        name=_container_name(run_id, turn),
        env=dict(CONTAINER_ENV),
        labels={"skillkit.run": run_id, "skillkit.component": COMPONENT_LABEL},
        timeout_s=timeout_s,
        session=session_id,
        expected_image_id=expected_image_id,
        audit_key=audit_key,
        resources=resources,
        tmpfs=tmpfs,
    )
    return config.validated()


def _container_name(run_id: str, turn: int) -> str:
    """A bounded, run-scoped, per-turn container name."""
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:12]
    return f"skillkit-eval-{digest}-{turn}"
