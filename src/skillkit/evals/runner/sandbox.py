"""Evaluator-owned synthetic trees, mount preparation, and path translation (Inc 3c).

The controller, not the evaluator, prepares everything the container mounts. All
traversal here is lstat-based: symlinks are never followed and special files are
refused, so a hostile entry cannot redirect a ownership change or a mount source
outside the disposable sandbox.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from skillkit.evals.runner.isolation import BindMount

# The evaluator image's own non-root account; the disposable tree is handed to it.
EVALUATOR_UID = 10001
EVALUATOR_GID = 10001


class SandboxError(RuntimeError):
    """Raised when a synthetic tree or mount layout is unsafe to use."""


@dataclass(frozen=True)
class SandboxMounts:
    """The disposable mount sources for one run, before ownership is applied."""

    workspace: Path
    home: Path
    tmp: Path
    config: Path
    skills: Path

    def mounts(self) -> tuple[BindMount, ...]:
        """The four container bind mounts, in destination order."""
        return (
            BindMount(self.workspace, "/workspace"),
            BindMount(self.home, "/home/evaluator"),
            BindMount(self.skills, "/workspace/.opencode/skills", read_only=True),
            BindMount(self.config, "/home/evaluator/.config/opencode", read_only=True),
        )


def _mkdir_inside(root: Path, relative: str) -> Path:
    """Create ``root/relative``, refusing symlinked components below ``root``."""
    current = root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise SandboxError(f"mount source path must not be a symlink: {current}")
        if current.exists() and not current.is_dir():
            raise SandboxError(f"mount source path must be a directory: {current}")
        current.mkdir(exist_ok=True)
    return current


def validate_topology(mounts: tuple[BindMount, ...]) -> None:
    """Reject a mount layout where a read-only mount could shadow a writable one.

    A destination nested under another destination (``/workspace/.opencode/skills``
    under ``/workspace``) is only valid when its source exists and sits inside the
    parent's source; otherwise Docker would mount unrelated host content there.
    """
    for mount in mounts:
        if not mount.read_only:
            continue
        for other in mounts:
            if other.read_only or other.destination == mount.destination:
                continue
            source = other.source.resolve()
            protected = mount.source.resolve()
            if source == protected or source.is_relative_to(protected):
                raise SandboxError(
                    f"read-only mount {mount.destination} contains the writable "
                    f"destination {other.destination} ({source})"
                )
    for mount in mounts:
        parent = _parent_destination(mount.destination, mounts)
        if parent is None:
            continue
        source = mount.source
        if not source.is_dir() or source.is_symlink():
            raise SandboxError(f"nested mount source must be an existing directory: {source}")
        parent_source = parent.source.resolve()
        resolved = source.resolve()
        if resolved == parent_source or not resolved.is_relative_to(parent_source):
            raise SandboxError(
                f"nested mount source for {mount.destination} must live inside {parent.destination}: {source}"
            )


def _parent_destination(destination: str, mounts: tuple[BindMount, ...]) -> BindMount | None:
    """The most specific other mount destination that contains ``destination``."""
    best: BindMount | None = None
    for mount in mounts:
        if mount.destination == destination:
            continue
        if destination.startswith(mount.destination.rstrip("/") + "/") and (
            best is None or len(mount.destination) > len(best.destination)
        ):
            best = mount
    return best


def _roots(mounts: tuple[BindMount, ...]) -> list[tuple[Path, str]]:
    """Writable mount sources and destinations, longest source first."""
    pairs = [(mount.source.resolve(), mount.destination) for mount in mounts if not mount.read_only]
    return sorted(pairs, key=lambda pair: len(pair[0].parts), reverse=True)


def to_container(path: Path, mounts: tuple[BindMount, ...]) -> str:
    """Translate a host sandbox path into its container path under a mount."""
    resolved = path.resolve()
    for source, destination in _roots(mounts):
        if resolved == source or resolved.is_relative_to(source):
            relative = resolved.relative_to(source).as_posix()
            return destination if relative == "." else f"{destination}/{relative}"
    raise SandboxError(f"path is outside every writable mount source: {path}")


def to_host(path: str, mounts: tuple[BindMount, ...]) -> Path:
    """Translate a container path into the host sandbox path that backs it."""
    if not path or not path.startswith("/"):
        raise SandboxError(f"container path must be absolute: {path!r}")
    parts = Path(path).parts
    if ".." in parts or "." in parts:
        raise SandboxError(f"container path must not contain relative segments: {path!r}")
    for source, destination in _roots(mounts):
        if path == destination or path.startswith(destination.rstrip("/") + "/"):
            relative = path[len(destination) :].lstrip("/")
            return source / relative
    raise SandboxError(f"container path is outside every writable mount: {path}")


def assert_evidence_disjoint(evidence_dir: Path, mounts: tuple[BindMount, ...]) -> None:
    """Fail closed if evidence could be read or written through a mount.

    Evidence is never mounted into the evaluator, in either direction: a mount
    source inside the evidence tree would hand graded material to the agent, and
    evidence inside a mount source would be agent-writable.
    """
    evidence = evidence_dir.resolve()
    for mount in mounts:
        source = mount.source.resolve()
        if evidence == source or evidence.is_relative_to(source) or source.is_relative_to(evidence):
            raise SandboxError(f"evidence directory overlaps the {mount.destination} mount source: {evidence_dir}")


def write_trusted_config(config_dir: Path, content: str) -> Path:
    """Write the provider config into a controller-owned directory exactly once.

    An existing file means another provisioner already claimed this run, and a
    symlink means something is trying to redirect the write; both fail closed.
    """
    target = config_dir / "opencode.jsonc"
    if target.is_symlink():
        raise SandboxError(f"provider config must not be a symlink: {target}")
    if target.exists():
        raise SandboxError(f"provider config is already provisioned: {target}")
    target.write_text(content, encoding="utf-8")
    return target


def prepare_mounts(
    run_root: Path,
    *,
    config_content: str | None = None,
    uid: int = EVALUATOR_UID,
    gid: int = EVALUATOR_GID,
    chown: Callable[[Path, int, int], None] | None = None,
) -> tuple[BindMount, ...]:
    """Create the disposable mount sources and hand the writable ones to the evaluator.

    The writable workspace and synthetic home go to the evaluator account; the
    read-only skill and provider-config trees stay controller-owned and are
    mounted read-only, so the evaluator cannot rewrite its own harness.
    """
    if not run_root.is_dir() or run_root.is_symlink():
        raise SandboxError(f"run root must be an existing directory: {run_root}")
    workspace = _mkdir_inside(run_root, "workspace")
    home = _mkdir_inside(run_root, "home")
    tmp = _mkdir_inside(run_root, "tmp")
    _mkdir_inside(workspace, ".opencode/skills")
    _mkdir_inside(workspace, "skills")
    config = _mkdir_inside(home, ".config/opencode")
    if config_content is not None:
        write_trusted_config(config, config_content)
    mount_sources = SandboxMounts(
        workspace=workspace,
        home=home,
        tmp=tmp,
        config=config,
        skills=workspace / ".opencode" / "skills",
    )
    chown_tree(workspace, uid, gid, chown=chown)
    chown_tree(home, uid, gid, chown=chown, exclude=(config,))
    chown_tree(tmp, uid, gid, chown=chown)
    return mount_sources.mounts()


def chown_tree(
    root: Path,
    uid: int,
    gid: int,
    *,
    chown: Callable[[Path, int, int], None] | None = None,
    exclude: tuple[Path, ...] = (),
) -> None:
    """Hand the disposable tree to the evaluator without following symlinks.

    The tree is controller-created and disposable, so ownership can move; a
    symlink is skipped rather than followed, and a special file aborts the run.
    ``exclude`` paths stay controller-owned: they are mounted read-only, so the
    evaluator must not own them.
    """
    if not root.exists():
        raise SandboxError(f"synthetic root does not exist: {root}")
    if root.is_symlink():
        raise SandboxError(f"synthetic root must not be a symlink: {root}")
    skip = {path.resolve() for path in exclude}
    apply_chown = chown if chown is not None else os.chown
    if root.resolve() not in skip:
        apply_chown(root, uid, gid)
    for dir_path, dir_names, file_names in os.walk(root, followlinks=False):
        base = Path(dir_path)
        keep: list[str] = []
        for name in dir_names:
            entry = base / name
            if entry.is_symlink() or entry.resolve() in skip:
                continue
            keep.append(name)
        dir_names[:] = keep
        for name in [*keep, *file_names]:
            entry = base / name
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise SandboxError(f"synthetic tree contains a special file: {entry}")
            if entry.resolve() in skip:
                continue
            apply_chown(entry, uid, gid)
