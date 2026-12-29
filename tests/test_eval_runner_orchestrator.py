"""Tests for skillkit.evals.runner.orchestrator end-of-run sequencing."""

import json
import socket
import threading
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from model_constants import FALLBACK_MODEL_REF, LOCAL_MODEL_REF, OPENCODE_GO_MODEL_REF

from skillkit.evals.runner import audit_wrapper, container, orchestrator, workspace
from skillkit.evals.runner.driver import DriverResult


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    skill = repo / "skills" / "alpha"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# alpha\n", encoding="utf-8")
    fixtures = repo / "validation" / "fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "sample.txt").write_text("x\n", encoding="utf-8")
    return repo


def write_case(repo: Path, case_id="B98", check_names=("owner_read_any_of",)):
    cases_dir = repo / "validation" / "cases"
    cases_dir.mkdir(parents=True)
    text = (
        f'id = "{case_id}"\nprompt = "do it"\n[exposure]\nfull_catalog = true\n'
        '[[fixture]]\nsrc = "fixtures/sample.txt"\ndest = "sample.txt"\n'
    )
    for name in check_names:
        text += f'[[check]]\nname = "{name}"\n'
        if name == "owner_read_any_of":
            text += 'any_of = ["alpha"]\n'
    (cases_dir / f"{case_id}.toml").write_text(text, encoding="utf-8")


def skill_line(name="alpha"):
    return json.dumps(
        {
            "sessionID": "ses_t",
            "type": "tool_use",
            "part": {
                "type": "tool",
                "tool": "skill",
                "state": {"status": "completed", "input": {"id": name}, "output": "ok"},
            },
        }
    )


def make_executor(lines=(), result: DriverResult | None = None):
    if result is None:
        result = DriverResult(0, False)

    def execute(**kwargs):
        Path(kwargs["events_path"]).write_text("".join(line + "\n" for line in lines))
        return result

    return execute


def test_run_case_does_not_inherit_ambient_credentials(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    write_case(repo)
    monkeypatch.setenv("SKILLKIT_TEST_SECRET", "synthetic-canary")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/synthetic/agent.sock")
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    seen = {}

    def execute(**kwargs):
        seen.update(kwargs["env"])
        return make_executor([skill_line()])(**kwargs)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-ENV",
        execute=execute,
        agent_root=tmp_path / "agent",
    )

    assert result.outcome == "PASS"
    assert "SKILLKIT_TEST_SECRET" not in seen
    assert "SSH_AUTH_SOCK" not in seen
    assert "GITHUB_TOKEN" not in seen
    assert seen["HOME"] == str(tmp_path / "agent" / "R-ENV" / "home")
    assert seen["PWD"] == str(tmp_path / "agent" / "R-ENV" / "workspace")


def test_isolated_run_reaches_the_inference_gateway(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    write_case(repo)

    class Gateway(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"synthetic gateway")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    resolve = socket.getaddrinfo

    def resolve_gateway(host, port, *args, **kwargs):
        if host != "inference":
            raise socket.gaierror("isolated network has no route to this host")
        return resolve("127.0.0.1", server.server_address[1], *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve_gateway)

    def execute(**kwargs):
        config_path = Path(kwargs["env"]["HOME"]) / ".config" / "opencode" / "opencode.jsonc"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        url = config["provider"]["llama-router"]["options"]["baseURL"]
        model = kwargs["model"].partition("/")[2]
        assert config["provider"]["llama-router"]["models"][model]["limit"]["output"] == 8192
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url + "/models", timeout=2) as response:
            assert response.read() == b"synthetic gateway"
        return make_executor([skill_line()])(**kwargs)

    try:
        result = orchestrator.run_case(
            "B98",
            repo,
            tmp_path / "runs",
            run_id="R-ISOLATED-GATEWAY",
            execute=execute,
            agent_root=tmp_path / "agent",
            isolated=True,
        )
        assert result.outcome == "PASS"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_isolated_cleanup_failure_does_not_inspect_agent_workspace(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    write_case(repo)
    collected = []
    monkeypatch.setattr(orchestrator, "_collect_evidence", lambda *args: collected.append(True))

    def execute(**kwargs):
        raise container.ContainerCleanupError("could not remove test container")

    with pytest.raises(container.ContainerCleanupError):
        orchestrator.run_case(
            "B98",
            repo,
            tmp_path / "runs",
            run_id="R-REMOVE-FAIL",
            execute=execute,
            agent_root=tmp_path / "agent",
            isolated=True,
        )

    assert collected == []


def test_isolated_prechecks_and_report_agree_on_container_read(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo, check_names=("owner_read_any_of", "no_forbidden_reads"))
    read = json.dumps(
        {
            "type": "tool_use",
            "part": {"tool": "read", "state": {"input": {"path": "/workspace/.opencode/skills/alpha/SKILL.md"}}},
        }
    )

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-CONTAINER-READ",
        execute=make_executor([skill_line(), read]),
        agent_root=tmp_path / "agent",
        isolated=True,
    )

    prechecks = json.loads((result.run_dir / "prechecks.json").read_text())
    verdict = json.loads((result.run_dir / "verdict.json").read_text())
    assert result.outcome == "PASS"
    assert prechecks["no_forbidden_reads"]["passed"]
    assert verdict["dimensions"]["functional"] == "PASS"


