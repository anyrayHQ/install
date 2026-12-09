{{/*
Expand the name of the chart.
*/}}
{{- define "anyray.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Resolve an app component's effective image tag. */}}
{{- define "anyray.effectiveImageTag" -}}
{{- $component := ternary "gateway" .component (eq .component "inference") -}}
{{- $image := index .context.Values.images $component | default dict -}}
{{- $image.tag | default .context.Values.image.tag | default .context.Chart.AppVersion | toString -}}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "anyray.fullname" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels applied to every resource.
*/}}
{{- define "anyray.labels" -}}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Selector labels for a given component.
Usage: include "anyray.selectorLabels" (dict "component" "gateway" "context" .)
*/}}
{{- define "anyray.selectorLabels" -}}
app.kubernetes.io/name: anyray
app.kubernetes.io/component: {{ .component }}
app.kubernetes.io/instance: {{ .context.Release.Name }}
{{- end }}

{{/*
Secret key reference helper.
Usage: include "anyray.secretRef" (dict "key" "ANYRAY_ADMIN_TOKEN" "context" .)
*/}}
{{- define "anyray.secretRef" -}}
secretKeyRef:
  name: {{ .context.Values.secretName }}
  key: {{ .key }}
{{- end }}

{{/*
Optional Secret key reference — same shape, but the pod still starts when the
key is absent from the Secret.

This exists because `anyray.secretRef` is REQUIRED-by-omission: kubelet refuses
to start a container whose secretKeyRef names a missing key, so wiring an
opt-in credential through it would crashloop every install that has not opted
in. Use this for anything a deployment may legitimately not have.

Usage: include "anyray.optionalSecretRef" (dict "key" "X" "context" .)
*/}}
{{- define "anyray.optionalSecretRef" -}}
secretKeyRef:
  name: {{ .context.Values.secretName }}
  key: {{ .key }}
  optional: true
{{- end }}

{{/*
External Secret key reference helper.
Usage: include "anyray.externalSecretRef" .Values.postgres.external.databaseUrlSecretKeyRef
*/}}
{{- define "anyray.externalSecretRef" -}}
secretKeyRef:
  name: {{ required "secretKeyRef.name is required" .name }}
  key: {{ required "secretKeyRef.key is required" .key }}
{{- with .optional }}
  optional: {{ . }}
{{- end }}
{{- end }}

{{/*
Image helper. Tag resolution, most specific first:
  images.<component>.tag  >  image.tag  >  .Chart.AppVersion
So by default every app image is pinned to the chart's appVersion (the release
this chart ships), giving reproducible, auditable deploys. policy-stable is the
moving channel; latest/stable are legacy channels. appVersion is always set, so
a bare (untagged) reference should not occur; the else branch is a defensive
fallback.
*/}}
{{- define "anyray.image" -}}
{{- $image := index .context.Values.images .component | default dict -}}
{{- $repository := required (printf "images.%s.repository is required" .component) $image.repository -}}
{{- $tag := include "anyray.effectiveImageTag" (dict "component" .component "context" .context) -}}
{{- $globalRegistry := (.context.Values.global | default dict).imageRegistry | default "" -}}
{{- if $globalRegistry -}}
{{- /* Private-registry mirror: swap the registry host of every image
       so one value repoints all of them (e.g. public.ecr.aws/anyray/gateway ->
       my.registry:5000/anyray/gateway). The image path after the host is preserved
       so a straight `crane cp` mirror works. */ -}}
{{- $repository = printf "%s/%s" $globalRegistry (regexReplaceAll "^[^/]+/" $repository "") -}}
{{- end -}}
{{- if $tag -}}
{{- printf "%s:%s" $repository $tag -}}
{{- else -}}
{{- $repository -}}
{{- end -}}
{{- end }}

{{- /* The roll's schedule: the value when set, else every 5 minutes for a region (it is not ready until moved to home's build) and nightly elsewhere. */}}
{{- define "anyray.autoUpdateSchedule" -}}
{{- .Values.autoUpdate.schedule | default (ternary "*/5 * * * *" "30 3 * * *" (eq .Values.topology "region")) -}}
{{- end }}

{{/*
Whether an effective image tag is a MOVING channel — one whose digest changes
under it — rather than an immutable pinned build.

Single source of truth on purpose. Two places must agree about this and would
otherwise drift: the pullPolicy helper (a moving tag has to re-pull or the digest
is never re-resolved) and the autoUpdate guard (a nightly roll onto a pinned tag
can only land on the same build). Splitting them once meant `latest` rendered a
CronJob that restarted pods with pullPolicy: IfNotPresent, so the roll pulled
nothing and the schedule was decorative.

`stable` and `latest` are legacy channels kept for installs that already set them.
Usage: include "anyray.isMovingTag" $tag
*/}}
{{- define "anyray.isMovingTag" -}}
{{- if has (toString .) (list "policy-stable" "stable" "latest") -}}
true
{{- end -}}
{{- end }}

