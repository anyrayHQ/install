#!/usr/bin/env node
// Writes the AWS Marketplace variant of the chart in helm/. Every edit is anchored: a missing anchor stops the build.
// build-chart.mjs --out DIR --image-tag vX.Y.Z --chart-version X.Y.Z (--registry HOST --{gateway,optimizer,proxy}-repository NAME | --test-public-images)
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const HERE = dirname(fileURLToPath(import.meta.url));
const COMPONENTS = ['gateway', 'optimizer', 'proxy'];
const PUBLIC_REGISTRY = 'public.ecr.aws';
const TEST_ANNOTATION = 'anyray.ai/test-build';

const check = (ok, message) => { if (!ok) throw new Error(message); };

const readInputs = () => {
  const names = ['out', 'source', 'registry', 'image-tag', 'chart-version', ...COMPONENTS.map(c => `${c}-repository`)];
  const options = Object.fromEntries(names.map(n => [n, { type: 'string' }]));
  const { values } = parseArgs({ options: { ...options, 'test-public-images': { type: 'boolean' } } });
  const required = name => { check(values[name], `--${name} is required`); return values[name]; };
  const matching = (name, pattern, what) => { check(pattern.test(required(name)), `--${name} must be ${what}, got "${values[name]}"`); return values[name]; };
  const test = Boolean(values['test-public-images']);
  const given = ['registry', ...COMPONENTS.map(c => `${c}-repository`)].filter(n => values[n] !== undefined);
  check(!test || given.length === 0, `--test-public-images sets the registry and repositories itself; drop --${given[0]}`);
  return {
    out: resolve(required('out')),
    source: resolve(values.source ?? join(HERE, '..')),
    test,
    registry: test ? PUBLIC_REGISTRY : matching('registry', /^\d{12}\.dkr\.ecr\.[a-z]{2}(-[a-z]+)+-\d\.amazonaws\.com$/, 'a private Amazon ECR registry host'),
    repositories: Object.fromEntries(COMPONENTS.map(c => [c, test ? `anyray/${c}` : matching(`${c}-repository`, /^[a-z0-9]+([._-][a-z0-9]+)*(\/[a-z0-9]+([._-][a-z0-9]+)*)*$/, 'an ECR repository name')])),
    tag: matching('image-tag', /^v\d+\.\d+\.\d+$/, 'an immutable release tag like v1.2.3'),
    version: matching('chart-version', /^\d+\.\d+\.\d+$/, 'a chart version like 1.2.3'),
  };
};

const walk = dir => readdirSync(dir, { withFileTypes: true }).flatMap(e => e.isDirectory() ? walk(join(dir, e.name)) : [join(dir, e.name)]);

const DROPPED = ['README.md', 'check-chart-drift.sh', 'files/autoupdate-pin.mjs', 'templates/NOTES.txt', 'templates/autoUpdate.yaml', 'templates/postgres.yaml'];

const TEMPLATES = ['_capacity.tpl', '_gatewayEnv.tpl', '_helpers.tpl', 'autoscaling.yaml', 'gateway.yaml', 'gatewayInternal.yaml', 'httproute.yaml', 'inference.yaml', 'ingress.yaml',
  'networkPolicy.yaml', 'optimizer.yaml', 'podDisruptionBudget.yaml', 'priorityClass.yaml', 'proxy.yaml', 'serviceAccount.yaml', 'topologyValidation.yaml'];
const CARRIED = ['Chart.yaml', 'values.yaml', 'files/edgeRoutes.json', ...TEMPLATES.map(f => `templates/${f}`)];

const readSource = source => {
  const found = walk(source).map(f => relative(source, f).split('\\').join('/'))
    .filter(f => !f.startsWith('marketplace/') && f !== '.helmignore' && !/(^|\/)\.DS_Store$|\.orig$|\.swp$/.test(f))
    .sort();
  for (const file of DROPPED) check(found.includes(file), `expected ${file} in the chart`);
  const kept = found.filter(f => !DROPPED.includes(f));
  for (const file of kept) {
    check(CARRIED.includes(file), `${file} is new to the chart: say in build-chart.mjs whether the variant carries it`);
  }
  return new Map(kept.map(f => [f, readFileSync(join(source, f), 'utf8')]));
};

