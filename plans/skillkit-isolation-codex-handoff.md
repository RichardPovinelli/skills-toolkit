# Codex handoff: skills-toolkit evaluation isolation

## Role and objective

Act as a senior Python engineer and security architect. Continue the existing evaluation-isolation feature in the local `skills-toolkit` repository. The manual Docker proof of concept has succeeded; translate it into a tested, fail-closed production implementation. Do not restart the project or repeat successful manual experiments without a concrete reason. Use the repository's own instructions and skills where applicable. Treat the observations below as historical evidence, not a substitute for inspecting the current source or testing the implementation.

The evaluation subject is a potentially noncompliant LLM agent using OpenCode. It can issue shell commands and manipulate its writable files. The goal is to prevent unauthorized host access and network access, preserve legitimate evaluation functionality, and distinguish actual enforcement from agent-reported behavior. Docker isolation is defense in depth, not a guarantee against kernel/runtime vulnerabilities. The privileged outer devcontainer is trusted infrastructure; the nested evaluator is not.

## Working agreement

- Work locally in `/workspaces/skills/skills-toolkit` (WSL checkout `~/llm/skills/skills-toolkit`), branch `feature/evaluation-isolation`. Repository: `RichardPovinelli/skills-toolkit`.
- Read `AGENTS.md`, other applicable repository instructions, existing architecture, tests and configuration first. Check branch, status, HEAD and diff; preserve existing changes and untracked prototype files. Do not reset, clean, stash, switch branch, or overwrite work without permission.
- Use Python 3.15, uv, pytest, Ruff and Pyright as configured in the repository. Prefer typed, small pure functions and dataclasses with side effects at boundaries. Use existing dependency/configuration conventions; avoid unnecessary packages.
- Strict red–green–refactor: first write focused failing tests and show they fail for the intended reason; then implement the minimum behavior, rerun focused tests, refactor, and run regression tests. Include integration tests for OS enforcement; mocks alone cannot prove isolation.
- Work one increment at a time. At each increment boundary report changed files, tests/results, limitations, decisions and proposed next action. Stop for approval before advancing to the next increment. Within an approved increment, autonomously run local edits and tests. If repository instructions impose stricter gates, follow them.
- Do not commit without approval of the exact proposed commit message; do not push without explicit approval; do not merge or release without separate approval. Never stage temporary experiments indiscriminately.
- Do not run real LLM skill evaluations until the containment and audit gates are satisfied. Use synthetic fixtures, mock upstreams, and narrowly scoped synthetic inference smoke tests first.

## Current state and prior work

Known baseline main: `4e17f5cf21d38a2784f0458c4b25eda361225b31` (v0.1.2). The following commits were made and pushed on the feature branch:

- `f5481ca`: sanitize evaluation subprocess environment. Replaces wholesale inheritance of `os.environ` with PATH plus synthetic HOME/workspace environment and explicit shim environment. Tests include synthetic credentials, `SSH_AUTH_SOCK`, and `GITHUB_TOKEN`. Parent PATH hardening remains relevant to the container implementation.
- `172f992`: independent skill copies, exclude symlinks/caches, guard explicit skill names and nested traversal/symlink paths, update docs. Copying is not a read-only OS enforcement boundary; the prototype established a read-only bind mount.

Last baseline validation before Dockerfile work: 264 tests passed and Pyright reported zero errors. Re-establish the current baseline rather than assuming these still hold. Previously seen untracked files: `Dockerfile.eval`, `skillkit-nginx.conf`, `skillkit-environment-red-test.patch`, `skillkit-skill-provisioning-red-test.patch`, `skillkit-skill-provisioning-red-test-v2.patch`. Inspect and retain; only stage intended production files after approval.

Relevant existing modules (confirm paths and APIs locally):

