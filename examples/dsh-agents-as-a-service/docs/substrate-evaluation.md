# Evaluating Agent Substrate as the runtime for DSH sandboxes

Status: **evaluation** (no manifests shipped; nothing here is deployed by the example).
Upstream: <https://github.com/agent-substrate/substrate> — Apache-2.0, latest
release `v1.0.1`, read on `main` at
[`c56d0674`](https://github.com/agent-substrate/substrate/tree/c56d067497f21a2ef9bbad10fa4d0bfefb1ad625)
(2026-11-24).

Related: [agentgateway evaluation](agentgateway-evaluation.md). The two overlap:
agentgateway is one of Substrate's supported dataplanes, and `substrateIngress`
is the feature that evaluation called out as "built for a different actor
runtime than agent-sandbox". Substrate *is* that runtime.

Follow-up: [kagent and Substrate example proposals](../../../docs/kagent-substrate-examples.md)
turn this evaluation into three candidate examples, including the
`dsh-on-substrate` example that gathers the evidence §4 asks for.

## TL;DR

**Substrate is the only runtime in this space that fixes the two real weaknesses
of the shipped platform — a 240 s wake budget and a pod that is not a hardened
multi-tenant boundary — but it cannot host DSH Web as-is, and the fix for the
second one is already available here for free (`runtimeClassName: gvisor`).**

| # | Role | Verdict | Why |
| --- | --- | --- | --- |
| 1 | **Egress credential injection + per-actor identity** (borrow the design, keep `agent-sandbox`) | **Recommended, separate concern** | Removes the shared `dsh-provider-keys` Secret from every sandbox and gives per-actor outbound identity. Substrate is the best reference for the pattern; the idea does not require adopting the runtime. |
| 2 | **Replacement runtime: one actor per user, memory-resume** | **Spike, not a plan** | Would cut wake from minutes to sub-second and make gVisor the default. Blocked by no Secret/env injection, golden-snapshot identity, readiness probing, a Python↔gRPC control plane, and snapshot cost for GB workspaces. |
| 3 | **Isolation boundary only** | **Already available cheaper** | The example already ships a commented `runtimeClassName: gvisor`. Substrate adds nothing to isolation that a RuntimeClass does not. |
| 4 | **Drop-in replacement for `dsh-gateway`** | **Not viable** | Substrate has no browser ingress and no per-actor DNS. Every request needs mTLS plus an `ate-target-actor` header, and lifecycle control is gRPC-only. The gateway stays. |

The sharpest finding is this: **Substrate's headline feature (memory snapshot
and resume) freezes DSH's boot-generated identity into every clone of a
template.** Today DSH mints a random launch token per process and a browser
cookie signing secret in `$DSH_HOME/.credentials.yaml`; a golden-snapshot actor
restored from the same template inherits both, so all users land in one shared
DSH authentication domain. The fix is a DSH change, not a Substrate config
change — see §4.3.

---

## 1. What Agent Substrate is

- **Actor**: a stateful workload instance addressed by `(atespace, name)`. It has
  no Kubernetes Pod of its own and moves between workers over its lifetime.
- **ActorTemplate**: immutable blueprint — digest-pinned OCI image(s), command,
  literal env, volumes, `wakeupProbe`, resources, snapshot fidelity. Not a CRD;
  it lives behind the gRPC API.
- **WorkerPool / Worker**: a `WorkerPool` CRD renders a Deployment of warm,
  pre-started worker pods; actors are multiplexed onto them and several actors
  can share a worker up to its capacity.
- **Suspend / resume**: idle actors are checkpointed (durable volumes, rootfs
  writes, optionally process memory) to object storage and their worker freed;
  a request or `ResumeActor` restores them. Fidelity is a *ceiling*
  (`SNAPSHOT_FIDELITY_MEMORY` is best-effort and can fall back to rootfs or
  volumes only).
- **Sandbox classes**: `gvisor` (`runsc`) or `microvm` (Cloud Hypervisor). Plain
  Linux containers are **not** supported; gVisor is mandatory.