{{/*
Updater image (the kubectl the autoUpdate CronJob runs). Mirrored by
global.imageRegistry like every other image, so a private-registry install pulls
it from the same place. The upstream image publishes no `latest` tag, so the
default in values.yaml is an explicit version.
*/}}
{{- define "anyray.updaterImage" -}}
{{- $repository := required "autoUpdate.image.repository is required" .Values.autoUpdate.image.repository -}}
{{- $globalRegistry := (.Values.global | default dict).imageRegistry | default "" -}}
{{- if $globalRegistry -}}
{{- $repository = printf "%s/%s" $globalRegistry (regexReplaceAll "^[^/]+/" $repository "") -}}
{{- end -}}
{{- printf "%s:%s" $repository (required "autoUpdate.image.tag is required" .Values.autoUpdate.image.tag) -}}
{{- end }}

{{/*
Per-component imagePullPolicy helper.
*/}}
{{- define "anyray.imagePullPolicy" -}}
{{- $image := index .context.Values.images .component | default dict -}}
{{- $tag := include "anyray.effectiveImageTag" (dict "component" .component "context" .context) -}}
{{- if include "anyray.isMovingTag" $tag -}}
Always
{{- else -}}
{{- default .context.Values.image.pullPolicy $image.pullPolicy -}}
{{- end -}}
{{- end }}

{{/*
ServiceAccount name helper.
*/}}
{{- define "anyray.serviceAccountName" -}}
{{- if .Values.serviceAccount.name -}}
{{- .Values.serviceAccount.name -}}
{{- else if .Values.serviceAccount.create -}}
{{- include "anyray.fullname" . -}}
{{- else -}}
default
{{- end -}}
{{- end }}

{{/*
Common pod labels and annotations.
Usage: include "anyray.podMetadata" (dict "component" "gateway" "context" .)
*/}}
{{- define "anyray.podMetadata" -}}
labels:
  {{- include "anyray.selectorLabels" (dict "component" .component "context" .context) | nindent 2 }}
  {{- with .context.Values.podLabels }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
{{- with .context.Values.podAnnotations }}
annotations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
Common pod spec fields. Excludes podSecurityContext for components that need a
component-specific security context.

Scheduling fields (nodeSelector / affinity / tolerations /
topologySpreadConstraints / priorityClassName) are per-component overridable:
pass (dict "component" <name> "context" .) and a non-empty .Values.<name>.<field>
wins over the global .Values.<field>; unset falls back to the global. Called with
the bare root context (.) it emits the global values only. The component blocks
that carry overrides are gateway / optimizer / proxy / postgres.

terminationGracePeriodSeconds resolves the same way but keys off hasKey rather
than truthiness, so an explicit component-level 0 is honoured instead of falling
back to the global (Go templates treat 0 as empty).
*/}}
{{- define "anyray.podSpecCommonNoSecurity" -}}
{{- $context := . -}}
{{- $overrides := dict -}}
{{- $component := "" -}}
{{- if hasKey . "context" -}}
{{- $context = .context -}}
{{- $component = toString .component -}}
{{- $overrides = (index $context.Values .component | default dict) -}}
{{- end -}}
{{- $nodeSelector := $overrides.nodeSelector | default $context.Values.nodeSelector -}}
{{- $affinity := $overrides.affinity | default $context.Values.affinity -}}
{{- $tolerations := $overrides.tolerations | default $context.Values.tolerations -}}
{{- $topologySpreadConstraints := $overrides.topologySpreadConstraints | default $context.Values.topologySpreadConstraints -}}
{{- $priorityClassName := $overrides.priorityClassName | default $context.Values.priorityClassName | default (include "anyray.defaultPriorityClass" (dict "component" $component "context" $context)) -}}
{{- $terminationGrace := $context.Values.terminationGracePeriodSeconds -}}
{{- if hasKey $overrides "terminationGracePeriodSeconds" -}}
{{- $terminationGrace = $overrides.terminationGracePeriodSeconds -}}
{{- end -}}
serviceAccountName: {{ include "anyray.serviceAccountName" $context }}
{{- /* No app container calls the Kubernetes API, so none needs the API token
       mounted into it. A null value leaves the field unset (the service
       account's own setting applies). Not on the bundled Postgres: a change to
       its pod spec restarts it on upgrade, and while it is down /v1 fails
       closed. */}}
{{- $automount := $context.Values.serviceAccount.automountServiceAccountToken }}
{{- if and (kindIs "bool" $automount) (ne $component "postgres") }}
automountServiceAccountToken: {{ $automount }}
{{- end }}
{{- if not (kindIs "invalid" $terminationGrace) }}
terminationGracePeriodSeconds: {{ int $terminationGrace }}
{{- end }}
{{- with $context.Values.image.pullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- if $affinity }}
affinity:
  {{- toYaml $affinity | nindent 2 }}
{{- else if $component }}
{{- /* No affinity configured: fall back to soft per-component anti-affinity so
       replicas separate by node (then zone) instead of stacking on one. */}}
affinity:
  {{- include "anyray.defaultAffinity" (dict "component" $component "context" $context) | nindent 2 }}
{{- end }}
{{- with $tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $topologySpreadConstraints }}
topologySpreadConstraints:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $priorityClassName }}
priorityClassName: {{ . | quote }}
{{- end }}
{{- end }}

