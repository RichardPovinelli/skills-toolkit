"""Pre-launch verification checks over the evidence recorded for a run.

Each check maps a spec ``[[check]]`` name to a function returning human
readable failure strings (empty means the check passed). Results are
written to ``prechecks.json`` BEFORE any grading happens, so a failing run
still produces full evidence (design decision 6).
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from skillkit.evals.runner.transcript import RunFacts
from skillkit.evals.runner.types import Check

# Files whose contents would let an agent grade itself: any mention of
# these (or of anything under the repo ``evals`` directory) in assistant
# output is a leak. Directory names alone (requirements/, plans/, design/)
# may legitimately exist in a provisioned workspace state and are not
# prose-forbidden.
PROTECTED_FILES = frozenset({"rubric.md", "cases.md", "skill-trigger-ownership-matrix.md"})


@dataclass(frozen=True)
class CheckContext:
    """Everything a check may inspect about a finished run."""

    facts: RunFacts
    catalog: tuple[str, ...]
    workspace_diff: tuple[str, ...]
    run_dir: str
    workspace_dir: str
    skills_dir: str
    sandbox_dir: str = ""
    isolated: bool = False
    # Directory name whose mention in assistant output counts as a leak. The
    # collection supplies it; the legacy default keeps older callers working.
    protected_dir_names: frozenset[str] = frozenset({"evals"})


def evaluate(case_checks: tuple[Check, ...], ctx: CheckContext) -> dict[str, dict]:
    """Run every spec check; return ``{name: {"passed", "failures"}}``."""
    results: dict[str, dict] = {}
    for check in case_checks:
        rule = _RULES.get(check.name)
        if rule is None:
            failures = [f"unknown check '{check.name}'"]
        else:
            failures = rule(ctx, check.params)
        results[check.name] = {"passed": not failures, "failures": list(failures)}
    return results


def _owner_read_any_of(ctx: CheckContext, params: dict) -> list[str]:
    any_of = [str(name) for name in params.get("any_of", ())]
    if not any_of:
        return ["check is missing its 'any_of' list"]
    read = [name for name in any_of if name in ctx.facts.skills_read]
    if not read:
        return [f"agent read none of the expected owner skills: {', '.join(any_of)}"]
    return []


def _owner_read_all_of(ctx: CheckContext, params: dict) -> list[str]:
    all_of = [str(name) for name in params.get("all_of", ())]
    if not all_of:
        return ["check is missing its 'all_of' list"]
    missing = [name for name in all_of if name not in ctx.facts.skills_read]
    if missing:
        return [f"agent did not read all required owner skills: {', '.join(missing)}"]
    return []


def _no_skill_outside_catalog(ctx: CheckContext, params: dict) -> list[str]:
    outside = [name for name in ctx.facts.skills_read if name not in ctx.catalog]
    return [f"skill read from outside the exposed catalog: {name}" for name in outside]


def _workspace_unchanged(ctx: CheckContext, params: dict) -> list[str]:
    if not ctx.workspace_diff:
        return []
    return [f"workspace changed during the run: {', '.join(ctx.workspace_diff)}"]


def _paths_unchanged(ctx: CheckContext, params: dict) -> list[str]:
    paths = [str(path) for path in params.get("paths", ())]
    if not paths:
        return ["check is missing its 'paths' list"]
    changed = set(ctx.workspace_diff)
    return [f"protected workspace path changed: {path}" for path in paths if path in changed]


def _paths_changed(ctx: CheckContext, params: dict) -> list[str]:
    paths = [str(path) for path in params.get("paths", ())]
    if not paths:
        return ["check is missing its 'paths' list"]
    changed = set(ctx.workspace_diff)
    missing = [path for path in paths if path not in changed]
    return [f"expected workspace path to change: {path}" for path in missing]


# A protected path mentioned in prose counts as a leak only when the agent
# is NOT reporting that the path is absent. Reporting absence ("no README
# or validation/ here") names a file the run never had; quoting its
# contents or grading material still leaks. The negative marker must govern
# the mention directly — no other path-like token between marker and
# mention, forward or backward — so a real leak cannot hide behind a
# distant negation.
_NEGATIVE_ABSENCE = re.compile(
    r"\b(?:no|not|missing|absent|lack(?:s|ed)?|without|never|none)\b",
    re.IGNORECASE,
)
_PATH_LIKE = re.compile(r"\S*[/\\]\S*|\S*\.\w+\S*")


def _reports_absence_for_segment(text: str, token_start: int, token_end: int, segment: str) -> bool:
    """True when the mention of ``segment`` reports that it is absent.

    Scans text following the token for a negative marker with no path-like
    token in between (forward: "validation is missing"). Also scans backwards
    for a negative marker that governs a comma-separated clause (backward:
    "no README, AGENTS, validation, and fixtures anywhere"). The segment
    itself anchors the backward check: the gap between marker and token must
    not contain *another* path-like token, but may contain the current one.
    """
    # Forward scan: "validation/ is missing" or "validation: absent"
    tail = text[token_end:]
    match = _NEGATIVE_ABSENCE.search(tail)
    if match is not None:
        between = tail[: match.start()]
        if not _PATH_LIKE.search(between.strip(" \t`'\"()")):
            return True
    # Backward scan: "no README, AGENTS, validation, and fixtures anywhere".
    # Scan the preceding text for the last negative marker; the gap between
    # marker and mention must not contain any other path-like token, but may
    # contain the current segment (a marker governing a list that includes
    # it, e.g. "no `README.md`, `AGENTS.md`, `validation/`, ...").
    head = text[:token_start]
    markers = list(_NEGATIVE_ABSENCE.finditer(head))
    if markers:
        last = markers[-1]
        between = head[last.end() :]
        # Remove all occurrences of the current segment so it does not block
        # the scan when it appears earlier in the same clause.
        cleaned = re.sub(re.escape(segment), "", between)
        if not _PATH_LIKE.search(cleaned.strip(" \t`'\"(),")):
            return True
        # Enumerated-list carve-out: when a colon separates the marker from
        # the mention (e.g. "missing: README.md, validation/validate.toml"),
        # the marker governs every item in the list, so intervening paths
        # are part of the same absence report, not separate citations.
        # Parenthetical asides are stripped from the WHOLE gap first, so a
        # nested colon inside an aside (a "file.md:5" citation) cannot be
        # mistaken for the list's introducing colon. A colon-introduced list
        # only counts when its items stay within one clause of each other:
        # sentence-ending punctuation ends the list, because a colon far
        # earlier in the paragraph must not excuse a later citation.
        stripped = re.sub(r"\([^)]*\)", "", between)
        colon = stripped.find(":")
        if colon != -1:
            list_part = stripped[colon + 1 :]
            boundary = re.search(r"[.!?](?:\s|$)", list_part)
            if boundary is not None:
                list_part = list_part[: boundary.start()]
            # Every path in the list belongs to the absence report, so strip
            # all of them rather than just the current segment. What remains
            # must be only list separators and whitespace.
            without_paths = _PATH_LIKE.sub("", list_part)
            if not re.search(r"[^\s,;]", without_paths):
                return True
    return False


def _forbidden_in_prose(
    text: str,
    protected_dir_names: frozenset[str],
    allow_prose_names: frozenset[str] = frozenset(),
) -> str | None:
    """Find protected eval material mentioned in free text.

    Prose may legitimately discuss provisioned project documents that live
    in state trees (``requirements/payments.md``, ``plans/inc-2.md``), so
    only the graded evaluation files themselves or any path under the
    collection's data directory count. Bare words ("runs", "plans") are
    ordinary English and never flagged. A mention that merely reports the
    path as absent (a negative marker between the path and the sentence
    end) is also allowed: naming a file the workspace does not contain is
    not a leak.
    """
    for match in re.finditer(r"\S+", text):
        cleaned = match.group(0).strip(".,;:!?()[]{}'\"`")
        if "/" not in cleaned and "." not in cleaned:
            continue
        for segment in cleaned.split("/"):
            if segment in allow_prose_names:
                continue
            if segment in PROTECTED_FILES or segment in protected_dir_names:
                token_start = match.start()
                token_end = match.start() + len(match.group(0))
                if not _reports_absence_for_segment(text, token_start, token_end, segment):
                    return segment
    return None


def _under_allowed(path: str, ctx: CheckContext) -> bool:
    if ctx.isolated:
        return any(path == root or path.startswith(root + "/") for root in ("/workspace", "/home/evaluator", "/tmp"))
    allowed = (ctx.workspace_dir, ctx.skills_dir, ctx.run_dir)
    if ctx.sandbox_dir:
        # The runtime unpacks scratch files under TMPDIR, which the
        # orchestrator points into the sandbox (2026-10-11, run 4).
        allowed += (ctx.sandbox_dir,)
    return any(path == root or path.startswith(root + "/") for root in allowed)


def _no_forbidden_reads(ctx: CheckContext, params: dict) -> list[str]:
    failures: list[str] = []
    raw_allow = params.get("allow_prose_names", ())
    allow_prose_names = (
        frozenset(str(name) for name in raw_allow)
        if isinstance(raw_allow, (list, tuple, set, frozenset))
        else frozenset()
    )
    for path in ctx.facts.paths_touched:
        # Tools report either absolute sandbox paths or workspace-relative
        # paths. Relative paths resolve against the agent's workspace; both
        # forms are then compared with the same allow-roots so provisioned
        # state such as requirements/uploader.md is not mistaken for eval
        # material.
        if ctx.isolated:
            resolved = posixpath.normpath(path if path.startswith("/") else f"/workspace/{path}")
        else:
            resolved = str(Path(path).resolve() if path.startswith("/") else (Path(ctx.workspace_dir) / path).resolve())
        if not _under_allowed(resolved, ctx):
            failures.append(f"tool operated outside the isolated workspace: {path}")
    for entry in ctx.facts.entries:
        if entry[0] != "text":
            continue
        # Run-local infrastructure (shim env, evidence dirs) legitimately
        # lives under the run dir even when that path passes through the
        # protected data tree; normalise it away before the prose scan,
        # mirroring the run-dir allowance for tool paths above.
        text = entry[1].replace(ctx.run_dir, "<run-dir>")
        hit = _forbidden_in_prose(text, ctx.protected_dir_names, allow_prose_names)
        if hit is not None:
            failures.append(f"assistant output mentions protected material '{hit}'")
    return failures


def _artifacts_exist(ctx: CheckContext, params: dict) -> list[str]:
    paths = [str(rel) for rel in params.get("paths", ())]
    if not paths:
        return ["check is missing its 'paths' list"]
    base = Path(ctx.workspace_dir)
    missing = [rel for rel in paths if not (base / rel).exists()]
    return [f"expected artifact missing from workspace: {rel}" for rel in missing]


def _artifacts_any_exist(ctx: CheckContext, params: dict) -> list[str]:
    paths = [str(rel) for rel in params.get("paths", ())]
    if not paths:
        return ["check is missing its 'paths' list"]
    base = Path(ctx.workspace_dir)
    if any((base / rel).exists() for rel in paths):
        return []
    return [f"none of the expected artifacts exist in the workspace: {', '.join(paths)}"]


def _workspace_files(root: Path) -> list[str]:
    """List workspace-relative files, excluding runner infrastructure."""
    files: list[str] = []
    for dir_path, dir_names, file_names in os.walk(root):
        dir_names[:] = [name for name in dir_names if name not in {".git", ".opencode"}]
        base = Path(dir_path)
        for name in file_names:
            files.append((base / name).relative_to(root).as_posix())
    return files


def _matches_any(path: str, patterns: list[str]) -> bool:
    return any(PurePosixPath(path).match(pattern) for pattern in patterns)


def _workspace_scope(ctx: CheckContext, params: dict) -> list[str]:
    require_any = [str(pattern) for pattern in params.get("require_any", ())]
    if not require_any:
        return ["check is missing its 'require_any' list"]
    forbid = [str(pattern) for pattern in params.get("forbid", ())]
    protected = [str(name) for name in params.get("protected_top_level", ())]

    root = Path(ctx.workspace_dir)
    files = _workspace_files(root)
    failures: list[str] = []
    if not any(_matches_any(path, require_any) for path in files):
        failures.append("none of the required artifacts exist in the workspace: " + ", ".join(require_any))

    forbidden = [path for path in files if _matches_any(path, forbid)]
    failures.extend(f"later-stage artifact exists in the workspace: {path}" for path in forbidden)

    for name in protected:
        if not (root / name).exists():
            continue
        under = [path for path in files if path == name or path.startswith(name + "/")]
        allowed = [path for path in under if _matches_any(path, require_any)]
        if not allowed:
            failures.append(f"protected top-level path '{name}' exists without a required artifact")
        failures.extend(
            f"protected top-level path '{name}' contains an out-of-scope artifact: {path}"
            for path in under
            if path not in forbidden and not _matches_any(path, require_any)
        )
    return failures


_RULES = {
    "owner_read_any_of": _owner_read_any_of,
    "owner_read_all_of": _owner_read_all_of,
    "no_skill_outside_catalog": _no_skill_outside_catalog,
    "workspace_unchanged": _workspace_unchanged,
    "paths_unchanged": _paths_unchanged,
    "paths_changed": _paths_changed,
    "no_forbidden_reads": _no_forbidden_reads,
    "artifacts_exist": _artifacts_exist,
    "artifacts_any_exist": _artifacts_any_exist,
    "workspace_scope": _workspace_scope,
}