- **Identity**: every actor gets a short-lived SPIFFE X.509 certificate, but the
  workload never holds it — `atunnel` requests and keeps it, and only the egress
  gateway can mint actor JWTs.
- **Egress**: default-deny. Every actor TCP connection except DNS is redirected
  to a policy enforcement point; credentials are injected into approved
  outbound requests *outside* the sandbox.
- **Control plane**: gRPC `ate-api-server` (PostgreSQL required), `atelet`
  DaemonSet, `ate-controller`, `atenet-router` / `atenet-egress` (Envoy or
  agentgateway dataplane), `ate-idp-server`, plus object storage for snapshots.
- **Status**: self-declared 1.0 with API/CLI/config compatibility commitments;
  single Kubernetes cluster only; the project still describes itself as "VERY
  young".

## 2. The mapping, construct by construct

| This platform today (`agent-sandbox`) | Substrate equivalent | Verdict |
| --- | --- | --- |
| `SandboxTemplate` (`manifests/base/10-sandboxtemplate.yaml`) | `ActorTemplate` (gRPC, not a CRD) | Similar shape, fewer knobs: no `envFrom`, no init containers, no K8s probes |
| `SandboxWarmPool` (2 replicas) | `WorkerPool` CRD | Equivalent intent; workers are shared and pre-booted |
| `SandboxClaim` per user | `Actor` per user | Equivalent; actor starts `SUSPENDED` and resumes on first request |
| Per-sandbox headless Service + `serviceFQDN` | No Service, no DNS. `ate-target-actor: <atespace>/<actor>` header through `atenet-router`, mTLS required | Gateway must become the router client |
| `operatingMode: Suspended` (pod deleted, PVC kept) | `SuspendActor` → snapshot; `ResumeActor` restores | Stronger (memory) but not graceful; in-flight requests are cancelled |
| PVC per user | `durableDir` volume, snapshotted with the actor; per-actor CSI volumes are preview-only | Similar durability, different cost model |
| `pods/log` scrape for the DSH launch token | Nothing per actor — logs come from worker pods shared by many actors | Handshake must be redesigned (§4.3) |
| K8s RBAC on claims/sandboxes/pods/log | gRPC control plane + `podCertificate` identity for router ingress | New client stack in the gateway |
| `runtimeClassName: gvisor` (opt-in, commented) | gVisor by default (`sandboxClasses`) | Good, but obtainable today |
| Shared `dsh-provider-keys` Secret via `envFrom` | No Secret references at all; per-actor `EgressPolicy` + credential injection | Biggest semantic gap |
| Provisioning/wake in `gateway.py` | `CreateActor` / `ResumeActor` / `SuspendActor` / `DeleteActor` | Same lifecycle, different API |

## 3. What is genuinely better for this platform

### 3.1 Wake latency and memory continuity