const stripTemplateComments = text => {
  let open = 0;
  return text.replace(/(\{\{-?\s*)\/\*[\s\S]*?\*\/(\s*-?\}\})/g, '$1/* */$2').split('\n').filter(line => {
    const comment = open === 0 && /^\s*#/.test(line) && !line.includes('{{');
    open += line.split('{{').length - line.split('}}').length;
    return !comment;
  }).join('\n');
};

const replace = (chart, file, from, to) => {
  const text = chart.get(file);
  const count = text.split(from).length - 1;
  check(count === 1, `${file}: expected one match, found ${count}, for:\n${from}`);
  chart.set(file, text.replace(from, () => to));
};

// Finds a define and its matching end by counting the blocks opened between them.
const defineRange = (chart, file, name) => {
  const text = chart.get(file);
  const actions = [...text.matchAll(/\{\{-?\s*(\/\*[\s\S]*?\*\/|[\s\S]*?)\s*-?\}\}/g)];
  const first = actions.findIndex(a => a[1].startsWith(`define "${name}"`));
  check(first >= 0, `${file}: no define "${name}"`);
  let depth = 0;
  for (const action of actions.slice(first)) {
    if (/^(define|if|with|range|block)\b/.test(action[1])) depth += 1;
    if (action[1] === 'end') depth -= 1;
    if (depth === 0) return [actions[first].index, action.index + action[0].length];
  }
  throw new Error(`${file}: define "${name}" never ends`);
};
const removeDefine = (chart, file, name, to = '', pin) => {
  const [start, end] = defineRange(chart, file, name);
  const text = chart.get(file);
  if (pin !== undefined) {
    const hash = createHash('sha256').update(text.slice(start, end)).digest('hex').slice(0, 16);
    check(hash === pin, `${file}: define "${name}" changed (now ${hash}): carry the change into the variant's version, then update its pin`);
  }
  chart.set(file, text.slice(0, start) + to + text.slice(end));
};

const SECURITY_CONTEXTS = `{{- define "anyray.securityContextFor" -}}
{{- $component := toString .args.component -}}
{{- $uid := ternary 101 1000 (eq $component "proxy") -}}
{{- if eq .key "podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ $uid }}
runAsGroup: {{ $uid }}
fsGroup: {{ $uid }}
seccompProfile:
  type: RuntimeDefault
{{- if eq $component "proxy" }}
sysctls:
  - name: net.ipv4.ip_unprivileged_port_start
    value: "0"
{{- end }}
{{- else -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end -}}
{{- end }}`;

const imageLine = c => `image: "{{ .Values.images.${c}.registry }}/{{ .Values.images.${c}.repository }}:{{ .Values.images.${c}.tag }}"`;

const useValuesImages = (chart, file, component) => {
  replace(chart, file, `image: {{ include "anyray.image" (dict "component" "${component}" "context" .) }}`, imageLine(component));
  replace(chart, file, `imagePullPolicy: {{ include "anyray.imagePullPolicy" (dict "component" "${component}" "context" .) }}`, 'imagePullPolicy: {{ .Values.image.pullPolicy }}');
};

