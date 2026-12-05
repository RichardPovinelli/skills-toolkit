# Increment 3a working test list — typed isolation config and hardened argv

Plan: `plans/skillkit-isolation-codex-handoff.md` (Implementation sequence, 3a).
Scope: pure configuration types, validation, and Docker argument construction.
No container launch, no Dockerfile change, no gateway change, no CLI wiring.

## Current

- [ ] **Current** none — increment 3a behaviors are complete

## Pending
- [ ] Tag-only image is rejected; digest or expected image ID is accepted — test: `test_unpinned_image_is_rejected`
- [ ] Untrusted Docker executable and conflicting ambient Docker host are rejected — test: `test_docker_runtime_must_be_trusted`
- [ ] Ambient proxy and credential variables never reach the Docker client env — test: `test_docker_client_env_drops_proxy_and_credentials`
- [ ] Builtin, empty, and option-like network names are rejected — test: `test_network_must_be_a_dedicated_non_builtin_name`
- [ ] Model provider must be allowlisted and the model name injection-safe — test: `test_model_reference_is_validated`
- [ ] Session token must be a safe `ses_` identifier — test: `test_session_token_is_validated`
- [ ] Agent env is allowlisted and pins HOME/PWD/TMPDIR absolute paths — test: `test_agent_env_is_allowlisted_and_pinned`
- [ ] PATH entries must be absolute trusted container directories — test: `test_agent_path_entries_must_be_absolute_and_trusted`
- [ ] Mount sources must be absolute, existing, and inside a trusted root — test: `test_mount_source_must_live_under_a_trusted_root`
- [ ] Symlinked, FIFO, socket, device, and hardlinked sources are rejected — test: `test_mount_source_rejects_hostile_file_types`
- [ ] Destinations are allowlisted, unique, and the skills/config mounts are read-only — test: `test_mount_destinations_are_allowlisted_and_read_only`
- [ ] Tmpfs destination, options, and size are bounded — test: `test_tmpfs_is_bounded`
- [ ] Resource limits and timeout are bounded — test: `test_resource_limits_and_timeout_are_bounded`
- [ ] Container name and labels are validated — test: `test_name_and_labels_are_validated`
- [ ] Legacy mode never falls back to container argv — test: `test_legacy_mode_does_not_build_container_argv`
- [ ] Safety invariant rejects privileged, device, and raw-volume argv — test: `test_assert_safe_argv_rejects_unsafe_options`

## Completed

- [x] ~~Valid config builds the exact hardened Docker argv~~ — test: `test_builds_hardened_docker_argv`; R: `ImportError: cannot import name 'isolation'`; G: pass; T: env order was still insertion-ordered, so sorting env was required by this test; label ordering remains unestablished
- [x] ~~Mounts, env, and labels render deterministically from unsorted input~~ — test: `test_argv_is_deterministic_under_input_reordering`; R: `label order differed at index 37`; G: pass; T: no further ordering ambiguity, every collection is sorted
- [x] ~~Tag-only image is rejected; digest or expected image ID is accepted~~ — test: `test_unpinned_image_is_rejected`; R: `DID NOT RAISE IsolationError`; G: pass; T: pinning is satisfied by digest or expected image ID; digest format is not yet constrained
- [x] ~~Untrusted Docker executable and conflicting ambient Docker host are rejected~~ — test: `test_docker_runtime_must_be_trusted`; R: `DID NOT RAISE IsolationError`; G: pass; T: executable resolved under a trusted bin dir; host restricted to a unix socket
- [x] ~~Ambient proxy and credential variables never reach the Docker client env~~ — test: `test_docker_client_env_drops_proxy_and_credentials`; R: `AttributeError: docker_client_env`; G: pass; T: output is built, never copied, so proxy/credential keys cannot leak
- [x] ~~Builtin, empty, and option-like network names are rejected~~ — test: `test_network_must_be_a_dedicated_non_builtin_name`; R: `10 failed (no validation)`; G: pass; T: charset and builtin-set checks fully cover the rows
- [x] ~~Model provider must be allowlisted and the model name injection-safe~~ — test: `test_model_reference_is_validated`; R: `7 failed (no validation)`; G: pass; T: provider allowlist plus name charset and `..` rejection cover the rows
- [x] ~~Session token must be a safe `ses_` identifier~~ — test: `test_session_token_is_validated`; R: `DID NOT RAISE IsolationError`; G: pass; T: `None` means absent; any provided token must match `ses_` plus 1-64 alphanumerics
- [x] ~~Agent env is allowlisted and pins HOME/PWD/TMPDIR absolute paths~~ — test: `test_agent_env_is_allowlisted_and_pinned`; R: `DID NOT RAISE IsolationError`; G: pass; T: allowlist, control-character, pin, and XDG-prefix rules cover the rows; PATH entry shape is deferred to the next cycle
- [x] ~~PATH entries must be absolute trusted container directories~~ — test: `test_agent_path_entries_must_be_absolute_and_trusted`; R: `7 failed (no validation)`; G: pass; T: absolute, no-relative-segment, and trusted-root rules cover the rows
- [x] ~~Mount sources must be absolute, existing, and inside a trusted root~~ — test: `test_mount_source_must_live_under_a_trusted_root`; R: `DID NOT RAISE IsolationError`; G: pass; T: strict containment (never the root itself) plus `..` and existence checks cover the rows
- [x] ~~Symlinked, FIFO, socket, device, and hardlinked sources are rejected~~ — test: `test_mount_source_rejects_hostile_file_types`; R: `DID NOT RAISE IsolationError`; G: pass; T: the positive control needed an independent unlinked file because linking changed the original file's link count
- [x] ~~Destinations are allowlisted, unique, and the skills/config mounts are read-only~~ — test: `test_mount_destinations_are_allowlisted_and_read_only`; R: `DID NOT RAISE IsolationError`; G: pass; T: the four-destination map fixes both presence and write mode, so no separate nesting rule is needed
- [x] ~~Tmpfs destination, options, and size are bounded~~ — test: `test_tmpfs_is_bounded`; R: `7 failed (no validation)`; G: pass; T: canonical lowercase size rendering was required by the `64M` positive row
- [x] ~~Resource limits and timeout are bounded~~ — test: `test_resource_limits_and_timeout_are_bounded`; R: `8 failed (no validation)`; G: pass; T: bool rejection was required because `True` is an `int`; memory canonicalization is shared with tmpfs
- [x] ~~Container name and labels are validated~~ — test: `test_name_and_labels_are_validated`; R: `6 failed (no validation)`; G: pass; T: the owner-label rule makes containers attributable for cleanup without fixing a 3b naming scheme
- [x] ~~Legacy mode never falls back to container argv~~ — test: `test_legacy_mode_does_not_build_container_argv`; R: `DID NOT RAISE IsolationError`; G: pass; T: the mode check belongs in `_validate`, so no caller can bypass it
- [x] ~~Safety invariant rejects privileged, device, and raw-volume argv~~ — test: `test_assert_safe_argv_rejects_unsafe_options`; R: `AttributeError: assert_safe_argv`; G: pass; T: the builder now self-checks its own output, so the invariant cannot drift
- [x] ~~Prompt is control-character-free and size-bounded~~ — test: `test_prompt_is_bounded_and_control_free`; R: `DID NOT RAISE IsolationError`; G: pass; T: newlines are legitimate in prompts; only NUL and the 1,000,000-character ceiling are rejected

## Abandoned