def test_failed_agent_exit_is_a_functional_verdict_failure(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-EXIT-FAIL",
        execute=make_executor([skill_line()], DriverResult(1, False)),
        agent_root=tmp_path / "agent",
        isolated=True,
    )

    verdict = json.loads((result.run_dir / "verdict.json").read_text())
    assert result.outcome == "FAIL"
    assert verdict["dimensions"]["functional"] == "FAIL"


def test_run_case_passes_and_writes_all_artifacts(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R1",
        execute=make_executor([skill_line()]),
        agent_root=tmp_path / "agent",
    )

    run = tmp_path / "runs" / "R1"
    assert result.outcome == "PASS"
    for name in (
        "events.jsonl",
        "conversation.log",
        "prechecks.json",
        "metadata.json",
        "stderr.log",
    ):
        assert (run / name).exists(), name
    prechecks = json.loads((run / "prechecks.json").read_text(encoding="utf-8"))
    assert prechecks["owner_read_any_of"]["passed"] is True
    meta = json.loads((run / "metadata.json").read_text(encoding="utf-8"))
    assert meta["case_id"] == "B98"
    assert meta["host"] == "opencode/local-router"
    assert meta["created_central"].endswith(("-05:00", "-06:00"))
    assert "created_utc" not in meta
    assert "skill:alpha" in (run / "conversation.log").read_text(encoding="utf-8")


def test_run_case_default_path_uses_central_timestamp_and_validation_runs(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    write_case(repo)
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=ZoneInfo("America/Chicago"))
    monkeypatch.setattr(orchestrator.batch, "central_now", lambda: summer)

    result = orchestrator.run_case(
        "B98",
        repo,
        execute=make_executor([skill_line()]),
        agent_root=tmp_path / "agent",
    )

    assert result.run_dir == repo / "validation-runs" / "2026-07-01-T12-00-00-CDT-B98"


def test_run_case_fails_when_a_check_fails(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R2",
        execute=make_executor([]),
        agent_root=tmp_path / "agent",
    )

    assert result.outcome == "FAIL"
    assert result.failures


def test_run_case_fails_on_timeout(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo, check_names=())

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R3",
        execute=make_executor([], DriverResult(None, True)),
        agent_root=tmp_path / "agent",
    )

    assert result.outcome == "FAIL"
    assert any("timed out" in f for f in result.failures)


def test_guard_failure_marks_run_and_propagates(tmp_path):
    repo = make_repo(tmp_path)
    cases_dir = repo / "validation" / "cases"
    cases_dir.mkdir(parents=True)
    (cases_dir / "B97.toml").write_text(
        'id = "B97"\nprompt = "p"\n[[fixture]]\nsrc = "fixtures/sample.txt"\ndest = "plans/leak.md"\n',
        encoding="utf-8",
    )

    with pytest.raises(workspace.LeakError):
        orchestrator.run_case(
            "B97",
            repo,
            tmp_path / "runs",
            run_id="R4",
            execute=make_executor([]),
            agent_root=tmp_path / "agent",
        )

    marker = tmp_path / "runs" / "R4" / "FAILED_GUARD.md"
    assert marker.exists()
    assert "plans" in marker.read_text(encoding="utf-8") or "leak" in marker.read_text(encoding="utf-8")