{{/*
Common pod spec fields including the global podSecurityContext. Accepts the bare
root context or (dict "component" <name> "context" .) — see podSpecCommonNoSecurity.
*/}}
{{- define "anyray.podSpecCommon" -}}
{{- include "anyray.podSpecCommonNoSecurity" . }}
{{- with (include "anyray.securityContextFor" (dict "key" "podSecurityContext" "args" .) | fromYaml) }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
Common container security context. Accepts the bare root context (the global
value only) or (dict "component" <name> "context" .), like podSpecCommon.
*/}}
{{- define "anyray.containerSecurityContext" -}}
{{- with (include "anyray.securityContextFor" (dict "key" "containerSecurityContext" "args" .) | fromYaml) }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
The security context a pod or container gets, as YAML (empty for none).
`key` is podSecurityContext or containerSecurityContext; `args` is what the
caller received (the root context, or a dict with component + context).

  * When EITHER global value is set, both global values apply to every pod
    exactly as they always have, and no per-component value is mixed in: an
    install that already set one sees no change. (Mixing them can contradict:
    a global runAsUser 0 next to the gateway's runAsNonRoot will not start.)
  * Otherwise each component uses its own <component>.<key>. Only the gateway
    has a default (non-root): its image already drops to uid 1000 (node) at
    boot, so pinning that user changes nothing it runs as.
  * Except where the gateway's root-start entrypoint still has work to do:
    with its data volume (an older one can be root-owned), or when
    gateway.extraEnv moves ANYRAY_DATA_DIR or an ANYRAY_*_FILE path (the
    entrypoint creates and hands over those directories). The gateway then
    starts as before.
  * The proxy with proxy.nonRoot.enabled takes the non-root contexts below,
    with proxy.<key> merged over them key by key. The global value is ignored
    there: without the user and the port sysctl nginx cannot start.
*/}}
{{- define "anyray.securityContextFor" -}}
{{- $context := .args -}}
{{- $component := "" -}}
{{- if hasKey .args "context" -}}
{{- $context = .args.context -}}
{{- $component = toString .args.component -}}
{{- end -}}
{{- $chosen := index $context.Values .key | default dict -}}
{{- $globalSet := or $context.Values.podSecurityContext $context.Values.containerSecurityContext -}}
{{- $own := dict -}}
{{- if $component -}}
{{- $own = index (index $context.Values $component | default dict) .key | default dict -}}
{{- end -}}
{{- if and (eq $component "proxy") (include "anyray.proxyNonRoot" $context) -}}
{{- $chosen = mergeOverwrite (get (include "anyray.proxyNonRootContexts" . | fromYaml) .key) $own -}}
{{- else if and (not $globalSet) $component -}}
{{- if not (and (eq $component "gateway") (include "anyray.gatewayEntrypointPrepares" $context)) -}}
{{- $chosen = $own -}}
{{- end -}}
{{- end -}}
{{- with $chosen }}{{ toYaml . }}{{ end -}}
{{- end }}

{{/*
"true" when the gateway image's entrypoint must start as root to prepare a
directory: the data volume, or a data directory or ANYRAY_*_FILE path moved
through gateway.extraEnv.
*/}}
{{- define "anyray.gatewayEntrypointPrepares" -}}
{{- $prepares := .Values.gateway.persistence.enabled -}}
{{- range (.Values.gateway.extraEnv | default list) -}}
{{- $name := toString .name -}}
{{- if or (eq $name "ANYRAY_DATA_DIR") (regexMatch "^ANYRAY_[A-Z0-9_]+_FILE$" $name) -}}
{{- $prepares = true -}}
{{- end -}}
{{- end -}}
{{- if $prepares }}true{{ end -}}
{{- end }}

{{/* "true" when the proxy runs nginx without root (proxy.nonRoot.enabled). */}}
{{- define "anyray.proxyNonRoot" -}}
{{- if dig "nonRoot" "enabled" false (.Values.proxy | default dict) }}true{{ end -}}
{{- end }}

{{/*
What nginx needs to run without root and pass Pod Security "restricted": the
image's own nginx user (uid/gid 101), and binding :80 through the namespaced
`net.ipv4.ip_unprivileged_port_start` sysctl, which is in the safe set every
kubelet allows and Pod Security accepts. The writable paths come from the
emptyDirs in proxy.yaml.
*/}}
{{- define "anyray.proxyNonRootContexts" -}}
podSecurityContext:
  runAsNonRoot: true
  runAsUser: 101
  runAsGroup: 101
  fsGroup: 101
  seccompProfile:
    type: RuntimeDefault
  sysctls:
    - name: net.ipv4.ip_unprivileged_port_start
      value: "0"
containerSecurityContext:
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]
{{- end }}

