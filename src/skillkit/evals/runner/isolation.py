"""Typed isolation configuration and hardened Docker command construction (Inc 3a).

This module is pure: it launches nothing, reads no ambient environment, and
touches no network. A trusted controller supplies an :class:`IsolationConfig`;
:func:`build_evaluator_argv` returns an argument vector that carries only
explicit, validated values and never caller-supplied raw Docker flags.
"""

from __future__ import annotations

import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

# The Docker client is never resolved through an untrusted PATH entry.
TRUSTED_DOCKER_DIRS = frozenset({"/usr/bin", "/usr/local/bin", "/bin"})

# Builtin Docker networks provide host or unrestricted connectivity.
BUILTIN_NETWORKS = frozenset({"bridge", "host", "none", "default"})

_RESOURCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_AUDIT_KEY_RE = re.compile(r"^[0-9a-f]{64}$")

AUDIT_KEY_ENV = "SKILLKIT_AUDIT_KEY"
AUDIT_WRAPPER_PATH = "/home/evaluator/.config/opencode/skillkit-audit-wrapper.py"

# Only providers the controller can route through a trusted upstream.
ALLOWED_MODEL_PROVIDERS = frozenset({"llama-router", "opencode", "opencode-go"})

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:#@-]{0,127}$")
_SESSION_RE = re.compile(r"^ses_[A-Za-z0-9]{1,64}$")
PROMPT_MAX_CHARS = 1_000_000

# The evaluator sees only these variables, all synthetic or container-local.
AGENT_ENV_ALLOWED = frozenset(
    {
        "HOME",
        "PATH",
        "PWD",
        "TMPDIR",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PYTHONDONTWRITEBYTECODE",
        "SHIM_STATE",
        "SHIM_BIN",
        "EVAL_PYTHON",
    }
)

_PINNED_ENV = {"HOME": "/home/evaluator", "PWD": "/workspace", "TMPDIR": "/tmp"}
_XDG_ENV = frozenset({"XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"})

_SIZE_RE = re.compile(r"^(\d{1,6})([kmg])$", re.IGNORECASE)
_SIZE_UNITS = {"k": 1024, "m": 1024**2, "g": 1024**3}
TMPFS_MIN_BYTES = 1 * 1024**2
TMPFS_MAX_BYTES = 1 * 1024**3
TMPFS_MODE = "1777"

PIDS_MIN = 16
PIDS_MAX = 1024
MEMORY_MIN_BYTES = 128 * 1024**2
MEMORY_MAX_BYTES = 4 * 1024**3
CPUS_MIN = 0.1
CPUS_MAX = 8.0
TIMEOUT_MIN_S = 1
TIMEOUT_MAX_S = 3600

LABEL_VALUE_MAX = 256
LABEL_OWNER_PREFIX = "skillkit."

# Docker options that widen the trust boundary; the builder must never emit them.
UNSAFE_ARGV_TOKENS = frozenset(
    {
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
        "--expose",
    }
)
UNSAFE_ARGV_PREFIXES = ("--volume=", "--device=", "--mount=type=volume", "--privileged=")
REQUIRED_SAFETY_TOKENS = (
    "--pull=never",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges:true",
    "--read-only",
)

# Container PATH entries must be image-standard bins or run-local trees.
PATH_TRUSTED_ROOTS = (
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/bin",
    "/sbin",
    "/workspace",
    "/tmp",
)

# Exactly these destinations exist inside the evaluator; ``True`` means read-only.
REQUIRED_MOUNT_DESTINATIONS = {
    "/workspace": False,
    "/home/evaluator": False,
    "/workspace/.opencode/skills": True,
    "/home/evaluator/.config/opencode": True,
}


class IsolationError(ValueError):
    """Raised when isolation configuration is invalid or unsafe."""


class IsolationMode(StrEnum):
    """Execution mode for a graded run."""

    CONTAINER = "container"
    HOST_LEGACY = "host-legacy"