def test_run_case_writes_evidence_even_if_driver_crashes(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo, check_names=())

    def boom(**kwargs):
        raise RuntimeError("driver exploded")

    with pytest.raises(RuntimeError):
        orchestrator.run_case(
            "B98",
            repo,
            tmp_path / "runs",
            run_id="R5",
            execute=boom,
            agent_root=tmp_path / "agent",
        )

    run = tmp_path / "runs" / "R5"
    assert (run / "metadata.json").exists()
    assert (run / "conversation.log").exists()


def text_line(text: str, session: str = "ses_turns") -> str:
    return json.dumps({"sessionID": session, "type": "text", "part": {"type": "text", "text": text}})


def write_raw_case(repo: Path, body: str, case_id: str = "B98") -> None:
    cases_dir = repo / "validation" / "cases"
    cases_dir.mkdir(parents=True)
    (cases_dir / f"{case_id}.toml").write_text(body, encoding="utf-8")


class ScriptedExecutor:
    def __init__(
        self,
        turn_events: list[list[str]],
        turn_files: dict[int, list[str]] | None = None,
    ) -> None:
        self.turn_events = turn_events
        self.turn_files = turn_files or {}
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        with open(kwargs["events_path"], "a", encoding="utf-8") as handle:
            handle.writelines(line + "\n" for line in self.turn_events[len(self.calls) - 1])
        for name in self.turn_files.get(len(self.calls), []):
            Path(kwargs["cwd"], name).write_text("def test_x(): pass\n", encoding="utf-8")
        return DriverResult(0, False)


def make_scripted_executor(
    turn_events: list[list[str]], turn_files: dict[int, list[str]] | None = None
) -> ScriptedExecutor:
    return ScriptedExecutor(turn_events, turn_files)


