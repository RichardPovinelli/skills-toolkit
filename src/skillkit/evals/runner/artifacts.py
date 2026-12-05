"""Bounded, non-following artifact collection for run evidence (Inc 3c).

The evaluator can write anything into its workspace, so collection treats every
entry as hostile: it opens regular files with ``O_NOFOLLOW``, skips symlinks and
special files instead of reading them, and stops at hard byte and count caps
rather than streaming an unbounded tree into trusted evidence.

Collection runs only after the container is removed (or the host process has
exited), so no evaluator writer is still mutating the tree.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ArtifactLimits:
    """Hard caps that keep collection bounded regardless of evaluator behavior."""

    max_files: int = 2000
    max_file_bytes: int = 8 * 1024**2
    max_total_bytes: int = 64 * 1024**2


# The manifest is controller-written; a workspace file of the same name is skipped.
MANIFEST_NAME = "manifest.json"


@dataclass(frozen=True)
class ArtifactEntry:
    """One collected regular file."""

    path: str
    size: int
    mode: str
    sha256: str


@dataclass(frozen=True)
class ArtifactReport:
    """What collection copied, what it refused, and whether it hit a cap."""

    entries: tuple[ArtifactEntry, ...]
    skipped: tuple[str, ...]
    truncated: bool
    total_bytes: int

    def to_json(self) -> dict[str, object]:
        return {
            "entries": [
                {"path": entry.path, "size": entry.size, "mode": entry.mode, "sha256": entry.sha256}
                for entry in self.entries
            ],
            "skipped": list(self.skipped),
            "truncated": self.truncated,
            "total_bytes": self.total_bytes,
        }


def _copy_regular(source: Path, destination: Path, limit: int) -> str | None:
    """Copy one regular file without following symlinks; return its digest.

    The size is checked before any destination file is created, and a file that
    grows past the limit deletes its partial copy rather than leaving it behind.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        descriptor = os.open(source, flags)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        destination.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        written = 0
        with destination.open("wb") as writer:
            while chunk := reader.read(1024 * 1024):
                written += len(chunk)
                if written > limit:
                    writer.close()
                    destination.unlink(missing_ok=True)
                    return None
                digest.update(chunk)
                writer.write(chunk)
    return digest.hexdigest()


def collect(
    root: Path,
    destination: Path,
    limits: ArtifactLimits | None = None,
) -> ArtifactReport:
    """Copy the workspace's regular files into evidence under hard caps."""
    caps = limits or ArtifactLimits()
    entries: list[ArtifactEntry] = []
    skipped: list[str] = []
    truncated = False
    total = 0
    destination.mkdir(parents=True, exist_ok=True)
    for dir_path, dir_names, file_names in os.walk(root, followlinks=False):
        base = Path(dir_path)
        keep: list[str] = []
        for name in dir_names:
            entry = base / name
            relative = entry.relative_to(root).as_posix()
            if entry.is_symlink():
                skipped.append(relative)
                continue
            keep.append(name)
        dir_names[:] = keep
        for name in file_names:
            entry = base / name
            relative = entry.relative_to(root).as_posix()
            if relative == MANIFEST_NAME:
                # The agent could otherwise forge or shadow the manifest.
                skipped.append(relative)
                continue
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                skipped.append(relative)
                continue
            if len(entries) >= caps.max_files or total + info.st_size > caps.max_total_bytes:
                truncated = True
                continue
            digest = _copy_regular(entry, destination / relative, caps.max_file_bytes)
            if digest is None:
                skipped.append(relative)
                continue
            total += info.st_size
            entries.append(
                ArtifactEntry(
                    path=relative,
                    size=info.st_size,
                    mode=oct(stat.S_IMODE(info.st_mode)),
                    sha256=digest,
                )
            )
    report = ArtifactReport(
        entries=tuple(entries),
        skipped=tuple(skipped),
        truncated=truncated,
        total_bytes=total,
    )
    (destination / MANIFEST_NAME).write_text(
        json.dumps(report.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return report