@dataclass(frozen=True)
class ImageRef:
    """An evaluator image reference: repository with a tag and/or digest."""

    repository: str
    tag: str = ""
    digest: str = ""

    def reference(self) -> str:
        """Render the reference Docker receives on the command line."""
        if self.digest:
            return f"{self.repository}@{self.digest}"
        if self.tag:
            return f"{self.repository}:{self.tag}"
        return self.repository


@dataclass(frozen=True)
class DockerRuntime:
    """The trusted Docker client the controller invokes."""

    executable: Path
    host: str = "unix:///var/run/docker.sock"


@dataclass(frozen=True)
class BindMount:
    """One bind mount from a trusted host path into the evaluator."""

    source: Path
    destination: str
    read_only: bool = False

    def render(self) -> str:
        spec = f"type=bind,src={self.source},dst={self.destination}"
        return f"{spec},readonly" if self.read_only else spec


@dataclass(frozen=True)
class TmpfsMount:
    """The evaluator's bounded, non-executable scratch filesystem."""

    destination: str = "/tmp"
    size: str = "128m"
    mode: str = "1777"

    def render(self) -> str:
        return f"{self.destination}:rw,nosuid,nodev,mode={self.mode},size={self.size}"


@dataclass(frozen=True)
class ResourceLimits:
    """Bounded CPU, memory, and process limits for the evaluator."""

    pids: int = 128
    memory: str = "1g"
    cpus: float = 2.0


@dataclass(frozen=True)
class ModelRef:
    """An allowlisted provider/model pair."""

    provider: str
    name: str

    def reference(self) -> str:
        return f"{self.provider}/{self.name}"


@dataclass(frozen=True)
class IsolationConfig:
    """Everything needed to describe one hardened evaluator launch."""

    mode: IsolationMode
    image: ImageRef
    runtime: DockerRuntime
    network: str
    mounts: tuple[BindMount, ...]
    trusted_roots: tuple[Path, ...]
    model: ModelRef
    name: str
    env: Mapping[str, str] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    timeout_s: int = 600
    session: str | None = None
    expected_image_id: str | None = None
    audit_key: str = ""
    resources: ResourceLimits = ResourceLimits()
    tmpfs: TmpfsMount = TmpfsMount()
    user: str = "10001:10001"
    workdir: str = "/workspace"

    def validated(self) -> IsolationConfig:
        """Return a canonical copy of this config, or raise :class:`IsolationError`."""
        return _validate(self)


def _validate(config: IsolationConfig) -> IsolationConfig:
    if config.mode is not IsolationMode.CONTAINER:
        raise IsolationError(f"mode {config.mode} is an explicit unsafe legacy path and has no container command")
    if not config.image.digest and not config.expected_image_id:
        raise IsolationError("evaluator image must be pinned by digest or verified by expected image ID")
    _validate_audit_key(config.audit_key)
    _validate_runtime(config.runtime)
    _validate_network(config.network)
    _validate_model(config.model)
    _validate_session(config.session)
    _validate_agent_env(config.env)
    _validate_mounts(config.mounts, config.trusted_roots)
    tmpfs = _validate_tmpfs(config.tmpfs)
    if tmpfs is not config.tmpfs:
        config = replace(config, tmpfs=tmpfs)
    resources = _validate_resources(config.resources)
    if resources is not config.resources:
        config = replace(config, resources=resources)
    _validate_timeout(config.timeout_s)
    _validate_name(config.name)
    _validate_labels(config.labels)
    return config


def _validate_name(name: str) -> None:
    if not _RESOURCE_NAME_RE.fullmatch(name):
        raise IsolationError(f"container name is not a safe Docker resource name: {name!r}")


def _validate_labels(labels: Mapping[str, str]) -> None:
    owned = False
    for key, value in labels.items():
        if not _RESOURCE_NAME_RE.fullmatch(key):
            raise IsolationError(f"label key is not a safe Docker label name: {key!r}")
        if "\x00" in value or "\n" in value or "\r" in value:
            raise IsolationError(f"label {key!r} contains a control character")
        if len(value) > LABEL_VALUE_MAX:
            raise IsolationError(f"label {key!r} value is longer than {LABEL_VALUE_MAX} characters")
        owned = owned or key.startswith(LABEL_OWNER_PREFIX)
    if labels and not owned:
        raise IsolationError(f"labels must include an owner label starting with {LABEL_OWNER_PREFIX!r}")