{{/*
Container lifecycle preStop hook. Holds the pod open for preStopDrainSeconds
BEFORE SIGTERM, covering the window where Kubernetes has begun terminating the
pod but its removal from the Service endpoints has not yet reached every
kube-proxy / nginx upstream. Without the pause those in-flight requests land on
a process that is already shutting down and surface to the caller as a reset
connection rather than a retryable response.

Emits nothing at 0 (or nil), so the hook can be switched off. Per-component
overridable via .Values.<component>.preStopDrainSeconds — keyed off hasKey so an
explicit 0 is honoured.

Uses `sleep` rather than the native preStop `sleep:` action because that field
requires Kubernetes >= 1.29 and this chart declares no kubeVersion floor. All
three runtime images carry a full userland — the `FROM scratch` final stages
copy one in from their assemble stage — so /bin/sleep is present in each.
*/}}
{{- define "anyray.preStopDrain" -}}
{{- $context := . -}}
{{- $overrides := dict -}}
{{- $component := "" -}}
{{- if hasKey . "context" -}}
{{- $context = .context -}}
{{- $component = toString .component -}}
{{- $overrides = (index $context.Values .component | default dict) -}}
{{- end -}}
{{- $seconds := $context.Values.preStopDrainSeconds -}}
{{- if hasKey $overrides "preStopDrainSeconds" -}}
{{- $seconds = $overrides.preStopDrainSeconds -}}
{{- end -}}
{{- $grace := $context.Values.terminationGracePeriodSeconds -}}
{{- if hasKey $overrides "terminationGracePeriodSeconds" -}}
{{- $grace = $overrides.terminationGracePeriodSeconds -}}
{{- end -}}
{{- if and (not (kindIs "invalid" $seconds)) (gt (int $seconds) 0) -}}
{{- /* The pre-stop sleep is spent INSIDE the termination budget, so a pause at
or above it means the kubelet SIGKILLs the container before the app is ever
signalled — every in-flight request reset, and the app's own drain never runs.
Fail the render rather than ship that silently. */ -}}
{{- if and (not (kindIs "invalid" $grace)) (ge (int $seconds) (int $grace)) -}}
{{- fail (printf "preStopDrainSeconds (%d) must be less than terminationGracePeriodSeconds (%d): the pre-stop pause is spent inside the termination budget, so the container would be SIGKILLed before it is ever sent SIGTERM" (int $seconds) (int $grace)) -}}
{{- end -}}
{{- /* The pause is only half the budget: after SIGTERM the app drains its own
in-flight requests. The gateway does that for ANYRAY_SHUTDOWN_DRAIN_MS — and a
drain running past the remaining budget puts SIGKILL back in the middle of it,
which is the very thing terminationGracePeriodSeconds was set to prevent.

Seed each component's compiled-in default so the check covers the path nobody
configures, then let an extraEnv override replace it where the app reads one, and
check the SUM. TWO services drain, and their budgets differ by an order of
magnitude on purpose:

  * gateway          90000ms — a streaming completion runs minutes.
                               ANYRAY_SHUTDOWN_DRAIN_MS.
  * optimizer        15000ms — an optimize call is ~44ms p50 and the gateway's
                               own ceiling on it is 10s (vision), so the drain
                               only has to outlive one in-flight call.
                               ANYRAY_SHUTDOWN_DRAIN_MS (same name, own default).

The proxy stays at 0: it drains on nginx's own SIGQUIT, not on a budget of ours,
so charging it a wait it never performs would fail renders for nothing.

All are CEILINGS, not delays — close() resolves as soon as the last in-flight
request finishes — so a quiet pod still stops at once and the sum is only ever
the worst case.

CHANGE-BOTH-TOGETHER: these constants mirror the monorepo
(gateway/src/start-server.ts, optimizer/src/index.ts). Lower one here and the
guard stops protecting the real default; raise the app's without raising this
and a stock install is SIGKILLed mid-drain again. */ -}}
{{- $drainMs := 0 -}}
{{- $drainEnv := "" -}}
{{- if has $component (list "gateway" "inference") -}}
{{- $drainMs = 90000 -}}
{{- $drainEnv = "ANYRAY_SHUTDOWN_DRAIN_MS" -}}
{{- else if eq $component "optimizer" -}}
{{- $drainMs = 15000 -}}
{{- $drainEnv = "ANYRAY_SHUTDOWN_DRAIN_MS" -}}
{{- end -}}
{{- /* Only for the components whose drain is actually env-tunable. */ -}}
{{- if $drainEnv -}}
{{- $envs := $overrides.extraEnv | default list -}}
{{- if eq $component "inference" -}}
{{- $envs = $context.Values.gateway.extraEnv -}}
{{- end -}}
{{- range $env := $envs -}}
{{- if eq (toString $env.name) $drainEnv -}}
{{- $drainMs = int (toString $env.value) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and (gt $drainMs 0) (not (kindIs "invalid" $grace)) -}}
{{- $needed := add (int $seconds) (div (add $drainMs 999) 1000) -}}
{{- if ge $needed (int $grace) -}}
{{- $source := ternary (printf "%s (%dms)" $drainEnv $drainMs) (printf "the %s shutdown drain (%dms, compiled in)" $component $drainMs) (ne $drainEnv "") -}}
{{- fail (printf "preStopDrainSeconds (%ds) plus %s needs %ds, which leaves no headroom under terminationGracePeriodSeconds (%ds): the kubelet would SIGKILL as the drain ends, or during it, resetting in-flight streams. Raise terminationGracePeriodSeconds above %d" (int $seconds) $source $needed (int $grace) $needed) -}}
{{- end -}}
{{- end -}}
lifecycle:
  preStop:
    exec:
      command: ["sleep", "{{ int $seconds }}"]
{{- end -}}
{{- end }}

{{/*
Deployment minReadySeconds — how long a new pod must stay Ready before the
rollout treats it as available, so a pod that passes one probe and then crashes
cannot retire the previous version. Per-component overridable; explicit 0 is
honoured (hasKey, not truthiness).
*/}}
{{- define "anyray.minReadySeconds" -}}
{{- $context := . -}}
{{- $overrides := dict -}}
{{- if hasKey . "context" -}}
{{- $context = .context -}}
{{- $overrides = (index $context.Values .component | default dict) -}}
{{- end -}}
{{- $seconds := $context.Values.minReadySeconds -}}
{{- if hasKey $overrides "minReadySeconds" -}}
{{- $seconds = $overrides.minReadySeconds -}}
{{- end -}}
{{- if not (kindIs "invalid" $seconds) -}}
minReadySeconds: {{ int $seconds }}
{{- end -}}
{{- end }}