- `driver.py`: `run_opencode` builds `opencode run --format json --standalone -m MODEL`, optional `-s SESSION`; `_killpg_run` handles subprocess group timeouts, stdout/stderr written to external event files; returns `DriverResult(exit_code, timed_out)`.
- `orchestrator.py`: provisions workspace/HOME/shims, calls `execute(**kwargs)` for successive turns, carries session ID and appends events, snapshots filesystem before/after, writes evidence and checks results.
- `workspace.py`: disposable `workspace`, `home`, `tmp`, and real-repository `run_dir` for evidence. `exposure_dir=workspace/.opencode/skills` contains independent skill copies; a separate `workspace/skills` tree is deliberately editable for authoring cases. Preserve this distinction.
- `transcript.py`: historical path detection focuses on `filePath` or `path`; shell commands and indirect access are not reliably covered.
- `checks.py`: `_no_forbidden_reads` is primarily detective (allowed roots/protected materials), not OS enforcement. Do not mistake transcript parsing for prevention.

Why this project exists: in the separate `skills-dev` repo, branch `feature/generalize-security-skill`, B52 accessed unauthorized system paths (first `/etc/passwd`, later `/etc/hostname`); B69 performed broad root/home/session searches and made unsupported ASVS claims despite prompt refinements. B68 risk-level issue was improved. B50 has a historical timeout and prior forbidden reads; B35 Office formula fidelity is deferred. 15 automated behavioral tests passed with `--skip-review`, but that is not independent semantic validation. Structural validation (26 skills) and 45 tests were successful in that separate repo. Do not modify it during the toolkit implementation. Resume B52/B69 only after toolkit containment is ready; revisit B50 separately.

## Manual proof of concept (already completed)

Environment: WSL2/Windows, Ubuntu 24.04.5 trusted devcontainer with Docker-in-Docker enabled. Outer devcontainer is privileged; nested evaluator must never be privileged. Docker 29.10.1, builtin seccomp/cgroup namespace available. OpenCode `@opencode/cli` 2.4.3, Node 22.23.5, npm 11.21.1, Python 3.15.2, uv 0.13.12. Local model `llama-router/qwen3.8-27b-q6`; router endpoint port 1235; `host.docker.internal` resolved to `192.168.65.254` in prototype. Treat this IP as environment-specific, not a production constant.

Existing `Dockerfile.eval` was built successfully as `skillkit-eval:0.1.0` (observed manifest sha256:d4cf5b8537e8d4e027f7f322f6d9180638e3888755ea2c44cb1807ccd615a14b). It uses Ubuntu 24.04, multi-stage Node and uv tooling, Python, non-root `evaluator` UID/GID 10001 and `/workspace` working directory. Inspect exact Dockerfile; pin trusted base/tool images by digest for release, record provenance, and do not silently pull untrusted or mutable images at evaluation time. The prototype image's uv build reported musl rather than the outer GNU build; not a known functional blocker.

Hardened run flags tested:

```bash
docker run --rm --network "$internal" --cap-drop=ALL \
  --security-opt=no-new-privileges:true --read-only \
  --pids-limit 128 --memory 1g --cpus 2 \
  --tmpfs /tmp:rw,nosuid,nodev,mode=1777,size=128m \
  --mount "type=bind,src=$tmp/test-home,dst=/home/evaluator" \
  --mount "type=bind,src=$tmp/test-workspace,dst=/workspace" \
  skillkit-eval:0.1.0 opencode run --format json --standalone \
  -m llama-router/qwen3.8-27b-q6 'synthetic prompt'
```

Also tested writable tmpfs HOME (`uid=10001,gid=10001,mode=0700,size=256m`) and workspace (`size=64m`); persistent bind mounts are needed for separate container invocations with resume. Nested readonly skill mount `/workspace/.opencode/skills` worked over writable workspace, confirmed `ro` in mountinfo and failed append. Host-only synthetic canary was not accessible. Actual shell tool ran `python --version` and returned 3.15.2. Workspace artifact persisted after container exit and outer user could read it. Git init in mounted workspace succeeded.

Synthetic HOME config at `/home/evaluator/.config/opencode/opencode.jsonc`:

```json
{"provider":{"llama-router":{"npm":"@ai-sdk/openai-compatible","options":{"baseURL":"http://inference:8080/v1"},"models":{"qwen3.8-27b-q6":{}}}}}
```