def _validate_resources(resources: ResourceLimits) -> ResourceLimits:
    if isinstance(resources.pids, bool) or not isinstance(resources.pids, int):
        raise IsolationError(f"resource pids limit must be an integer: {resources.pids!r}")
    if not PIDS_MIN <= resources.pids <= PIDS_MAX:
        raise IsolationError(f"resource pids limit is outside {PIDS_MIN}..{PIDS_MAX}: {resources.pids}")
    if isinstance(resources.cpus, bool) or not isinstance(resources.cpus, (int, float)):
        raise IsolationError(f"resource cpu limit must be a number: {resources.cpus!r}")
    if not CPUS_MIN <= resources.cpus <= CPUS_MAX:
        raise IsolationError(f"resource cpu limit is outside {CPUS_MIN}..{CPUS_MAX}: {resources.cpus}")
    _, canonical_memory = _parse_size(resources.memory, MEMORY_MIN_BYTES, MEMORY_MAX_BYTES, "resource memory")
    if canonical_memory != resources.memory:
        return replace(resources, memory=canonical_memory)
    return resources


def _validate_audit_key(audit_key: str) -> None:
    if not isinstance(audit_key, str) or not _AUDIT_KEY_RE.fullmatch(audit_key):
        raise IsolationError("isolated runs require a 64-character lowercase hex audit key")


def _validate_timeout(timeout_s: int) -> None:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int):
        raise IsolationError(f"timeout must be an integer number of seconds: {timeout_s!r}")
    if not TIMEOUT_MIN_S <= timeout_s <= TIMEOUT_MAX_S:
        raise IsolationError(f"timeout is outside {TIMEOUT_MIN_S}..{TIMEOUT_MAX_S} seconds: {timeout_s}")


def _parse_size(value: str, minimum: int, maximum: int, label: str) -> tuple[int, str]:
    match = _SIZE_RE.fullmatch(value)
    if match is None:
        raise IsolationError(f"{label} size must look like 128m or 1g: {value!r}")
    amount, unit = int(match.group(1)), match.group(2).lower()
    size_bytes = amount * _SIZE_UNITS[unit]
    if not minimum <= size_bytes <= maximum:
        raise IsolationError(f"{label} size is outside the allowed range: {value!r}")
    return size_bytes, f"{amount}{unit}"


def _validate_tmpfs(tmpfs: TmpfsMount) -> TmpfsMount:
    if tmpfs.destination != "/tmp":
        raise IsolationError(f"tmpfs destination must be /tmp: {tmpfs.destination!r}")
    if tmpfs.mode != TMPFS_MODE:
        raise IsolationError(f"tmpfs mode must be {TMPFS_MODE}: {tmpfs.mode!r}")
    _, canonical = _parse_size(tmpfs.size, TMPFS_MIN_BYTES, TMPFS_MAX_BYTES, "tmpfs")
    if canonical != tmpfs.size:
        return replace(tmpfs, size=canonical)
    return tmpfs


def validate_mount_source(source: Path, trusted_roots: tuple[Path, ...]) -> Path:
    """Resolve ``source`` and prove it sits strictly inside one trusted root."""
    if not source.is_absolute():
        raise IsolationError(f"mount source must be an absolute path: {source}")
    if ".." in source.parts:
        raise IsolationError(f"mount source must not contain '..': {source}")
    try:
        resolved = source.resolve(strict=True)
    except OSError as err:
        raise IsolationError(f"mount source does not exist: {source}") from err
    if source.is_symlink():
        raise IsolationError(f"mount source must not be a symlink: {source}")
    info = resolved.stat()
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise IsolationError(f"mount source must be a regular file or directory: {source}")
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise IsolationError(f"mount source must not be a hardlinked file: {source}")
    for root in trusted_roots:
        try:
            root_resolved = root.resolve(strict=True)
        except OSError as err:
            raise IsolationError(f"trusted root does not exist: {root}") from err
        if resolved != root_resolved and resolved.is_relative_to(root_resolved):
            return resolved
    raise IsolationError(f"mount source must live under a trusted root: {source}")