{{/*
Rollout bookkeeping shared by every Deployment.

revisionHistoryLimit bounds the retired ReplicaSets kept for rollback. The
Kubernetes default of 10 is not free here: each one pins its pod template, and on
a chart this size that is the difference between a readable `kubectl get rs` and
a wall. Ten is more rollback depth than anyone uses; three covers "roll back the
bad release and the one before it".

progressDeadlineSeconds is the one that matters for availability. Left unset,
Kubernetes uses 600s: a rollout whose new pods never pass their probes sits
"progressing" for ten minutes before it is marked failed, and nothing surfaces
until then. Since maxUnavailable is 0 on every rolling workload the old pods keep
serving throughout, so a shorter deadline costs no traffic — it only makes a
stuck rollout say so, which is what a `helm upgrade --atomic` waits on to trigger
its rollback.
*/}}
{{- define "anyray.rolloutMeta" -}}
{{- $context := . -}}
{{- $overrides := dict -}}
{{- if hasKey . "context" -}}
{{- $context = .context -}}
{{- $overrides = (index $context.Values .component | default dict) -}}
{{- end -}}
{{- $history := $context.Values.revisionHistoryLimit -}}
{{- if hasKey $overrides "revisionHistoryLimit" -}}
{{- $history = $overrides.revisionHistoryLimit -}}
{{- end -}}
{{- $deadline := $context.Values.progressDeadlineSeconds -}}
{{- if hasKey $overrides "progressDeadlineSeconds" -}}
{{- $deadline = $overrides.progressDeadlineSeconds -}}
{{- end -}}
{{- if not (kindIs "invalid" $history) }}
revisionHistoryLimit: {{ int $history }}
{{- end }}
{{- if not (kindIs "invalid" $deadline) }}
{{- /* progressDeadlineSeconds must exceed minReadySeconds or the rollout is
declared failed before a healthy pod can ever be counted available. */ -}}
{{- $ready := $context.Values.minReadySeconds -}}
{{- if hasKey $overrides "minReadySeconds" -}}
{{- $ready = $overrides.minReadySeconds -}}
{{- end -}}
{{- if and (not (kindIs "invalid" $ready)) (le (int $deadline) (int $ready)) -}}
{{- fail (printf "progressDeadlineSeconds (%d) must be greater than minReadySeconds (%d), or the rollout is marked failed before a healthy pod can be counted available" (int $deadline) (int $ready)) -}}
{{- end }}
progressDeadlineSeconds: {{ int $deadline }}
{{- end }}
{{- end }}

{{/*
Liveness probe — "should the kubelet kill this pod?", and nothing else.

This is the failure a readiness probe alone leaves running forever: a wedged
event loop (an exhausted pg pool, a hung await). Readiness takes the pod out of
the Service, and then nothing ever puts it back or restarts it — with one replica
that is a silent, permanent outage. It cost a customer a fleet-dark window on
2026-08-06.

Two properties make it safe, and both are load-bearing:

  * It targets `/livez`, NOT `/`. The readiness route turns 503 on SIGTERM so a
    draining pod leaves the Service; a liveness probe pointed there would restart
    the container mid-drain and reset every in-flight stream — the exact
    "Connection closed mid-response" the drain budget exists to prevent.
  * `/livez` checks no dependency. A probe that touched Postgres would turn a
    database blip into a fleet-wide crashloop: every replica killed at once for a
    fault restarting cannot fix. Dependency health is the admin-gated
    `/admin/health`, a diagnostic, not a probe.

`failureThreshold` x `periodSeconds` is deliberately slack (60s). Liveness is the
blunt instrument — restarting a pod that was merely slow is itself an outage, so
it must fire well after readiness has already pulled the pod from the Service.

VERSION GUARD: `/livez` ships from the appVersion named below. Rendering this
probe against an older image would 404 every check and crashloop the whole
deployment on `helm upgrade` — a self-inflicted outage far worse than the wedge
it prevents. So it renders only when the effective tag is a release known to
serve the route; anything unrecognised (a custom tag, a private mirror tag)
falls back to today's behaviour of no liveness probe. `policy-stable` is the
moving newest-build channel and always carries it.
*/}}
{{/*
The appVersion floor for everything this chart's availability posture depends on
the IMAGE to provide. One constant, because both features ship in the same
release and splitting it would invite the two to drift:

  * `GET /livez`, the liveness probe target (below);
  * the last file-backed stores moving to Postgres (gateway 0057, optimizer
    0058), which is what makes persistence.enabled=false lossless for both.

CHANGE-BOTH-TOGETHER: this must name the release that actually carries both. Set
too low, the probes 404 and the deployment crashloops; set too high, the chart
silently keeps the old single-replica posture.
*/}}
{{- /* v1.10.222 and .223 were cut BEFORE /livez and 0057 merged, so an earlier
       draft of this floor named a release that has neither. Verify against
       `git tag` before changing it. */ -}}
{{- define "anyray.haFloor" -}}v1.10.224{{- end }}