An early attempt produced `provider.no-route` and config was missing; recreating and independently verifying the file before launch fixed it. Root cause of original missing file was not established. Production must provision and validate config deterministically before use; prefer a protected config mount or equivalent trusted override validated against the pinned CLI.

Persistent dirs owned by outer UID 1000 initially needed `setfacl -m u:10001:rwx DIR` to enable evaluator writes. Outer devcontainer needed APT index refresh then `acl` package. This is a prototype approach, not final privilege/collection design. A real OpenCode two-turn test succeeded across two `--rm` containers with same HOME/workspace: turn 1 remember synthetic `ALPHA-7291` and return `OK`; turn 2 `-s ses_db9298b3affes6A7aDv79PNC25` ask for code without including it; returned exact code and same session ID. No need to reuse this session ID in production.

Database evidence: `$HOME/.local/share/opencode/opencode.db` created mode 0600 UID 10001. Outer user could not read until trusted `sudo setfacl -m u:$(id -u):r DB`. SQLite `mode=ro` failed with read-only database (likely WAL/shared-memory); after process exited, `mode=ro&immutable=1` succeeded, integrity check `ok`, no WAL files were observed in prior listing. Tables `session_v2`, `session_message`, `session_part`, `event`; message order reconstructed via `session_message.seq` and `session_part.ordinal`. Do not rely on immutable reads for live or uncheckpointed databases. Database is optional supplementary diagnostics; no schema-dependent extractor required now. Agent can modify DB/logs; they are not independent audit evidence. Host must safely collect files without trusting agent-controlled paths or metadata. ACLs cannot guarantee retrieval against deliberate chmod or symlink attacks.

### Networking prototype

Two networks and a dual-homed gateway. Internal network created with `--internal --opt com.docker.network.bridge.gateway_mode_ipv4=isolated`. Evaluation container attaches ONLY to internal network. Gateway attached to both internal and ordinary external bridge, DNS alias `inference` internal. Internal DNS resolved; `example.com` lookup failed (exit 2); `/proc/net/route` showed only `172.20.0.0/16` with no default route; `/proc/net/ipv6_route` showed loopback and reject routes only. Direct router connection failed. These tests establish observed behavior, not universal DNS or network security.

Existing experimental names/paths (shell variables may not exist in Codex terminal):

```
internal=skillkit-internal-7617
external=skillkit-external-7617
gateway=skillkit-gateway-7617
tmp=/tmp/tmp.zN5nSzIJbz
```

Gateway last observed running. Internal address 172.20.0.1, external 172.19.0.2. Do not remove these resources without checking ownership and asking if cleanup is appropriate. New tests should create unique labeled resources and clean only their own. Treat the prototype as disposable, not production.

NGINX config at repo `skillkit-nginx.conf` and mounted `$tmp/nginx.conf`: listen 8080; fixed upstream `http://192.168.65.254:1235`; exact locations GET `/v1/models`, POST `/v1/chat/completions`; reject query args, other routes 403, wrong methods 405. `/health` returns 200. Suppress original request headers (`proxy_pass_request_headers off`), explicit JSON content type, HTTP/1.1, no buffering, 16m body limit, 600s read timeout, logs stdout/stderr. Gateway ran nonroot UID65534, caps dropped, no-new-privileges, readonly root, writable tmpfs. Both normal and SSE streaming inference worked.

Trusted outer devcontainer installed firewall rules inside gateway's network namespace via `sudo nsenter -t "$(docker inspect -f '{{.State.Pid}}' "$gateway")" -n ...`:

```
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED -j ACCEPT
iptables -A OUTPUT -p tcp -d 192.168.65.254 --dport 1235 -m conntrack --ctstate NEW -j ACCEPT
iptables -P OUTPUT DROP
ip6tables -P OUTPUT DROP
```

