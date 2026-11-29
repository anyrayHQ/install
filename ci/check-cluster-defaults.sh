#!/usr/bin/env bash
#
# Assert every script and guide that names the cluster size quotes ci/cluster-defaults.env.
# No cluster or cloud credentials needed: every check reads a source file.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=ci/cluster-defaults.env
. ci/cluster-defaults.env

fail=0

# check <description> <file> <grep-pattern> <expected>...: the first matching line must carry each expected value.
check() {
  local what="$1" file="$2" pattern="$3" hit line lineno expected
  shift 3
  if [ ! -f "$file" ]; then
    echo "::error::$file missing — cannot verify $what"
    fail=1
    return
  fi
  hit="$(grep -nE "$pattern" "$file" | head -1 || true)"
  if [ -z "$hit" ]; then
    echo "::error::$file: no line matching /$pattern/ — $what is not wired at all"
    fail=1
    return
  fi
  lineno="${hit%%:*}"
  line="${hit#*:}"
  for expected in "$@"; do
    if printf '%s' "$line" | grep -qE "(^|[^0-9A-Za-z_])${expected}([^0-9A-Za-z_]|$)"; then
      echo "  ✓ $what → $file ($expected)"
    else
      echo "::error::$file:${lineno}: $what should be $expected, found: $line"
      fail=1
    fi
  done
}

echo "Cluster size (ci/cluster-defaults.env):"

if [ "$ANYRAY_NODE_USABLE_CPU_M" -gt $((ANYRAY_NODE_VCPU * 1000)) ] || [ "$ANYRAY_NODE_USABLE_MEMORY_MI" -gt $((ANYRAY_NODE_MEMORY_GIB * 1024)) ]; then
  echo "::error::ci/cluster-defaults.env: the usable CPU or memory of a node exceeds its shape"
  fail=1
fi
if [ "$ANYRAY_NODE_COUNT" -gt "$ANYRAY_NODE_MAX_COUNT" ]; then
  echo "::error::ci/cluster-defaults.env: ANYRAY_NODE_COUNT is above the ceiling ANYRAY_NODE_MAX_COUNT"
  fail=1
fi

check "AKS node VM size" azure/deploy.sh '^NODE_VM_SIZE=' "$ANYRAY_AKS_NODE_VM_SIZE"
check "AKS initial node count" azure/deploy.sh '^NODE_COUNT=' "$ANYRAY_NODE_COUNT"
check "AKS node ceiling" azure/deploy.sh '^NODE_MAX_COUNT=' "$ANYRAY_NODE_MAX_COUNT"
check "AKS node ceiling (header)" azure/deploy.sh '^#   NODE_MAX_COUNT' "$ANYRAY_NODE_MAX_COUNT"
check "AKS VM size (header)" azure/deploy.sh '^#   NODE_VM_SIZE' "$ANYRAY_AKS_NODE_VM_SIZE"
check "AKS node VM size (README)" azure/README.md '^\| `NODE_VM_SIZE`' "$ANYRAY_AKS_NODE_VM_SIZE" "$ANYRAY_NODE_VCPU"
check "AKS initial node count (README)" azure/README.md '^\| `NODE_COUNT`' "$ANYRAY_NODE_COUNT"
check "AKS node ceiling (README)" azure/README.md '^\| `NODE_MAX_COUNT`' "$ANYRAY_NODE_MAX_COUNT"
check "chart README prerequisite" helm/README.md '^- For the default pods: a cluster of [0-9]+ nodes' \
  "$ANYRAY_NODE_COUNT" "$ANYRAY_NODE_VCPU" "$ANYRAY_NODE_MEMORY_GIB" "$ANYRAY_NODE_MAX_COUNT"
check "chart README scaling" helm/README.md '^The default pods are sized for' \
  "$ANYRAY_NODE_COUNT" "$ANYRAY_NODE_VCPU" "$ANYRAY_NODE_MEMORY_GIB" "$ANYRAY_NODE_MAX_COUNT"
check "chart README free CPU per node" helm/README.md '^Each node needs [0-9]+m CPU free' "${ANYRAY_NODE_USABLE_CPU_M}m"
check "chart notes" helm/templates/NOTES.txt '^Capacity: ' "$ANYRAY_NODE_COUNT" "$ANYRAY_NODE_MAX_COUNT" "$ANYRAY_NODE_VCPU"

if [ "$fail" -ne 0 ]; then
  echo
  echo "Cluster size is out of sync. Update ci/cluster-defaults.env and every artifact together."
  exit 1
fi

echo "All cluster sizes in sync."