def _validate_mounts(mounts: tuple[BindMount, ...], trusted_roots: tuple[Path, ...]) -> None:
    seen: set[str] = set()
    for mount in mounts:
        if mount.destination not in REQUIRED_MOUNT_DESTINATIONS:
            raise IsolationError(f"mount destination is not allowlisted: {mount.destination}")
        if mount.destination in seen:
            raise IsolationError(f"mount destination appears more than once: {mount.destination}")
        seen.add(mount.destination)
        required_read_only = REQUIRED_MOUNT_DESTINATIONS[mount.destination]
        if mount.read_only != required_read_only:
            mode = "read-only" if required_read_only else "writable"
            raise IsolationError(f"mount destination {mount.destination} must be {mode}")
        validate_mount_source(mount.source, trusted_roots)
    for destination in REQUIRED_MOUNT_DESTINATIONS:
        if destination not in seen:
            raise IsolationError(f"mount destination is required but missing: {destination}")


def _validate_agent_env(env: Mapping[str, str]) -> None:
    for key, value in env.items():
        if key not in AGENT_ENV_ALLOWED:
            raise IsolationError(f"environment variable {key!r} is not on the evaluator allowlist")
        if "\x00" in value or "\n" in value or "\r" in value:
            raise IsolationError(f"environment variable {key!r} contains a control character")
        pinned = _PINNED_ENV.get(key)
        if pinned is not None and value != pinned:
            raise IsolationError(f"environment variable {key!r} must be pinned to {pinned!r}")
        if key in _XDG_ENV and not value.startswith("/home/evaluator/"):
            raise IsolationError(f"environment variable {key!r} must live under the synthetic HOME")
        if key == "PATH":
            _validate_path(value)


def _validate_path(value: str) -> None:
    entries = value.split(":")
    for entry in entries:
        if not entry or not entry.startswith("/"):
            raise IsolationError(f"PATH entry must be an absolute container path: {entry!r}")
        parts = Path(entry).parts
        if "." in parts or ".." in parts:
            raise IsolationError(f"PATH entry must not contain relative segments: {entry!r}")
        if not any(entry == root or entry.startswith(root + "/") for root in PATH_TRUSTED_ROOTS):
            raise IsolationError(f"PATH entry is not a trusted container directory: {entry!r}")


def _validate_session(session: str | None) -> None:
    if session is None:
        return
    if not _SESSION_RE.fullmatch(session):
        raise IsolationError(f"session token is not a safe identifier: {session!r}")


def _validate_prompt(prompt: str) -> None:
    if "\x00" in prompt:
        raise IsolationError("prompt contains a NUL character")
    if len(prompt) > PROMPT_MAX_CHARS:
        raise IsolationError(f"prompt is longer than {PROMPT_MAX_CHARS} characters")


def _validate_model(model: ModelRef) -> None:
    if model.provider not in ALLOWED_MODEL_PROVIDERS:
        raise IsolationError(f"unsupported model provider: {model.provider!r}")
    if ".." in model.name or not _MODEL_NAME_RE.fullmatch(model.name):
        raise IsolationError(f"model name is not a safe identifier: {model.name!r}")


def _validate_network(name: str) -> None:
    if name in BUILTIN_NETWORKS:
        raise IsolationError(f"network must be a dedicated isolated network, not builtin {name!r}")
    if not _RESOURCE_NAME_RE.fullmatch(name):
        raise IsolationError(f"network name is not a safe Docker resource name: {name!r}")


def _validate_runtime(runtime: DockerRuntime) -> None:
    executable = runtime.executable
    if not executable.is_absolute():
        raise IsolationError(f"Docker executable must be an absolute path: {executable}")
    try:
        resolved = executable.resolve(strict=True)
    except OSError as err:
        raise IsolationError(f"Docker executable is missing: {executable}") from err
    if not resolved.is_file() or str(resolved.parent) not in TRUSTED_DOCKER_DIRS:
        raise IsolationError(f"Docker executable is not in a trusted directory: {executable}")
    if not runtime.host.startswith("unix:///"):
        raise IsolationError(f"Docker host must be a local unix socket, not a network endpoint: {runtime.host}")


