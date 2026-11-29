#!/usr/bin/env bash
# Live scheduling check on fake nodes (KWOK: real scheduler, no containers) of the shape in
# ci/cluster-defaults.env. On a home install it requires:
#   - every pod scheduled at the floor, and a rolling restart of all three Deployments completing;
#   - the same with the gateway at the autoscaler's maximum (the replica count is set directly);
#   - Postgres coming back after a waiting gateway pod took the room it left.
# Usage:  tests/cluster-fit-live.sh [chart-dir]     (default: ./helm)
#   CLUSTER_DEFAULTS_FILE overrides ci/cluster-defaults.env; KWOKCTL names the binary.
# Needs docker, kwokctl, kubectl, helm and jq. Uses its own kubeconfig and workdir, never
# ~/.kube/config, and deletes only the cluster it created.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CHART="$(cd "${1:-$HERE/../helm}" && pwd)"
# shellcheck source=ci/cluster-defaults.env
. "${CLUSTER_DEFAULTS_FILE:-$HERE/../ci/cluster-defaults.env}"
KWOKCTL="${KWOKCTL:-kwokctl}"
CLUSTER=anyray-cluster-fit
NS=anyray
WORK="$(mktemp -d)"
chmod 700 "$WORK"
export KWOK_WORKDIR="$WORK/kwok"
KCFG="$WORK/kubeconfig"
FAILS=0

k() { kubectl --kubeconfig "$KCFG" "$@"; }
h() { helm --kubeconfig "$KCFG" "$@"; }
log() { printf '\n== %s\n' "$*"; }
ok() { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; FAILS=$((FAILS + 1)); }

[ -f "$CHART/Chart.yaml" ] || { echo "not a chart directory: $CHART" >&2; exit 2; }
if "$KWOKCTL" get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "a KWOK cluster named $CLUSTER already exists; delete it first (this script only deletes what it created)" >&2
  exit 2
fi