The current example suspends a sandbox by deleting its pod and keeps the PVC.
Every resume is a cold DSH boot; the template's own comment budgets
"tens of seconds", and
[`WAKE_TIMEOUT`](../manifests/base/50-gateway.yaml) is 240 s. Substrate advertises
<500 ms resume and 500+ activations/s from a RAM snapshot. The closest
precedent is Substrate's
[Jupyter demo](https://github.com/agent-substrate/substrate/blob/c56d067497f21a2ef9bbad10fa4d0bfefb1ad625/demos/jupyter/README.md):
an unmodified interactive web app on port 80, `MEMORY` fidelity, browser
requests auto-resuming it through the router. Structurally, DSH Web is the same
kind of workload — a long-lived Node server with a UI, SSE and WebSockets — so
the demo is the right reference point, not the terminal-only agent demos.

### 3.2 The isolation boundary becomes real

The example is explicit that `DSH_PERMISSION_MODE=danger-full-access` is a
concession: DSH's inner command sandbox has no usable backend in the pod, so
**the pod is the boundary**, and the docs say plainly that this "is NOT a
hardened multi-tenant boundary on a shared kernel". Substrate makes gVisor or a
microVM mandatory, which turns that concession into a VM-grade boundary. The
cheap alternative is to uncomment `runtimeClassName: gvisor` (already documented
in [optional hardening](optional-hardening.md)) and pay for a gVisor node pool —
no new runtime needed.

### 3.3 Secrets stop entering the sandbox

Today every sandbox mounts `dsh-provider-keys` and the DSH process reads real
provider keys into its memory; an agent with `danger-full-access` can read them
(and `.credentials.yaml`). Substrate's design instead keeps the actor
credential-free: the actor sends a placeholder header, the egress gateway
replaces it with a secret fetched from a credential provider that only the
gateway can reach. A DSH `EgressPolicy` would look like:

```yaml
rules:
  - https:
      hostnames: ["api.anthropic.com"]
      effects:
        replaceHeaders:
          - header: x-api-key
            credentialUri: ate-secret://k8s.io/default/ns1/dsh-provider-keys/anthropic-key
  - https:
      hostnames: ["api.openai.com", "api.deepseek.com", "integrate.api.nvidia.com"]
      effects:
        replaceHeaders:
          - header: Authorization
            prefix: "Bearer "
            credentialUri: ate-secret://k8s.io/default/ns1/dsh-provider-keys/openai-key
```

Caveats from upstream: header replacement only (no query/body injection), MITM
is required for any effect, WebSocket egress is rejected, DNS resolves only
policy-listed names, and grants are atespace-scoped, never per actor. The actor
also needs the egress trust bundle for Node to trust the MITM certificate
(`NODE_EXTRA_CA_CERTS`). DSH itself would still have to be changed to send
placeholder keys and never persist real ones.

### 3.4 Density

A warm worker hosts multiple actors and snapshots idle ones out of memory; the
project's demo multiplexes ~250 stateful actors over 8 pods. Current platform
density is one pod per user with a 2-replica warm pool; idle users cost nothing
only after the gateway suspends them, and the suspend path is a pod delete.

## 4. Where it does not fit (hard mismatches)

### 4.1 No Secret or env injection into the actor

Actor env is literal `value` entries only; `envFrom`/`valueFrom` do not exist.
The provider-keys Secret cannot ride into the actor, and the template does not
support init containers to materialize one. Provider credentials have to move to
egress injection (§3.3) or stay out of the runtime entirely.

### 4.2 Readiness probing does not match DSH's readiness signal

Substrate has no Kubernetes readiness probe. A container may declare one
**one-shot `wakeupProbe`**; `ResumeActor` blocks until it returns 200, and a
golden snapshot is taken right after it passes (upstream warms up 20 s only when
*no* container declares a probe). DSH's actual readiness signal is its stdout
line `dsh web: <url>?token=...`, which upstream publishes only after the Loader
tree settles and the web server exists. `/favicon.svg` returns 200 as soon as
the HTTP listener binds, i.e. earlier. Pointing `wakeupProbe` at
`/favicon.svg` risks freezing a half-initialized Node process into the golden
snapshot. A correct variant needs a small wrapper (or a second container in the
actor) that watches for the readiness line and only then serves the probe
endpoint. A wakeup that times out does not merely delay the request: the actor
moves to `CRASHED`, and it must be reverted to its last snapshot before it can
resume. The repository owns the image ([Dockerfile](../../../Dockerfile)), so
this is feasible, but it is a real change to the main artifact.

### 4.3 The golden snapshot bakes one DSH identity into every clone

Verified against upstream DSH and Substrate:

- The launch token is generated per process with `randomBytes`
  (`packages/client/connection/src/browser-auth.ts`), and the browser cookie
  signing secret is persisted in `$DSH_HOME/.credentials.yaml` — inside the
  durable volume that the golden snapshot captures.
- A golden snapshot is created by running the image once, probing it, and
  snapshotting RAM + volumes; every actor created from that template starts
  from that snapshot. There is no per-actor re-generation on first resume.

Net effect: every user's DSH shares the same launch token and the same cookie
signing secret. A browser cookie minted for user A's DSH is cryptographically
valid at user B's DSH, and the "one-time launch token" stops being one-time.
That is survivable only while `dsh-gateway` is the sole path to any actor and
never lets a user select an actor name (it routes session → user), i.e. the
gateway would become the entire authentication boundary — exactly the trade the
Jupyter demo makes by running with `--ServerApp.token=''`.

Options, all imperfect:

1. **Accept it** and make the gateway the only boundary, retiring the DSH
   launch-token handshake (§5). Needs a deliberate, documented security
   decision; the current docs treat DSH's own auth as a real layer.
2. **Disable golden snapshots** (`GOLDEN_SNAPSHOT_MODE_DISABLED`) and cold-boot
   per actor, so DSH generates its own secrets. This gives up the memory-resume
   advantage, which is the reason to adopt Substrate at all.
3. **One atespace per user**, each with its own template and therefore its own
   golden snapshot. Per-user golden creation costs roughly a cold boot per
   signup, and destroys the warm-pool economics.
4. **Upstream DSH change**: allow the browser-session signing secret (and a
   launch-token bypass when fronted by a trusted authenticator) to be supplied
   externally. Substrate could then mount it as a `systemInfo`/`durableDir` file
   seeded per actor — but today nothing can seed a per-actor file *before* the
   restored process reads it.

This is the single issue that determines whether a Substrate backend is
viable. It should be answered before any implementation work.

### 4.4 Ingress is mTLS plus a routing header, with a global allowlist

There is no per-actor Service and no browser-facing listener. Clients send
`ate-target-actor: <atespace>/<actor>` to `atenet-router`, presenting a SPIFFE
client certificate; the router's allowlist is global ("any ID on the allowlist
may use the ingress router to contact any actor"). The upstream docs name the
exact pattern this platform already has: *"browser-based and other fixed clients
connect through a user-controlled reverse proxy that authenticates to
`atenet-router` and sets `ate-target-actor` from trusted configuration or
authenticated request context"* — that proxy is `dsh-gateway`. Concretely the
gateway needs a `podCertificate` projected volume, its SPIFFE ID in
`--ingress-allowed-spiffe-ids`, and a per-request header set from its own
session table. That is tractable, but it is a new trust path and new RBAC, not
a configuration change.

### 4.5 The actor serves port 80, not 3080

`ActorTemplate` containers have no `ports` field. Non-default ports require an
HTTP `CONNECT` tunnel (HTTP(S) only), which the gateway would have to implement
for every request. The simple path is to run DSH with `DSH_PORT=80` (the
entrypoint already accepts it) and keep the image's `EXPOSE 3080` irrelevant to
this backend.

### 4.6 No idle sweep, and suspend is not graceful

Substrate has no built-in idle detector; the caller decides when to suspend,
exactly as `gateway.py` does today. But `SuspendActor` **cancels in-flight
requests** rather than draining, and open WebSocket/SSE streams die with the
connection. The gateway would need to suspend only when no browser is attached,
and the SPA must reconnect; whether DSH's client reconnects a raw WebSocket (as
opposed to EventSource) is unverified. Two upstream timeouts also matter:
streaming and long-running requests are supported (max request duration is
disabled by default) but the Envoy route timeout defaults to 5 minutes and must
be raised for long-lived tunnels; WebSocket upgrades are explicitly supported
on ingress.

