"""Tests for skillkit.evals.runner.sandbox: evaluator-owned synthetic trees."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from skillkit.evals.runner import sandbox
from skillkit.evals.runner.sandbox import SandboxError

UID = 10001
GID = 10001


class FakeChown:
    """Record ownership changes instead of performing them."""

    def __init__(self) -> None:
        self.calls: list[tuple[Path, int, int]] = []

    def __call__(self, path: Path, uid: int, gid: int) -> None:
        self.calls.append((path, uid, gid))


def make_tree(tmp_path: Path) -> Path:
    root = tmp_path / "agent"
    (root / "workspace" / "input").mkdir(parents=True)
    (root / "workspace" / "input" / "sample.txt").write_text("data\n", encoding="utf-8")
    (root / "home").mkdir()
    return root


def test_chown_tree_follows_no_symlinks(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me\n", encoding="utf-8")
    link_dir = root / "workspace" / "escape"
    link_dir.symlink_to(outside.parent, target_is_directory=True)
    link_file = root / "home" / "link.txt"
    link_file.symlink_to(outside)
    chown = FakeChown()

    sandbox.chown_tree(root, UID, GID, chown=chown)

    owned = {path for path, _, _ in chown.calls}
    assert root in owned
    assert root / "workspace" / "input" / "sample.txt" in owned
    assert link_dir not in owned
    assert link_file not in owned
    assert outside not in owned
    assert all(uid == UID and gid == GID for _, uid, gid in chown.calls)
    assert outside.read_text(encoding="utf-8") == "keep me\n"


def test_chown_tree_refuses_special_files(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    os.mkfifo(root / "workspace" / "pipe")

    with pytest.raises(SandboxError, match="special file"):
        sandbox.chown_tree(root, UID, GID, chown=FakeChown())

    with pytest.raises(SandboxError, match="does not exist"):
        sandbox.chown_tree(tmp_path / "missing", UID, GID, chown=FakeChown())


def test_prepare_mounts_creates_and_returns_mounts(tmp_path: Path) -> None:
    run_root = tmp_path / "agent" / "R1"
    run_root.mkdir(parents=True)
    chown = FakeChown()

    mounts = sandbox.prepare_mounts(run_root, chown=chown)

    assert [mount.destination for mount in mounts] == [
        "/workspace",
        "/home/evaluator",
        "/workspace/.opencode/skills",
        "/home/evaluator/.config/opencode",
    ]
    assert [mount.read_only for mount in mounts] == [False, False, True, True]
    for mount in mounts:
        assert mount.source.is_dir()
    assert mounts[0].source == run_root / "workspace"
    assert (run_root / "tmp").is_dir()

    with pytest.raises(SandboxError, match="run root"):
        sandbox.prepare_mounts(tmp_path / "missing", chown=chown)


def test_prepare_mounts_does_not_add_unrequested_workspace_content(tmp_path: Path) -> None:
    run_root = tmp_path / "agent"
    skills = run_root / "workspace" / ".opencode" / "skills"
    skills.mkdir(parents=True)

    sandbox.prepare_mounts(run_root, chown=FakeChown())

    assert sorted(path.name for path in (run_root / "workspace").iterdir()) == [".opencode"]


CONFIG = '{"provider":{"llama-router":{"models":{"m":{}}}}}\n'


def config_owner(chown: FakeChown, config_dir: Path) -> bool:
    return any(path == config_dir or path.is_relative_to(config_dir) for path, _, _ in chown.calls)


def test_prepare_mounts_injects_trusted_config(tmp_path: Path) -> None:
    run_root = tmp_path / "agent" / "R1"
    run_root.mkdir(parents=True)
    chown = FakeChown()

    sandbox.prepare_mounts(run_root, config_content=CONFIG, chown=chown)

    config_dir = run_root / "home" / ".config" / "opencode"
    written = config_dir / "opencode.jsonc"
    assert written.read_text(encoding="utf-8") == CONFIG
    assert not config_owner(chown, config_dir)

    with pytest.raises(SandboxError, match="already provisioned"):
        sandbox.prepare_mounts(run_root, config_content=CONFIG + "x", chown=chown)

    other = tmp_path / "agent" / "R2"
    other.mkdir(parents=True)
    target = other / "home" / ".config" / "opencode"
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    target.mkdir(parents=True)
    (target / "opencode.jsonc").symlink_to(outside)
    with pytest.raises(SandboxError, match="symlink"):
        sandbox.prepare_mounts(other, config_content=CONFIG, chown=chown)


def prepared(tmp_path: Path) -> tuple[Path, tuple]:
    run_root = tmp_path / "agent" / "R1"
    run_root.mkdir(parents=True)
    return run_root, sandbox.prepare_mounts(run_root, chown=FakeChown())


def test_evidence_must_not_overlap_mounts(tmp_path: Path) -> None:
    run_root, mounts = prepared(tmp_path)
    evidence = tmp_path / "evidence" / "R1"
    evidence.mkdir(parents=True)

    sandbox.assert_evidence_disjoint(evidence, mounts)

    with pytest.raises(SandboxError, match="evidence"):
        sandbox.assert_evidence_disjoint(run_root / "workspace" / "evidence", mounts)
    with pytest.raises(SandboxError, match="evidence"):
        sandbox.assert_evidence_disjoint(run_root / "workspace", mounts)
    with pytest.raises(SandboxError, match="evidence"):
        sandbox.assert_evidence_disjoint(run_root, mounts)


def test_read_only_mount_must_not_contain_writable_mount(tmp_path: Path) -> None:
    run_root, mounts = prepared(tmp_path)
    workspace = run_root / "workspace"
    home = run_root / "home"

    sandbox.validate_topology(mounts)

    hostile = (
        sandbox.BindMount(run_root, "/workspace", read_only=True),
        sandbox.BindMount(workspace, "/home/evaluator"),
        sandbox.BindMount(run_root / "workspace" / ".opencode" / "skills", "/workspace/.opencode/skills", True),
        sandbox.BindMount(home / ".config" / "opencode", "/home/evaluator/.config/opencode", True),
    )
    with pytest.raises(SandboxError, match="read-only"):
        sandbox.validate_topology(hostile)


def test_nested_mount_source_must_exist_inside_parent(tmp_path: Path) -> None:
    run_root, mounts = prepared(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    sandbox.validate_topology(mounts)

    escaped = tuple(
        sandbox.BindMount(outside, mount.destination, mount.read_only)
        if mount.destination == "/workspace/.opencode/skills"
        else mount
        for mount in mounts
    )
    with pytest.raises(SandboxError, match="nested"):
        sandbox.validate_topology(escaped)

    missing = tuple(
        sandbox.BindMount(run_root / "workspace" / ".opencode" / "absent", mount.destination, mount.read_only)
        if mount.destination == "/workspace/.opencode/skills"
        else mount
        for mount in mounts
    )
    with pytest.raises(SandboxError, match="nested"):
        sandbox.validate_topology(missing)


def test_translate_paths(tmp_path: Path) -> None:
    run_root, mounts = prepared(tmp_path)
    workspace = run_root / "workspace"
    home = run_root / "home"

    assert sandbox.to_container(workspace / "pkg" / "app.py", mounts) == "/workspace/pkg/app.py"
    assert sandbox.to_container(home / ".config" / "x", mounts) == "/home/evaluator/.config/x"
    assert sandbox.to_host("/workspace/pkg/app.py", mounts) == workspace / "pkg" / "app.py"
    assert sandbox.to_host("/home/evaluator/notes.md", mounts) == home / "notes.md"
    assert sandbox.to_host("/workspace", mounts) == workspace

    for hostile in ("/etc/passwd", "/workspace/../../etc/passwd", "relative/path", ""):
        with pytest.raises(SandboxError, match="path"):
            sandbox.to_host(hostile, mounts)
    with pytest.raises(SandboxError, match="path"):
        sandbox.to_container(tmp_path / "outside.txt", mounts)
