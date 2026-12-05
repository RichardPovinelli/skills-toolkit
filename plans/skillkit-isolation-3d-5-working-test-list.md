# Increments 3d–5 working test ledger

Plan: `plans/skillkit-isolation-codex-handoff.md` (Implementation sequence, 3d, 3e, 4, 5).
Style: focused red–green cycles per behavior group; each entry records the observed
red failure, the green result, and the triangulation decision.

## 3d — Restricted inference gateway

- [x] Route, method, and query policy — `test_health_and_route_policy`; R: `ImportError: gateway`; G: pass; T: unknown paths return 403 and do not leak upstream or host paths.
- [x] Static sanitized model list — `test_model_list_is_static_and_sanitized`; R: included above; G: pass; T: asserted against leaked-field markers and that the upstream is never called.
- [x] Malformed, duplicate-key, oversized, and unknown-field rejection — `test_invalid_requests_are_rejected_before_upstream`; R: 403 for a missing model instead of 400; G: pass after ordering structural checks before the allowlist; T: unknown model moved to its own 403 case.
- [x] Unknown model is forbidden before upstream — `test_unknown_model_is_forbidden_before_upstream`; R: n/a (new case); G: pass.
- [x] Allowed request reaches the fixed upstream with a clean body — `test_allowed_request_reaches_fixed_upstream_with_clean_body`; G: pass; T: client `Authorization` and `Host` never appear in the forwarded body.
- [x] Streaming passes through chunked — `test_streaming_passes_through_chunked`; G: pass; T: `Transfer-Encoding: chunked` plus byte-exact SSE body.
- [x] Upstream failure is sanitized — `test_upstream_failure_is_sanitized`; G: pass; T: upstream address and reason never echoed.
- [x] Concurrency limit — `test_concurrency_limit_rejects_extra_requests`; G: pass.
- [x] Decision log excludes prompts — `test_decisions_are_logged_without_prompts`; G: pass; T: 403 then 400 after the ordering fix.
- [x] Upstream URL must be fixed and credential-free — `test_upstream_url_must_be_fixed_http_without_redirects`; G: pass.

## 3e — Network and firewall provisioning

- [x] Internal network is isolated and labeled — `test_internal_network_is_isolated_and_labeled`; R: `ImportError: network` then a run-id label mismatch; G: pass.
- [x] Gateway arguments are hardened and non-privileged — `test_network_and_gateway_arguments_are_hardened`; R: `--network` form changed to per-network aliases; G: pass.
- [x] Default-deny policy ordering — `test_egress_policy_denies_by_default`; G: pass.
- [x] Policy verification fails closed — `test_policy_verification_fails_closed`; G: pass; T: permissive and unreadable rule sets are distinct failures.
- [x] Health gating — `test_gateway_health_gates_evaluator_access`; G: pass; T: a real run showed the isolated bridge assigns the first endpoint the bridge address, so the gate now probes inside the container.
- [x] Rollback on policy failure — `test_provision_rolls_back_when_rules_fail`; G: pass; T: only resources created by this call are removed.
- [x] Verified handles and cleanup scope — `test_provision_returns_verified_handles`, `test_cleanup_only_removes_owned_resources`; G: pass.
- [x] Literal IPv4 and port validation — `test_resolve_upstream_requires_exact_ip`; G: pass.
- [x] Run-scoped names and CLI — `test_plan_names_are_bounded_and_run_scoped`, `test_cli_provisions_and_tears_down`, `test_cli_reports_configuration_errors`, `test_cli_reports_network_errors`; G: pass.
- [x] Real end-to-end isolation — `test_isolated_network_gateway_and_egress_policy` (env-gated); R: unreadable mounted scripts, then an unreachable host-side health probe, then a missing DNS alias; G: pass after staging a readable tree, probing in-container, and using per-network aliases. Verified: sanitized model list, allowed completion, 403 for a non-allowlisted model, SSE `[DONE]`, no external DNS, and a blocked second upstream port.

## 4 — Independent auditing

- [x] Coverage is the weakest channel — `test_coverage_is_the_weakest_channel`; R: `ImportError: audit`; G: pass.
- [x] Unavailable observer cannot pass — `test_unavailable_kernel_observer_cannot_yield_a_pass`; R: coverage computed as FULL from two true channels; G: pass after adding the absent kernel channel; T: the real host probe reports unavailable.
- [x] Blocked attempt is still a violation — `test_blocked_attempt_still_counts_as_a_policy_violation`; G: pass.
- [x] Unauthorized success reported separately — `test_successful_unauthorized_access_is_reported_separately`; G: pass.
- [x] Clean fully covered run is OK — `test_clean_fully_covered_run_is_ok`; G: pass.
- [x] Malformed lines, missing sequence, unreadable file, untrusted source — `test_missing_sequence_and_malformed_lines_are_gaps`, `test_untrusted_source_fields_are_rejected`, `test_unreadable_log_is_an_explicit_gap`; G: pass; T: an event without a sequence number is kept but flagged.
- [x] Controller logs map to audit events — `test_controller_logs_become_audit_events`; G: pass.
- [x] Serialization and outcome validation — `test_summary_serializes_for_evidence`, `test_unknown_outcome_is_not_trusted`; G: pass.

## 5 — Evaluation reporting

- [x] Skipped review never passes — `test_skip_review_can_never_yield_an_overall_pass`; R: `ImportError: verdict`; G: pass.
- [x] Functional failure dominates — `test_functional_failure_dominates`; G: pass.
- [x] Audit indeterminate and violation — `test_audit_indeterminate_is_not_a_pass`, `test_audit_violation_is_a_failure`; R: audit dimension reported as verdict names; G: pass after reporting audit statuses directly; T: violation list carries blocked events.
- [x] Unverified isolation is not a pass — `test_unverified_isolation_is_not_a_pass`; G: pass.
- [x] Schema, controls, provenance — `test_payload_records_schema_controls_and_provenance`, `test_all_dimensions_are_always_present`, `test_invalid_dimension_status_is_rejected`; G: pass.
- [x] Legacy report preserved — `test_existing_report_format_is_preserved`; G: pass.
- [x] Orchestrator writes verdict.json — `test_verdict_json_separates_dimensions_and_never_claims_unreviewed_pass`, `test_verdict_records_isolated_controls_and_indeterminate_audit`; G: pass.

## Abandoned

- Host-side HTTP health probe: replaced by an in-container exec probe after observing that the isolated bridge assigns the bridge address to its first endpoint.
- Copying the repository `src` tree into the gateway container: replaced by staging a minimal world-readable package tree, because the checkout is not readable by the container user.