{{- /* First appVersion where a retrieval handle resolves on every optimizer
       replica, with or without a content key (ANY-439, v1.10.403; ANY-334 and
       ANY-407 had already stopped per-pod mints under content mode off). */}}
{{- define "anyray.multiOptimizerFloor" -}}v1.10.403{{- end }}

{{- /* First appVersion whose region pod stays not ready when it is newer than home or home's build is unknown; an older one serves without that check. */}}
{{- define "anyray.regionFloor" -}}v1.10.637{{- end }}

{{- /* Region mode switches the chart sets itself under topology=region; extraEnv would flip a home pod into region mode. */}}
{{- define "anyray.regionModeEnv" -}}
{{- list "ANYRAY_REGION_TOKEN" "ANYRAY_REGION_GATEWAY_URL" | toJson -}}
{{- end }}

{{- /* Home-only env a region refuses to start with; topologyValidation keeps it out of both extraEnvs. */}}
{{- define "anyray.regionForbiddenEnv" -}}
{{- list "ANYRAY_ADMIN_TOKEN" "ANYRAY_DEPLOYMENT_TOKEN" "ANYRAY_CONTENT_KEY" "ANYRAY_METERING_ENABLED" "ANYRAY_PSEUDONYM_SALT" "ANYRAY_OBSERVABILITY_DB_URL" | toJson -}}
{{- end }}

{{- /* Optimizer replica count. An explicit value wins; unset resolves to 2, or
       to 1 wherever a default of 2 would render stricter than chart 0.7.x did
       (persistence on, or an image below the multi-replica floor). */}}
{{- define "anyray.optimizerReplicas" -}}
{{- $r := .Values.optimizer.replicas -}}
{{- if kindIs "invalid" $r -}}
{{- if or .Values.optimizer.persistence.enabled (not (include "anyray.atLeastAppVersion" (dict "component" "optimizer" "floor" (include "anyray.multiOptimizerFloor" .) "context" .))) -}}1{{- else -}}2{{- end -}}
{{- else -}}{{ int $r }}{{- end -}}
{{- end }}

{{/*
Whether the resolved image for a component is at least `floor`.

Returns "" (falsey) for anything unrecognised — a private-mirror tag, a custom
build, a channel name we do not know — so every caller degrades to the older,
safer behaviour rather than assuming a capability the image may not have.
`policy-stable` is the moving newest-build channel and always qualifies.

Usage: include "anyray.atLeastAppVersion" (dict "component" "gateway" "floor" (include "anyray.haFloor" .) "context" .)
*/}}
{{- define "anyray.atLeastAppVersion" -}}
{{- $tag := include "anyray.effectiveImageTag" (dict "component" .component "context" .context) -}}
{{- if eq $tag "policy-stable" -}}
true
{{- else if regexMatch "^v?[0-9]+\\.[0-9]+\\.[0-9]+$" $tag -}}
{{- if semverCompare (printf ">=%s-0" (trimPrefix "v" .floor)) (trimPrefix "v" $tag) -}}
true
{{- end -}}
{{- end -}}
{{- end }}

{{- define "anyray.servesLivez" -}}
{{- include "anyray.atLeastAppVersion" (dict "component" .component "floor" (include "anyray.haFloor" .context) "context" .context) -}}
{{- end }}

{{- /* /livez ships in the optimizer from v1.10.432. Older or unrecognised
       tags keep /health; atLeastAppVersion also accepts policy-stable. */ -}}
{{- define "anyray.optimizerServesLivez" -}}
{{- include "anyray.atLeastAppVersion" (dict "component" "optimizer" "floor" "v1.10.432" "context" .) -}}
{{- end }}

{{- define "anyray.livenessProbe" -}}
{{- $context := .context -}}
{{- $overrides := (index $context.Values .component | default dict) -}}
{{- $probe := $context.Values.livenessProbe -}}
{{- if hasKey $overrides "livenessProbe" -}}
{{- $probe = $overrides.livenessProbe -}}
{{- end -}}
{{- if and $probe $probe.enabled -}}
{{- /* `unguarded` callers select a route served by their effective image;
       everything else must clear the /livez version floor or render nothing. */ -}}
{{- if or .unguarded (include "anyray.servesLivez" (dict "component" .component "context" $context)) -}}
livenessProbe:
  httpGet:
    path: {{ $probe.path | default .path | default "/livez" }}
    port: {{ .port }}
  initialDelaySeconds: {{ $probe.initialDelaySeconds | default 15 }}
  periodSeconds: {{ $probe.periodSeconds | default 10 }}
  timeoutSeconds: {{ $probe.timeoutSeconds | default 5 }}
  failureThreshold: {{ $probe.failureThreshold | default 6 }}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Startup probe — decouples "slow to boot" from "wedged".

