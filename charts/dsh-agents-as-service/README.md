# dsh-agents-as-service

A simple PoC Helm chart for the DeepSeek Harness Web (DSH) **"agents as a
service"** platform pattern, based on
[`examples/dsh-agents-as-a-service/`](../../examples/dsh-agents-as-a-service/).

It packages the **resource layer**:

- the release `Namespace`;
- a `SandboxTemplate` (`dsh-web`) — the DSH Web blueprint;
- a `SandboxWarmPool` (`dsh-pool`) — pre-warmed spares so a claim is ~2s;
- the [agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox) CRDs and
  controller as a vendored Helm dependency (`charts/agent-sandbox/`).

You create `SandboxClaim` resources yourself to claim an instance for a user.

**Out of scope for this PoC:** the gateway Deployment/RBAC/Service
(`examples/dsh-agents-as-a-service/manifests/base/50-gateway.yaml`), the
exposure variants (Ingress, Gateway API + SSO), and optional hardening
(NetworkPolicy, gVisor, nodeSelector, failed-Pod policy).

## Prerequisites

- A Kubernetes cluster (`kubeVersion >= 1.27.0-0`) with a default StorageClass.
- The agent-sandbox CRDs. They are installed by the chart's `agent-sandbox`
  dependency, which is on by default. Set `agent-sandbox.enabled=false` if your
  cluster already has them.
- The shared provider-key Secret, created **before** installing (the template
  references `dsh-provider-keys` as required and this chart never ships it):

  ```bash
  kubectl -n dsh-demo create secret generic dsh-provider-keys \
    --from-literal=DEEPSEEK_API_KEY="sk-..." \
    --dry-run=client -o yaml | kubectl apply -f -
  ```

  Optional extra providers go in a second, optional Secret:
  `dsh-provider-keys-extra` (for example `OPENROUTER_API_KEY`).

## Install

```bash
helm install dsh-aaas ./charts/dsh-agents-as-service \
  --namespace dsh-demo --create-namespace
```

The chart renders the namespace from the release namespace; pass
`--namespace` at install time rather than hardcoding one.

## Claim an instance

```bash
kubectl -n dsh-demo apply -f - <<EOF
apiVersion: extensions.agents.x-k8s.io/v1beta1
kind: SandboxClaim
metadata:
  name: dsh-alice
  namespace: dsh-demo
spec:
  warmPoolRef:
    name: dsh-pool
  additionalPodMetadata:
    labels:
      sandbox.users.io/dsh-user: alice
EOF
```

Then read the DSH launch token from the sandbox pod log and port-forward. See
the rendered install notes (`helm get notes dsh-aaas -n dsh-demo`) for the full
walkthrough.

## Values

| Key | Default | Description |
| --- | --- | --- |
| `agent-sandbox.enabled` | `true` | Install the agent-sandbox CRDs/controller subchart. |
| `agent-sandbox.image.tag` | `"v1.0.10"` | Agent-sandbox controller image tag (matches `AGENT_SANDBOX_VERSION` in `versions.env`). |
| `image.repository` | `"ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox"` | DSH Web image repository. |
| `image.tag` | `"v0.4.3"` | DSH Web image tag. |
| `image.pullPolicy` | `"IfNotPresent"` | DSH Web image pull policy. |
| `warmPool.enabled` | `true` | Create the SandboxWarmPool. |
| `warmPool.name` | `"dsh-pool"` | SandboxWarmPool name. |
| `warmPool.replicas` | `2` | Pre-warmed spares. |
| `sandboxTemplate.enabled` | `true` | Create the SandboxTemplate. |
| `sandboxTemplate.name` | `"dsh-web"` | SandboxTemplate name. |
| `dsh.publicScheme` | `"https"` | DSH_PUBLIC_SCHEME. |
| `dsh.trustedHosts` | `""` | DSH_TRUSTED_HOSTS; empty for port-forward/localhost. |
| `dsh.publicHost` | `""` | DSH_PUBLIC_HOST; empty advertises the bind origin. |
| `dsh.permissionMode` | `"danger-full-access"` | DSH_PERMISSION_MODE; fallback where no command-sandbox backend is usable. |
| `resources.requests.cpu` / `.memory` | `"250m"` / `"512Mi"` | Container requests. |
| `resources.limits.cpu` / `.memory` | `"1"` / `"1Gi"` | Container limits. |
| `storage.size` | `"5Gi"` | Per-sandbox PVC size. |
| `storage.storageClassName` | `""` | StorageClass; empty uses the cluster default. |

`values.schema.json` mirrors these keys and is enforced by `helm lint`/`install`.

## Verify locally

```bash
helm lint ./charts/dsh-agents-as-service --strict
helm template rel ./charts/dsh-agents-as-service --namespace dsh-demo
```

## Cleanup

```bash
kubectl -n dsh-demo delete sandboxclaim --all
helm uninstall dsh-aaas -n dsh-demo
```

## Limitations

This is a **PoC**, not a hardened multi-tenant platform. The base manifests it
mirrors are demo-only without gVisor, NetworkPolicies, provider-key isolation and
the gateway's auth/session layer. See the
[example README](../../examples/dsh-agents-as-a-service/README.md) and its
[optional hardening](../../examples/dsh-agents-as-a-service/docs/optional-hardening.md)
for the production checklist.
