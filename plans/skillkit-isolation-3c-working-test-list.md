# Increment 3c working test list — workspace/HOME provisioning and artifact boundary

Plan: `plans/skillkit-isolation-codex-handoff.md` (Implementation sequence, 3c).
Scope: evaluator-owned synthetic tree, safe mountpoint creation, mount topology
validation, trusted config injection, safe artifact collection with caps and a
manifest, and host/container path translation. Host execution path unchanged.
No live model calls; no gateway or network-setup changes.

## Current

- [ ] **Current** none — increment 3c behaviors are complete

## Pending
- [ ] Provider config is injected only into a controlled config directory — test: `test_prepare_mounts_injects_trusted_config`
- [ ] Evidence directory must be disjoint from every mount source — test: `test_evidence_must_not_overlap_mounts`
- [ ] Read-only mounts may not be ancestors of writable destinations — test: `test_read_only_mount_must_not_contain_writable_mount`
- [ ] Nested mount sources must exist and sit inside their parent source — test: `test_nested_mount_source_must_exist_inside_parent`
- [ ] Artifact collection skips symlinks and records them — test: `test_collect_skips_symlinks_and_records_them`
- [ ] Artifact collection refuses special files and bounds size and count — test: `test_collect_bounds_size_and_count`
- [ ] Artifact manifest records relative path, size, mode, and digest — test: `test_collect_writes_manifest`
- [ ] Paths translate between the host sandbox and the container — test: `test_translate_paths`
- [ ] A finished container turn collects artifacts outside the container — test: `test_turn_collects_artifacts_after_removal`

## Completed

- [x] ~~Synthetic tree ownership changes without following symlinks~~ — test: `test_chown_tree_follows_no_symlinks`; R: `ImportError: sandbox`; G: pass; T: injecting `chown` keeps the test root-independent while proving the traversal order
- [x] ~~Special files in the owned tree are refused~~ — test: `test_chown_tree_refuses_special_files`; R: none, already green because the lstat branch shipped with the first cycle; G: pass; T: FIFO refusal and a missing root are distinct failures
- [x] ~~Mountpoint sources are created and returned as the four mounts~~ — test: `test_prepare_mounts_creates_and_returns_mounts`; R: `AttributeError: prepare_mounts`; G: pass; T: destination order and read-only flags are both pinned, and the config subtree is excluded from chown- [x] ~~Provider config is injected only into a controlled config directory~~ — test: `test_prepare_mounts_injects_trusted_config`; R: `TypeError: config_content`; G: pass; T: write-once semantics and symlink refusal both fail closed before chown
- [x] ~~Evidence directory must be disjoint from every mount source~~ — test: `test_evidence_must_not_overlap_mounts`; R: `AttributeError: assert_evidence_disjoint`; G: pass; T: both directions matter, so containment is checked both ways
- [x] ~~Read-only mounts may not be ancestors of writable destinations~~ — test: `test_read_only_mount_must_not_contain_writable_mount`; R: `AttributeError: validate_topology`; G: pass; T: the check is source-based, because Docker resolves bind sources, not destinations
- [x] ~~Nested mount sources must exist and sit inside their parent source~~ — test: `test_nested_mount_source_must_exist_inside_parent`; R: `DID NOT RAISE`; G: pass; T: the parent must be the most specific containing destination, so nesting is computed rather than assumed
- [x] ~~Artifact collection skips symlinks and records them~~ — test: `test_collect_skips_symlinks_and_records_them`; R: `ImportError: artifacts`; G: pass; T: `O_NOFOLLOW` makes the skip race-resistant rather than merely lstat-filtered
- [x] ~~Artifact collection refuses special files and bounds size and count~~ — test: `test_collect_bounds_size_and_count`; R: `evidence2/big.bin` existed because the destination opened before the size check; G: pass after checking size first; T: partial copies are deleted, so a cap breach cannot leave truncated evidence
- [x] ~~Artifact manifest records relative path, size, mode, and digest~~ — test: `test_collect_writes_manifest`; R: `NameError: json`, then a umask-dependent mode assertion; G: pass after comparing the recorded mode to the source; T: a workspace `manifest.json` is skipped so the agent cannot forge it
- [x] ~~Paths translate between the host sandbox and the container~~ — test: `test_translate_paths`; R: `AttributeError: to_container`; G: pass; T: relative segments and paths outside every writable mount are rejected in both directions
- [x] ~~A finished container turn collects artifacts outside the container~~ — test: `test_turn_collects_artifacts_after_removal`; R: `TypeError: collect_into`; G: pass; T: `rm` precedes collection so no evaluator writer races the copy, and an overlapping evidence directory fails before `create`
## Abandoned