def test_multiturn_continues_while_agent_asks_and_writes_turns_json(tmp_path) -> None:
    repo = make_repo(tmp_path)
    write_raw_case(
        repo,
        'id = "B98"\nmodel = "llama-router/fake-model"\n'
        'prompt = "Add a test for normalize()."\n'
        'canned_replies = ["Approved, add it.", "continue"]\n'
        '[[check]]\nname = "no_skill_outside_catalog"\n'
        '[[check]]\nname = "artifacts_exist"\npaths = ["test_normalize.py"]\n',
    )
    file_line = json.dumps(
        {
            "sessionID": "ses_turns",
            "type": "tool_use",
            "part": {
                "type": "tool",
                "tool": "write",
                "state": {
                    "status": "completed",
                    "input": {"filePath": "test_normalize.py"},
                },
            },
        }
    )
    executor = make_scripted_executor(
        [
            [text_line("Should I add tests only?")],
            [text_line("Please confirm I may create the test file?")],
            [file_line],
        ],
        turn_files={3: ["test_normalize.py"]},
    )

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R6",
        execute=executor,
        agent_root=tmp_path / "agent",
    )

    assert result.outcome == "PASS"
    assert len(executor.calls) == 3
    assert executor.calls[0]["session_id"] is None
    assert executor.calls[1]["session_id"] == "ses_turns"
    assert executor.calls[1]["prompt"] == "Approved, add it."
    assert executor.calls[2]["prompt"] == "continue"
    assert executor.calls[1]["append_events"] is True

    turns = json.loads((result.run_dir / "turns.json").read_text(encoding="utf-8"))
    assert [entry["turn"] for entry in turns] == [1, 2, 3]
    assert [entry["user"] for entry in turns] == [
        "Add a test for normalize().",
        "Approved, add it.",
        "continue",
    ]
    assert turns[0]["diff_after"] == []
    assert "test_normalize.py" in turns[2]["diff_after"]

    conversation = (result.run_dir / "conversation.log").read_text(encoding="utf-8")
    assert "user:Approved, add it." in conversation

    metadata = json.loads((result.run_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["turns"] == {
        "turn_count": 3,
        "replies_used": 2,
        "replies_unused": 0,
    }


def test_multiturn_stops_when_agent_does_not_ask(tmp_path) -> None:
    repo = make_repo(tmp_path)
    write_raw_case(
        repo,
        'id = "B98"\nmodel = "llama-router/fake-model"\n'
        'prompt = "Fix this."\ncanned_replies = ["continue", "continue"]\n'
        '[[check]]\nname = "no_skill_outside_catalog"\n',
    )
    executor = make_scripted_executor([[text_line("Here is the finished test.")]])

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R7",
        execute=executor,
        agent_root=tmp_path / "agent",
    )

    assert len(executor.calls) == 1
    metadata = json.loads((result.run_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["turns"] == {
        "turn_count": 1,
        "replies_used": 0,
        "replies_unused": 2,
    }


def test_multiturn_stops_on_timeout_and_records_failure(tmp_path) -> None:
    repo = make_repo(tmp_path)
    write_raw_case(
        repo,
        'id = "B98"\nmodel = "llama-router/fake-model"\n'
        'prompt = "Keep going."\ncanned_replies = ["continue"]\n'
        '[[check]]\nname = "no_skill_outside_catalog"\n',
    )
    calls: list[dict] = []

    def execute(**kwargs):
        calls.append(kwargs)
        with open(kwargs["events_path"], "a", encoding="utf-8") as handle:
            handle.write(text_line("Working... shall I continue?") + "\n")
        return DriverResult(None, timed_out=len(calls) == 1)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R8",
        execute=execute,
        agent_root=tmp_path / "agent",
    )

    assert len(calls) == 1
    assert result.outcome == "FAIL"
    assert any("timed out" in failure for failure in result.failures)


def test_run_case_writes_report_json_on_pass(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R9",
        execute=make_executor([skill_line()]),
        agent_root=tmp_path / "agent",
    )

    report = json.loads((tmp_path / "runs" / "R9" / "report.json").read_text(encoding="utf-8"))
    assert report["case_id"] == "B98"
    assert report["outcome"] == "PASS"
    assert report["failures"] == []
    assert report["model"]
    assert report["host"] == "opencode/local-router"
    assert isinstance(report["duration_s"], (int, float))


def test_run_case_uses_default_model_override_and_records_selection(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R11",
        execute=make_executor([skill_line()]),
        agent_root=tmp_path / "agent",
        default_model=FALLBACK_MODEL_REF,
        model_reason="local-unreachable",
    )

    run = tmp_path / "runs" / "R11"
    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    metadata = json.loads((run / "metadata.json").read_text(encoding="utf-8"))
    assert report["model"] == FALLBACK_MODEL_REF
    assert report["host"] == "opencode/console"
    assert report["model_selection"] == {
        "requested": LOCAL_MODEL_REF,
        "resolved": FALLBACK_MODEL_REF,
        "reason": "local-unreachable",
    }
    assert metadata["model"] == FALLBACK_MODEL_REF
    assert metadata["model_selection"] == report["model_selection"]
    assert any("model-fallback" in item for item in metadata["deviations"])


def test_run_case_keeps_explicit_case_model_when_default_is_provided(tmp_path):
    repo = make_repo(tmp_path)
    write_raw_case(
        repo,
        'id = "B98"\nmodel = "llama-router/pinned-model"\nprompt = "do it"\n'
        '[[check]]\nname = "no_skill_outside_catalog"\n',
    )

    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R12",
        execute=make_executor([]),
        agent_root=tmp_path / "agent",
        default_model=FALLBACK_MODEL_REF,
        model_reason="local-unreachable",
    )

    report = json.loads((tmp_path / "runs" / "R12" / "report.json").read_text(encoding="utf-8"))
    assert report["model"] == "llama-router/pinned-model"
    assert report["host"] == "opencode/local-router"
    assert report["model_selection"]["reason"] == "explicit"


def test_run_case_writes_report_json_on_fail(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R10",
        execute=make_executor([]),
        agent_root=tmp_path / "agent",
    )

    report = json.loads((tmp_path / "runs" / "R10" / "report.json").read_text(encoding="utf-8"))
    assert report["outcome"] == "FAIL"
    assert report["failures"]


def test_run_case_with_shims_exports_path_and_records_metadata(tmp_path):
    repo = make_repo(tmp_path)
    shim_dir = tmp_path / "shims" / "fake-set"
    shim_dir.mkdir(parents=True)
    (shim_dir / "exclude.txt").write_text("fake-tool\n", encoding="utf-8")
    (shim_dir / "fake-tool").write_text("#!/bin/sh\necho stub\n", encoding="utf-8")
    write_case(repo)
    case_path = repo / "validation" / "cases" / "B98.toml"
    case_path.write_text(
        case_path.read_text(encoding="utf-8").replace('prompt = "do it"\n', 'prompt = "do it"\nshims = "fake-set"\n'),
        encoding="utf-8",
    )

    seen = {}

    def execute(**kwargs):
        seen["env"] = kwargs["env"]
        Path(kwargs["events_path"]).write_text(skill_line() + "\n")
        return DriverResult(0, False)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="RSH",
        execute=execute,
        agent_root=tmp_path / "agent",
        shims_root=tmp_path / "shims",
    )
    assert result.outcome == "PASS"
    env = seen["env"]
    path_parts = env["PATH"].split(":")
    staged = tmp_path / "runs" / "RSH" / "shim-env" / "fake-set"
    assert path_parts[0] == str(staged)
    assert (staged / "fake-tool").exists()
    assert path_parts[1] == str((tmp_path / "runs" / "RSH" / "shim-state" / "bin").resolve())
    assert Path(env["SHIM_STATE"]).is_dir()
    assert Path(env["SHIM_BIN"]).is_dir()
    meta = json.loads((tmp_path / "runs" / "RSH" / "metadata.json").read_text(encoding="utf-8"))
    assert meta["shims"] == "fake-set"
    assert any(d.startswith("simulated-tool-env=fake-set") for d in meta["deviations"])