const transformTemplates = chart => {
  const helpers = 'templates/_helpers.tpl';
  replace(chart, helpers, `{{- $image := index .context.Values.images $component | default dict -}}
{{- $image.tag | default .context.Values.image.tag | default .context.Chart.AppVersion | toString -}}`, '{{- (index .context.Values.images $component).tag | toString -}}');

  removeDefine(chart, helpers, 'anyray.securityContextFor', SECURITY_CONTEXTS, 'f18e7738359ab585');
  removeDefine(chart, helpers, 'anyray.proxyNonRootContexts', '', 'bb1c443c23320e29');
  for (const name of ['image', 'imagePullPolicy', 'autoUpdateSchedule', 'isMovingTag', 'updaterImage', 'gatewayEntrypointPrepares', 'proxyNonRoot', 'storageMi', 'validatePostgresStorage']) {
    removeDefine(chart, helpers, `anyray.${name}`);
  }

  replace(chart, helpers, 'serviceAccountName: {{ include "anyray.serviceAccountName" $context }}',
    'serviceAccountName: {{ if has $component (list "gateway" "inference") }}{{ include "anyray.serviceAccountName" $context }}{{ else }}default{{ end }}');
  replace(chart, helpers, '{{- if and (kindIs "bool" $automount) (ne $component "postgres") }}', '{{- if kindIs "bool" $automount }}');
  replace(chart, 'templates/_capacity.tpl', `{{- if eq .component "postgres" -}}
{{- include "anyray.priorityClassFullname" (dict "tier" "database" "context" .context) -}}
{{- else if has .component (list "gateway" "inference" "optimizer" "proxy") -}}`, '{{- if has .component (list "gateway" "inference" "optimizer" "proxy") -}}');

  replace(chart, helpers, `{{- if and (not .Values.postgres.enabled) (not .Values.postgres.external.databaseUrl) (not .Values.postgres.external.databaseUrlSecretKeyRef.name) -}}
{{- fail "postgres.enabled=false requires postgres.external.databaseUrl or postgres.external.databaseUrlSecretKeyRef" -}}`, `{{- if not .Values.postgres.external.databaseUrlSecretKeyRef.name -}}
{{- fail "postgres.external.databaseUrlSecretKeyRef.name is required" -}}`);
  replace(chart, helpers, `{{- else if .Values.postgres.external.databaseUrl }}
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
`, '');
  replace(chart, helpers, `{{- else if .Values.postgres.external.databaseUrl }}
- name: ANYRAY_SPEND_DB_URL
  value: {{ .Values.postgres.external.databaseUrl | quote }}
{{- else }}
- name: POSTGRES_PASSWORD
  valueFrom:
    {{- include "anyray.secretRef" (dict "key" "POSTGRES_PASSWORD" "context" .) | nindent 4 }}
- name: ANYRAY_SPEND_DB_URL
  value: "postgresql://postgres:$(POSTGRES_PASSWORD)@{{ include "anyray.fullname" . }}-postgres:5432/postgres"
`, '');

  useValuesImages(chart, 'templates/gateway.yaml', 'gateway');
  useValuesImages(chart, 'templates/inference.yaml', 'gateway');
  useValuesImages(chart, 'templates/optimizer.yaml', 'optimizer');
  useValuesImages(chart, 'templates/proxy.yaml', 'proxy');

  replace(chart, 'templates/proxy.yaml', '          {{- if include "anyray.proxyNonRoot" . }}\n', '');
  replace(chart, 'templates/proxy.yaml', '          emptyDir: {}\n          {{- end }}\n', '          emptyDir: {}\n');

  replace(chart, 'templates/networkPolicy.yaml', `        - podSelector:
            matchLabels:
              {{- include "anyray.selectorLabels" (dict "component" "updater" "context" .) | nindent 14 }}
`, '');
  replace(chart, 'templates/topologyValidation.yaml', '{{- if and (not .Values.postgres.enabled) .Values.postgres.external.maxConnections }}', '{{- if .Values.postgres.external.maxConnections }}');

  const classes = 'templates/priorityClass.yaml';
  replace(chart, classes, '{{- $database := $classes.database | default dict }}\n', '');
  replace(chart, classes, `apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: {{ include "anyray.priorityClassFullname" (dict "tier" "database" "context" .) }}
  labels:
    {{- include "anyray.labels" . | nindent 4 }}
value: {{ ternary $database.value 1000 (hasKey $database "value") }}
globalDefault: false
description: Anyray bundled Postgres, scheduled before the serving pods.
---
`, '');
};

