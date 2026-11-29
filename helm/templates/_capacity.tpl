{{/* The chart's PriorityClass name for a component, or "" when classes are off or the component has none. */}}
{{- define "anyray.defaultPriorityClass" -}}
{{- if (.context.Values.priorityClasses | default dict).enabled -}}
{{- if eq .component "postgres" -}}
{{- include "anyray.priorityClassFullname" (dict "tier" "database" "context" .context) -}}
{{- else if has .component (list "gateway" "inference" "optimizer" "proxy") -}}
{{- include "anyray.priorityClassFullname" (dict "tier" "serving" "context" .context) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* PriorityClass is cluster-wide, so the name carries the namespace to keep two releases apart (a DNS subdomain: no 63 limit). */}}
{{- define "anyray.priorityClassFullname" -}}
{{- printf "%s-%s-%s" (include "anyray.fullname" .context) .context.Release.Namespace .tier -}}
{{- end }}

{{/*
Postgres connections the pods can open at the autoscalers' maximum, plus the one pod
each Deployment surges while it rolls. Images before v1.10.431 open more per pod.
*/}}
{{- define "anyray.connectionsNeeded" -}}
{{- $gatewayCurrent := include "anyray.atLeastAppVersion" (dict "component" "gateway" "floor" "v1.10.431" "context" .) -}}
{{- $optimizerCurrent := include "anyray.atLeastAppVersion" (dict "component" "optimizer" "floor" "v1.10.431" "context" .) -}}
{{- $perGateway := ternary 24 47 (not (empty $gatewayCurrent)) -}}
{{- $perOptimizer := ternary 8 20 (not (empty $optimizerCurrent)) -}}
{{- $gateway := ternary .Values.gateway.autoscaling.maxReplicas (int (include "anyray.gatewayReplicas" .)) (not (empty (include "anyray.gatewayAutoscaling" .))) | int -}}
{{- $gateway = add $gateway (ternary 0 1 .Values.gateway.persistence.enabled) -}}
{{- $inference := 0 -}}
{{- if eq .Values.topology "split" -}}
{{- $inference = add (ternary .Values.inference.autoscaling.maxReplicas .Values.inference.replicas .Values.inference.autoscaling.enabled) 1 -}}
{{- end -}}
{{- $optimizer := ternary .Values.optimizer.autoscaling.maxReplicas (int (include "anyray.optimizerReplicas" .)) .Values.optimizer.autoscaling.enabled | int -}}
{{- $optimizer = add $optimizer (ternary 0 1 .Values.optimizer.persistence.enabled) -}}
{{- add (mul $perGateway (add $gateway $inference)) (mul $perOptimizer $optimizer) -}}
{{- end }}
