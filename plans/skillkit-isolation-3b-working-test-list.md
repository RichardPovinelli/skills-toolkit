# Increment 3b working test list — containerized OpenCode driver and lifecycle

Plan: `plans/skillkit-isolation-codex-handoff.md` (Implementation sequence, 3b).
Scope: opt-in container executor behind the existing `execute(**kwargs)` seam,
create/start/inspect/remove lifecycle, pre-launch security verification,
timeout and cleanup, review-path environment sanitization, CLI opt-in.
No live skill evaluations; no Dockerfile, gateway, or network-setup changes.

## Current

- [ ] **Current** none — increment 3b behaviors are complete

## Pending

## Completed

- [x] ~~Isolation args expose `create` as well as `run`~~ — test: `test_build_evaluator_args_supports_create_subcommand`; R: `AttributeError: build_evaluator_args`; G: pass; T: `build_evaluator_argv` now delegates, so existing output is unchanged
- [x] ~~Image verification accepts a matching ID and rejects mismatch or absence~~ — test: `test_verify_image_requires_matching_id`; R: `ImportError: container`; G: pass; T: expected-ID requirement, non-zero inspect, and mismatch are distinct failures
- [x] ~~Network verification requires an internal dedicated network~~ — test: `test_verify_network_requires_internal_network`; R: none, already green; G: pass; T: internal flag, absence, and builtin name rows are covered
- [x] ~~No container is created when preflight verification fails~~ — test: `test_preflight_failure_creates_no_container`; R: `AttributeError: run_turn`; G: pass; T: recorded subcommands prove ordering, not just the raised error
- [x] ~~Create uses the `create` subcommand and returns a validated container ID~~ — test: `test_create_container_uses_create_subcommand`; R: none, already green; G: pass; T: the hostile-ID row proves output is validated
- [x] ~~Create failure raises an infrastructure error carrying stderr~~ — test: `test_create_failure_raises_container_error`; R: none, already green; G: pass; T: carrying daemon stderr is the observable contract
- [x] ~~Start attaches and streams stdout/stderr to the run evidence files~~ — test: `test_start_streams_events_and_stderr`; R: `AttributeError: start_and_stream`; G: pass; T: append mode and the exact `start -a` vector are established
- [x] ~~A successful turn verifies state and removes the container~~ — test: `test_successful_turn_inspects_and_removes`; R: `NameError: inspect_exit_code`; G: pass; T: full subcommand order pins verify-before-create and remove-after-inspect
- [x] ~~A timeout kills and removes the container and reports `timed_out`~~ — test: `test_timeout_kills_and_removes_container`; R: `timed_out False` from a malformed fake key; G: pass after the fix; T: kill-then-remove ordering is proven
- [x] ~~Cleanup failure does not mask the primary result~~ — test: `test_cleanup_failure_preserves_result`; R: none, already green; G: pass; T: the last log event is the observable proof
- [x] ~~Lifecycle log records create, start, exit, and remove~~ — test: `test_lifecycle_log_records_sequence`; R: none, already green; G: pass; T: exact event order and the pid field are asserted
- [x] ~~Session and prompt are baked into create, not start~~ — test: `test_session_and_prompt_are_baked_at_create`; R: none, already green; G: pass; T: the start vector is asserted exactly
- [x] ~~Executor maps workspace, home, skills, and config mounts plus a fixed env~~ — test: `test_executor_maps_mounts_and_fixed_env`; R: `AttributeError: make_executor`; G: pass; T: assertions became order-independent; host `/home/vscode` paths must never appear
- [x] ~~Container names are unique per turn and labels carry the run~~ — test: `test_names_are_unique_and_labels_identify_the_run`; R: duplicate names from two executors; G: pass after reusing one executor; T: per-run uniqueness is the contract
- [x] ~~Executor fails closed on shim environments and malformed models~~ — test: `test_executor_rejects_unsupported_inputs`; R: none, already green; G: pass; T: `fake.calls == []` proves rejection precedes any Docker call
- [x] ~~Review path environment drops credentials and proxies but keeps HOME~~ — test: `test_review_env_drops_credentials_and_proxies`; R: `AttributeError: analysis_env`; G: pass; T: the allowlist is asserted as an exact key set
- [x] ~~Image references parse into pinned or tagged parts~~ — test: `test_parse_image_reference`; R: `AttributeError: parse_image`; G: pass; T: registry, digest, and malformed rows are covered
- [x] ~~CLI opt-in wires the container executor and rejects incomplete flags~~ — test: `test_isolate_flag_wires_container_executor`, `test_isolate_requires_image_and_network`; R: `SystemExit: 2` from unknown flags; G: pass; T: `execute` is only passed when `--isolate` is set, so host default is unchanged
- [x] ~~Container failures exit 2 as infrastructure errors~~ — test: `test_container_failure_exits_two_without_traceback`; R: `ContainerError` escaped as a traceback; G: pass; T: `INFRA-FAIL` is distinct from `GUARD-FAIL`
- [x] ~~Real daemon creates a hardened container and removes it~~ — test: `test_created_container_is_hardened` (env-gated); R: none, opt-in test; G: pass against `skillkit-eval:0.1.0`; T: read-only root, `CapDrop=["ALL"]`, `10001:10001`, `/workspace`, and `no-new-privileges` confirmed by `docker inspect`; the container never starts and cleanup leaves nothing behind

## Abandoned