created=0
cleanup() {
  if [ "$created" = 1 ]; then
    "$KWOKCTL" delete cluster --name "$CLUSTER" >/dev/null 2>&1 && echo "deleted KWOK cluster $CLUSTER"
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

# wait_for <seconds> <command...>: run the command every 2 s until it succeeds.
wait_for() {
  local deadline=$((SECONDS + $1))
  shift
  until "$@" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 2
  done
}

live_pods() { k -n "$NS" get pods -o json | jq '[.items[] | select(.metadata.deletionTimestamp == null)]'; }
not_running() { live_pods | jq -r '.[] | select(.status.phase != "Running") | .metadata.name'; }
all_running() { [ "$(live_pods | jq 'length')" -gt 0 ] && [ -z "$(not_running)" ]; }
replicas_are() { [ "$(k -n "$NS" get deploy "$1" -o jsonpath='{.status.availableReplicas}')" = "$2" ]; }
show_pending() {
  k -n "$NS" get pods -o wide
  k -n "$NS" get events --field-selector reason=FailedScheduling -o json \
    | jq -r '[.items[] | "\(.involvedObject.name): \(.message)"] | unique | .[]' | head -5
}

# expect_settled <what>: every pod Running, or print what is waiting and why.
expect_settled() {
  if wait_for 120 all_running; then ok "$1: every pod is scheduled"; else bad "$1: still not running: $(not_running | tr '\n' ' ')"; show_pending; fi
}

# expect_rollout <what>: restart the three Deployments together and wait for each.
expect_rollout() {
  k -n "$NS" rollout restart deploy/anyray-gateway deploy/anyray-optimizer deploy/anyray-proxy >/dev/null
  local d failed=0
  for d in gateway optimizer proxy; do
    k -n "$NS" rollout status "deploy/anyray-$d" --timeout=300s >/dev/null 2>&1 || { failed=1; echo "  deploy/anyray-$d did not finish rolling"; }
  done
  if [ "$failed" = 0 ] && all_running; then ok "$1: the rolling restart completed"; else bad "$1: the rolling restart did not complete"; show_pending; fi
}

add_node() {
  k apply -f - >/dev/null <<YAML || { echo "could not add node $1"; exit 1; }
apiVersion: v1
kind: Node
metadata:
  name: fit-node-$1
  annotations:
    kwok.x-k8s.io/node: fake
  labels:
    kubernetes.io/hostname: fit-node-$1
    kubernetes.io/os: linux
    kubernetes.io/arch: amd64
status:
  capacity: {cpu: "$ANYRAY_NODE_VCPU", memory: ${ANYRAY_NODE_MEMORY_GIB}Gi, pods: "110"}
  allocatable: {cpu: ${ANYRAY_NODE_USABLE_CPU_M}m, memory: ${ANYRAY_NODE_USABLE_MEMORY_MI}Mi, pods: "110"}
YAML
}

# The Postgres volume exists only on fit-node-0, as a zonal disk is tied to one node's zone.
add_volume() {
  k apply -f - >/dev/null <<YAML || { echo "could not add the Postgres volume"; exit 1; }
apiVersion: v1
kind: PersistentVolume
metadata:
  name: anyray-fit-postgres
spec:
  capacity: {storage: 200Gi}
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  hostPath: {path: /tmp/anyray-fit-postgres}
  nodeAffinity:
    required:
      nodeSelectorTerms:
        - matchExpressions:
            - {key: kubernetes.io/hostname, operator: In, values: [fit-node-0]}
YAML
}

install_chart() {
  h install anyray "$CHART" --namespace "$NS" --create-namespace --set host=anyray.example.com \
    --set postgres.storage=150Gi --set priorityClasses.enabled=true "$@" >/dev/null || { echo "helm install failed"; exit 1; }
}

command -v "$KWOKCTL" >/dev/null || { echo "$KWOKCTL not found" >&2; exit 2; }
log "KWOK cluster $CLUSTER: $ANYRAY_NODE_COUNT nodes of ${ANYRAY_NODE_VCPU} vCPU, ${ANYRAY_NODE_USABLE_CPU_M}m usable"
"$KWOKCTL" create cluster --name "$CLUSTER" --runtime docker --kubeconfig "$KCFG" --wait 300s >/dev/null 2>&1 \
  || { echo "kwokctl create cluster failed (left in place: it may belong to another run)" >&2; exit 2; }
created=1
add_volume
for i in $(seq 0 $((ANYRAY_NODE_COUNT - 1))); do add_node "$i"; done

log "floor, $ANYRAY_NODE_COUNT nodes"
install_chart
wait_for 120 replicas_are anyray-gateway 2 || bad "the gateway never reached its autoscaler's minimum of 2"
expect_settled "floor"

log "rolling restart at the floor"
expect_rollout "floor"

log "autoscaler's maximum, $ANYRAY_NODE_MAX_COUNT nodes"
for i in $(seq "$ANYRAY_NODE_COUNT" $((ANYRAY_NODE_MAX_COUNT - 1))); do add_node "$i"; done
GATEWAY_MAX="$(k -n "$NS" get hpa anyray-gateway -o jsonpath='{.spec.maxReplicas}')"
k -n "$NS" scale deploy/anyray-gateway --replicas="$GATEWAY_MAX" >/dev/null
wait_for 120 replicas_are anyray-gateway "$GATEWAY_MAX" || bad "the gateway never reached $GATEWAY_MAX pods"
expect_settled "maximum ($GATEWAY_MAX gateway pods)"

log "rolling restart at the maximum"
expect_rollout "maximum"

log "Postgres back after a waiting gateway pod took its room"
h uninstall anyray --namespace "$NS" >/dev/null || { echo "helm uninstall failed"; exit 1; }
k delete namespace "$NS" --wait=true >/dev/null
k delete pv anyray-fit-postgres --wait=true >/dev/null
k delete node -l kubernetes.io/os=linux --wait=true >/dev/null
add_volume
add_node 0
install_chart --set gateway.replicas=1 --set optimizer.replicas=1 --set proxy.replicas=1
wait_for 120 all_running || { echo "the single-node install never settled"; show_pending; exit 1; }
# The API prints 1000m as "1", so read every quantity through one converter.
milli='def milli: if endswith("m") then rtrimstr("m") | tonumber else tonumber * 1000 end;'
used="$(k get pods -A -o json | jq "$milli"' [.items[] | select(.spec.nodeName == "fit-node-0") | .spec.containers[].resources.requests.cpu // "0m" | milli] | add')"
gateway_cpu="$(k -n "$NS" get deploy anyray-gateway -o json | jq -r "$milli"' .spec.template.spec.containers[0].resources.requests.cpu | milli')"
# A system pod holds the rest of the node, leaving the gateway pod 100m short.
ballast=$((ANYRAY_NODE_USABLE_CPU_M - used - gateway_cpu + 100))
[ "$ballast" -gt 0 ] || { echo "no room for the ballast pod: $used of $ANYRAY_NODE_USABLE_CPU_M used"; exit 1; }
k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Pod
metadata: {name: ballast, namespace: kube-system}
spec:
  nodeName: fit-node-0
  priorityClassName: system-node-critical
  containers:
    - {name: ballast, image: registry.k8s.io/pause:3.10, resources: {requests: {cpu: ${ballast}m}}}
YAML
k -n "$NS" scale deploy/anyray-gateway --replicas=2 >/dev/null
waiting_gateway() { live_pods | jq -e '[.[] | select(.metadata.name | startswith("anyray-gateway-")) | select(.status.phase == "Pending")] | length == 1' >/dev/null; }
wait_for 60 waiting_gateway || { echo "the second gateway pod is not waiting"; show_pending; exit 1; }
old_uid="$(k -n "$NS" get pod anyray-postgres-0 -o jsonpath='{.metadata.uid}')"
# Postgres leaves (a node drain, an eviction) and the gateway pod that waits takes its room.
k -n "$NS" scale statefulset/anyray-postgres --replicas=0 >/dev/null
gateway_took_room() { [ "$(live_pods | jq '[.[] | select(.metadata.name | startswith("anyray-gateway-")) | select(.status.phase == "Running")] | length')" = 2 ]; }
wait_for 60 gateway_took_room || { echo "the waiting gateway pod did not take the room Postgres left"; show_pending; exit 1; }
k -n "$NS" scale statefulset/anyray-postgres --replicas=1 >/dev/null
postgres_back() {
  [ "$(k -n "$NS" get pod anyray-postgres-0 -o jsonpath='{.status.phase}')" = Running ] \
    && [ "$(k -n "$NS" get pod anyray-postgres-0 -o jsonpath='{.metadata.uid}')" != "$old_uid" ]
}
if wait_for 60 postgres_back; then
  ok "Postgres came back although a gateway pod had taken its room"
else
  bad "Postgres is still $(k -n "$NS" get pod anyray-postgres-0 -o jsonpath='{.status.phase}') after the gateway pod took its room"
  show_pending
fi

if [ "$FAILS" -ne 0 ]; then
  echo
  echo "$FAILS check(s) failed."
  exit 1
fi
echo
echo "All checks passed."