### 4.7 Workspace size versus snapshot cost

A per-user DSH workspace is not a small agent state: repositories, `node_modules`,
downloaded artifacts. Substrate snapshots the durable volume on every suspend
and uploads to object storage; a multi-GB workspace means multi-GB snapshot
churn per idle user. CSI external volumes (preview, disabled by default) are
*not* captured in snapshots and are deleted with the actor, which avoids churn
but makes the workspace a node/driver-dependent attachment and removes it from
the portability story. Neither option has been measured for DSH-sized
workspaces; this is a cost/latency question that needs a benchmark, not an
opinion.

### 4.8 Operational footprint

Adopting Substrate adds PostgreSQL, an object-storage bucket, a node DaemonSet
with `SYS_ADMIN`/`NET_ADMIN`, gVisor assets, a sandbox-class/asset cache, the
controller, the API server, the router and egress gateways, and a separate gRPC
control plane — on top of whatever serves snapshots. The current example needs
one upstream controller and a warm pool. Node prerequisites (gVisor, kernel
neighbour table size beyond ~1000 sandboxes) also constrain which clusters can
run it. Multi-arch is fine: Substrate publishes `linux/amd64` and `linux/arm64`.

### 4.9 Control-plane client gap

The `ate-api-server` is gRPC-only. There is no REST/JSON gateway and no public
client package (`internal/ateclient` is internal; `pkg/client` is only the
generated Kubernetes clients for the CRDs). `dsh-gateway` is Python, so a
Substrate backend needs generated Python stubs from `api/ateapi/v1/ateapi.proto`
(or a small Go sidecar). Also, the current launch-token handshake reads
`pods/log`; Substrate has no per-actor pod, so that mechanism disappears
entirely — consistent with §4.3, which recommends retiring the handshake in this
backend.