Without one, a liveness probe has to be lenient enough to cover the worst-case
cold start (image pull, migration ledger, onnxruntime warm-up), which makes it
too slow to catch a wedge later. The startup probe holds liveness off entirely
until the process answers once, so liveness can then be tight. Its budget is
generous on purpose: the gateway applies the migration ledger under an advisory
lock on first connect, so one replica in a cold cluster can legitimately take
minutes while its peers wait on the lock.
*/}}
{{- define "anyray.startupProbe" -}}
{{- $context := .context -}}
{{- $overrides := (index $context.Values .component | default dict) -}}
{{- $probe := $context.Values.startupProbe -}}
{{- if hasKey $overrides "startupProbe" -}}
{{- $probe = $overrides.startupProbe -}}
{{- end -}}
{{- if and $probe $probe.enabled -}}
{{- if or .unguarded (include "anyray.servesLivez" (dict "component" .component "context" $context)) -}}
startupProbe:
  httpGet:
    path: {{ $probe.path | default .path | default "/livez" }}
    port: {{ .port }}
  periodSeconds: {{ $probe.periodSeconds | default 5 }}
  timeoutSeconds: {{ $probe.timeoutSeconds | default 5 }}
  failureThreshold: {{ $probe.failureThreshold | default 360 }}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Scheduling spread.

An unset `affinity` used to mean "put the pods anywhere", which at proxy
replicas: 2 routinely lands both on one node — a single node drain then takes out
the whole workload the second replica exists to protect. So an unset affinity now
resolves to SOFT (preferred) pod anti-affinity per component: the scheduler
separates replicas by hostname when it can, and still schedules when it cannot.
Soft rather than required is the point — a required rule on a single-node or
capacity-tight cluster leaves pods Pending forever, trading a rare correlated
failure for a certain one. An explicit `affinity` still replaces this wholesale.
*/}}
{{- define "anyray.defaultAffinity" -}}
podAntiAffinity:
  preferredDuringSchedulingIgnoredDuringExecution:
    - weight: 100
      podAffinityTerm:
        topologyKey: kubernetes.io/hostname
        labelSelector:
          matchLabels:
            {{- include "anyray.selectorLabels" (dict "component" .component "context" .context) | nindent 12 }}
    - weight: 50
      podAffinityTerm:
        topologyKey: topology.kubernetes.io/zone
        labelSelector:
          matchLabels:
            {{- include "anyray.selectorLabels" (dict "component" .component "context" .context) | nindent 12 }}
{{- end }}

{{/*
External dependency guardrails.
*/}}
{{- define "anyray.requirePostgres" -}}
{{- if and (not .Values.postgres.enabled) (not .Values.postgres.external.databaseUrl) (not .Values.postgres.external.databaseUrlSecretKeyRef.name) -}}
{{- fail "postgres.enabled=false requires postgres.external.databaseUrl or postgres.external.databaseUrlSecretKeyRef" -}}
{{- end -}}
{{- end }}

{{/*
Normalize a Kubernetes storage quantity to whole MEBIBYTES.

Integer maths throughout: Helm comparisons on floats are a foot-gun, and the
only consumer is a floor check where truncation rounds the wrong way safely
(a value that truncates DOWN can only make an undersized volume look smaller,
never larger). "Gi" must be tested before "G", "Ti" before "T", and so on, or
the binary suffix falls through to the decimal branch.
*/}}
{{- define "anyray.storageMi" -}}
{{- $s := . | toString -}}
{{- if hasSuffix "Gi" $s -}}{{- mul (trimSuffix "Gi" $s | int) 1024 -}}
{{- else if hasSuffix "Ti" $s -}}{{- mul (trimSuffix "Ti" $s | int) 1048576 -}}
{{- else if hasSuffix "Mi" $s -}}{{- trimSuffix "Mi" $s | int -}}
{{- else if hasSuffix "T" $s -}}{{- mul (trimSuffix "T" $s | int) 953674 -}}
{{- else if hasSuffix "G" $s -}}{{- mul (trimSuffix "G" $s | int) 953 -}}
{{- else if hasSuffix "M" $s -}}{{- div (mul (trimSuffix "M" $s | int) 1000000) 1048576 -}}
{{- else -}}{{- div ($s | int) 1048576 -}}
{{- end -}}
{{- end }}