def docker_client_env(
    runtime: DockerRuntime,
    base: Mapping[str, str],
    config_dir: Path | None = None,
) -> dict[str, str]:
    """Return a minimal Docker client environment for the trusted controller.

    Ambient Docker context, a conflicting Docker host, proxy settings, and
    credential material are never forwarded to the client or the daemon.
    """
    if "DOCKER_CONTEXT" in base:
        raise IsolationError("ambient DOCKER_CONTEXT is not trusted; unset it before launching")
    ambient_host = base.get("DOCKER_HOST")
    if ambient_host and ambient_host != runtime.host:
        raise IsolationError(
            f"ambient DOCKER_HOST {ambient_host!r} conflicts with the configured host {runtime.host!r}"
        )
    trusted_path = base.get("PATH", "")
    if not trusted_path:
        raise IsolationError("Docker client PATH is required")
    env = {"PATH": trusted_path}
    if config_dir is not None:
        if not config_dir.is_absolute():
            raise IsolationError(f"Docker config directory must be absolute: {config_dir}")
        env["DOCKER_CONFIG"] = str(config_dir)
    return env


def assert_safe_argv(argv: list[str]) -> None:
    """Reject an argument vector that could widen the evaluator's trust boundary."""
    if len(argv) < 2 or argv[-2] != "--":
        raise IsolationError("unsafe argv: the prompt must follow the '--' end-of-options marker")
    for token in argv:
        if token in UNSAFE_ARGV_TOKENS or token.startswith(UNSAFE_ARGV_PREFIXES):
            raise IsolationError(f"unsafe argv: forbidden Docker option {token!r}")
    for index, token in enumerate(argv):
        if token == "--network" and index + 1 < len(argv) and argv[index + 1] in BUILTIN_NETWORKS:
            raise IsolationError(f"unsafe argv: builtin or host network {argv[index + 1]!r}")
    for token in REQUIRED_SAFETY_TOKENS:
        if token not in argv:
            raise IsolationError(f"unsafe argv: missing required hardening option {token!r}")


def build_evaluator_argv(config: IsolationConfig, prompt: str) -> list[str]:
    """Return the full hardened Docker client vector, ``--host`` and all."""
    args = build_evaluator_args(config, prompt)
    return [str(config.runtime.executable), "--host", config.runtime.host, *args]


def build_evaluator_args(config: IsolationConfig, prompt: str, *, subcommand: str = "run") -> list[str]:
    """Return the hardened Docker subcommand and its arguments for one turn."""
    if subcommand not in {"run", "create"}:
        raise IsolationError(f"unsupported Docker subcommand for the evaluator: {subcommand!r}")
    _validate_prompt(prompt)
    config = config.validated()
    argv = [
        subcommand,
        "--pull=never",
        "--name",
        config.name,
        "--network",
        config.network,
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
        "--pids-limit",
        str(config.resources.pids),
        "--memory",
        config.resources.memory,
        "--cpus",
        f"{config.resources.cpus:g}",
        "--user",
        config.user,
        "--workdir",
        config.workdir,
        "--tmpfs",
        config.tmpfs.render(),
    ]
    for mount in sorted(config.mounts, key=lambda mount: mount.destination):
        argv.extend(["--mount", mount.render()])
    for key in sorted(config.env):
        argv.extend(["--env", f"{key}={config.env[key]}"])
    argv.extend(["--env", f"{AUDIT_KEY_ENV}={config.audit_key}"])
    for key in sorted(config.labels):
        argv.extend(["--label", f"{key}={config.labels[key]}"])
    argv.extend(
        [
            config.image.reference(),
            "python",
            "-I",
            AUDIT_WRAPPER_PATH,
            "--",
            "opencode",
            "run",
            "--format",
            "json",
            "--standalone",
            "-m",
            config.model.reference(),
        ]
    )
    if config.session:
        argv.extend(["-s", config.session])
    argv.extend(["--", prompt])
    assert_safe_argv(argv)
    return argv