## 5. What a Substrate backend would look like

Illustrative only — not shipped, not added to `versions.env`.

```yaml
# ActorTemplate (protojson-shaped, created through the gRPC API / kubectl ate)
metadata:
  atespace: dsh
  name: dsh-web
workerSelector:
  matchLabels:
    workload: dsh-web
containers:
  - name: dsh-web
    # Must be pinned by digest; versions.env would gain a DSH_IMAGE_DIGEST.
    image: ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox@sha256:<digest>
    env:
      - {name: DSH_PORT, value: "80"}
      - {name: DSH_PERMISSION_MODE, value: danger-full-access}
      # Readiness/token wrapper: serves a probe only after DSH's own
      # "dsh web: ...?token=" line, and exposes the token to the platform.
    wakeupProbe:
      httpGet: {path: /readyz, port: 81}
      # ResumeActor blocks until 200; the 30s default is shorter than a DSH
      # cold boot, and a wakeup that times out crashes the actor.
      timeoutSeconds: 180
    volumeMounts:
      - {name: home, mountPath: /home/node/.dsh}
resources:
  limits: {cpuMillicores: 2000, memoryBytes: 4294967296}  # 2 CPU / 4 Gi
snapshotConfig:
  preferredFidelity: SNAPSHOT_FIDELITY_MEMORY
volumes:
  - name: home
    durableDir: {}
```

```yaml
apiVersion: ate.dev/v1
kind: WorkerPool
metadata: {name: dsh-web, namespace: dsh-demo}
spec:
  replicas: 2
  workerImage: <substrate worker image>
  sandboxClasses: [{name: gvisor}]
  template:
    resources:
      limits: {cpu: "4", memory: 6Gi}
      requests: {cpu: "1", memory: 6Gi}
```

Gateway changes, in dependency order:

1. **Control-plane client**: generated stubs for `Control` (`CreateActor`,
   `ResumeActor`, `SuspendActor`, `DeleteActor`, `GetActor`, `ListActors`,
   `CreateActorEgressPolicy`), replacing the Kubernetes claim calls.
2. **Router ingress**: target `https://atenet-router.ate-system.svc` with the
   `ate-target-actor` header from the session table, using the projected
   `podCertificate`; preserve the browser `Host` (DSH Host/Origin fencing relies
   on it and `DSH_TRUSTED_HOSTS` already exists for that).
3. **Readiness/handshake**: replace the `pods/log` scrape with whatever the
   wrapper exposes (a token per actor, or a shared token if §4.3 option 1 is
   chosen).
4. **Sweeper**: keep the idle policy; call `SuspendActor` only when no browser
   stream is attached, and expect clients to reconnect after resume.
5. **Exposure/session layer**: unchanged. This is the part of `dsh-gateway` that
   Substrate does not touch.