// The few block-YAML edits values.yaml and Chart.yaml need, on comment-free lines.
const yamlLines = text => text.split('\n').filter(l => l.trim() && !/^\s*#/.test(l));
const indentOf = line => line.length - line.trimStart().length;
const locate = (lines, path, file) => {
  let [from, to, indent, start] = [0, lines.length, 0, -1];
  for (const key of path.split('.')) {
    start = -1;
    for (let i = from; i < to && start < 0; i += 1) {
      if (indentOf(lines[i]) === indent && lines[i].trimStart().startsWith(`${key}:`)) start = i;
    }
    check(start >= 0, `${file}: no key ${path}`);
    let end = start + 1;
    while (end < to && indentOf(lines[end]) > indent) end += 1;
    [from, to, indent] = [start + 1, end, indent + 2];
  }
  return [start, to];
};
const childKeys = (lines, path, file) => {
  const [start, end] = locate(lines, path, file);
  const indent = indentOf(lines[start]) + 2;
  return lines.slice(start + 1, end).filter(l => indentOf(l) === indent).map(l => l.trim().split(':')[0]);
};
const removeKey = (lines, path, file) => {
  const [start, end] = locate(lines, path, file);
  lines.splice(start, end - start);
};
const setKey = (lines, path, block, file) => {
  const [start, end] = locate(lines, path, file);
  const pad = ' '.repeat(indentOf(lines[start]));
  lines.splice(start, end - start, ...block.map(l => pad + l));
};
const onlyKeys = (lines, path, expected, file) => {
  const extra = childKeys(lines, path, file).filter(k => !expected.includes(k));
  check(extra.length === 0, `${file}: ${path}.${extra[0]} is new: say in build-chart.mjs whether the variant carries it`);
};

const REMOVED = [
  'global', 'autoUpdate', 'image.tag', 'podSecurityContext', 'containerSecurityContext', 'priorityClasses.database',
  ...COMPONENTS.flatMap(c => [`${c}.podSecurityContext`, `${c}.containerSecurityContext`]),
  'proxy.nonRoot',
  ...['enabled', 'maxConnections', 'livenessProbe', 'storage', 'minStorageGi', 'acknowledgeSmallVolume', 'storageClass', 'resources', 'podSecurityContext', 'containerSecurityContext', 'external.databaseUrl'].map(k => `postgres.${k}`),
  'images.postgres',
];

const COMMENTS = {
  topology: 'single: one gateway. split: model requests get their own gateway pods (needs ingress or httpRoute).\nregion: a second region that runs against a home deployment.',
  inference: 'Model-request pods, used only with topology: split.',
  'inference.host': 'Optional second hostname that serves only model requests.',
  host: 'Public hostname of the gateway and console. Needed by ingress and httpRoute.',
  clusterDomain: 'DNS domain of the cluster.',
  image: 'Settings that apply to every image.',
  'image.pullPolicy': 'IfNotPresent, Always or Never.',
  'image.pullSecrets': 'Names of existing image pull Secrets, as [{name: ...}].',
  images: 'Container images. Each pod renders registry/repository:tag from these three fields.\nTo use another AWS Region, change every registry.',
  secretName: 'Name of an existing Secret with the keys ANYRAY_ADMIN_TOKEN, ANYRAY_OPTIMIZER_TOKEN,\nANYRAY_CONTENT_KEY, ANYRAY_DEPLOYMENT_TOKEN and ANYRAY_PSEUDONYM_SALT.\nA region needs ANYRAY_REGION_TOKEN and ANYRAY_OPTIMIZER_TOKEN.',
  serviceAccount: 'Service account of the gateway pods. To give them an AWS role, set create: true and\nannotations: {eks.amazonaws.com/role-arn: <role ARN>}. Other pods never use it.',
  podAnnotations: 'Extra annotations for every pod.',
  podLabels: 'Extra labels for every pod.',
  nodeSelector: 'Scheduling for every pod. A component block can override each of these.',
  affinity: 'Unset, replicas of one component prefer different nodes and zones.',
  tolerations: 'Tolerations for every pod.',
  topologySpreadConstraints: 'Spread constraints for every pod.',
  priorityClassName: 'An existing PriorityClass for every pod.',
  priorityClasses: 'Creates a cluster-wide PriorityClass for the serving pods.',
  preStopDrainSeconds: 'Seconds a stopping pod keeps serving before it is signalled.',
  terminationGracePeriodSeconds: 'Must cover the pre-stop pause and the shutdown drain.',
  minReadySeconds: 'Seconds a new pod must stay ready before a rollout counts it.',
  revisionHistoryLimit: 'Old ReplicaSets kept for rollback.',
  progressDeadlineSeconds: 'Seconds a rollout may make no progress before it fails.',
  livenessProbe: 'Restarts a gateway or optimizer that stops answering.',
  startupProbe: 'Gives a starting pod time to run its database migrations.',
  podDisruptionBudget: 'Limits how many pods a node drain may evict at once.',
  gateway: 'Gateway.',
  'gateway.replicas': 'Unset: autoscaled. A number fixes the pod count.',
  'gateway.autoscaling': 'Needs a metrics server in the cluster.',
  'gateway.resources': 'CPU and memory per pod.',
  'gateway.contentMode': 'encrypted or off, read by the optimizer. The gateway\'s own mode is set in the console.',
  'gateway.upstreamUrl': 'An existing OpenAI-compatible endpoint to send requests to. No credentials in the URL.',
  'gateway.publicUrl': 'URL developer tools use. Defaults to https://<host>.',
  'gateway.consolePublicUrl': 'URL of the console, when it differs from the gateway URL.',
  'gateway.trustProxy': 'Set "false" only if the gateway Service is exposed with no proxy in front.',
  'gateway.spendRetentionDays': 'Days of spend and trace data to keep; 0 keeps everything.',
  'gateway.metering': 'Usage metering for the subscription.',
  'gateway.extraEnv': 'More environment variables, each read from a Secret or ConfigMap:\n[{name: HTTPS_PROXY, valueFrom: {secretKeyRef: {name: my-proxy, key: url}}}]',
  'gateway.extraVolumes': 'More volumes and where to mount them, for example a database CA bundle.',
  'gateway.persistence': 'A data volume. It limits the gateway to one pod.',
  optimizer: 'Optimizer.',
  'optimizer.replicas': 'Unset: two pods.',
  'optimizer.persistence': 'A data volume. It limits the optimizer to one pod.',
  'optimizer.extraEnv': 'Same shape as gateway.extraEnv.',
  proxy: 'Proxy that serves the console.',
  'proxy.service': 'Type, node port and allowed source ranges of the console Service.',
  'proxy.extraEnv': 'Same shape as gateway.extraEnv.',
  postgres: 'The PostgreSQL database, which you run outside this chart, for example on Amazon RDS.',
  'postgres.external.databaseUrlSecretKeyRef': 'An existing Secret and the key in it that holds the connection URL.\nAmazon RDS requires TLS: end the URL with ?sslmode=verify-full.',
  'postgres.external.maxConnections': 'The connection limit of the database. A render that could exceed it is refused.',
  optimizerRequestSigning: 'The gateway signs optimizer requests; keys ANYRAY_OPTIMIZER_SIGNING_KEY and\nANYRAY_OPTIMIZER_VERIFY_KEY in secretName. Turn on enforce only after enabled has rolled out.',
  networkPolicy: 'Lets only gateway pods reach the optimizer.',
  ingress: 'Ingress for the console and gateway. Set ingress or httpRoute, not both.',
  'ingress.tls': 'Names of existing TLS Secrets and their hosts.',
  httpRoute: 'Gateway API HTTPRoute attached to a Gateway you already run.',
};

const secretName = /pass(word|wd)|secret|token|api_?key|credential|private|certificate|database_?url|dsn|connection_?string|access_?key/i;
const SECRET_REFERENCES = ['secretName', 'image.pullSecrets', 'postgres.external.databaseUrlSecretKeyRef', 'postgres.external.databaseUrlSecretKeyRef.name', 'postgres.external.databaseUrlSecretKeyRef.key', 'serviceAccount.automountServiceAccountToken'];
const keyPaths = lines => {
  const stack = [];
  return lines.flatMap(line => {
    const key = line.match(/^(\s*)([A-Za-z_][\w.-]*):/);
    if (!key) return [];
    stack.length = key[1].length / 2;
    stack.push(key[2]);
    return [stack.join('.')];
  });
};

const buildValues = (text, inputs) => {
  const file = 'values.yaml';
  const lines = yamlLines(text);
  onlyKeys(lines, 'images', [...COMPONENTS, 'postgres'], file);
  for (const c of COMPONENTS) {
    onlyKeys(lines, `images.${c}`, ['repository', 'tag'], file);
    locate(lines, `images.${c}.repository`, file);
  }
  onlyKeys(lines, 'postgres.external', ['databaseUrl', 'databaseUrlSecretKeyRef', 'maxConnections'], file);
  for (const path of REMOVED) removeKey(lines, path, file);
  onlyKeys(lines, 'postgres', ['external'], file);
  for (const c of COMPONENTS) {
    setKey(lines, `images.${c}`, [`${c}:`, `  registry: "${inputs.registry}"`, `  repository: "${inputs.repositories[c]}"`, `  tag: "${inputs.tag}"`], file);
  }
  setKey(lines, 'postgres.external.databaseUrlSecretKeyRef', ['databaseUrlSecretKeyRef:', '  name: anyray-database', '  key: DATABASE_URL'], file);

  for (const path of keyPaths(lines)) {
    check(!secretName.test(path.split('.').at(-1)) || SECRET_REFERENCES.includes(path), `${file}: ${path} looks like it holds a secret; the variant takes only Secret names`);
  }
  for (const key of keyPaths(lines).filter(p => !p.includes('.'))) {
    check(COMMENTS[key], `${file}: ${key} is new: add its comment in build-chart.mjs once you know the variant should carry it`);
  }
  for (const [path, comment] of Object.entries(COMMENTS)) {
    const [start] = locate(lines, path, file);
    const pad = ' '.repeat(indentOf(lines[start]));
    lines.splice(start, 0, ...(pad ? [] : ['']), ...comment.split('\n').map(l => `${pad}# ${l}`));
  }
  return `${lines.join('\n').trim()}\n`;
};

const buildChartYaml = (text, inputs) => {
  const file = 'Chart.yaml';
  const lines = yamlLines(text);
  setKey(lines, 'version', [`version: ${inputs.version}${inputs.test ? '-test' : ''}`], file);
  setKey(lines, 'appVersion', [`appVersion: "${inputs.tag}"`], file);
  setKey(lines, 'description', [`description: ${inputs.test ? 'TEST BUILD, not for release. ' : ''}Anyray gateway, optimizer and console. Needs a PostgreSQL database.`], file);
  removeKey(lines, 'sources', file);
  removeKey(lines, 'annotations', file);
  check(!lines.some(l => l.startsWith('dependencies:')), `${file}: the variant takes no chart dependencies`);
  if (inputs.test) lines.push('annotations:', `  ${TEST_ANNOTATION}: "true"`);
  return `${lines.join('\n')}\n`;
};

const verifyTemplates = chart => {
  const templates = [...chart].filter(([f]) => f.startsWith('templates/'));
  const defined = new Set(templates.flatMap(([, t]) => [...t.matchAll(/define "([^"]+)"/g)].map(m => m[1])));
  const allowed = new Set(COMPONENTS.map(imageLine));
  for (const [file, text] of templates) {
    for (const line of text.split('\n')) {
      check(!/^\s*(- )?image\s*:/.test(line) || allowed.has(line.trim().replace(/^- /, '')), `${file}: image not read from values: ${line.trim()}`);
      check(!/\.dkr\.ecr\.|public\.ecr\.aws|docker\.io|registry\.k8s\.io|ghcr\.io|quay\.io/.test(line), `${file}: names a registry: ${line.trim()}`);
      check(!/^kind:\s*(StatefulSet|CronJob|Job|DaemonSet|Pod)\s*$/.test(line), `${file}: the variant ships no ${line.slice(5).trim()}`);
    }
    const gone = text.match(/\.Values\.(autoUpdate|global|podSecurityContext|containerSecurityContext|image\.tag|proxy\.nonRoot|postgres(?!\.external\b)[\w.]*|[\w.]*external\.databaseUrl\b)/);
    check(!gone, `${file}: reads ${gone?.[0]}, which the variant does not have`);
    for (const [, name] of text.matchAll(/include "([^"]+)"/g)) check(defined.has(name), `${file}: includes "${name}", which the variant does not define`);
  }
};

const main = () => {
  const inputs = readInputs();
  check(!existsSync(inputs.out) || readdirSync(inputs.out).length === 0, `${inputs.out} is not empty`);

  const chart = readSource(inputs.source);
  for (const [file, text] of chart) {
    if (file.startsWith('templates/')) chart.set(file, stripTemplateComments(text));
  }
  transformTemplates(chart);
  chart.set('values.yaml', buildValues(chart.get('values.yaml'), inputs));
  chart.set('Chart.yaml', buildChartYaml(chart.get('Chart.yaml'), inputs));
  chart.set('templates/NOTES.txt', readFileSync(join(HERE, 'NOTES.txt'), 'utf8'));
  chart.set('values.schema.json', readFileSync(join(HERE, 'values.schema.json'), 'utf8'));
  verifyTemplates(chart);

  for (const [file, text] of [...chart].sort(([a], [b]) => (a < b ? -1 : 1))) {
    mkdirSync(dirname(join(inputs.out, file)), { recursive: true });
    writeFileSync(join(inputs.out, file), text);
  }
  process.stdout.write(`${inputs.test ? 'Test build' : 'Chart'} ${inputs.version} written to ${inputs.out}\n`);
};

try {
  main();
} catch (error) {
  process.stderr.write(`build-chart: ${error.message}\n`);
  process.exit(1);
}
