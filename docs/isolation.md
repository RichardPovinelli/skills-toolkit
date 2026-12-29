# Isolation Architecture and Threat Model

For how to operate the runner, see the [eval developer manual](../README.md) and [Runner environments](runner-environments.md). This page explains what the isolation design protects, what it does not, and how to run it.

## Trusted and untrusted

| Trusted | Untrusted |
| --- | --- |
| The outer dev container and its Docker daemon | The evaluator container and everything the agent writes in it |
| The controller process that builds evidence | The agent's shell commands, files, and database |
| The evaluator image build chain and pinned digests | Model output, including apparent refusals, claims, and errors |
| The gateway policy configuration | Request headers, bodies, and model identifiers the agent sends |

Docker isolation is defense in depth, not a proof against kernel or runtime vulnerabilities. A compromised daemon, kernel, or image defeats these controls; the design assumes those remain intact.

## Boundaries

1. **Files.** The evaluator sees a disposable workspace and synthetic home under one controller-created root. Only four destinations are mounted: writable `/workspace` and `/home/evaluator`, read-only skills at `/workspace/.opencode/skills`, and read-only provider config. The controller owns the read-only trees and hands only the writable trees to the evaluator account. No host path outside the run root can be a mount source; symlinks, special files, hardlinked files, and `..` are rejected. The evidence directory must be disjoint from every mount source.
2. **Process.** The container runs non-root with a read-only root filesystem, all capabilities dropped, `no-new-privileges`, bounded PIDs, memory, and CPU, and no host PID, IPC, device, or Docker-socket access.
3. **Network.** The evaluator attaches only to a dedicated internal bridge with an isolated gateway mode, so it has no default route or external DNS. A dual-homed gateway is the only reachable service, published as `inference`.
4. **Gateway.** Only `/health`, `/v1/models`, and `/v1/chat/completions` exist, with exact methods and no query parameters. Request bodies are size-bounded, duplicate JSON keys are refused, unknown top-level fields are rejected rather than forwarded, and fields that ask a backend to fetch a resource are refused. The model list is built from trusted configuration, never proxied. Only the model identifier is checked against an allowlist, and only a validated body reaches the single fixed upstream. Client headers, including `Authorization` and `Host`, are discarded.
5. **Egress.** The gateway network namespace gets a default-deny policy: established traffic, then one new TCP flow to the resolved upstream address and port, then `OUTPUT DROP` for IPv4 and IPv6. The controller resolves and validates the upstream address once and passes the literal address to both the gateway and the firewall, so a DNS answer cannot redirect either.
6. **Evidence.** The controller writes evidence outside every mount. Artifacts are collected only after the container is removed, with `O_NOFOLLOW`, and under file-count and byte caps. The manifest is controller-written; an agent file of the same name is skipped.

## Setup ordering

No untrusted process starts until the required checks pass:

1. The image resolves to the expected content ID.
2. The network exists and is internal.
3. The gateway starts and answers healthy inside its own namespace.
4. The egress policy is installed and read back; any mismatch fails closed.
5. Only then is the evaluator container created.

A failure at any step removes exactly the resources this run created.

## Audit limits

Audit evidence comes only from controller-side channels: the lifecycle log, signed records from the container-local syscall wrapper, and a captured gateway decision log. Agent-written logs, transcripts, and databases are not audit authority.

Isolated runs launch a self-contained wrapper as the container's PID 1. The wrapper makes itself non-dumpable and traces only its own child process tree with unprivileged `ptrace`; it never attaches to another process, never uses host-wide or shared-host tracing, and needs no capabilities beyond the already-unprivileged container account. It records selected filesystem and network syscalls: opens of protected resources, writes or denied attempts on read-only mounts, and connection attempts. Ordinary image-local reads such as `/etc/passwd` are not host-file access and do not create events.

The controller generates a per-run audit key, passes it only to the wrapper, and verifies an HMAC on every record. The wrapper removes the key from the traced child's environment and blocks descendant access to its own environment and descriptors. Every wrapper run emits signed start and end markers; a killed, crashed, truncated, or unsigned log leaves syscall coverage incomplete and the run `INDETERMINATE`, never `OK`.

Gateway decision records come from the gateway container's logs after each turn, filtered by the turn start time and appended to `gateway.log`. An unavailable or ambiguous gateway lookup fails closed and leaves gateway coverage incomplete. Firewall drops are not established by that log.

Remaining limits:

- The syscall wrapper observes Linux x86_64 only and supports a bounded event budget; unsupported architectures and truncated logs fail closed.
- The collector records policy-relevant syscalls, not every syscall, and it does not observe kernel or runtime escapes or activity before tracing starts.
- Firewall drops and traffic rejected before reaching the gateway are not independently observed.

## Verdicts

`verdict.json` reports four independent dimensions:

| Dimension | Values | Meaning |
| --- | --- | --- |
| `functional` | `PASS`, `FAIL` | The mechanical checks over the run's evidence |
| `isolation` | `PASS`, `UNVERIFIED` | Whether the hardened controls were actually applied |
| `audit` | `OK`, `VIOLATION`, `INDETERMINATE` | Coverage-aware attempt evidence |
| `semantic` | `NOT_REVIEWED` or a reviewed verdict | Human or reviewer judgment |

`overall` is the weakest dimension, so `--skip-review` can never produce `PASS`, a blocked attempt is still a `VIOLATION`, and missing audit coverage yields `INDETERMINATE`. The legacy `report.json` is unchanged.

## Operating the isolated runner

```bash
# Tag the verified evaluator image ID locally, then build the gateway:
docker image tag sha256:<verified-evaluator-image-id> skillkit-eval-base:local
DOCKER_BUILDKIT=0 docker build --network=none --pull=false -f Dockerfile.gateway \
  --build-arg EVAL_IMAGE=skillkit-eval-base:local \
  -t skillkit-gateway:0.1.0 .

skillkit-isolation-network up \
  --run-id R1 \
  --image skillkit-gateway:0.1.0 \
  --upstream-ip 192.168.65.254 --upstream-port 1235 \
  --model qwen4-35b-a3b-ud@q6_k

skillkit-evals B52 --collection . --isolate \
  --image skillkit-eval:0.1.0 \
  --expected-image-id sha256:... \
  --network skillkit-int-r1-<suffix>

skillkit-isolation-network down --run-id R1
```

`--docker` selects the trusted client. Build the gateway only from a verified,
trusted evaluator image; its entrypoint receives the literal upstream and
provider-free model ID from the network provisioner. The model defaults to the
runner's local model, and must match the model used for the evaluation. The
offline build above uses Docker's legacy builder; other builders must be
configured to use the verified local base without pulling it.

### Requirements and limits

- The controller needs Docker access and non-interactive privilege for the namespace firewall (`sudo -n` in this environment). It needs the ability to set ownership on the sandbox, or a scoped ACL, before any container starts.
- Shims are not supported in container mode yet; those cases fail closed and must run on the host executor.
- `--isolate` remains opt-in. Changing the default is a separate migration decision.
- Registry digest pinning, image provenance attestation, and per-run concurrency limits across cases are release-increment work.

## What this is not

- Not a guarantee that a determined kernel or runtime exploit is contained.
- Not a substitute for reviewing the agent's output.
- Not a claim that every attempt is observed. Absence of an event is not evidence of absence of an attempt.