6. **Recreate/delete semantics**: map to `DeleteActor` + `CreateActor`;
   `RevertActor` is the nearest analogue of "start fresh" but reverts to the
   last snapshot, not to an empty workspace — verify against the product
   meaning of `/recreate`.

## 6. Spike plan (time-boxed, throwaway)

Falsify the expensive assumptions before writing platform code. Each step has a
kill criterion.

1. **Boot DSH as an actor on kind**: Substrate quickstart, one `ActorTemplate`
   for the published `dsh-v0.3.0-rc.1-r2` image with `DSH_PORT=80`. *Kill:* DSH
   cannot start under `runsc` (bubblewrap/userns assumptions, Node native
   modules), or the actor cannot be created without a digest-pinned image we do
   not publish yet.
2. **Prove the readiness problem and fix it in a wrapper**: confirm
   `/favicon.svg` passes before the `dsh web:` line, then close the gap.
   *Kill:* no reliable readiness signal can be exposed without forking the image.
3. **Measure suspend/resume with a real workspace**: 1 GB and 5 GB synthetic
   workspace, `MEMORY` fidelity, `kubectl ate suspend` then request.
   *Kill:* suspend+upload takes minutes or cost per idle user is worse than the
   current pod-per-user model.
4. **Prove memory fidelity survives Node**: suspend mid-session, resume, check
   that a browser cookie survives and the UI reconnects over WS/SSE. Note the
   fidelity fallback rate. *Kill:* restored Node crashes, or sessions are lost
   in practice.
5. **Prove the gateway path**: mTLS + `ate-target-actor` through
   `atenet-router`, HTTP and WebSocket upgrade, with two users on two actors.
   *Kill:* WebSocket upgrade or SSE does not survive the router's timeouts, or
   cookie→actor routing cannot be made safe with a global allowlist.
6. **Prove credential injection for one provider**: egress policy + MITM trust
   bundle + a DSH build that accepts placeholder keys. *Kill:* DSH cannot be
   made to stop reading real keys, or Anthropic's `x-api-key` path cannot be
   injected cleanly.

If steps 1–5 fail, the answer is "keep `agent-sandbox`, add gVisor and an egress
proxy". If they pass, §4.3 still has to be decided by the product owner.

## 7. Recommendation

1. **Do not change the shipped runtime now.** The example works, the CI covers
   it, and the two headline wins are either obtainable cheaper (gVisor) or
   blocked on a DSH change (memory resume + identity).
2. **Borrow the egress idea independently.** The platform's largest real gap is
   one shared provider key with no per-actor separation or spend control. That
   problem is solvable today with an egress proxy in front of provider APIs
   (the [agentgateway evaluation](agentgateway-evaluation.md) already
   recommends the same role), and Substrate's credential-injection design is a
   good specification to copy.
3. **If a Substrate spike is funded, fund it as a runtime experiment, not as a
   migration**, with the six kill criteria above and a two-week box.
4. **Revisit when** any of these becomes true: DSH accepts an externally
   supplied browser-session secret and a trusted-authenticator mode; DSH
   exposes a real readiness endpoint; Substrate supports per-actor secrets or
   `envFrom`; or the product needs sub-second resume badly enough to accept a
   shared DSH auth domain.

## 8. Open questions (unverified)

- Does DSH's browser client reconnect WebSockets after the server's socket dies,
  or only EventSource?
- Can DSH's inner command sandbox (bubblewrap) work under gVisor, or does the
  image stay on `danger-full-access` (pod/sandbox remains the only boundary)?
- What is the actual `MEMORY` fidelity fallback rate for a Node workload on the
  gVisor class, and what does a fallback log/behave like for the gateway?
- Does the egress gateway's 5-minute CONNECT `stream_idle_timeout` cut very slow
  LLM/SSE streams, and does the router's default 5-minute route timeout need
  raising for DSH's streaming turns?
- Does a `SuspendActor` during an open WebSocket leave the actor's in-memory
  session table consistent after restore?
- What does a DSH-sized (GB) durable volume do to snapshot latency and object
  storage cost, and is CSI external volume attach deterministic across workers?
