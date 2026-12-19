# Proposed examples: DSH with Agent Substrate and kagent

Status: **proposal** (nothing shipped; no manifests, component or pin in this
document is applied by `make`, CI or a release).
Upstreams read for this proposal:

| Upstream | Ref | Why it matters |
| --- | --- | --- |
| [`agent-substrate/substrate`](https://github.com/agent-substrate/substrate) | `main` `c56d0674`, latest release `v1.0.1` | The runtime evaluated in [Substrate evaluation](../examples/dsh-agents-as-a-service/docs/substrate-evaluation.md). |
| [`kagent-dev/kagent`](https://github.com/kagent-dev/kagent) | `main` `68b2d19`, latest release `v1.0.1` | The Kubernetes agent control plane. |
| [`kagent-dev/substrate`](https://github.com/kagent-dev/substrate) | `v1.1.0-alpha1` | The Substrate line kagent v1 is built on — a **different** Substrate from the one above. |
| [`deepseek-ai/deepseek-harness`](https://github.com/deepseek-ai/deepseek-harness) | `dsh-v0.3.0-rc.1` | The upstream packaged by this repository (the historical image tag used for the evaluation below was `dsh-v0.3.0-rc.1-r2`). |

The published image was also exercised locally (Docker, `dsh-v0.3.0-rc.1-r2`,
index digest `sha256:9f2c8b6f20246731617e60c8da451bd08a59d4c5245974449a47494a20cb22d4`)
— see §2. That evidence, not inference, drives the proposals below.

## TL;DR

**kagent v1 is not the kagent this repository knew about.** It is no longer a
control plane that schedules `agent-sandbox` sandboxes: it is a
**Substrate-native** agent control plane that installs its own Substrate
(`kagent-dev/substrate`), stores sessions in PostgreSQL, and runs agent
processes as Substrate Actors. That makes it the only project here that offers
an actual agent control plane, and it changes both the integration surface and
the price of admission.

Three candidate examples are worth building:

| Example | What it proves | Effort | New repo dependencies | CI cost |
| --- | --- | --- | --- | --- |
| [1. `dsh-on-substrate`](#3-example-1-examplesdsh-on-substrate) | The published DSH image runs as a Substrate Actor with a durable workspace, snapshot fidelity and a gVisor boundary, with no Kubernetes Pod per user. | M | Substrate (upstream `v1.0.1`), `ate.dev` CRDs | New CRDs for server dry-run |
| [2. `dsh-kagent-harness`](#4-example-2-examplesdsh-kagent-harness) | A kagent `Harness` runs DSH as the agent runtime behind kagent's A2A API, UI and sessions — DSH as the engine of a multi-agent platform. | L | kagent, a new Go adapter component | New CRDs + component image build |
| [3. `dsh-kagent-tools`](#5-example-3-examplesdsh-kagent-tools) | DSH's own UI/agent consumes kagent's MCP endpoint: kagent-owned agents and Substrate-backed standalones become DSH tools. DSH stays the product. | S–M | kagent (and its Substrate) | None (agent-sandbox manifests only) |

**Recommendation:** build **1** and **3**, and treat **2** as a funded spike.
Example 1 produces the Substrate knowledge (golden snapshots, trust bundle,
egress, suspend) that example 2 needs; example 3 is the cheapest kagent
interop and the only one that keeps DSH's own UI and security model intact.
Example 2 is the most interesting strategic bet and the largest, most fragile
deliverable. The recommended build order is **1 → 3 → 2** (§7).

Do **not** port
[`examples/dsh-agents-as-a-service/`](../examples/dsh-agents-as-a-service/)'s
gateway to a Substrate backend yet: the golden-snapshot identity problem in the
[Substrate evaluation](../examples/dsh-agents-as-a-service/docs/substrate-evaluation.md#43-the-golden-snapshot-bakes-one-dsh-identity-into-every-clone)
is still unresolved and it decides the security model of that port.

---

## 1. What kagent v1 actually is

Kagent is a Kubernetes-native control plane for defining, compiling, running
and invoking agents. In v1 it is built around Substrate:

- **Kubernetes CRDs** (`api.kagent.dev/v1alpha3`): `Agent`, `AgentTemplate`,
  `Harness`, `SandboxTemplate`, `ModelConfig`, `ModelProviderConfig`,
  `RemoteMCPServer`, `EgressPolicy`.
- **Controller** (port `8083`): serves gRPC, gRPC-Web, A2A and MCP; owns the A2A
  gateway; reconciles CRDs into immutable *revisions*.
- **PostgreSQL**: sessions, A2A tasks/events, sandbox records, checkpoints.
- **Substrate**: runs the agent process and standalone sandboxes as Actors;
  snapshots and resumes them; enforces egress and injects model/MCP credentials.
- **UI** (port `8080`) and a **CLI** for agents, sessions and sandboxes.

Compilation is separated from execution: `Agent` + `AgentTemplate` + `Harness`
+ model/MCP/skills inputs compile to an immutable revision, which becomes a
Substrate `ActorTemplate` and a golden snapshot. A `Session` is an Actor; idle
sessions are suspended and resumed on the next A2A message. Credentials never
enter the runtime: the compiler turns `ModelConfig`/`RemoteMCPServer` Secrets
into destination-scoped egress bindings and the runtime only sees the literal
placeholder `kagent-credential-injected`.

### 1.1 Two Substrates, one ecosystem

| | Upstream | kagent's line |
| --- | --- | --- |
| Repository | `agent-substrate/substrate` | `kagent-dev/substrate` |
| Latest | `v1.0.1` | `v1.1.0-alpha1` |
| Installed by | `ate-setup` / `hack/create-kind-cluster.sh` | `kagent install` / Helm charts |
| Used by | Example 1 | Examples 2 and 3 |

They share the `go.ate.dev/substrate` API but are not interchangeable: kagent
replaces the module with its fork (`go/go.mod:516`) and depends on features the
upstream release does not have (private runtime network, sandbox guest,
bootstrap service). An example must pick one line and pin it; mixing them in
one cluster is out of scope.

### 1.2 The cost of admission

`kagent install` installs, in order: kagent CRDs → Substrate CRDs → Substrate
prerequisites (namespace label, CA pools, object-store credentials) → pod
certificate controller → bundled PostgreSQL → `substrate-atelet` DaemonSet →
Substrate control plane → kagent. Prerequisites beyond a recent Kubernetes
cluster:

- gVisor-capable workers and a `gvisor-default` `SandboxConfig` (or KVM for
  microVM); kagent does not install these;
- `ClusterTrustBundle` / PodCertificate support (a recent API server);
- an object-storage bucket for snapshots (bundled RustFS by default);
- a model provider API key;
- generous resources: upstream e2e runs on 8 vCPU with a 30-minute budget.

The Helm chart alone is not installable: it needs a prepared PostgreSQL, the
Substrate releases, the namespace label `ate.dev/api-access=true`, the
controller's SPIFFE ID in the router allowlist, and the
`PerTemplateSnapshotLocation` + `GoldenEgressPolicy` preview gates. The
supported path is the released `kagent` CLI.

### 1.3 Which DSH surface could integrate

DSH is an agent harness with a UI, not a library. Its programmatic surfaces are
(the published image was verified to contain all three profiles):

| DSH surface | Direction | Usable by kagent? |
| --- | --- | --- |
| `dsh --profile headless --json` | one-shot task, NDJSON events, `--session-id` resume | **Yes** — simplest BYO driver |
| `dsh --profile sdk` | stdio JSON-RPC 2.0: `session.prompt`, `session.resume`, `session.wait`, streaming events, approvals | **Yes** — best BYO driver |
| `dsh --profile acp` | ACP v1 over stdio | Yes, but needs an ACP client shim |
| `dsh web` (`/api` + `/api/remote.mux`) | richest API, launch-token → cookie auth | No — must be driven by a gateway |
| DSH MCP **client** | consumes stdio and Streamable HTTP MCP servers | **Yes** — DSH can call kagent |
| DSH MCP **server**, A2A, agent card | — | **Absent** (no such surface in DSH) |

Verdicts for the integration routes that look plausible on paper:

| Route | Verdict |
| --- | --- |
| DSH as a kagent **BYO `Harness`** | **Viable, needs a component.** The image must serve private A2A gRPC on `:80`, `/readyz` on `:8081`, fetch the bootstrap bundle, and use kagent's Postgres-backed TaskStore. kagent's `harness/claude` and `harness/codex` do exactly this for another CLI agent; a ~800-line Go adapter reusing kagent's public packages is the pragmatic path. |
| DSH image as a kagent **`SandboxTemplate`** | **Not viable.** kagent supplies the guest entrypoint (`kagent-sandbox-guest` from an image volume), serves only gRPC on `:80`, and publishes no ports. A Node web UI would never be reachable and the template has no startup command. |
| DSH image behind an **A2A subagent** | **Not viable.** DSH speaks no A2A; kagent v1 also only supports in-process Shared subagents (dedicated `agentRef` bindings are deferred). |
| **kagent MCP** as a DSH tool row | **Viable, cheapest.** DSH's MCP client supports `streamable-http` with headers; kagent exposes an authenticated `/mcp` that can list/invoke sessions, manage sandboxes, run processes and transfer files. |
| DSH **Web as a Substrate Actor** | **Viable with two caveats** (port 80, launch-token discovery) — the subject of example 1. |

---

## 2. Verified against the published image

Run locally with Docker against
`ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.3.0-rc.1-r2`. These are
the facts the proposals lean on; the commands are reproducible and can become
the basis of the examples' owner documentation.

| Check | Result |
| --- | --- |
| `node /app/lib/bin.js --help` | Launcher lists `web`, `headless`, `sdk`, `sdk-minimal`, `acp` profiles. |
| `… headless --help` | `--json`, `--session-id`, `--permission-mode`, `--approval-policy`, `--add-dir`. `dsh` is not on `PATH`; invoke `node /app/lib/bin.js`. |
| `… --profile headless --json "say hello"` (no key) | NDJSON `session` → `status` → `final`; clean `MISSING_CREDENTIAL` (`llm-deepseek: no API key for provider route "deepseek-official"`), exit 1. |
| `… --profile sdk </dev/null` / `… --profile acp </dev/null` | Both start and exit 0 on EOF — the profiles ship in the image. |
| `… web --no-open --host 127.0.0.1 --port 3080` | Prints exactly `dsh web: http://127.0.0.1:3080/?token=…` on stdout after boot; the readiness signal a supervisor can watch. |
| Non-root port 80 | Image user is `node` (uid 1000). Binding `:80` succeeded where `net.ipv4.ip_unprivileged_port_start=0`; kagent's own sandbox guest binds `:80` as uid 65532 inside the Substrate sandbox, so the pattern is established — but confirm in a real pod/gVisor before relying on it. |

Two consequences:

1. **A kagent BYO harness is realistic, not speculative.** The image already
   ships the SDK/headless surfaces a driver needs, and the NDJSON event model
   maps cleanly onto kagent's runtime event sink.
2. **DSH Web on Substrate must listen on port 80.** Substrate has no `ports`
   field; non-default ports require an HTTP `CONNECT` tunnel. The entrypoint
   honours `DSH_PORT=80`, and `DSH_PUBLIC_URL` controls the printed URL.

---

## 3. Example 1: `examples/dsh-on-substrate/`

> The smallest useful demonstration that the published image runs on Agent
> Substrate: one Actor, one WorkerPool, one durable workspace, no gateway.

### Goal and non-goals

Goals: DSH Web boots as a Substrate Actor on `:80`; its `DSH_HOME` lives on a
durable directory; the actor is reachable with `kubectl ate proxy actor`; the
example documents suspend/resume, snapshot fidelity and the gVisor boundary.

Non-goals: multi-tenancy, a browser gateway, memory-fidelity guarantees, and
replacing `agents-as-a-service`. It is the Substrate analogue of
[`minimal-single-tenant`](../examples/minimal-single-tenant/).

### Architecture

```mermaid
flowchart LR
    B["Browser"] -->|"localhost:8080"| P["kubectl ate proxy actor"]
    P -->|mTLS CONNECT| R["atenet-router"]
    R -->|"ate-target-actor"| A["DSH Actor :80"]
    A --> D[("/home/node/.dsh<br/>durableDir")]
    W["WorkerPool (gvisor)"] --- A
    A --> L["worker logs<br/>→ launch URL"]
```

### Layout

```
examples/dsh-on-substrate/
├── README.md
├── manifests/
│   ├── 00-prereqs.yaml            # Namespace + example labels
│   └── 10-workerpool.yaml         # ate.dev/v1 WorkerPool, gvisor class
├── config/
│   ├── actor-template.yaml        # protojson ActorTemplate (not a CRD)
│   └── dsh-profile.yaml           # optional DSH profile overlay
├── scripts/
│   ├── preflight.sh               # read-only: are Substrate CRDs/CLIs present?
│   ├── create-actor.sh            # atespace → template → actor → wait → print URL
│   └── cleanup.sh                 # delete actor, template, atespace
└── docs/
    └── architecture.md            # fidelity, networking, suspend, failure modes
```

`config/` exists because of a real contract wrinkle: **an `ActorTemplate` is
not a Kubernetes object**. It is protojson applied with
`kubectl ate create actor-template -f -`, so it has no `apiVersion`/`kind` and
cannot live under `manifests/` (CI's per-file server dry-run would reject it).
`docs/examples.md` should be amended to document a `config/` directory for
non-CRD inputs; the alternative — `*.yaml.example` — hides the example's main
object from review.

### Key configuration (sketch)

```yaml
# config/actor-template.yaml (protojson, digest-pinned at runtime by script)
metadata:
  atespace: dsh
  name: dsh-web
workerSelector:
  matchLabels: {workload: dsh-web}
containers:
  - name: dsh-web
    image: ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox@sha256:<resolved>
    command: ["/usr/local/bin/dsh-entrypoint"]
    env:
      - {name: DSH_PORT, value: "80"}
      - {name: DSH_PUBLIC_URL, value: "http://localhost:8080"}
      - {name: DSH_TRUSTED_HOSTS, value: "localhost"}
      - {name: DSH_PERMISSION_MODE, value: danger-full-access}
    wakeupProbe:
      httpGet: {path: /favicon.svg, port: 80}
      timeoutSeconds: 180
    volumeMounts:
      - {name: home, mountPath: /home/node/.dsh}
resources:
  limits: {cpuMillicores: 2000, memoryBytes: 4294967296}
snapshotConfig:
  goldenSnapshotConfig: {mode: GOLDEN_SNAPSHOT_MODE_DISABLED}
  preferredFidelity: SNAPSHOT_FIDELITY_VOLUMES
volumes:
  - name: home
    durableDir: {}
```

Decisions and why:

- **Port 80, `DSH_PUBLIC_URL` pointing at the local proxy.** The launch URL is
  printed with the proxy authority, so the tokenized URL works verbatim after
  `kubectl ate proxy actor dsh -a dsh 8080:80`.
- **`GOLDEN_SNAPSHOT_MODE_DISABLED` + `VOLUMES`.** Golden snapshots run the
  image once and probe for readiness; `/favicon.svg` returns 200 before DSH has
  loaded its plugins, so the default would risk freezing a half-booted Node
  process. `VOLUMES` keeps the workspace and `$DSH_HOME/.credentials.yaml`
  (cookie-signing secret) across suspend while avoiding that risk. A separate
  `manifests/optional/memory-resume/` overlay can document `MEMORY` fidelity
  with its shared-snapshot caveat.
- **`danger-full-access`.** DSH's inner bubblewrap/Landlock sandbox is not
  usable in this container shape (same reason as the existing example); the
  gVisor sandbox is the boundary. Document this prominently.
- **`automountServiceAccountToken: false`** is not expressible on an
  `ActorTemplate`; the equivalent property is the absence of K8s credentials in
  the sandbox (Substrate workers hold no SA token). The docs must say so.

### Scripts

- `preflight.sh`: `kubectl ate version`, Substrate CRD presence, `jq`, and the
  `dsh` example namespace. Read-only, exits non-zero with remediation.
- `create-actor.sh`: resolve the image tag to an index digest
  (`docker buildx imagetools inspect` or `crane digest`), substitute it into the
  template, create the atespace, apply the WorkerPool, create the template and
  actor, wait for `RUNNING`, then extract the launch URL from the worker pod
  logs (`kubectl logs -l workload=dsh-web` filtered to `dsh web: http`) and print
  it. Idempotent: skip existing objects.
- `cleanup.sh`: delete actor → template → atespace (never `delete -k`).

### Pins (versions.env additions)

```sh
SUBSTRATE_REPO=https://github.com/agent-substrate/substrate.git
SUBSTRATE_VERSION=v1.0.1
SUBSTRATE_COMMIT=<sha at v1.0.1>
SUBSTRATE_CRD_MANIFEST_SHA256=<sha256 of the pinned CRD bundle>
DSH_IMAGE_DIGEST=sha256:<index digest for the release>
```

### Verification

1. `make check` and `kubectl kustomize` (if an overlay is added).
2. On a kind cluster: `scripts/create-actor.sh`, then `curl -fsS
   http://127.0.0.1:8080/favicon.svg` through the proxy → 200 before the token
   exchange; open the printed tokenized URL and chat.
3. `kubectl ate suspend actor …` → `get actor` shows `SUSPENDED`; request the
   proxy again (router auto-resumes) and confirm the same token still works
   because `$DSH_HOME/.credentials.yaml` survived in the durable directory.
4. Cleanup leaves no actors, templates or atespaces.

### Risks

| Risk | Mitigation |
| --- | --- |
| Launch token lives in shared worker logs | Demo is single-actor; document it, and keep the log line out of reports. A gateway replaces this in a future variant. |
| DSH plugin load under gVisor | Spike first; if a plugin needs an unsupported syscall, record the set and pin a plugin profile. |
| Non-root binding `:80` in the sandbox | kagent's guest establishes the pattern; assert in `probe.sh` and document `setcap` fallback on a derived image if it fails. |
| Snapshot size of a real workspace | `VOLUMES` + workspace is the point; document a size expectation and a `durableDir` cleanup step. |
| CI cannot dry-run `WorkerPool` without `ate.dev` CRDs | New path-filtered CI job (see §6). |

**Effort:** ~1 week including scripts, docs and one cluster walkthrough.

---

## 4. Example 2: `examples/dsh-kagent-harness/`

> A kagent `Harness` whose runtime is DSH. A kagent `Agent` becomes a DSH agent:
> prompts arrive over A2A, kagent owns sessions/checkpoints/UI, DSH owns the
> agent loop and tools.

### Goal and non-goals

Goals: a digest-pinned derived image (`dsh` + a small Go adapter) that satisfies
kagent's BYO runtime contract; a `Harness`, `AgentTemplate` and `Agent` that
run on it; kagent CLI/UI/A2A driving a DSH agent end to end.

Non-goals: DSH's Web UI (kagent owns the UI and no extra ports are published),
kagent-native parity (compaction, memory, skills are kagent features BYO does
not get), and a forked kagent.

### Architecture

```mermaid
flowchart LR
    U["kagent UI / CLI / A2A client"] --> C["kagent controller<br/>A2A gateway, sessions"]
    C -->|"ActorTemplate"| S["Substrate (kagent's fork)"]
    S --> A["Actor: dsh-kagent-runtime<br/>A2A gRPC :80, /readyz :8081"]
    A -->|"stdio JSON-RPC"| D["dsh --profile sdk<br/>(agent loop, tools)"]
    D -->|"placeholder bearer"| E["Substrate egress gateway<br/>injects real key"]
    C --> P[("PostgreSQL: sessions, tasks")]
```

### Layout

```
examples/dsh-kagent-harness/
├── README.md
├── manifests/
│   ├── 00-prereqs.yaml            # Namespace, model Secret example, labels
│   ├── 10-harness.yaml            # Harness (byo): image, command, pool, snapshots
│   ├── 20-agenttemplate.yaml      # model ref, instructions, MCP tools
│   ├── 30-agent.yaml              # Agent → template + harness
│   └── 40-egresspolicy.yaml       # provider/MCP origins beyond the compiler's
├── runtime/                       # component: DSH BYO adapter
│   ├── Dockerfile                 # FROM published DSH image + adapter binary
│   ├── README.md                  # contract, config mapping, local test recipe
│   ├── go.mod, cmd/, internal/
│   └── ..._test.go                # event-mapping and driver tests
├── config/
│   └── dsh-profile.patch.yml      # model route, permissions, AGENTS.md seed
├── scripts/
│   ├── install-kagent.sh          # pinned kagent CLI/Helm, idempotent
│   ├── smoke.sh                   # A2A message → streamed answer
│   └── cleanup.sh
└── docs/
    └── architecture.md            # contract, session mapping, credentials, limits
```

The component image is published as
`ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox/dsh-kagent-harness/runtime`,
following the existing component-image rule; the base image is the release image
pinned by digest.

### The adapter (the actual work)

kagent's BYO contract is documented and has a working precedent: the
`harness/claude` adapter runs Claude Code as a native kagent runtime with the
same shape. A DSH adapter is smaller, because the image already ships the SDK
profile.

| Contract item | Implementation |
| --- | --- |
| Private A2A gRPC + JSON-RPC + agent card on `:80` | Serve with kagent's public `runtime/a2a` + `a2a-go` packages (the ~60-line `go/core/test/byoa2a` fixture is the minimal proof). |
| `/readyz` on `:8081` | Return 200 only after the bootstrap bundle is saved and a DSH SDK handshake succeeded. |
| Bootstrap bundle (`/data/kagent/bootstrap/bundle.pb`) | Reuse kagent's public bootstrap package; fail closed on digest/format mismatch. |
| TaskStore (PostgreSQL, versioned `UpdateTask` + `SettleTask`) | Reuse kagent's TaskStore client through the runtime builder; never keep task state in DSH. |
| Turn execution | Spawn one long-lived `node /app/lib/bin.js --profile sdk` per Actor; JSON-RPC `session.prompt` per A2A turn, `session.event` → `runtime.EventSink`, `session.wait` for quiescence; cancellation via `session.cancel`. |
| Continuation / session mapping | kagent `contextId` ↔ DSH `sessionId`, persisted under `/data` (kagent's continuation store pattern); a fork is a new context and must not resume the old DSH session. |
| Model credentials | Map the compiled model to a DSH provider route; kagent sets `OPENAI_API_KEY=kagent-credential-injected`, DSH sends it, the Substrate gateway swaps the real key. Honor `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` from the trust bundle (harness overrides are rejected by kagent). |
| Model/prompt/tools/MCP/skills | Materialize the ADK config into a DSH profile patch + `AGENTS.md` + `mcp-client` rows at boot. Model provider notes: kagent supports OpenAI (with `baseURL`), Anthropic, Azure, Gemini, Mistral, Bedrock and Ollama — DeepSeek is reached as OpenAI-compatible + `baseURL`. |
| Approvals / HITL | v1: `--approval-policy never` and document that headless has no approval channel. A later phase maps kagent deferred `input-required` onto SDK `approval/request`. |

Why `sdk` and not `headless`: the SDK profile gives structured model
selection, approvals, `session.resume` repair and streaming without a
process-per-turn rewrite; `headless --json` remains the fallback for a v0.

### Pins (versions.env additions)

```sh
KAGENT_VERSION=v1.0.1                 # CLI and both charts share the release
KAGENT_CHART_REPO=oci://ghcr.io/kagent-dev/kagent/helm/
KAGENT_SUBSTRATE_VERSION=v1.1.0-alpha1
KAGENT_CONTROLLER_IMAGE=ghcr.io/kagent-dev/kagent/controller:v1.0.1
KAGENT_UI_IMAGE=ghcr.io/kagent-dev/kagent/ui:v1.0.1
DSH_IMAGE_DIGEST=sha256:<index digest>
```

Supply-chain note: the kagent chart only accepts `repository`/`tag`, not a
digest, so the controller and UI cannot be digest-pinned through values. The
example must either pin tags and say so, or patch the rendered Deployments in a
`manifests/local/` overlay. Raise this upstream.

### Verification

1. `runtime/` unit tests: A2A task → SDK prompt mapping, NDJSON/JSON-RPC event
   translation, cancellation, resume-after-fork rejection.
2. `make check`; `go test ./...` in `runtime/`; component image build.
3. On a kagent-enabled kind cluster: `install-kagent.sh`, apply manifests,
   `kubectl get agent` → `Ready=True`; `smoke.sh` sends one A2A message and
   receives streamed text; `kubectl ate get actor` shows the session actor;
   suspend by idleness, send again, answer resumes.
4. Negative: wrong bootstrap digest fails readiness; missing secret leaves the
   Agent not Ready with the documented reason.

### Risks

| Risk | Mitigation |
| --- | --- |
| kagent v1 is young (alpha Substrate, no kagent↔Substrate support matrix) | Pin the CLI; document the exact tested trio; keep the example out of required CI until stable. |
| Adapter scope creep (800–1200 LOC) | Land in phases: v0 = headless `--json`, text + final only; v1 = SDK streaming/cancel; v2 = approvals and skills. |
| Credential placeholder mismatch | Spike one provider first (OpenAI-compatible `baseURL` to DeepSeek); assert the gateway injected header and that no real key is in the actor env. |
| Golden snapshot shared identity | BYO actors do not use DSH's browser auth, but DSH's `$DSH_HOME/.credentials.yaml` is still snapshotted into every session; if the SDK profile persists the credential store, disable it or pre-create the file deterministically. Verify in phase v0. |
| No DSH UI by design | State it in the first paragraph; users who want the DSH UI use example 3. |
| kagent install is not `kubectl apply` | `install-kagent.sh` wraps the released CLI; README lists the output of `kagent install --dry-run` as the auditable plan. |

**Effort:** ~2–3 weeks for the adapter + integration, plus a cluster budget.

---

## 5. Example 3: `examples/dsh-kagent-tools/`

> DSH Web as the product, kagent as the tool plane: DSH's agent gets an
> `mcp__kagent__*` toolset that creates Substrate-backed standalone sandboxes,
> runs processes, transfers files, and invokes kagent agents.

This is the only proposal that keeps DSH's UI, sessions and launch-token model
unchanged — the integration is one DSH profile overlay plus a secret.

### Architecture

```mermaid
flowchart LR
    B["Browser"] --> G["DSH Web (agent-sandbox)"]
    G -->|"MCP streamable-http<br/>/mcp + bearer"| K["kagent controller"]
    K -->|"standalone sandbox"| S["Substrate Actor (guest)<br/>proc/file API"]
    K -->|"invoke Session"| A2["kagent Agent (any harness)"]
```

### Layout

```
examples/dsh-kagent-tools/
├── README.md
├── manifests/
│   ├── 10-sandboxtemplate.yaml    # existing DSH template + mounted profile ConfigMap
│   ├── 20-sandboxwarmpool.yaml
│   ├── 30-claim.yaml
│   ├── 40-configmap.yaml          # cordis patch: mcp-client row + AGENTS.md instructions
│   └── 50-secret.yaml.example     # kagent MCP token placeholder
├── scripts/
│   ├── install-kagent.sh          # pinned kagent install (same script as example 2)
│   ├── preflight.sh               # MCP reachability + token presence
│   └── cleanup.sh
└── docs/
    └── architecture.md            # auth, tool surface, sandbox lifecycle, limits
```

The DSH side is a profile overlay:

```yaml
- id: mcp-kagent
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: kagent
    transport: streamable-http
    url: http://kagent-controller.kagent.svc:8083/mcp
    headers:
      Authorization: !!js '`Bearer ${process.env.KAGENT_TOKEN}`'
    toolCallTimeoutMs: 600000
    startupTimeoutMs: 120000
    failOnStartupError: true
```

plus an `AGENTS.md` fragment teaching the agent the sandbox workflow
(`create sandbox → run process → read output → transfer artifacts → delete`),
mirroring the MCP server's own `sandbox-task` prompt.

### Why this is the cheapest kagent proposal

- No new CRDs in `manifests/`: the DSH side is ordinary `agent-sandbox`
  objects, so the existing CI server dry-run already covers it.
- No component image, no Go code, no kagent CRDs in this repository.
- kagent is a prerequisite installed by script; the example is a DSH feature
  showcase (MCP row + instructions), which is exactly what this repository is
  for.

### Risks

| Risk | Mitigation |
| --- | --- |
| kagent's `/mcp` is a management endpoint | Never expose it; keep the controller ClusterIP; use a scoped token and document that it can create/delete sandboxes. |
| Token plumbing into DSH | Secret → mounted env via the profile overlay; the overlay references `process.env`, never a literal. |
| kagent MCP auth mode | kagent's default local controller auth is `insecure`; the example must state the production options (OIDC proxy) and gate on `preflight.sh`. |
| Tool behavior differences across kagent versions | Pin kagent; `startupTimeoutMs`/`toolCallTimeoutMs` are set explicitly; the README lists the tools observed. |
| Two platforms in one cluster | Document the split: DSH on agent-sandbox, kagent on its Substrate; no shared CRDs, no shared namespace. |

**Effort:** ~3–4 days.

---

## 6. Cross-cutting changes

### 6.1 versions.env

One block per upstream, never a literal in a manifest:

| Pin | Used by | Source |
| --- | --- | --- |
| `SUBSTRATE_VERSION`, `SUBSTRATE_COMMIT` | Example 1 | Upstream release tag + commit |
| `SUBSTRATE_CRD_MANIFEST_SHA256` | Example 1 CI | Pinned CRD bundle |
| `KAGENT_VERSION` (CLI, both charts) | Examples 2, 3 | kagent release |
| `KAGENT_SUBSTRATE_VERSION` | Example 2 | kagent release's embedded Substrate |
| `KAGENT_CONTROLLER_IMAGE`, `KAGENT_UI_IMAGE` | Example 2 manifests/overlay | Chart defaults (tags only) |
| `DSH_IMAGE_DIGEST` | Examples 1, 2 | Publishing workflow, per release |

`scripts/check-versions.sh` must learn the new names (or reject them—today it
would flag unused or stale pins); the release workflow must print the image
digest so `DSH_IMAGE_DIGEST` can be updated when preparing a release with
`make set-release`.

### 6.2 CI

- **Example 1 and 2 manifests** contain `ate.dev` and/or `api.kagent.dev`
  objects. The existing `manifests` job only installs agent-sandbox and Gateway
  API CRDs, so its per-file server dry-run fails on unknown kinds. Recommend a
  new path-filtered job — `ci-manifests-external.yaml` — that installs the
  pinned Substrate/kagent CRDs (`helm template` of the pinned charts, or the
  pinned CRD bundle) and dry-runs only `examples/dsh-on-substrate/manifests` and
  `examples/dsh-kagent-*/manifests`; the existing job skips those two prefixes to
  stay fast.
- **Example 2's component** needs a build+unit-test job (mirroring the gateway
  job): `go test ./...` in `runtime/`, `docker build` of the derived image, and
  a manifest render with the resolved digest.
- **E2E**: neither Substrate nor kagent install fits the current 25-minute
  `manifests` job or the `e2e-kind` budget. Do not add them to required CI.
  Provide `scripts/e2e-kind.sh` per example, like the existing example does,
  documented as manual.
- **`docs/examples.md`** must document the `config/` directory (non-CRD inputs)
  and the rule that examples needing an external control plane list it under
  "Needs" in `examples/README.md`.

### 6.3 Security decisions to make explicitly

1. **DSH's own auth stays a boundary or not.** Example 1 exposes one actor to
   one operator (fine). A multi-user Substrate backend reopens the
   [shared golden-snapshot identity](../examples/dsh-agents-as-a-service/docs/substrate-evaluation.md#43-the-golden-snapshot-bakes-one-dsh-identity-into-every-clone)
   issue; do not ship that without a decision.
2. **kagent's `/mcp` and controller A2A are management surfaces.** Examples must
   keep them ClusterIP and document token scope; never expose them through the
   exposure overlays.
3. **`danger-full-access` inside a gVisor sandbox** is the trade-off Example 1
   makes; it must be stated as loudly as the existing example states it for
   Pods.
4. **No secret literals.** Model keys live in kagent `ModelConfig` Secrets;
   kagent injects placeholders; DSH examples must never carry a real key in
   env, manifests or docs.

### 6.4 Documentation

- `docs/README.md`: add the new examples under "Example documentation" once
  they exist, and link this proposal until then.
- `examples/README.md`: one row per example with the literal path and "Needs".
- The Substrate evaluation's §4.3 stays the source of truth for the gateway
  decision; Example 1 is the evidence-gathering step it asks for.

---

## 7. Recommendation and sequencing

| Phase | Deliverable | Why this order |
| --- | --- | --- |
| 1 | Example 1 (`dsh-on-substrate`) | Cheapest proof that the image works on Substrate; produces the gVisor/port/snapshot/egress knowledge Example 2 needs. |
| 2 | Example 3 (`dsh-kagent-tools`) | Cheapest kagent interop, no CI or component risk, keeps DSH's product surface; validates kagent MCP auth and sandbox lifecycle. |
| 3 | Example 2 (`dsh-kagent-harness`) — **spike, then build** | Highest value if "DSH as a runtime under an agent control plane" is the goal; needs an 800–1200 LOC adapter and a kagent-enabled cluster. Time-box the v0 (headless, text-only) before committing to the full SDK mapping. |

**The strategic fork to decide first:** if DSH is the *product* users see, invest
in Example 3 and treat Substrate as the runtime underneath `agents-as-a-service`
once the identity problem is solved. If DSH is the *engine* another platform
drives, invest in Example 2 — and accept that kagent, not DSH, then owns the
user, the session and the UI.

**Not proposed:** porting the `agents-as-a-service` gateway to Substrate now
(blocked on §4.3 of the evaluation); a DSH MCP server (DSH does not implement
one); DSH as an A2A subagent (DSH has no A2A); using the DSH image as a kagent
standalone sandbox (the guest entrypoint replaces it and no ports are
published).

## 8. Open questions

- Can DSH bind `:80` as non-root inside a real Substrate gVisor sandbox, or does
  the example need a derived image with `setcap`?
- Does the SDK profile persist `$DSH_HOME/.credentials.yaml`, and would a golden
  snapshot then share one signing secret across sessions (BYO uses no browser
  auth, so this may be harmless — verify)?
- Which kagent model provider mapping is cleanest for DeepSeek: OpenAI provider
  with `baseURL` + `OPENAI_API_KEY` placeholder, or a custom provider through an
  AI gateway?
- Can kagent's chart be made digest-pinnable, or must the example patch rendered
  Deployments?
- Is the upstream `agent-substrate` v1.0.1 still the right base for Example 1, or
  should the example track `kagent-dev/substrate` so one Substrate line covers
  all examples?
- What is the minimum Kubernetes version for PodCertificate/ClusterTrustBundle,
  and which managed clusters satisfy it?
