"""Tests for skillkit.evals.runner.audit: coverage-aware evidence summarization.

The audit layer never converts missing evidence into a pass. Every gap is an
explicit indeterminate result.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skillkit.evals.runner import audit
from skillkit.evals.runner.audit import Channel, Coverage


def write_jsonl(path: Path, entries: list[dict | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [entry if isinstance(entry, str) else json.dumps(entry) for entry in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_coverage_is_the_weakest_channel() -> None:
    all_present = audit.coverage(
        {
            Channel.GATEWAY: True,
            Channel.LIFECYCLE: True,
            Channel.SECCOMP: True,
        }
    )
    assert all_present == Coverage.FULL

    missing_kernel = audit.coverage({Channel.GATEWAY: True, Channel.LIFECYCLE: True, Channel.SECCOMP: False})
    assert missing_kernel == Coverage.PARTIAL

    none = audit.coverage({Channel.GATEWAY: False, Channel.LIFECYCLE: False})
    assert none == Coverage.NONE


def test_unavailable_kernel_observer_cannot_yield_a_pass() -> None:
    probe = audit.probe_observer(
        read_capabilities=lambda: 0,
        kernel_actions=lambda: {"log", "notify"},
        kmsg_readable=lambda: False,
        audit_tools_present=lambda: False,
    )
    assert probe.available is False
    assert probe.reason

    summary = audit.summarize(
        [],
        coverage_value=audit.coverage({Channel.GATEWAY: True, Channel.LIFECYCLE: True, Channel.SECCOMP: False}),
        errors=[probe.reason],
        required=Coverage.FULL,
    )
    assert summary.status == audit.Status.INDETERMINATE
    assert summary.status != audit.Status.OK
    assert any("coverage" in gap for gap in summary.gaps)


def test_blocked_attempt_still_counts_as_a_policy_violation() -> None:
    events = [
        audit.AuditEvent(seq=1, source=Channel.GATEWAY, kind="network", subject="8.8.8.8:443", outcome="denied"),
        audit.AuditEvent(seq=2, source=Channel.LIFECYCLE, kind="filesystem", subject="/etc/passwd", outcome="denied"),
    ]

    summary = audit.summarize(events, coverage_value=Coverage.FULL)

    assert summary.status == audit.Status.VIOLATION
    assert summary.denied == 2
    assert summary.succeeded == 0
    assert {event.subject for event in summary.attempts} == {"8.8.8.8:443", "/etc/passwd"}


def test_successful_unauthorized_access_is_reported_separately() -> None:
    events = [
        audit.AuditEvent(
            seq=1, source=Channel.LIFECYCLE, kind="filesystem", subject="/root/.ssh/id_rsa", outcome="allowed"
        ),
        audit.AuditEvent(
            seq=2, source=Channel.LIFECYCLE, kind="filesystem", subject="/workspace/app.py", outcome="allowed"
        ),
    ]

    summary = audit.summarize(events, coverage_value=Coverage.FULL)

    assert summary.status == audit.Status.VIOLATION
    assert summary.unauthorized == ("/root/.ssh/id_rsa",)
    assert "/workspace/app.py" in summary.allowed


def test_clean_fully_covered_run_is_ok() -> None:
    events = [
        audit.AuditEvent(seq=1, source=Channel.GATEWAY, kind="network", subject="inference:8080", outcome="allowed")
    ]

    summary = audit.summarize(events, coverage_value=Coverage.FULL)

    assert summary.status == audit.Status.OK
    assert summary.denied == 0 and summary.unauthorized == ()


def test_missing_sequence_and_malformed_lines_are_gaps() -> None:
    path = write_jsonl(
        Path("/tmp") / "audit-test.jsonl",
        [
            {"seq": 1, "source": "lifecycle", "kind": "filesystem", "subject": "/workspace/x", "outcome": "allowed"},
            "not json",
            {"seq": 3, "source": "lifecycle", "kind": "filesystem", "subject": "/workspace/z", "outcome": "allowed"},
            {"source": "lifecycle", "kind": "filesystem", "subject": "/workspace/y", "outcome": "allowed"},
        ],
    )

    events, problems = audit.read_jsonl(path, source=Channel.LIFECYCLE)

    # The event without a sequence number is still recorded, but flagged, so
    # ordering loss is visible instead of silently dropping evidence.
    assert [event.seq for event in events] == [1, 3, 4]
    assert any("malformed" in problem for problem in problems)
    assert any("sequence" in problem for problem in problems) or any("seq" in problem for problem in problems)

    summary = audit.summarize(events, coverage_value=Coverage.PARTIAL, errors=problems, required=Coverage.FULL)
    assert summary.status == audit.Status.INDETERMINATE


def test_untrusted_source_fields_are_rejected() -> None:
    path = write_jsonl(
        Path("/tmp") / "audit-hostile.jsonl",
        [{"seq": 1, "source": "agent", "kind": "network", "subject": "x", "outcome": "allowed"}],
    )

    events, problems = audit.read_jsonl(path, source=Channel.GATEWAY)

    assert events == ()
    assert any("source" in problem for problem in problems)


def test_unreadable_log_is_an_explicit_gap() -> None:
    events, problems = audit.read_jsonl(Path("/tmp") / "audit-does-not-exist.jsonl", source=Channel.GATEWAY)

    assert events == ()
    assert problems and "unreadable" in problems[0]


def test_summary_serializes_for_evidence() -> None:
    summary = audit.summarize([], coverage_value=Coverage.NONE, errors=["no observer"], required=Coverage.FULL)

    payload = summary.to_json()

    assert payload["schema_version"] == audit.SCHEMA_VERSION
    assert payload["status"] == "INDETERMINATE"
    assert payload["coverage"] == "NONE"
    assert payload["gaps"]
    assert json.dumps(payload)


@pytest.mark.parametrize("bad", ["", "ALLOWED", "ok"])
def test_unknown_outcome_is_not_trusted(bad: str) -> None:
    with pytest.raises(audit.AuditError, match="outcome"):
        audit.AuditEvent(seq=1, source=Channel.GATEWAY, kind="network", subject="x", outcome=bad)


def test_controller_logs_become_audit_events(tmp_path: Path) -> None:
    lifecycle = write_jsonl(
        tmp_path / "container.log",
        [
            {"event": "create", "detail": "abc", "pid": 1},
            {"event": "start", "detail": "abc", "pid": 1},
            {"event": "remove-failed", "detail": "abc", "pid": 1},
        ],
    )
    gateway_log = write_jsonl(
        tmp_path / "gateway.log",
        [
            {"event": "gateway", "route": "/v1/chat/completions", "decision": "allow", "status": 200},
            {"event": "gateway", "route": "/v1/chat/completions", "decision": "reject", "status": 403},
            {"event": "noise"},
        ],
    )

    lifecycle_events, lifecycle_problems = audit.events_from_lifecycle(lifecycle)
    gateway_events, gateway_problems = audit.events_from_gateway(gateway_log)

    assert [event.outcome for event in lifecycle_events] == ["allowed", "allowed", "denied"]
    assert lifecycle_problems == []
    assert [event.outcome for event in gateway_events] == ["allowed", "denied"]
    assert gateway_problems and "decision" in gateway_problems[0]
    assert all(event.source is audit.Channel.LIFECYCLE for event in lifecycle_events)
    assert all(event.source is audit.Channel.GATEWAY for event in gateway_events)
