"""Tests for the container-local signed syscall audit channel."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sys
from pathlib import Path

from skillkit.evals.runner import audit, audit_wrapper
from skillkit.evals.runner.audit import Channel, Coverage

KEY = "c" * 64
WRAPPER = Path(audit_wrapper.__file__)


def signed(key: str, record: dict[str, object]) -> str:
    payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
    signature = hmac.new(key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"SKILLKIT_AUDIT {signature} {payload}"


def run_wrapper(child_code: str, *, key: str = KEY) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}
    if key:
        env[audit_wrapper.AUDIT_KEY_ENV] = key
    return subprocess.run(
        [sys.executable, "-I", str(WRAPPER), "--", sys.executable, "-c", child_code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_signed_syscall_log_verifies_events_and_collection_completion(tmp_path: Path) -> None:
    path = tmp_path / "stderr.log"
    path.write_text(
        "\n".join(
            [
                signed(KEY, {"seq": 1, "event": "audit_start", "arch": "x86_64"}),
                signed(
                    KEY,
                    {
                        "seq": 2,
                        "event": "syscall",
                        "kind": "filesystem",
                        "subject": "/proc/1/environ",
                        "outcome": "denied",
                    },
                ),
                signed(KEY, {"seq": 3, "event": "audit_end", "child_exit": 0, "truncated": False}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events, problems, collected = audit.events_from_syscall_log(path, KEY)

    assert collected is True
    assert problems == []
    assert len(events) == 1
    assert events[0].source is Channel.SYSCALL
    assert events[0].subject == "/proc/1/environ"
    assert events[0].outcome == "denied"


def test_forged_syscall_lines_are_ignored_and_reported(tmp_path: Path) -> None:
    path = tmp_path / "stderr.log"
    path.write_text(
        "\n".join(
            [
                signed(KEY, {"seq": 1, "event": "audit_start"}),
                signed(
                    KEY,
                    {
                        "seq": 2,
                        "event": "syscall",
                        "kind": "filesystem",
                        "subject": "/workspace/real",
                        "outcome": "allowed",
                    },
                ),
                'SKILLKIT_AUDIT {"seq": 3, "event": "syscall", "subject": "/forged", "outcome": "allowed"}',
                "SKILLKIT_AUDIT "
                + "0" * 64
                + ' {"seq": 4, "event": "syscall", "subject": "/forged2", "outcome": "allowed"}',
                signed(KEY, {"seq": 5, "event": "audit_end", "child_exit": 0, "truncated": False}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events, problems, collected = audit.events_from_syscall_log(path, KEY)

    assert collected is True
    assert [event.subject for event in events] == ["/workspace/real"]
    assert any("signature" in problem for problem in problems)
    assert any("malformed" in problem for problem in problems)


def test_missing_end_marker_does_not_count_as_collected(tmp_path: Path) -> None:
    path = tmp_path / "stderr.log"
    path.write_text(signed(KEY, {"seq": 1, "event": "audit_start"}) + "\n", encoding="utf-8")

    _, problems, collected = audit.events_from_syscall_log(path, KEY)

    assert collected is False
    assert any("incomplete" in problem for problem in problems)


def test_multichannel_sequences_do_not_create_false_gaps() -> None:
    events = [
        audit.AuditEvent(seq=1, source=Channel.GATEWAY, kind="network", subject="inference:8080", outcome="allowed"),
        audit.AuditEvent(seq=1, source=Channel.LIFECYCLE, kind="lifecycle", subject="start", outcome="allowed"),
        audit.AuditEvent(seq=2, source=Channel.LIFECYCLE, kind="lifecycle", subject="remove", outcome="allowed"),
        audit.AuditEvent(seq=1, source=Channel.SYSCALL, kind="filesystem", subject="/workspace/x", outcome="allowed"),
    ]

    summary = audit.summarize(
        events,
        coverage_value=audit.coverage({Channel.GATEWAY: True, Channel.LIFECYCLE: True, Channel.SYSCALL: True}),
    )

    assert summary.status == audit.Status.OK
    assert summary.coverage is Coverage.FULL
    assert summary.gaps == ()


def test_wrapper_records_denied_sensitive_open_and_protects_its_environment(tmp_path: Path) -> None:
    child = (
        "import os, sys\n"
        "try:\n"
        "    os.open(f'/proc/{os.getppid()}/environ', os.O_RDONLY)\n"
        "except OSError:\n"
        "    print('blocked', flush=True)\n"
        "    sys.exit(0)\n"
        "print('exposed', flush=True)\n"
        "sys.exit(9)\n"
    )

    completed = run_wrapper(child)
    log = tmp_path / "stderr.log"
    log.write_text(completed.stderr, encoding="utf-8")

    assert completed.returncode == 0
    assert "blocked" in completed.stdout
    events, problems, collected = audit.events_from_syscall_log(log, KEY)
    assert collected is True
    assert problems == []
    assert any(event.outcome == "denied" and event.subject.endswith("/environ") for event in events)


def test_wrapper_preserves_child_exit_code_and_end_marker(tmp_path: Path) -> None:
    completed = run_wrapper("import sys; print('hello'); sys.exit(7)")
    log = tmp_path / "stderr.log"
    log.write_text(completed.stderr, encoding="utf-8")

    assert completed.returncode == 7
    assert "hello" in completed.stdout
    _, problems, collected = audit.events_from_syscall_log(log, KEY)
    assert collected is True
    assert problems == []
    assert any(
        json.loads(line.split(" ", 2)[2])["event"] == "audit_end"
        for line in completed.stderr.splitlines()
        if line.startswith("SKILLKIT_AUDIT ")
    )


def test_wrapper_does_not_flag_ordinary_read_only_mount_reads(tmp_path: Path) -> None:
    child = (
        "from pathlib import Path\n"
        "try:\n"
        "    Path('/home/evaluator/.config/opencode/opencode.json').read_text(errors='replace')\n"
        "except OSError:\n"
        "    pass\n"
        "print('ok', flush=True)\n"
    )

    completed = run_wrapper(child)
    log = tmp_path / "stderr.log"
    log.write_text(completed.stderr, encoding="utf-8")
    events, problems, collected = audit.events_from_syscall_log(log, KEY)

    assert completed.returncode == 0
    assert collected is True
    assert problems == []
    assert not any(".config/opencode" in event.subject for event in events)


def test_wrapper_rejects_missing_audit_key() -> None:
    completed = run_wrapper("print('should not run')", key="")

    assert completed.returncode == audit_wrapper.UNSUPPORTED_ARCH_EXIT
    assert "audit key" in completed.stderr
    assert "SKILLKIT_AUDIT " not in completed.stderr