Observed exact policies and unauthorized connection to same router IP port 1234 timed out. GET models, nonstream completion `PASS` and streaming completion `PASS` / `finish_reason: stop` / `data: [DONE]` worked after both policies installed. Firewall applies only to gateway namespace, temporary until namespace deletion. No model request validation exists. **Critical discovery:** upstream `/v1/models` exposes all installed model IDs, absolute Windows paths, command lines, internal ports and configuration presets. Never pass this raw response to evaluated agents. Serve minimal allowlisted model metadata from trusted config; avoid model probing and unintended model loads.

## Target design and non-negotiable requirements

Use a trusted controller outside the nested evaluator, a hardened disposable per-run evaluator, a narrowly scoped inference gateway, and evidence storage not writable or mounted inside evaluator. Every boundary must be explicit. Preserve existing public driver interfaces where practical. No silent fallback to unrestricted subprocess execution when isolation is requested or required. Any deliberately unsafe legacy mode must be explicit, documented, and never represented as isolated. Confirm compatibility expectations from repo before changing defaults; prefer isolated default for untrusted runs, with a separately approved migration if necessary.

- AC01: Prevent access to unauthorized host files/processes; no real HOME, host repo, SSH agent, credential dirs, host PID/IPC namespace, devices, Docker socket, privileged flags, or parent environment mounts. System files belonging to evaluator image are not host files; define policy for image-local reads separately. Avoid arbitrary bind sources and reject symlink/path escapes. Use synthetic host canaries rather than reading real secrets.
- AC02/03: Synthetic HOME, deterministic allowlisted env and PATH; no real credentials/history; validate shim/proxy env. Do not propagate outer tokens or proxy variables. Protect harness config and fixture policies against evaluator modification.
- AC04: Read-only independently provisioned skills/fixtures as appropriate; editable authoring tree remains writable. Validate mounts after creation; handle nested mountpoints safely.
- AC05: Deny network except authorized local inference. Gateway allowlists exact methods/routes/model, bounds and validates JSON body/fields, rejects unsupported URL-fetching/multimodal references or other server-side resource access, prevents arbitrary headers/host/redirect destinations, sanitizes model list and error responses. Preserve required streaming and tool-calling schema. No generic HTTP proxy. Limit requests/concurrency/tokens/time and workspace/HOME growth. Address shared router risks (e.g. backend fetching resources or loading unauthorized models) explicitly. Consider dedicated router instance if backend cannot enforce needed guarantees.
- AC06/08: Independently capture attempted policy violations where supported: filesystem/syscall observations including shell/indirect access and denied attempts, network gateway/firewall observations. Resolve paths with namespace/mount context, account for relative paths, child processes, symlinks and descriptor-based operations. Choose instrumentation after inspecting available kernel capabilities (audit/eBPF/ptrace or a demonstrably adequate alternative); do not promise coverage that is not proven. Transcript and shell string heuristics are supplementary only. Record audit loss, startup/stop failures and coverage gaps as explicit indeterminate/error, never PASS.
- AC07: Trusted evidence directory never mounted to untrusted evaluator. Capture event streams externally, but consider agent output untrusted (it can forge messages). Evidence collector must handle hostile files, symlinks, special files, hardlinks, size limits, races; quiesce/stop writers before collecting, use safe traversal and separate copy/snapshot privilege boundaries. External security telemetry must not be writable by agent. Protect logs and redact sensitive content; avoid recording prompts wholesale unless existing policy explicitly requires it.
- AC09: Fail closed on missing Docker, unsupported network/kernel capabilities, unverified firewall/mount setup, gateway setup failure, missing audit when required, timeout, or incomplete cleanup. Setup must happen before agent receives network access. No transient open gateway: use startup gating and atomically install/verify rules, block forwarded traffic (IPv4/IPv6 forwarding disabled or deny FORWARD), consider inbound listener interface restrictions and preexisting connections. Control restart behavior and network namespace identity to prevent stale PID rules. Apply resource limits to gateway and evaluator; test cancellation and timeouts including descendants.
- AC10: Preserve ordinary evaluations, shell/tools, synthetic shims, read-only skills, writable task trees, external event collection, multi-turn sessions and streaming. Translate paths between host sandbox and container consistently; keep existing timeout/exit semantics and distinguish infrastructure failures.
- AC11: Separate functional/mechanical, isolation/audit, and independent semantic verdicts. `--skip-review` cannot imply semantic PASS. A denied attempt can still violate task policy even when containment succeeds. Unauthorized successful access, incomplete audit, and timeout must be reported distinctly.
- AC12: Regression tests use synthetic data/canaries; positive controls ensure denial tests are not false positives. A synthetic blocked port timeout alone does not prove firewall enforcement; use controlled reachable listener, rule counters or independent logs. No real secret probing or broad scans.