{{/*
Refuse a FRESH install whose Postgres volume cannot hold the retention window.

The gateway keeps 90 days of trace content by default, so the store grows for
three months before the first prune reclaims anything, and a volume that fills
stops Postgres and takes the spend + trace stores with it. The size lands in a
StatefulSet volumeClaimTemplate, which Kubernetes makes IMMUTABLE, so this is
the last moment it can be chosen freely rather than migrated.

Guarded on .Release.IsInstall so a genuine `helm upgrade` of an existing small
deployment still rolls (its live volume cannot be changed in place anyway, and
blocking upgrades would block security updates). NOTE: `helm template`, and
therefore ArgoCD/Flux rendering, reports IsInstall=true — a GitOps deployment
running below the floor has to set acknowledgeSmallVolume, which is why the
message names it.

Skipped entirely for postgres.enabled=false: with an external/managed database
the chart provisions no volume and this value is inert.
*/}}
{{- define "anyray.validatePostgresStorage" -}}
{{- if and .Values.postgres.enabled .Release.IsInstall (not .Values.postgres.acknowledgeSmallVolume) -}}
{{- $floorGi := .Values.postgres.minStorageGi | default 50 | int -}}
{{- $haveMi := include "anyray.storageMi" .Values.postgres.storage | int -}}
{{- if lt $haveMi (mul $floorGi 1024) -}}
{{- fail (printf `postgres.storage is %s, below the %dGi that holds the gateway's 90-day trace retention window. This volume is IMMUTABLE after install (StatefulSet volumeClaimTemplate), so it cannot be grown later without a manual PVC expansion, and only on a StorageClass with allowVolumeExpansion.

  Set it deliberately:
    postgres:
      storage: %dGi      # or your own measured 90-day figure

  Keeping a smaller volume on purpose (short ANYRAY_SPEND_RETENTION_DAYS, or ANYRAY_CONTENT_MODE=off so no content is stored)? Acknowledge it:
    postgres:
      acknowledgeSmallVolume: true

  Already running below the floor and hitting this through ArgoCD/Flux, or a plain "helm template" (all of them report IsInstall)? Your live volume is unchanged; add acknowledgeSmallVolume: true to keep rendering.

  Sizing model and the queries that measure your own rate:
  https://docs.anyray.ai/get-started/install/choose-your-setup#size-the-datastore-before-you-install` .Values.postgres.storage $floorGi $floorGi) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Gateway trace + spend store env. The gateway persists content-free traces +
observations to Postgres (anyray_traces / anyray_observations, auto-created;
content AES-256-GCM encrypted at rest) and reads them in-process. Defaults to the
in-chart Postgres; honors postgres.external for a managed database.

POSTGRES_PASSWORD must precede ANYRAY_OBSERVABILITY_DB_URL when it is interpolated:
k8s only resolves $(VAR) against vars declared earlier in the env list.
*/}}
{{- define "anyray.observabilityDbEnv" -}}
{{- include "anyray.requirePostgres" . }}
{{- if .Values.postgres.external.databaseUrlSecretKeyRef.name }}
- name: ANYRAY_OBSERVABILITY_DB_URL
  valueFrom:
    {{- include "anyray.externalSecretRef" .Values.postgres.external.databaseUrlSecretKeyRef | nindent 4 }}
- name: ANYRAY_SPEND_DB_URL
  valueFrom:
    {{- include "anyray.externalSecretRef" .Values.postgres.external.databaseUrlSecretKeyRef | nindent 4 }}
{{- else if .Values.postgres.external.databaseUrl }}
- name: ANYRAY_OBSERVABILITY_DB_URL
  value: {{ .Values.postgres.external.databaseUrl | quote }}
- name: ANYRAY_SPEND_DB_URL
  value: {{ .Values.postgres.external.databaseUrl | quote }}
{{- else }}
- name: POSTGRES_PASSWORD
  valueFrom:
    {{- include "anyray.secretRef" (dict "key" "POSTGRES_PASSWORD" "context" .) | nindent 4 }}
- name: ANYRAY_OBSERVABILITY_DB_URL
  value: "postgresql://postgres:$(POSTGRES_PASSWORD)@{{ include "anyray.fullname" . }}-postgres:5432/postgres"
- name: ANYRAY_SPEND_DB_URL
  value: "postgresql://postgres:$(POSTGRES_PASSWORD)@{{ include "anyray.fullname" . }}-postgres:5432/postgres"
{{- end }}
{{- end }}

{{/*
Optimizer durable-stash env: ANYRAY_SPEND_DB_URL only (same three source
branches as anyray.observabilityDbEnv). Deliberately NOT the paired helper —
setting ANYRAY_OBSERVABILITY_DB_URL on the optimizer would half-enable its
BYO /v1/record path, which full-stack installs don't use.
*/}}
{{- define "anyray.spendDbEnv" -}}
{{- include "anyray.requirePostgres" . }}
{{- if .Values.postgres.external.databaseUrlSecretKeyRef.name }}
- name: ANYRAY_SPEND_DB_URL
  valueFrom:
    {{- include "anyray.externalSecretRef" .Values.postgres.external.databaseUrlSecretKeyRef | nindent 4 }}
{{- else if .Values.postgres.external.databaseUrl }}
- name: ANYRAY_SPEND_DB_URL
  value: {{ .Values.postgres.external.databaseUrl | quote }}
{{- else }}
- name: POSTGRES_PASSWORD
  valueFrom:
    {{- include "anyray.secretRef" (dict "key" "POSTGRES_PASSWORD" "context" .) | nindent 4 }}
- name: ANYRAY_SPEND_DB_URL
  value: "postgresql://postgres:$(POSTGRES_PASSWORD)@{{ include "anyray.fullname" . }}-postgres:5432/postgres"
{{- end }}
{{- end }}

{{- define "anyray.gatewayReplicas" -}}
{{- if or (eq .Values.topology "split") (kindIs "invalid" .Values.gateway.replicas) -}}2{{- else -}}{{ .Values.gateway.replicas }}{{- end -}}
{{- end }}

{{- /* "true" when the gateway runs under its HPA. An unset autoscaling.enabled
       follows what the install already pinned: a replica count, a data volume or
       the split topology keeps its fixed gateway, as does an image older than
       v1.10.431, whose pods open about 47 connections each (24 from then on). */}}
{{- define "anyray.gatewayAutoscaling" -}}
{{- $enabled := .Values.gateway.autoscaling.enabled -}}
{{- if kindIs "invalid" $enabled -}}
{{- if and (kindIs "invalid" .Values.gateway.replicas) (not .Values.gateway.persistence.enabled) (ne .Values.topology "split") (include "anyray.atLeastAppVersion" (dict "component" "gateway" "floor" "v1.10.431" "context" .)) -}}true{{- end -}}
{{- else if $enabled -}}true{{- end -}}
{{- end }}
