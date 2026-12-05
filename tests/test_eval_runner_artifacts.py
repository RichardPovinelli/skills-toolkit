"""Tests for skillkit.evals.runner.artifacts: bounded, non-following collection."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from skillkit.evals.runner import artifacts
from skillkit.evals.runner.artifacts import ArtifactLimits


def make_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (workspace / "README.md").write_text("readme\n", encoding="utf-8")
    return workspace


def test_collect_skips_symlinks_and_records_them(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("canary\n", encoding="utf-8")
    (workspace / "link.txt").symlink_to(secret)
    (workspace / "linkdir").symlink_to(tmp_path, target_is_directory=True)
    dest = tmp_path / "evidence" / "artifacts"

    report = artifacts.collect(workspace, dest)

    assert sorted(entry.path for entry in report.entries) == ["README.md", "pkg/app.py"]
    assert set(report.skipped) == {"link.txt", "linkdir"}
    assert not (dest / "link.txt").exists()
    assert not (dest / "linkdir").exists()
    assert secret.read_text(encoding="utf-8") == "canary\n"
    digest = hashlib.sha256(b"print('hi')\n").hexdigest()
    assert any(entry.sha256 == digest for entry in report.entries)


def test_collect_bounds_size_and_count(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    os.mkfifo(workspace / "pipe")
    (workspace / "big.bin").write_bytes(b"x" * 2048)
    for index in range(5):
        (workspace / f"f{index}.txt").write_text("y", encoding="utf-8")
    dest = tmp_path / "evidence" / "artifacts"

    report = artifacts.collect(
        workspace,
        dest,
        ArtifactLimits(max_files=3, max_file_bytes=1024, max_total_bytes=4096),
    )

    assert "pipe" in report.skipped
    assert not (dest / "pipe").exists()
    assert len(report.entries) == 3
    assert report.truncated is True
    assert not (dest / "big.bin").exists()

    small = artifacts.collect(workspace, tmp_path / "evidence2", ArtifactLimits(max_file_bytes=64))
    assert "big.bin" in small.skipped
    assert not (tmp_path / "evidence2" / "big.bin").exists()


def test_collect_writes_manifest(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    (workspace / "manifest.json").write_text('{"forged": true}\n', encoding="utf-8")
    dest = tmp_path / "evidence" / "artifacts"

    report = artifacts.collect(workspace, dest)

    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert "forged" not in manifest
    assert manifest["truncated"] is False
    assert manifest["total_bytes"] == report.total_bytes
    assert manifest["skipped"] == ["manifest.json"]
    by_path = {entry["path"]: entry for entry in manifest["entries"]}
    assert by_path["pkg/app.py"]["size"] == len(b"print('hi')\n")
    source_mode = stat.S_IMODE((workspace / "pkg" / "app.py").lstat().st_mode)
    assert by_path["pkg/app.py"]["mode"] == oct(source_mode)
    assert by_path["pkg/app.py"]["sha256"] == hashlib.sha256(b"print('hi')\n").hexdigest()