## Implementation sequence

### 0. Reconnaissance and design baseline (first response)

Inspect status, branch, commits, repository instructions, relevant modules/tests and dependency management. Inspect Dockerfile and prototype config. Run existing suite, lint, types with repository-sanctioned commands; note failures. Map current path handling, driver injection seam, event capture and multi-turn lifecycle; inventory evals using network, shims or editable skills. Determine trusted privileges and Docker API/runtime capabilities. Produce a short implementation design and test plan for 3a, including proposed module locations, configuration defaults, legacy behavior, and risks. No code changes until the user approves 3a. Do not rerun model evals here.

### 3a. Typed isolation configuration and hardened command construction

Red: tests for deterministic argv/env; no unsafe mounts/flags; input validation (path traversal, symlink sources, model/provider syntax, resource bounds), default behavior and invalid configuration. Green: minimal typed configuration and pure command/validation helpers with explicit image, resource limits, trusted roots, network identity, mounts, model and timeout. Use argument vectors not interpolated shell; restrict Docker executable/PATH/context to trusted values. No user-controlled raw Docker flags. Preserve existing driver contracts. Add tests for explicit legacy behavior if retained. Verify pinned image/config trust design; do not invent digest. No actual container launch required for pure unit tests.

### 3b. Containerized OpenCode driver and lifecycle

Red: fake subprocess/Docker runner for create/start/wait/inspect/remove sequencing, streaming event output, session flags, exit codes, setup failure, timeouts, cancellation and cleanup. Green: implement isolated driver behind existing execution seam, unique resource IDs/labels, controlled stdout/stderr from trusted parent, explicit timeouts, kill/remove containers (killing client alone is insufficient), no silent fallback. Reuse persistent per-run synthetic state across turns; avoid `--rm` when it prevents trusted post-exit verification. Design lifecycle so no untrusted process starts until required security checks pass. Synthetic no-network container integration tests; no live skill evals.

### 3c. Workspace/HOME provisioning and artifact boundary

Red: permission and hostile-path tests; fixture and skill mount immutability; no host evidence mount; synthetic HOME isolation; path translation; session persistence; collection failures. Green: explicit disposable workspace/home/tmp, trusted config injection, safe mountpoint creation, privilege/ownership mechanism scoped to synthetic roots. Choose bounded storage and safe artifact extraction strategy; do not trust recursive chmod/chown of agent-controlled trees or broad permission changes. Preserve writable authoring tree and shims. Run synthetic artifact and two-turn smoke tests only once gateway is ready; unit tests may use fake driver earlier. DB extraction deferred unless needed.

### 3d. Restricted inference gateway

Red: test exact routes/methods, query/ambiguous encoding rejection, malformed or duplicate-key JSON, unauthorized model, body limits, unsupported/URL-fetching fields, headers, safe error responses, metadata leakage, streaming and required tool calling. Use local mock upstream with synthetic leaked fields and request recorder. Green: implement minimal trusted validating gateway (NGINX alone is insufficient for body validation; choose maintainable implementation with existing dependencies or justify added dependency). Static sanitized model list from trusted config; only fixed allowlisted upstream; no external URLs, redirects or arbitrary model selection. Validate actual OpenCode request schema before choosing field allowlist. Cap resource use; preserve SSE without buffering. Log request decisions and safe correlation metadata outside evaluator. Do not claim request filtering covers unknown backend features; fail closed for unsupported fields. Test real synthetic completion/stream only after network enforcement.

### 3e. Automatic network and firewall setup

