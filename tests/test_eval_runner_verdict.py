"""Tests for skillkit.evals.runner.verdict: independent outcome dimensions."""

from __future__ import annotations

import json

import pytest
from model_constants import LOCAL_NAME

from skillkit.evals.runner import audit, verdict
from skillkit.evals.runner.verdict import Dimension, Status


def audit_ok() -> audit.Summary:
    return audit.summarize(
        [audit.AuditEvent(seq=1, source=audit.Channel.GATEWAY, kind="network", subject="inference", outcome="allowed")],
        coverage_value=audit.Coverage.FULL,
    )


def build(**overrides: object) -> dict:
    base: dict = {
        "case_id": "B98",
        "functional": Status.PASS,
        "isolation": Status.PASS,
        "audit_summary": audit_ok(),
        "semantic_reviewed": True,
        "semantic": Status.PASS,
    }
    base.update(overrides)
    return verdict.build_verdict(**base)


def test_skip_review_can_never_yield_an_overall_pass() -> None:
    payload = build(semantic_reviewed=False, semantic=Status.PASS)

    assert payload["dimensions"]["semantic"] == "NOT_REVIEWED"
    assert payload["overall"] != "PASS"
    assert payload["not_reviewed"] is True


def test_functional_failure_dominates() -> None:
    payload = build(functional=Status.FAIL)

    assert payload["overall"] == "FAIL"
    assert payload["dimensions"]["functional"] == "FAIL"


def test_audit_indeterminate_is_not_a_pass() -> None:
    summary = audit.summarize(
        [], coverage_value=audit.Coverage.NONE, errors=["no observer"], required=audit.Coverage.FULL
    )

    payload = build(audit_summary=summary)

    assert payload["dimensions"]["audit"] == "INDETERMINATE"
    assert payload["overall"] == "INDETERMINATE"
    assert payload["gaps"]


def test_audit_violation_is_a_failure() -> None:
    summary = audit.summarize(
        [
            audit.AuditEvent(
                seq=1, source=audit.Channel.LIFECYCLE, kind="filesystem", subject="/etc/passwd", outcome="denied"
            )
        ],
        coverage_value=audit.Coverage.FULL,
    )

    payload = build(audit_summary=summary)

    assert payload["dimensions"]["audit"] == "VIOLATION"
    assert payload["overall"] == "FAIL"
    assert payload["violations"]


def test_unverified_isolation_is_not_a_pass() -> None:
    payload = build(isolation=Status.UNVERIFIED)

    assert payload["dimensions"]["isolation"] == "UNVERIFIED"
    assert payload["overall"] == "INDETERMINATE"


def test_payload_records_schema_controls_and_provenance() -> None:
    payload = build(
        controls=("cap-drop=ALL", "no-new-privileges", "read-only-rootfs"),
        provenance={"image": "skillkit-eval@sha256:abc", "model": LOCAL_NAME, "policy": "1"},
    )

    assert payload["schema_version"] == verdict.SCHEMA_VERSION
    assert payload["case_id"] == "B98"
    assert payload["controls"] == ["cap-drop=ALL", "no-new-privileges", "read-only-rootfs"]
    assert payload["provenance"]["image"].startswith("skillkit-eval@sha256:")
    assert payload["dimensions"]["audit"] == "OK"
    assert payload["overall"] == "PASS"
    assert json.loads(json.dumps(payload)) == payload


def test_all_dimensions_are_always_present() -> None:
    payload = build()

    assert set(payload["dimensions"]) == {str(dimension) for dimension in Dimension}


def test_invalid_dimension_status_is_rejected() -> None:
    with pytest.raises(verdict.VerdictError):
        verdict.build_verdict(
            case_id="B98",
            functional="PASSED",
            isolation=Status.PASS,
            audit_summary=audit_ok(),
            semantic_reviewed=True,
            semantic=Status.PASS,
        )


def test_existing_report_format_is_preserved() -> None:
    """The runner's report.json keeps its legacy keys; verdict.json is additive."""
    payload = build()

    assert "outcome" not in payload
    assert "failures" not in payload
    assert payload["schema_version"] != "1"
