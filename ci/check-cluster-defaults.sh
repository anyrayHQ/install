#!/usr/bin/env bash
#
# Assert every script and guide that names the cluster size quotes ci/cluster-defaults.env.
# No cluster or cloud credentials needed: every check reads a source file.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=ci/cluster-defaults.env
. ci/cluster-defaults.env

fail=0

# check <description> <expected> <file> <grep-pattern>: the first matching line must carry the expected number.
check() {
  local what="$1" expected="$2" file="$3" pattern="$4" line lineno
  if [ ! -f "$file" ]; then
    echo "::error::$file missing — cannot verify $what"
    fail=1
    return
  fi
  line="$(grep -E "$pattern" "$file" | head -1 || true)"
  lineno="$(grep -nE "$pattern" "$file" | head -1 | cut -d: -f1 || true)"
  if [ -z "$line" ]; then
    echo "::error::$file: no line matching /$pattern/ — $what is not wired at all"
    fail=1
    return
  fi
  if printf '%s' "$line" | grep -qE "(^|[^0-9A-Za-z_])${expected}([^0-9A-Za-z_]|$)"; then
    echo "  ✓ $what → $file ($expected)"
  else
    echo "::error::$file:${lineno}: $what should be $expected, found: $line"
    fail=1
  fi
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

check "AKS node VM size" "$ANYRAY_AKS_NODE_VM_SIZE" azure/deploy.sh '^NODE_VM_SIZE='
check "AKS initial node count" "$ANYRAY_NODE_COUNT" azure/deploy.sh '^NODE_COUNT='
check "AKS node ceiling" "$ANYRAY_NODE_MAX_COUNT" azure/deploy.sh '^NODE_MAX_COUNT='
check "AKS node ceiling (header)" "$ANYRAY_NODE_MAX_COUNT" azure/deploy.sh '^#   NODE_MAX_COUNT'
check "AKS VM size (header)" "$ANYRAY_AKS_NODE_VM_SIZE" azure/deploy.sh '^#   NODE_VM_SIZE'
check "AKS node VM size (README)" "$ANYRAY_AKS_NODE_VM_SIZE" azure/README.md '^\| `NODE_VM_SIZE`'
check "AKS initial node count (README)" "$ANYRAY_NODE_COUNT" azure/README.md '^\| `NODE_COUNT`'
check "AKS node ceiling (README)" "$ANYRAY_NODE_MAX_COUNT" azure/README.md '^\| `NODE_MAX_COUNT`'
check "AKS node vCPU (README)" "$ANYRAY_NODE_VCPU" azure/README.md '^\| `NODE_VM_SIZE`'

check "chart README prerequisite nodes" "$ANYRAY_NODE_COUNT" helm/README.md '^- For the default pods: a cluster of [0-9]+ nodes'
check "chart README prerequisite vCPU" "$ANYRAY_NODE_VCPU" helm/README.md '^- For the default pods: a cluster of [0-9]+ nodes'
check "chart README prerequisite memory" "$ANYRAY_NODE_MEMORY_GIB" helm/README.md '^- For the default pods: a cluster of [0-9]+ nodes'
check "chart README prerequisite ceiling" "$ANYRAY_NODE_MAX_COUNT" helm/README.md '^- For the default pods: a cluster of [0-9]+ nodes'
check "chart README scaling nodes" "$ANYRAY_NODE_COUNT" helm/README.md '^The default pods are sized for'
check "chart README scaling vCPU" "$ANYRAY_NODE_VCPU" helm/README.md '^The default pods are sized for'
check "chart README scaling memory" "$ANYRAY_NODE_MEMORY_GIB" helm/README.md '^The default pods are sized for'
check "chart README scaling ceiling" "$ANYRAY_NODE_MAX_COUNT" helm/README.md '^The default pods are sized for'

check "chart notes nodes at the start" "$ANYRAY_NODE_COUNT" helm/templates/NOTES.txt '^Capacity: '
check "chart notes node ceiling" "$ANYRAY_NODE_MAX_COUNT" helm/templates/NOTES.txt '^Capacity: '
check "chart notes node vCPU" "$ANYRAY_NODE_VCPU" helm/templates/NOTES.txt '^Capacity: '

if [ "$fail" -ne 0 ]; then
  echo
  echo "Cluster size is out of sync. Update ci/cluster-defaults.env and every artifact together."
  exit 1
fi

echo "All cluster sizes in sync."
