# Anyray Helm Chart

Deploys the full Anyray stack — gateway, optimizer, proxy (console), and Postgres
— to any Kubernetes cluster. No external chart dependencies; all services are
self-contained in this chart. The gateway persists content-free traces, spend,
and observations to Postgres (`anyray_traces` / `anyray_observations`,
auto-created; any stored content is AES-256-GCM encrypted at rest) and reads them
in-process — there is no separate observability backend to run.

## Prerequisites

- Kubernetes 1.24+
- Helm 3.10+
- A default StorageClass (or set `*.storageClass` in values)
- For the default pods: a cluster of 2 nodes of 4 vCPU and 16 GB that can grow to 6 (see [Scaling](#scaling))
- A target namespace that already exists, if you install outside your current namespace
- `setup.sh --k8s --connect <adt_token>` run locally to generate the Secret manifest

## Install from the OCI registry (recommended for ArgoCD / GitOps)

The chart is published as an OCI artifact to the same public registry as the
images — no git clone, no `setup.sh`:

```bash
helm install anyray oci://public.ecr.aws/anyray/anyray \
  --version <x.y.z> \
  --namespace "$ANYRAY_NAMESPACE" \
  -f my-values.yaml
```

Browse released versions with `helm show chart oci://public.ecr.aws/anyray/anyray`.
Pulls are anonymous — nothing to authenticate.

**Your values file must set `postgres.storage`.** The gateway keeps 90 days of
trace content by default, so the store grows for three months before the first
prune reclaims anything, and the size lands in a StatefulSet
`volumeClaimTemplate` that Kubernetes makes immutable. A fresh install below
`postgres.minStorageGi` (150Gi) is refused at render time rather than
provisioning a volume that wedges later:

```yaml
postgres:
  storage: 150Gi    # or your own measured 90-day figure
```

Running a smaller volume deliberately (short `ANYRAY_SPEND_RETENTION_DAYS`, or
`ANYRAY_CONTENT_MODE=off` so no content is stored) needs
`postgres.acknowledgeSmallVolume: true`. ArgoCD and Flux render with `helm
template`, which reports an install, so an existing deployment already below the
floor needs that same line to keep syncing; its live volume is untouched.
Sizing model and the queries that measure your own rate:
https://docs.anyray.ai/get-started/install/choose-your-setup#size-the-datastore-before-you-install

### ArgoCD

Point an Application straight at the OCI chart:

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: anyray
  namespace: argocd
spec:
  project: default
  source:
    repoURL: public.ecr.aws/anyray   # registry, no chart name
    chart: anyray
    targetRevision: 0.4.17             # a released chart version
    helm:
      valuesObject:
        host: anyray.example.com
        gateway:
          publicUrl: https://anyray.example.com
          consolePublicUrl: https://anyray.example.com
        # image.tag omitted → pinned to the chart's appVersion (see note below)
  destination:
    server: https://kubernetes.default.svc
    namespace: team-ai
```

The chart reads every credential from a Secret named `anyray-secrets` (see
[Secrets](#secrets)). Manage it the GitOps way — External Secrets Operator,
Sealed Secrets, or SOPS — or apply a plain manifest once. You do **not** need
`setup.sh` for a GitOps install; it is only a local convenience that writes that
Secret plus a starter values file, and it never runs inside your cluster. The two
keys that must be present are `ANYRAY_DEPLOYMENT_TOKEN` (your `adt_…` connect
token) and an `ANYRAY_PSEUDONYM_SALT` you generate once and keep in-cluster.

> **Image tags are pinned by default.** Each chart version ships a fixed
> `appVersion`, and images default to it, so a given `targetRevision` always
> deploys the same, auditable build. That is what you want under GitOps, and it
> is unchanged from earlier charts: upgrading the chart never moves a running
> deployment off its pinned build.
>
> **Auto-update is one value** (chart 0.6.0+). Set `image.tag: policy-stable` and
> the deployment keeps itself current: the channel is promoted on every release,
> the chart forces `imagePullPolicy: Always`, and the bundled `autoUpdate`
> CronJob rolls the Deployments nightly so the moving tag actually resolves to a
> new digest. `setup.sh --k8s` writes that line into the values file it
> generates, so a new install is self-updating out of the box.
>
> ```yaml
> image:
>   tag: policy-stable     # the whole opt-in; autoUpdate follows automatically
> ```
>
> Leave the tag unset and the nightly roll is skipped on its own, because a
> restart onto an identical build is pure churn. See
> [Automatic image updates](#automatic-image-updates-autoupdate).

## Install from source (setup.sh)

```bash
# 1. Choose the namespace (optional, but recommended)
export ANYRAY_NAMESPACE="team-ai"   # replace with your target namespace

# 2. Generate secrets
./setup.sh --k8s --connect adt_XXXX --host <your-hostname-or-ip> --namespace "$ANYRAY_NAMESPACE"
# Emits: anyray-secrets.yaml  my-values.yaml

# 3. Apply the Secret
kubectl apply -n "$ANYRAY_NAMESPACE" -f anyray-secrets.yaml

# 4. Install the chart
helm install anyray ./helm -f my-values.yaml --namespace "$ANYRAY_NAMESPACE"

# 5. Wait for pods
kubectl rollout status -n "$ANYRAY_NAMESPACE" deployment/anyray-gateway
kubectl rollout status -n "$ANYRAY_NAMESPACE" deployment/anyray-proxy

# 6. Access
#   Ingress:  console https://<host>/  gateway https://<host>/v1
#   NodePort: console http://<node-ip>:30000  gateway http://<node-ip>:30787
```

Use an existing namespace unless your cluster policy says the installer should
create one. If you are allowed to create it, run
`kubectl create namespace "$ANYRAY_NAMESPACE"` before applying the Secret.
Omit `--namespace` and the `-n` / `--namespace` flags to use your current kubectl
and Helm namespace. `setup.sh` never creates a namespace automatically and never
assumes `default`.

## Upgrade

```bash
git fetch && git reset --keep origin/main
# Run before the first upgrade from an older Secret. Safe to repeat.
./setup.sh --k8s --connect adt_XXXX --host <your-hostname-or-ip> --namespace "$ANYRAY_NAMESPACE"
kubectl apply -n "$ANYRAY_NAMESPACE" -f anyray-secrets.yaml
helm upgrade anyray ./helm -f my-values.yaml --namespace "$ANYRAY_NAMESPACE"
```

Apply the updated Secret before upgrading. The gateway pod will not start
without `ANYRAY_DEPLOYMENT_TOKEN` and `ANYRAY_PSEUDONYM_SALT`.

When following `policy-stable` the bundled `autoUpdate` CronJob does this for you
nightly. To roll immediately instead of waiting for the schedule:

```bash
kubectl rollout restart deployment -n "$ANYRAY_NAMESPACE" \
  -l app.kubernetes.io/instance=anyray
kubectl rollout status deployment -n "$ANYRAY_NAMESPACE" \
  -l app.kubernetes.io/instance=anyray --timeout=10m
```

### Automatic image updates (`autoUpdate`)

Added in chart 0.6.0, and armed by a single value. `autoUpdate.enabled` is `true`
out of the box but renders **nothing** while `image.tag` is pinned, because a
nightly restart onto an identical build is pure churn: setting
`image.tag: policy-stable` is what turns the feature on. A CronJob then pins
each Deployment to the digest the tag resolves to that night and runs
`kubectl rollout restart` against this release's Deployments.

The pin is what keeps every replica on one build between rolls. Without it, a pod
that starts later (a reschedule, a node drain, an autoscale) pulls whatever
`policy-stable` points at by then, and replicas split across builds: proxies on
two builds blank the console, optimizers on two builds rewrite a session's prompt
cache on every hop between them. The Job's init containers pull each app image at
the moving tag, so the kubelet resolves the digests with your own pull secrets and
mirror. Every digest resolves before anything is patched, so a failed pull skips
the night's roll rather than half-applying it. The Deployments then show images as
`public.ecr.aws/anyray/<app>:policy-stable@sha256:…`. A `helm upgrade` renders the
plain tag again, which rolls onto the newest build, and the next scheduled run
pins it.

That pairing is deliberate rather than a quirk. It means upgrading the chart
never changes what a running deployment does: an install that never set a tag
renders exactly the workloads it did before, with no CronJob.
The Postgres StatefulSet is never restarted, and the selector is scoped to this
release's instance label, so a second release in the same namespace is untouched.

| Value | Default | What it does |
| --- | --- | --- |
| `autoUpdate.enabled` | `true` | Arms the roll. Renders nothing unless `image.tag` can actually move, so a pinned install is never restarted onto the same build. Set `false` to keep a moving tag without a scheduled roll. |
| `autoUpdate.schedule` | `""` | Standard cron. Empty runs daily at 03:30, or every 5 minutes under `topology: region`; a value you set wins in both. |
| `autoUpdate.timeZone` | `""` | IANA name (`Europe/Berlin`). Empty uses the cluster's zone. Needs Kubernetes 1.27+. |
| `autoUpdate.image.repository` / `.tag` | `registry.k8s.io/kubectl` / `v1.33.0` | Any kubectl within one minor of your cluster. Mirrored by `global.imageRegistry` like every other image. The upstream image has no `latest` tag, so this is always explicit. |
| `autoUpdate.resources` | 10m/32Mi → 100m/128Mi | Per container: the image resolvers, the pin step, and kubectl. Each makes a few API calls at most. |
| `autoUpdate.nodeSelector` / `.tolerations` | `{}` / `[]` | Falls back to the global scheduling values. |

It needs a `Role` (never a `ClusterRole`) granting `get`, `list` and `patch` on
`apps/deployments` in this namespace, and `get` on `pods`: `get`/`list` resolve
the label selector, `patch` pins the image and stamps the restart annotation, and
the pod read is the Job reading its own resolved digests. Nothing else.

#### In a region: follow home's build

Under `topology: region` the job does not follow the channel. A region must
never run a newer build than home: home refuses data it cannot read, and the
region's usage queue stops at that row. So every 5 minutes (by default) the job asks the region
gateway which build home's gateways run (`GET /v1/region-home-build` on
`gateway-internal:8789`) and acts on the answer:

| Answer | What the job does |
| --- | --- |
| Home's build is known and the region runs it | Nothing. No patch, no restart. |
| Home's build is known and differs | Sets the optimizer, then the gateway image to that release tag (`public.ecr.aws/anyray/gateway:v1.10.619`). The Deployments roll as usual; a run that stops half way is finished by the next. |
| Unknown, stale or unreachable | Nothing. It logs `hold: <reason>`. |

The region gateway reports home's lowest build over its last 10 minutes of
answers, and home reports the lowest build among its live gateway pods, so a
region waits until every home pod has moved. A region gateway older than this
answers 404, and a home older than this sends no build: in both cases the job
holds. It follows home down as well as up, so a home rollback moves the region
back. With `global.imageRegistry`, mirror the release tags too.

An optimizer pinned to its own tag (`images.optimizer.tag`) is left alone. The
job's `Role` here grants only `get` and `patch` on the gateway and optimizer
Deployments. A manual `helm upgrade` renders the channel tag again; the next
run (every 5 minutes) moves the region back to home's build.

Known issue: after the job sets an image, `helm upgrade` with Helm 4
(server-side apply) fails with a field-ownership conflict on the image field.
The nightly roll's pin has the same effect.

**Under ArgoCD or Flux, prefer pinning in Git over this roll.** A Job that
patches Deployments competes with the controller that owns them. Leave
`image.tag` unset (each chart version deploys its `appVersion`, and the roll
renders nothing), and upgrade by raising the chart version: `targetRevision` on
ArgoCD, `spec.chart.spec.version` on a Flux `HelmRelease`. What each version
changed: https://docs.anyray.ai/changelog (a chart version's `appVersion` names
the release).

If you do run `policy-stable` under ArgoCD, the pinned image reads as drift from
the rendered `:policy-stable`. On that channel the rendered image never changes,
so ignore the field rather than let a sync undo the pin:

```yaml
ignoreDifferences:
  - group: apps
    kind: Deployment
    jqPathExpressions:
      - .spec.template.spec.containers[].image
syncPolicy:
  syncOptions:
    - RespectIgnoreDifferences=true
```

> **Not with `ServerSideApply=true`.** ArgoCD 2.9.2 with server-side apply has
> synced this as gateway env entries that kept their names and lost their
> values: `ANYRAY_ADMIN_TOKEN`, `ANYRAY_CONTENT_KEY`, `ANYRAY_PSEUDONYM_SALT`
> and three more, all empty. Use it with client-side apply only, and after the
> first sync check that
> `kubectl get deploy anyray-gateway -n "$ANYRAY_NAMESPACE" -o yaml` still shows a
> value or `valueFrom` on every entry. A stripped `ANYRAY_ADMIN_TOKEN` shows on
> `/admin/health` (and the console Health page) as `secrets.adminToken: env_blank`.

**A build that will not start stalls the roll, it does not drop the deployment.**
The gateway, optimizer and proxy roll with `maxUnavailable: 0`, so a replacement
must pass its readiness probe before an old pod is retired. Turning
`optimizer.persistence.enabled` back on is the exception: its `ReadWriteOnce`
volume forces `strategy: Recreate` and a real gap. The gateway fails open across
that gap, so it costs prompt-cache efficiency rather than availability.

**A roll is unconditional.** It cannot tell a release that only needs new bytes
from one that needs a new setting from you first, which is the check the gateway
makes for itself where an applier exists. Such a release will not start and the
roll stalls; the console's **Updates** panel names what to set.

### Rollout behaviour and downtime

**The gateway rolls without a gap by default.** Since chart 0.5.0
`gateway.persistence.enabled` defaults to `false`, which is what allows
`replicas: 2` and the `RollingUpdate` strategy with `maxUnavailable` held at zero:
a replacement is Ready before any old pod is retired.

That volume is `ReadWriteOnce`, so one node must release it before a replacement
can mount it. Any component still on it uses `strategy: Recreate` (every old pod
stops, and only then does a new one start) and is capped at one replica. No
setting makes a rolling update possible while a single-attach volume is in play.

The optimizer has been off its PVC by default since chart 0.7.0, and its runtime
config lives in the shared Postgres, so every replica reads the same config.

Running the gateway on `emptyDir` is lossless as of appVersion v1.10.224, and the
chart refuses to render an older image without the volume. Everything an operator
sets now lives in the shared Postgres and is read identically by every replica:
client keys, provider keys, per-user caps, model aliases, team policy, the audit
trail, the runtime settings (content-capture mode, heartbeat tier), and the
default routing config. Spend and trace history were always there.

What still resets with the pod is the entitlement-lease cache, which is
deliberately node-local and re-fetched.

Independent of the strategy, three values shape how termination is handled, and
each is overridable per component:

| Value | Default | What it does |
| --- | --- | --- |
| `preStopDrainSeconds` | `5` | Keeps a pod serving after termination starts but before SIGTERM, so requests stop arriving before the process stops listening. On the `Recreate` path this also lengthens the gap, since nothing starts until the old pod is gone — set `0` to trade in-flight requests for a shorter window. |
| `terminationGracePeriodSeconds` | `120` | Budget from "terminating" to SIGKILL. Must exceed `preStopDrainSeconds` plus **that component's own** drain of in-flight requests, and the chart charges each one separately: gateway 90000ms and optimizer 15000ms (both `ANYRAY_SHUTDOWN_DRAIN_MS`, different defaults). Too low and streams are cut mid-response, which the developer's tool reports as "Connection closed mid-response". A ceiling, not a delay; the chart refuses to render if the sum no longer fits. |
| `minReadySeconds` | `10` | How long a new pod must stay Ready before the rollout counts it available, so a pod that passes one probe and then crashes cannot retire the previous version. |
| `progressDeadlineSeconds` | `300` | How long a rollout may make no progress before it is marked failed. Unset, Kubernetes waits 600s, so a rollout whose pods never pass their probes stalls silently for ten minutes. Since `maxUnavailable` is 0 the outgoing pods serve throughout, so a shorter deadline costs no traffic — it is what makes `helm upgrade --atomic` roll back promptly. Must exceed `minReadySeconds`. |
| `revisionHistoryLimit` | `3` | Retired ReplicaSets kept per Deployment for rollback (Kubernetes default 10). |

### Probes

Each workload has a **readiness** probe (is this pod fit to receive traffic?) and,
from appVersion `v1.10.224`, a **liveness** and **startup** probe (should the
kubelet restart this pod?).

The liveness probe exists for one failure that readiness cannot fix: a *wedged*
process — an exhausted connection pool, a hung await — is up, gets pulled from the
Service by readiness, and is then never restarted. At `replicas: 1` that is a
silent permanent outage.

| Value | Default | What it does |
| --- | --- | --- |
| `livenessProbe.enabled` | `true` | Restarts a wedged pod. Targets `/livez`: the gateway from appVersion `v1.10.224`, the optimizer from `v1.10.432` (earlier optimizer pins keep `/health`). The gateway's readiness route turns 503 while draining; a liveness probe there would restart the pod mid-drain and reset every in-flight stream. The optimizer's newer `/health` turns 503 while warming, so its liveness uses `/livez`. Neither route checks a dependency, so a database blip cannot crashloop the fleet. |
| `livenessProbe.failureThreshold` x `periodSeconds` | `6` x `10s` | A full minute of failure before a restart. Slack on purpose: restarting a merely-slow pod is itself an outage. |
| `startupProbe.enabled` | `true` | Holds liveness off until the process answers once, so the liveness budget above need not cover a cold start. 360 x 5s = 30 minutes, which must cover a full migration run: the gateway applies the ordered ledger at boot and refuses to serve on an unmigrated schema, so it opens no port until every pending migration has run, and the ledger allows a single statement 30 minutes (`MIGRATION_QUERY_TIMEOUT_MS`). A startup probe only ever delays a *restart*, never traffic, so the budget costs nothing. |
| `postgres.livenessProbe.enabled` | `true` | `pg_isready` against the bundled Postgres, with slack thresholds — interrupting crash recovery is worse than waiting it out. |

The gateway's probes render **only for an image that serves `/livez`** (appVersion
`v1.10.224` or later, or the `policy-stable` channel). Pinned to an earlier tag the
chart omits them rather than 404 every check and crashloop the deployment.

A `PodDisruptionBudget` (`podDisruptionBudget.maxUnavailable`, default `1`) is
created for each Deployment that runs two or more pods, capping how many pods a
node drain or autoscaler scale-down may remove at once. It is deliberately not
created for a single-replica workload: such a budget could never allow its only
pod to be evicted, and `kubectl drain` would block indefinitely on a node upgrade.
At the defaults that covers all three workloads, each at two replicas.

`podDisruptionBudget.unhealthyPodEvictionPolicy` defaults to `AlwaysAllow`.
Kubernetes' own default (`IfHealthyBudget`) refuses to evict pods that are running
but not Ready unless the workload is already at full health, which makes a broken
workload permanently undrainable — a node upgrade then blocks forever on exactly
the pods serving no traffic. `AlwaysAllow` still protects every Ready pod through
`maxUnavailable`. Requires Kubernetes 1.26+; older clusters ignore the field.

### Spreading replicas across nodes

With no `affinity` set, the chart applies **soft** (preferred) pod anti-affinity
per component: replicas separate by `kubernetes.io/hostname` first, then by
`topology.kubernetes.io/zone`. Without it, two replicas routinely land on one
node, and a single node drain takes out the whole workload the second replica
exists to protect. Soft rather than required is deliberate — a required rule on a
single-node or capacity-tight cluster leaves pods `Pending` forever. Setting
`affinity` (globally or per component) replaces this wholesale.

## Billing

Billing is required. The chart always enables content-free usage metering.
Create or update the Secret with:

```bash
./setup.sh --k8s --connect adt_XXXX --host <your-hostname-or-ip> --namespace "$ANYRAY_NAMESPACE"
```

`setup.sh` adds the deployment token and a local pseudonym salt to
`anyray-secrets.yaml`. The chart requires both keys. The Billing URL and
verification key are pinned in the gateway image, and the salt stays in your
cluster. Tune the reporting interval with
`gateway.metering.intervalMs` / `gateway.metering.graceMs`.

## Exposing services

By default all Services are `ClusterIP`. To expose externally:

**NodePort (simplest for on-prem / bare metal):**
```yaml
proxy:
  service:
    type: NodePort
    nodePort: 30000
gateway:
  service:
    type: NodePort
    nodePort: 30787
```

Note: the `gateway` and `optimizer` Services use bare (unprefixed) names because
nginx inside the proxy image hardcodes those upstream hostnames. Install the chart
in its own namespace to avoid name collisions.

**LoadBalancer (cloud providers):**
Set the proxy and gateway service type in `my-values.yaml`, and scope traffic to your org/VPN:
```yaml
proxy:
  service:
    type: LoadBalancer
    loadBalancerSourceRanges:
      - 203.0.113.0/24
gateway:
  service:
    type: LoadBalancer
    loadBalancerSourceRanges:
      - 203.0.113.0/24
```

**Ingress:** Set `ingress.enabled: true` in your values file and fill in `ingress.className`
and any cert-manager annotations. See the commented example in `values.yaml`.

The `/v1` path carries streaming completions that run for minutes and request bodies over a
megabyte, which ingress-nginx's stock 60s `proxy-read-timeout` and 1 MB `proxy-body-size` both cut
short. `ingress.streamingDefaults` (default `true`) therefore adds `proxy-read-timeout` and
`proxy-send-timeout` `3600`, `proxy-body-size` `32m`, and `proxy-buffering` `off`. Anything you set
in `ingress.annotations` wins over these key by key; set `streamingDefaults: false` to drop them
entirely. On the Gateway API path, `httpRoute.streamingDefaults` (default `true`) disables the
request timeout on every rule that reaches the gateway, because an unset Gateway API request timeout is
implementation-specific and some implementations apply a value far below one completion.

For TLS / Ingress installs, set the gateway and console public URLs explicitly so
links and auth callbacks use the externally reachable scheme and host:

```yaml
gateway:
  publicUrl: https://anyray.example.com
  consolePublicUrl: https://anyray.example.com
```

If you need multiple Ingress hosts, use `ingress.hosts`:

```yaml
ingress:
  enabled: true
  className: nginx
  hosts:
    - host: anyray.example.com
```

The chart routes every path itself, from `helm/files/edgeRoutes.json`: gateway paths go to the
gateway, `/admin` and the console go to the console proxy. That file is generated; don't edit it.
`ingress.hosts[].paths` is no longer supported, and the chart refuses a value other than the old default.

## Signing gateway → optimizer requests

The optimizer's shared token proves a caller is inside the deployment, not that it is
the gateway, and both services read that token from the same Secret. Request signing
separates the two: the gateway holds an Ed25519 private key and the optimizer only the
public half, so a workload that can read the optimizer's environment still cannot
produce a valid request.

Worth enabling where other workloads share the namespace — it limits what a compromised
sidecar, a co-tenant, or a leaked token can do.

### Generate the keypair

`setup.sh` mints the pair for you, but most Kubernetes installs never run it. Generate
it yourself and add both halves to the Secret the chart already reads:

```bash
openssl genpkey -algorithm ed25519 -out signing.pem
openssl pkey -in signing.pem -pubout -out verify.pub

kubectl -n "$ANYRAY_NAMESPACE" patch secret anyray-secrets --type merge -p "$(cat <<JSON
{"stringData": {
  "ANYRAY_OPTIMIZER_SIGNING_KEY": $(jq -Rs . < signing.pem),
  "ANYRAY_OPTIMIZER_VERIFY_KEY":  $(jq -Rs . < verify.pub)
}}
JSON
)"

shred -u signing.pem verify.pub   # the Secret is the only copy you need
```

Managing the Secret through External Secrets, Sealed Secrets, or SOPS instead? Put the
same two keys in whatever backs `secretName`. The chart only ever references them by
name, and both references are `optional: true`, so a key that is not there yet degrades
to unsigned rather than crashlooping a pod.

### Roll it out in two steps, in this order

```yaml
# Step 1 — the gateway starts signing. Harmless on its own: an optimizer with no
# verify key ignores the header. Let this roll out fully.
optimizerRequestSigning:
  enabled: true
  enforce: false
```

```yaml
# Step 2 — only once step 1 is live everywhere. The optimizer now REQUIRES a signature.
optimizerRequestSigning:
  enabled: true
  enforce: true
```

**Do not do both at once, and never `enforce` first.** The optimizer requires a
signature the moment it has a verify key, so enforcing ahead of the gateway refuses
every optimize call. Nothing appears to break — the gateway fails open on the 401 and
keeps serving traffic — you just silently lose *all* optimization and bust the provider
prompt cache on every warm session. Confirm with:

```bash
kubectl -n "$ANYRAY_NAMESPACE" exec deploy/anyray-optimizer -- \
  wget -qO- localhost:8088/health | grep requestSignatures
```

`enforced` means step 2 took. If optimization drops off after step 2, set
`enforce: false` and re-check that the gateway rolled with its key.

## Restricting the optimizer to the gateway

The optimizer is a ClusterIP Service on `:8088` and is deliberately never on the
Ingress, so it is unreachable from outside the cluster. Inside the namespace it
is unrestricted: any pod that can read the deployment's Secret can call it. The
gateway is the only component that belongs on that path — it applies your policy
and records usage — so `networkPolicy.enabled` restricts `:8088` to the gateway
pods.

```yaml
networkPolicy:
  enabled: true
  # Append rules for a caller of your own — a metrics scraper, a second gateway.
  optimizerExtraIngress:
    - from:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: prometheus
      ports:
        - protocol: TCP
          port: 8088
```

**It is off by default, and enabling it needs one verification step.** Whether
kubelet's liveness/readiness probes are subject to NetworkPolicy depends on your
CNI, and there is no portable way to express "the node this pod runs on" in a
policy. Cilium and Calico allow host-to-local-pod by default; some others do
not, and on those every optimizer pod fails its liveness probe and crashloops. A
down optimizer is not a safe failure — the gateway fails open and forwards the
original request, busting the provider prompt cache on every warm session, which
costs more than the optimization it lost.

So after enabling it:

```bash
kubectl -n "$ANYRAY_NAMESPACE" rollout status deploy/anyray-optimizer
kubectl -n "$ANYRAY_NAMESPACE" get pods -l app.kubernetes.io/component=optimizer
```

If the pods do not stay Ready, your CNI filters probes: set
`networkPolicy.enabled: false`. On a cluster with no policy controller at all
the rule is silently inert rather than harmful. Note that enabling it also cuts
any Prometheus/OTel scrape of the optimizer unless you add the scraper under
`optimizerExtraIngress`.

This is defence in depth rather than the whole control: the optimizer also
verifies the deployment's signed entitlement lease itself, so a lapsed or
suspended subscription is refused whatever calls it.

## Cluster policy knobs

Set these values when your cluster requires a specific service account, private
registry pull secret, or scheduling constraints:

```yaml
serviceAccount:
  create: true
  annotations:
    eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/anyray

image:
  pullSecrets:
    - name: ghcr-pull-secret

nodeSelector:
  workload: ai-platform
tolerations:
  - key: dedicated
    operator: Equal
    value: ai-platform
    effect: NoSchedule
```

### Pod security

The gateway, optimizer and proxy pods get no Kubernetes API token, and the gateway runs as a non-root user
by default. The optimizer, proxy and Postgres images start as root, so their
defaults leave them as they were. Every default below is a value you can change.

| Value | Default | What it does |
| --- | --- | --- |
| `serviceAccount.automountServiceAccountToken` | `false` | Mounts the API token into the gateway, optimizer and proxy pods. None of them calls the API. Set `true` if a sidecar you inject needs it, or `null` to leave it to the service account. The bundled Postgres pod is left as it was, since changing its spec would restart it on upgrade. The `autoUpdate` job keeps its token: it runs kubectl. |
| `gateway.podSecurityContext` | uid/gid/fsGroup `1000`, `runAsNonRoot`, seccomp `RuntimeDefault` | The gateway image already drops to uid 1000 (`node`) at boot, so this changes nothing it runs as. Not applied while `gateway.persistence.enabled` is `true` (an older volume can be root-owned, and only the image's own entrypoint, starting as root, can adopt it), nor when `gateway.extraEnv` sets `ANYRAY_DATA_DIR` or an `ANYRAY_*_FILE` path, which that entrypoint creates. |
| `gateway.containerSecurityContext` | `allowPrivilegeEscalation: false`, drop `ALL` capabilities | Same conditions as above. |
| `optimizer.podSecurityContext` / `containerSecurityContext` | `{}` | The image runs as root. It also boots as uid 1000 with no capabilities, if you set that here. |
| `proxy.nonRoot.enabled` | `false` | Runs nginx as its own user (uid 101) with no capabilities. It binds `:80` through the `net.ipv4.ip_unprivileged_port_start` sysctl, which kubelets allow by default from Kubernetes 1.22, and writes to three emptyDirs (`/etc/nginx/conf.d`, `/var/cache/nginx`, `/run`). Off, nginx starts as root as before. |
| `proxy.podSecurityContext` / `containerSecurityContext` | `{}` | Merged over the `nonRoot` contexts key by key when that is on. |
| `postgres.podSecurityContext` / `containerSecurityContext` | `{}` | The bundled Postgres starts as root and drops privileges itself, so do not set `runAsNonRoot` here. |
| `podSecurityContext` / `containerSecurityContext` | `{}` | Global. When either is set, both apply to every pod (Postgres included) as before, and the per-component values are not used, except the proxy's while `proxy.nonRoot.enabled` is on. |

To meet Pod Security `restricted`, with external Postgres and no `autoUpdate`
job (a pinned `image.tag`, or `autoUpdate.enabled: false`):

```yaml
optimizer:
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    seccompProfile: { type: RuntimeDefault }
  containerSecurityContext:
    allowPrivilegeEscalation: false
    capabilities: { drop: ["ALL"] }
proxy:
  nonRoot:
    enabled: true
```

`nodeSelector`, `affinity`, `tolerations`, `topologySpreadConstraints`, and
`priorityClassName` can also be set **per component**, on any of the `gateway`,
`optimizer`, `proxy`, or `postgres` blocks. A component-level value replaces the
global for that field (it does not merge); an unset component inherits the global.
Use it to place a specific workload on its own node pool — for example, keep the
Postgres pod on a dedicated instance type while everything else stays on the
default nodes:

```yaml
postgres:
  nodeSelector:
    node.kubernetes.io/instance-type: r6i.xlarge
  tolerations:
    - key: dedicated
      operator: Equal
      value: data-plane
      effect: NoSchedule
```

All component images can be redirected to an internal registry. This changes
image distribution only; the deployment must still connect to the Anyray
Billing app. Leave the app `tag` empty to keep the chart's pinned appVersion,
or set a concrete `vX.Y.Z`:

```yaml
images:
  gateway:
    repository: registry.example.com/anyray/gateway
    tag: ""            # inherits the chart appVersion
  optimizer:
    repository: registry.example.com/anyray/optimizer
    tag: ""
  postgres:
    repository: registry.example.com/postgres
    tag: "17"
```

**Running NetworkPolicies?** The chart ships none, but if your cluster enforces
default-deny, allow — in addition to the obvious proxy→gateway→optimizer lanes —
**optimizer → Postgres on 5432**. The gateway auto-provisions the optimizer's
durable context stash against the same database at boot (no values change
involved), so this lane is easy to miss. Blocking it is non-fatal: the optimizer
declines the persist within its budget and falls back to in-memory (stashed
context then won't survive a pod restart). The symptom is
`Context stash persist failed: ETIMEDOUT` in the optimizer logs.

## Gateway runtime knobs

`/v1/*` is always restricted to verified developers (a minted client key) —
secure-by-default, no toggle. The remaining gateway security and traffic controls
are first-class Helm values:

```yaml
gateway:
  hsts: "true"
  trustProxy: "true"
  rateLimitRpm: "600"
  rateLimitIpRpm: "1200"
  rateLimitUnauthRpm: "60"
  maxConcurrentRequests: "20"
  maxBodyBytes: "10485760"
```

Use `gateway.extraEnv`, `optimizer.extraEnv`, or `proxy.extraEnv` for advanced
environment variables not modeled directly. Billing variables cannot be
overridden through `gateway.extraEnv`.

To mount a file such as a database CA bundle, set `extraVolumes` and
`extraVolumeMounts` on `gateway` and `optimizer` (the two pods that open
Postgres), then point the URL at it with
`sslrootcert=/etc/anyray/db-ca/ca.pem`. RDS needs none of this: the images ship
Amazon's RDS roots, so `sslmode=verify-full` works as is.

```yaml
gateway:
  extraVolumes: [{name: db-ca, secret: {secretName: db-ca}}]
  extraVolumeMounts: [{name: db-ca, mountPath: /etc/anyray/db-ca, readOnly: true}]
optimizer:
  extraVolumes: [{name: db-ca, secret: {secretName: db-ca}}]
  extraVolumeMounts: [{name: db-ca, mountPath: /etc/anyray/db-ca, readOnly: true}]
```

## Scaling

Since chart 0.8.0 the gateway, optimizer and proxy each run two replicas, each
with a PodDisruptionBudget, so a node drain never takes both pods of a pair. The
bundled Postgres stays at one pod; for a database that fails over, use the
external-Postgres values below.

The optimizer resolves to one replica instead of two when
`optimizer.persistence.enabled` is true, or when the image is older than
`v1.10.403` (a retrieval handle minted on one pod may not resolve on another).
Set `optimizer.replicas` to override.

The gateway runs under a CPU autoscaler by default: 2 to 10 pods, each
requesting 1 vCPU, scaling out at 70% of that. Setting `gateway.replicas` pins
the count and turns the autoscaler off (set `gateway.autoscaling.enabled: true`
to keep both: the autoscaler wins). It is also off with
`gateway.persistence.enabled: true`, under `topology: split` and for a gateway
image older than `v1.10.431`. It needs a metrics server. Scale-in removes one
pod every 5 minutes, after 10 minutes below
the target (`gateway.autoscaling.behavior`); scale-out has no wait. A scaled-in
pod stops accepting, lets open streams finish and settles its usage writes for up
to 90 seconds inside the 120-second grace period; rows are lost only if that
drain runs out. A new pod starts with a cold prefix memo.

The default pods are sized for 2 nodes of 4 vCPU and 16 GB that can grow to 6
(`ci/cluster-defaults.env`). Two gateways, two optimizers and the rest request
about 4.3 vCPU, so 2 nodes hold them, and a rollout of one Deployment at a time
fits too.
Each node needs 3200m CPU free after the cloud's own pods and your add-ons (an
ingress controller on these nodes counts); measured free on a 4 vCPU EKS node:
3180-3280m, so check `kubectl describe node`. An auto-update roll restarts the
gateway, optimizer and proxy together and adds 2.1 vCPU: that needs the node
autoscaler or a third node. The gateway autoscaler needs one too: its maximum of
10 pods, with the other pods and a rollout's extra pods, fits 5 of the 6. The
Azure script creates a new pool with its autoscaler on; GKE Autopilot adds nodes
itself. A cluster built from smaller nodes needs more of them, since a 1 vCPU pod
fills most of a 2-vCPU node.

On the upgrade that first turns the autoscaler on, Helm drops `replicas` from
the live Deployment and Kubernetes briefly runs one pod until the autoscaler
raises it to 2, so run that upgrade in a quiet window. `helm upgrade
--reuse-values` keeps the previous release's values, old defaults included (the fixed count and the 250m request); use
`--reset-then-reuse-values` to take the new ones.

The other workloads' autoscaling is available but off (`<component>.autoscaling.enabled`).
A removed optimizer resets the gateway connections still pointed at it, which
sends those turns unoptimized and busts the prompt cache on warm sessions. If you
enable one, raise `postgres.maxConnections` for `maxReplicas` first:

```yaml
optimizer:
  autoscaling:
    enabled: true
    minReplicas: 2
    maxReplicas: 4
```

`postgres.maxConnections` defaults to 300. From v1.10.431, each gateway pod
opens up to 24 connections at peak, and each optimizer pod up to 8. The default
gateway ceiling of 10 pods and two optimizers use up to 256 of the 300, and a
rollout adds one gateway and one optimizer pod (32 more, 288 in all). On older images, each gateway pod uses about
47 and each optimizer pod about 20. Raise the limit before raising `maxReplicas`.
For external Postgres, size its limit the same way.

Under `topology: region` every gateway pod also polls home once a second for
each of its 3 copies (keys, config, budgets): 3 requests a second per region
pod to home's gateway, so a region at 10 pods asks home for 30 a second.

### Scheduling order

Off by default, so an upgrade changes nothing. Set `priorityClasses.enabled: true`
and, when room is short, Postgres is placed first, then the gateway, optimizer and
proxy. The chart creates two cluster-wide `PriorityClass` objects named after the
release namespace: `database` (1000) for Postgres and `serving` (500,
`preemptionPolicy: Never`) for the rest. A waiting serving pod never evicts another
pod; a waiting Postgres pod may evict a lower-priority one, in another namespace
too. Creating the classes needs rights beyond one namespace, and every pod
template changes, so the gateway, optimizer and proxy roll once and the bundled
Postgres restarts once (`/v1` fails closed while it is down): turn it on in a quiet
window. A `priorityClassName` set globally or on a component wins over these. The
Azure script turns it on for a new release only.

## Topology

`topology` picks what the release runs. The default, `single`, is everything
above.

**`split`** adds an `inference` Deployment and a `gateway-inference` Service for
model traffic, so model requests scale apart from management. It needs Ingress or
HTTPRoute and a gateway image of `v1.10.563` or newer. `inference.host` optionally
gives model traffic its own hostname. The Secret is the same as `single`.

```yaml
topology: split
ingress:
  enabled: true
inference:
  host: inference.anyray.example.com
```

**`region`** runs a second region against an existing home install. The release
runs the gateway and the optimizer on their own Postgres (bundled or
`postgres.external`), with no proxy and no console. Every Ingress or HTTPRoute
path goes to the gateway, which forwards management requests home. It needs gateway
and optimizer images of `v1.10.637` or newer. Mint the region on home first; the
token carries the region name and home's URL. Home offers the region to Connect at
`https://<host>`, or at `gateway.publicUrl` when set, so that must be the region's
own public address.

```yaml
topology: region
host: eu.anyray.example.com
ingress:
  enabled: true
```

The region's Secret holds only these keys:

| Key | Value |
|---|---|
| `ANYRAY_REGION_TOKEN` | the token home returned when you added the region |
| `ANYRAY_OPTIMIZER_TOKEN` | a new random value for this region |
| `POSTGRES_PASSWORD` | the bundled Postgres password (omit with `postgres.external`) |

`setup.sh` writes both files. Save the token to a file first, so it never
reaches your shell history:

```bash
./setup.sh --k8s --region --host eu.anyray.example.com --region-token-file region-token
```

It writes `anyray-secrets.yaml` with exactly the keys above and `my-values.yaml`
with `topology: region`, and refuses `--connect`, `--claim` and every other home
flag. It also refuses a directory that already holds a home install's files.

The chart refuses home-only variables in `gateway.extraEnv` or
`optimizer.extraEnv` under `region`: `ANYRAY_ADMIN_TOKEN`,
`ANYRAY_DEPLOYMENT_TOKEN`, `ANYRAY_CONTENT_KEY`, `ANYRAY_METERING_ENABLED`,
`ANYRAY_PSEUDONYM_SALT` and `ANYRAY_OBSERVABILITY_DB_URL`.

A `region` release also creates the ClusterIP Service `gateway-internal` on port
8789. The region optimizer pulls home's state through it, and the update job
reads home's build there. Never route it from an Ingress or HTTPRoute. With
`networkPolicy.enabled`, only this release's optimizer and update job pods reach
8789. See [Regions](https://docs.anyray.ai/operate/regions) for health and
operations.

## External Postgres

The chart bundles a single-replica Postgres StatefulSet for the gateway's trace +
spend store. To use a managed database instead, disable the bundled StatefulSet
and point the gateway at your external endpoint (the gateway reads it as
`ANYRAY_OBSERVABILITY_DB_URL`). Prefer a Secret reference for the credential:

```yaml
postgres:
  enabled: false
  external:
    databaseUrlSecretKeyRef:
      name: anyray-external-postgres
      key: DATABASE_URL
    maxConnections: 300   # the database's own limit
```

Size the database's connection limit for the pods at the autoscalers' maximum
plus the one pod each Deployment adds while it rolls: 24 connections per gateway
pod and 8 per optimizer pod (47 and 20 on images before `v1.10.431`). The
defaults need 288: (10 + 1) gateway pods and (2 + 1) optimizer pods. With
`maxConnections` set, the chart refuses a render that needs more and names the
number. Left unset, it checks nothing.

If the managed database sits behind a firewall or security-group allowlist,
permit **both the gateway and the optimizer pods** (in practice: the cluster's
egress source, e.g. the node or NAT addresses). The gateway hands the optimizer
this database for its durable context stash at boot, so an allowlist written for
the gateway alone silently degrades the optimizer to in-memory stash
(`Context stash persist failed: ETIMEDOUT` in its logs).

## v1 limitations to be aware of

- **Optimizer runtime state.** As of chart 0.7.0 the optimizer is off the
  single-attach PVC (runtime config in the shared Postgres, migration 0058), so it
  runs on `emptyDir` and rolls with `maxUnavailable: 0`. Setting
  `optimizer.persistence.enabled: true` is still supported and re-imposes the
  `Recreate` strategy and a one-replica cap (the optimizer then defaults to one).
  Both PVCs survive `helm uninstall` via a
  `helm.sh/resource-policy: keep` annotation.
- **Single-replica bundled Postgres.** The bundled Postgres is a `replicas: 1`
  StatefulSet — adequate for most orgs, but not HA. Use the external-Postgres
  values above for a managed cloud equivalent.

## Secrets

All secrets live in a single Kubernetes Secret named `anyray-secrets` (configurable
via `values.secretName`). Generate it with
`./setup.sh --k8s --connect <adt_token>`. Never commit
`anyray-secrets.yaml` — it is in `.gitignore` at the install repo root.

## Uninstall

```bash
helm uninstall anyray
kubectl delete -f anyray-secrets.yaml
# To also delete PVC data (destructive):
kubectl delete pvc -l app.kubernetes.io/instance=anyray
```

Add `--namespace "$ANYRAY_NAMESPACE"` to `helm uninstall` and `-n "$ANYRAY_NAMESPACE"`
to `kubectl delete` commands when you installed into a specific namespace.

## Troubleshooting

### Postgres won't start — `initdb: directory "/var/lib/postgresql/data" exists but is not empty` / `lost+found`

A volume mounted at the root of an `ext4` filesystem — which is what most cloud
block stores provision, e.g. an **AWS EBS** PVC — always contains a `lost+found`
directory, and Postgres's `initdb` refuses any non-empty data directory. The chart
avoids this by initializing into a `pgdata` subdirectory of the mount
(`PGDATA=/var/lib/postgresql/data/pgdata`). If you fork the Postgres template or
mount your own volume, keep `PGDATA` (or a `subPath`) pointed at a subdirectory,
never the mount root.

### Mixed-architecture clusters (arm64 + amd64 nodes)

Every image the chart ships is a **multi-arch manifest list** (`linux/amd64` +
`linux/arm64`) — the gateway, optimizer, and proxy images plus Postgres — so
Kubernetes schedules each pod onto any node and pulls the matching architecture
automatically. **No `nodeSelector` by architecture is required.**

To deliberately pin a workload to a node pool (e.g. keep Postgres on a specific
instance type), set `nodeSelector` / `affinity` / `tolerations` /
`topologySpreadConstraints` — either globally (every pod) or **per component** on
the individual `gateway` / `optimizer` / `proxy` / `postgres` blocks. See
[Cluster policy knobs](#cluster-policy-knobs).