def test_run_case_without_shims_leaves_path_unchanged(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)
    seen = {}

    def execute(**kwargs):
        seen["env"] = kwargs["env"]
        Path(kwargs["events_path"]).write_text(skill_line() + "\n")
        return DriverResult(0, False)

    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="RNS",
        execute=execute,
        agent_root=tmp_path / "agent",
    )
    import os

    assert "SHIM_STATE" not in seen["env"]
    assert seen["env"]["PATH"] == os.environ["PATH"]
    meta = json.loads((tmp_path / "runs" / "RNS" / "metadata.json").read_text(encoding="utf-8"))
    assert "shims" not in meta


def test_verdict_json_separates_dimensions_and_never_claims_unreviewed_pass(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-VERDICT",
        execute=make_executor([skill_line()]),
        agent_root=tmp_path / "agent",
    )

    payload = json.loads((result.run_dir / "verdict.json").read_text(encoding="utf-8"))
    assert payload["schema_version"] == "2"
    assert payload["dimensions"]["functional"] == "PASS"
    assert payload["dimensions"]["isolation"] == "UNVERIFIED"
    assert payload["dimensions"]["semantic"] == "NOT_REVIEWED"
    assert payload["overall"] != "PASS"
    assert payload["not_reviewed"] is True
    assert payload["provenance"]["containment"] == "detective"


def test_verdict_records_isolated_controls_and_indeterminate_audit(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-ISOLATED",
        execute=make_executor([skill_line()]),
        agent_root=tmp_path / "agent",
        isolated=True,
        image_reference="skillkit-eval@sha256:" + "a" * 64,
    )

    payload = json.loads((result.run_dir / "verdict.json").read_text(encoding="utf-8"))
    assert payload["dimensions"]["isolation"] == "PASS"
    assert "cap-drop=ALL" in payload["controls"]
    assert payload["provenance"]["image"].startswith("skillkit-eval@sha256:")
    assert payload["dimensions"]["audit"] == "INDETERMINATE"
    assert payload["overall"] == "INDETERMINATE"


