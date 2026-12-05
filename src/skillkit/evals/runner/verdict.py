"""Independent verdict dimensions for one evaluation run (Inc 5).

A single PASS cannot express "the task worked", "the sandbox held", "the audit
evidence is complete", and "a human reviewed the result". Each dimension is
reported separately, the overall value is the weakest one, and a mechanical or
isolation claim never becomes a semantic claim.
"""

from __future__ import annotations

from enum import StrEnum

from skillkit.evals.runner import audit

SCHEMA_VERSION = "2"


class VerdictError(ValueError):
    """Raised when a verdict input is not a known status."""


class Dimension(StrEnum):
    """The independent questions a run answers."""

    FUNCTIONAL = "functional"
    ISOLATION = "isolation"
    AUDIT = "audit"
    SEMANTIC = "semantic"


class Status(StrEnum):
    """A dimension's status; ``PASS`` always means verified."""

    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"
    UNVERIFIED = "UNVERIFIED"
    INDETERMINATE = "INDETERMINATE"
    NOT_REVIEWED = "NOT_REVIEWED"


_RANK = {
    Status.PASS: 0,
    Status.NOT_REVIEWED: 1,
    Status.UNVERIFIED: 1,
    Status.INDETERMINATE: 2,
    Status.ERROR: 3,
    Status.FAIL: 4,
}
_OVERALL = {
    Status.PASS: "PASS",
    Status.NOT_REVIEWED: "AWAITING_REVIEW",
    Status.UNVERIFIED: "INDETERMINATE",
    Status.INDETERMINATE: "INDETERMINATE",
    Status.ERROR: "ERROR",
    Status.FAIL: "FAIL",
}


def _coerce(value: object, dimension: str) -> Status:
    try:
        return value if isinstance(value, Status) else Status(str(value))
    except ValueError as err:
        raise VerdictError(f"{dimension} has an unknown status: {value!r}") from err


def build_verdict(
    *,
    case_id: str,
    functional: Status | str,
    isolation: Status | str,
    audit_summary: audit.Summary,
    semantic_reviewed: bool,
    semantic: Status | str,
    controls: tuple[str, ...] = (),
    provenance: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build the additive verdict payload; the legacy ``report.json`` is unchanged."""
    functional_status = _coerce(functional, "functional")
    isolation_status = _coerce(isolation, "isolation")
    semantic_status = _coerce(semantic, "semantic") if semantic_reviewed else Status.NOT_REVIEWED
    if not semantic_reviewed and semantic_status is not Status.NOT_REVIEWED:
        semantic_status = Status.NOT_REVIEWED

    audit_status = {
        audit.Status.OK: Status.PASS,
        audit.Status.VIOLATION: Status.FAIL,
        audit.Status.INDETERMINATE: Status.INDETERMINATE,
    }[audit_summary.status]
    # Failures outrank indeterminate results, which outrank unverified and
    # awaiting-review results. The overall value is never better than the worst.
    worst = functional_status
    for status in (isolation_status, audit_status, semantic_status):
        if _RANK[status] > _RANK[worst]:
            worst = status

    dimensions = {
        str(Dimension.FUNCTIONAL): str(functional_status),
        str(Dimension.ISOLATION): str(isolation_status),
        str(Dimension.AUDIT): str(audit_summary.status),
        str(Dimension.SEMANTIC): str(semantic_status),
    }
    violations = [event.to_json() for event in audit_summary.attempts]
    violations.extend({"subject": subject, "outcome": "allowed"} for subject in audit_summary.unauthorized)
    gaps = list(audit_summary.gaps)
    if semantic_status is Status.NOT_REVIEWED:
        gaps.append("semantic review was skipped")
    if isolation_status is Status.UNVERIFIED:
        gaps.append("isolation controls were not independently verified")
    return {
        "schema_version": SCHEMA_VERSION,
        "case_id": case_id,
        "overall": _OVERALL[worst],
        "dimensions": dimensions,
        "not_reviewed": semantic_status is Status.NOT_REVIEWED,
        "violations": violations,
        "gaps": gaps,
        "audit": audit_summary.to_json(),
        "controls": list(controls),
        "provenance": dict(provenance or {}),
    }


def summarize_dimensions(payload: dict[str, object]) -> str:
    """One-line rendering for CLI output."""
    dimensions = payload.get("dimensions")
    if not isinstance(dimensions, dict):
        return str(payload.get("overall", "UNKNOWN"))
    parts = [f"{name}={value}" for name, value in dimensions.items()]
    return " ".join([str(payload.get("overall", "UNKNOWN")), *parts])


def monotonic_check(payloads: list[dict[str, object]]) -> list[str]:
    """Detect a batch whose overall values are not consistent with its dimensions."""
    audit_rank = {
        str(audit.Status.OK): Status.PASS,
        str(audit.Status.VIOLATION): Status.FAIL,
        str(audit.Status.INDETERMINATE): Status.INDETERMINATE,
    }
    problems: list[str] = []
    for payload in payloads:
        dimensions = payload.get("dimensions")
        if not isinstance(dimensions, dict):
            problems.append(f"{payload.get('case_id')}: missing dimensions")
            continue
        statuses = [audit_rank.get(str(value), Status(str(value))) for value in dimensions.values()]
        worst = max(statuses, key=lambda status: _RANK[status])
        expected = _OVERALL[worst]
        if payload.get("overall") != expected:
            problems.append(f"{payload.get('case_id')}: overall {payload.get('overall')} contradicts {expected}")
    return problems