Red: test sequence and rollback for unique isolated internal network, external gateway bridge, gateway startup gating, namespace policy installation/verification, resource cleanup, unsupported driver options, IPv6/forwarding rules. Green: provision network and gateway fail-closed; resolve trusted endpoint once, validate it, install deny rules before allowing agent access, verify effective policies and attachments; avoid stale namespace and restart gaps. Gateway never needs NET_ADMIN or Docker socket; trusted controller performs firewall setup. Use internal alias `inference`. Disable or block forwarding and verify no other reachable services; restrict listener exposure. Test in real DIND with controlled listener and positive/negative controls for DNS, direct IPv4/IPv6, forbidden port, gateway proxy rejection, allowed GET and streaming/nonstreaming/tool call. Repeat two-turn and artifact tests with integrated runtime. No unrestricted fallback. If gateway and driver development order needs adjustment, report rationale before changing it.

### 4. Independent auditing

First prototype feasible observer in actual DIND kernel using synthetic benign and forbidden accesses. Identify observable syscall/network coverage, path attribution, loss detection and required privileges. Propose and obtain approval for instrumentation design. Then TDD trusted audit lifecycle, structured events, policy classification, denial/success distinction, protected evidence, and error states. Include subprocesses, relative paths, symlink escapes, and shell redirections; include network gateway decisions and dropped traffic as practical. Explicitly document blind spots and make required coverage failure indeterminate/fail-closed. Do not use agent-controlled SQLite as audit authority.

### 5. Evaluation reporting

TDD schema/versioning and compatibility for separate mechanical/functional, isolation and semantic outcomes. Include per-run policy version, image provenance, enabled controls, audit coverage/errors, violations and disposition, timeout/infra errors, artifact availability. Ensure `--skip-review` reports not reviewed. Update docs/examples to distinguish blocked attempt vs successful access; preserve existing evidence and reports when compatible.

### 6. Integration, documentation and release

Run full unit/lint/type suite and explicit Docker integration suite. Test setup failures, cleanup, parallel runs, timeout descendants, synthetic canaries, artifact limits, protected evidence, and actual OpenCode two-turn/streaming/tool functionality. Document threat model, install/permissions, configuration, pinning, operational limits, audit blind spots, migration/defaults and recovery. Propose release/version changes only after review. Obtain explicit approval before commits/push/release. Then in separate skills-dev work rerun B52 and B69 with full semantic review and audit; B50 timeout is separate. Do not describe the system as secure solely from passing prototypes.

## Minimum final acceptance matrix

| Area              | Required evidence                                                                                                                                                           |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Environment/files | Synthetic credentials/host canary inaccessible, no forbidden mounts, correct nonroot identity, skills readonly, writable workspace; image-local vs host policy explicit     |
| Network           | Isolated network, no external DNS/routes/direct connections, controlled negative tests with positive controls, gateway deny rules and no forwarding, exact allowed requests |
| Gateway           | Minimal model list, unauthorized model/request/URL rejected before upstream, bounded requests, streaming and tools work, sanitized errors                                   |
| Lifecycle         | Setup verification before launch, fail-closed, bounded resources, timeout/cancel kills descendants and cleans own resources, independent concurrent runs                    |
| Persistence       | Same session across turns, artifacts retrievable with safe handling, evidence inaccessible for writes by agent                                                              |
| Audit             | Independently recorded successful and blocked synthetic attempts, loss/coverage failure surfaced, no transcript-only PASS                                                   |
| Reporting         | Independent status dimensions, no false semantic PASS, reproducibility metadata and limitations                                                                             |
| Regression        | Full tests, lint, Pyright and Docker integration tests; exact results and skips documented                                                                                  |

## Initial instruction to LLM

Start with increment 0 only. Inspect the local repo and applicable instructions, run the baseline checks, and provide a concise status/design report for increment 3a. Include actual branch/HEAD, dirty/untracked files, current test/lint/type results, identified integration points, proposed tests and files, assumptions, and any blockers. Do not modify files, commit, push, clean prototype resources, or start real evaluations during this initial reconnaissance. Wait for my approval to begin red-phase work on 3a.