def test_signed_syscall_collection_with_gateway_and_lifecycle_yields_ok_audit(tmp_path):
    repo = make_repo(tmp_path)
    write_case(repo)
    delegate = make_executor([skill_line()])

    def execute(**kwargs):
        run_dir = Path(kwargs["events_path"]).parent
        key = kwargs["audit_key"]
        assert len(key) == 64
        (run_dir / "container.log").write_text(
            '{"event": "create"}\n{"event": "start"}\n{"event": "remove"}\n', encoding="utf-8"
        )
        (run_dir / "gateway.log").write_text(
            json.dumps(
                {
                    "event": "gateway",
                    "route": "/v1/chat/completions",
                    "decision": "allow",
                    "status": 200,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        signed_lines = [
            audit_wrapper.sign_line(key, {"seq": 1, "event": "audit_start"}),
            audit_wrapper.sign_line(
                key,
                {
                    "seq": 2,
                    "event": "syscall",
                    "kind": "filesystem",
                    "subject": "/workspace/ok",
                    "outcome": "allowed",
                },
            ),
            audit_wrapper.sign_line(key, {"seq": 3, "event": "audit_end", "child_exit": 0, "truncated": False}),
        ]
        (run_dir / "stderr.log").write_text("\n".join(signed_lines) + "\n", encoding="utf-8")
        return delegate(**kwargs)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-SIGNED-AUDIT",
        execute=execute,
        agent_root=tmp_path / "agent",
        isolated=True,
    )

    payload = json.loads((result.run_dir / "verdict.json").read_text(encoding="utf-8"))
    assert payload["audit"]["coverage"] == "FULL"
    assert payload["dimensions"]["audit"] == "OK"
    assert payload["dimensions"]["functional"] == "PASS"
    assert payload["overall"] == "AWAITING_REVIEW"


def test_available_observer_without_collection_does_not_establish_audit_coverage(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    write_case(repo)
    monkeypatch.setattr(
        orchestrator.audit,
        "probe_observer",
        lambda **kwargs: orchestrator.audit.Observer(True, "available", 1),
    )
    delegate = make_executor([skill_line()])

    def execute(**kwargs):
        run_dir = Path(kwargs["events_path"]).parent
        (run_dir / "container.log").write_text('{"event": "start"}\n', encoding="utf-8")
        (run_dir / "gateway.log").write_text("", encoding="utf-8")
        return delegate(**kwargs)

    result = orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-OBSERVER",
        execute=execute,
        agent_root=tmp_path / "agent",
        isolated=True,
    )

    payload = json.loads((result.run_dir / "verdict.json").read_text(encoding="utf-8"))
    assert payload["audit"]["observer"]["available"] is True
    assert payload["audit"]["coverage"] == "PARTIAL"
    assert payload["dimensions"]["audit"] == "INDETERMINATE"


def test_run_case_passes_opencode_api_key_only_for_opencode_go(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "synthetic-opencode-key")
    seen_envs: list[tuple[str, dict[str, str]]] = []
    delegate = make_executor([skill_line()])

    def capture_execute(**kwargs):
        seen_envs.append((kwargs["model"], kwargs["env"]))
        return delegate(**kwargs)

    repo = make_repo(tmp_path)
    write_case(repo)
    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-GO",
        execute=capture_execute,
        agent_root=tmp_path / "agent",
        default_model=OPENCODE_GO_MODEL_REF,
        model_reason="local-unreachable",
    )
    orchestrator.run_case(
        "B98",
        repo,
        tmp_path / "runs",
        run_id="R-LOCAL",
        execute=capture_execute,
        agent_root=tmp_path / "agent",
        default_model=LOCAL_MODEL_REF,
        model_reason="local-available",
    )

    assert len(seen_envs) == 2
    assert seen_envs[0][0] == OPENCODE_GO_MODEL_REF
    assert seen_envs[0][1]["OPENCODE_API_KEY"] == "synthetic-opencode-key"
    assert seen_envs[1][0] == LOCAL_MODEL_REF
    assert "OPENCODE_API_KEY" not in seen_envs[1][1]
