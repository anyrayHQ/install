import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { cpSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, relative } from 'node:path';
import { after, test } from 'node:test';

const HELM = process.env.HELM || 'helm';
const GENERATOR = 'helm/marketplace/build-chart.mjs';
const REGISTRY = '709825985650.dkr.ecr.us-east-1.amazonaws.com';
const REPOSITORIES = { gateway: 'example-seller/gateway', optimizer: 'example-seller/optimizer', proxy: 'example-seller/proxy' };
const TAG = 'v1.10.725';
const VERSION = '1.2.3';

const work = mkdtempSync(join(tmpdir(), 'anyray-marketplace-'));
after(() => rmSync(work, { recursive: true, force: true }));
let counter = 0;
const scratch = () => join(work, String(++counter));

const inputs = {
  '--registry': REGISTRY,
  '--gateway-repository': REPOSITORIES.gateway,
  '--optimizer-repository': REPOSITORIES.optimizer,
  '--proxy-repository': REPOSITORIES.proxy,
  '--image-tag': TAG,
  '--chart-version': VERSION,
};
const generate = (args, out = scratch()) => ({ out, ...spawnSync('node', [GENERATOR, '--out', out, ...args], { encoding: 'utf8' }) });
const build = (overrides = {}, extra = []) => {
  const args = Object.entries({ ...inputs, ...overrides }).filter(([, v]) => v !== undefined).flat();
  return generate([...args, ...extra]);
};
const built = (overrides, extra) => {
  const r = build(overrides, extra);
  assert.equal(r.status, 0, r.stderr);
  return r.out;
};

let cached;
const chart = () => (cached ??= built());

// No command here may reach whatever cluster the machine's kubeconfig names.
const env = { ...process.env, KUBECONFIG: join(work, 'no-kubeconfig') };
const helm = args => spawnSync(HELM, args, { encoding: 'utf8', maxBuffer: 32 * 1024 * 1024, env });
const sets = values => values.flatMap(v => ['--set', v]);
const render = (values = [], dir = chart()) => {
  const r = helm(['template', 'mp', dir, '--namespace', 'anyray', ...sets(values)]);
  assert.equal(r.status, 0, r.stderr);
  return r.stdout;
};

// Helm is the YAML parser, so the checks need no dependency.
const parse = yaml => {
  const dir = scratch();
  mkdirSync(join(dir, 'templates'), { recursive: true });
  writeFileSync(join(dir, 'Chart.yaml'), 'apiVersion: v2\nname: parse\nversion: 0.0.1\n');
  writeFileSync(join(dir, 'in.yaml'), yaml);
  writeFileSync(join(dir, 'templates', 'out.yaml'), '{{- range $d := mustRegexSplit "(?m)^---[ \\t]*$" (.Files.Get "in.yaml") -1 }}\n{{- $o := fromYaml $d }}\n{{- if $o }}\n---\n{{ toJson $o }}\n{{- end }}\n{{- end }}\n');
  const r = helm(['template', 'p', dir]);
  assert.equal(r.status, 0, r.stderr);
  const docs = r.stdout.split('\n').filter(l => l.startsWith('{')).map(l => JSON.parse(l));
  for (const d of docs) assert.equal(d.Error, undefined, d.Error);
  return docs;
};
const objects = (values, dir) => parse(render(values, dir));
// `helm template` skips NOTES.txt and `helm install` wants a cluster, so render it as an ordinary template.
const notes = (values = [], dir = chart()) => {
  const copy = scratch();
  cpSync(dir, copy, { recursive: true });
  cpSync(join(copy, 'templates', 'NOTES.txt'), join(copy, 'notes.txt'));
  writeFileSync(join(copy, 'templates', 'notes.yaml'), 'notes: {{ tpl (.Files.Get "notes.txt") . | toJson }}\n');
  const out = render(values, copy);
  return JSON.parse(out.split('\n').find(l => l.startsWith('notes: ')).slice(7));
};

const files = dir => readdirSync(dir, { recursive: true, withFileTypes: true }).filter(e => e.isFile()).map(e => relative(dir, join(e.parentPath, e.name))).sort();
const read = (dir, file) => readFileSync(join(dir, file), 'utf8');
const mutate = (file, from, to, source = chart()) => {
  const dir = scratch();
  cpSync(source, dir, { recursive: true });
  const text = read(dir, file);
  assert.ok(text.includes(from), `mutation anchor missing in ${file}: ${from}`);
  writeFileSync(join(dir, file), text.replace(from, () => to));
  return dir;
};

const podSpecs = docs => docs.filter(d => d.spec?.template?.spec || d.spec?.jobTemplate).map(d => ({ name: d.metadata.name, spec: d.spec.template?.spec ?? d.spec.jobTemplate.spec.template.spec }));
const containersOf = spec => [...(spec.initContainers ?? []), ...spec.containers, ...(spec.ephemeralContainers ?? [])];

const imageViolations = (docs, registry = REGISTRY) => podSpecs(docs).flatMap(({ name, spec }) => containersOf(spec).flatMap(c => {
  const match = c.image.match(/^([^/]+)\/(.+):([^:/]+)$/);
  if (!match) return [`${name}: ${c.image} is not registry/repository:tag`];
  const [, host, repository, tag] = match;
  return [
    ...(host === registry ? [] : [`${name}: ${c.image} is outside ${registry}`]),
    ...(Object.values(REPOSITORIES).includes(repository) ? [] : [`${name}: ${c.image} is an undeclared repository`]),
    ...(/^v\d+\.\d+\.\d+$/.test(tag) ? [] : [`${name}: ${c.image} uses a moving tag`]),
  ];
}));

const IMAGE_LINE = /^\s*image: "\{\{ \.Values\.images\.(\w+)\.registry \}\}\/\{\{ \.Values\.images\.\1\.repository \}\}:\{\{ \.Values\.images\.\1\.tag \}\}"$/;
const templateViolations = dir => files(dir).filter(f => f !== 'values.yaml').flatMap(file => read(dir, file).split('\n').flatMap(line => [
  ...(/^\s*(- )?image\s*:/.test(line) && !IMAGE_LINE.test(line) ? [`${file}: ${line.trim()}`] : []),
  ...(/\.dkr\.ecr\.|public\.ecr\.aws|docker\.io|registry\.k8s\.io|ghcr\.io|quay\.io/.test(line) ? [`${file}: names a registry: ${line.trim()}`] : []),
]));

const KINDS = new Set(['ConfigMap', 'Deployment', 'HorizontalPodAutoscaler', 'HTTPRoute', 'Ingress', 'NetworkPolicy', 'PersistentVolumeClaim', 'PodDisruptionBudget', 'PriorityClass', 'Service', 'ServiceAccount']);
const kindViolations = docs => docs.filter(d => !KINDS.has(d.kind)).map(d => `${d.kind} ${d.metadata.name}`);

const securityViolations = docs => podSpecs(docs).flatMap(({ name, spec }) => {
  const pod = spec.securityContext ?? {};
  const bad = [];
  if (spec.hostNetwork || spec.hostPID || spec.hostIPC) bad.push(`${name}: host namespace`);
  for (const c of containersOf(spec)) {
    const own = c.securityContext ?? {};
    const at = `${name}/${c.name}`;
    if ((own.runAsNonRoot ?? pod.runAsNonRoot) !== true) bad.push(`${at}: runAsNonRoot`);
    if (!((own.runAsUser ?? pod.runAsUser) > 0)) bad.push(`${at}: runAsUser`);
    if (!((own.runAsGroup ?? pod.runAsGroup) > 0)) bad.push(`${at}: runAsGroup`);
    if ((own.seccompProfile ?? pod.seccompProfile)?.type !== 'RuntimeDefault') bad.push(`${at}: seccomp`);
    if (own.allowPrivilegeEscalation !== false) bad.push(`${at}: privilege escalation`);
    if (own.privileged) bad.push(`${at}: privileged`);
    if (!own.capabilities?.drop?.includes('ALL') || own.capabilities?.add?.length) bad.push(`${at}: capabilities`);
  }
  return bad;
});

const SECRET_NAME = /pass(word|wd)|secret|token|api_?key|credential|private|certificate|database_?url|dsn|connection_?string|access_?key/i;
const SECRET_REFERENCES = new Set(['secretName', 'image.pullSecrets', 'postgres.external.databaseUrlSecretKeyRef', 'postgres.external.databaseUrlSecretKeyRef.name', 'postgres.external.databaseUrlSecretKeyRef.key', 'postgres.external.databaseUrlSecretKeyRef.optional', 'serviceAccount.automountServiceAccountToken']);
const paths = (value, prefix = '') => value && typeof value === 'object' && !Array.isArray(value)
  ? Object.entries(value).flatMap(([k, v]) => [prefix + k, ...paths(v, `${prefix}${k}.`)])
  : [];
const secretFieldViolations = dir => paths(parse(read(dir, 'values.yaml'))[0]).filter(p => SECRET_NAME.test(p.split('.').at(-1)) && !SECRET_REFERENCES.has(p));

const ingress = ['ingress.enabled=true', 'host=anyray.example.com'];
const route = ['httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway', 'host=anyray.example.com'];
const split = ['topology=split', 'inference.host=inference.anyray.example.com'];
const TOPOLOGIES = {
  default: [],
  ingress,
  httpRoute: route,
  split: [...split, ...ingress],
  splitHttpRoute: [...split, ...route],
  region: ['topology=region', ...ingress],
  persistence: ['gateway.persistence.enabled=true', 'optimizer.persistence.enabled=true', 'gateway.replicas=1'],
  everything: ['networkPolicy.enabled=true', 'priorityClasses.enabled=true', 'optimizer.autoscaling.enabled=true', 'proxy.autoscaling.enabled=true', 'serviceAccount.create=true', 'optimizerRequestSigning.enabled=true', 'optimizerRequestSigning.enforce=true'],
};

test('lint and template pass with no values at all', () => {
  const lint = helm(['lint', chart()]);
  assert.equal(lint.status, 0, lint.stdout + lint.stderr);
  assert.ok(objects().some(d => d.kind === 'Deployment'));
});

test('the chart carries the given version and image tag', () => {
  const meta = parse(read(chart(), 'Chart.yaml'))[0];
  assert.equal(meta.name, 'anyray');
  assert.equal(meta.version, VERSION);
  assert.equal(meta.appVersion, TAG);
  assert.equal(meta.annotations, undefined);
  assert.equal(meta.dependencies, undefined);
});

test('two builds of the same inputs are byte identical', () => {
  const a = built();
  const b = built();
  assert.deepEqual(files(a), files(b));
  for (const file of files(a)) assert.equal(read(a, file), read(b, file), file);
});

test('every rendered image comes from the given registry with an immutable tag', () => {
  for (const [name, values] of Object.entries(TOPOLOGIES)) {
    const docs = objects(values);
    assert.ok(podSpecs(docs).length >= 2, name);
    assert.deepEqual(imageViolations(docs), [], name);
  }
});

test('templates define images only through the AWS reference form', () => {
  assert.deepEqual(templateViolations(chart()), []);
});

test('changing the registry in values.yaml alone moves every image', () => {
  const other = '709825985650.dkr.ecr.eu-west-1.amazonaws.com';
  const dir = scratch();
  cpSync(chart(), dir, { recursive: true });
  writeFileSync(join(dir, 'values.yaml'), read(dir, 'values.yaml').replaceAll(REGISTRY, other));
  for (const [name, values] of Object.entries(TOPOLOGIES)) assert.deepEqual(imageViolations(objects(values, dir), other), [], name);
});

test('the image checks catch a foreign registry, a moving tag and a hardcoded image', () => {
  const line = 'image: "{{ .Values.images.optimizer.registry }}/{{ .Values.images.optimizer.repository }}:{{ .Values.images.optimizer.tag }}"';
  const foreign = mutate('templates/optimizer.yaml', line, 'image: "docker.io/library/nginx:v1.0.0"');
  assert.notDeepEqual(templateViolations(foreign), []);
  assert.match(imageViolations(objects([], foreign)).join(), /outside/);
  const moving = mutate('templates/optimizer.yaml', line, line.replace(':{{ .Values.images.optimizer.tag }}', ':latest'));
  assert.notDeepEqual(templateViolations(moving), []);
  assert.match(imageViolations(objects([], moving)).join(), /moving tag/);
  const hardcoded = mutate('templates/optimizer.yaml', line, `image: "${REGISTRY}/${REPOSITORIES.optimizer}:${TAG}"`);
  assert.notDeepEqual(templateViolations(hardcoded), []);
});

test('no topology renders a StatefulSet, CronJob, Job or bundled Postgres', () => {
  for (const [name, values] of Object.entries(TOPOLOGIES)) {
    const out = render(values);
    assert.deepEqual(kindViolations(parse(out)), [], name);
    assert.doesNotMatch(out, /POSTGRES_PASSWORD|anyray-postgres|anyray-autoupdate|component: (postgres|updater)/, name);
  }
  assert.deepEqual(files(chart()).filter(f => /postgres|autoupdate/i.test(f)), []);
});

test('the kind check catches a StatefulSet and a CronJob', () => {
  for (const [apiVersion, kind] of [['apps/v1', 'StatefulSet'], ['batch/v1', 'CronJob']]) {
    const dir = scratch();
    cpSync(chart(), dir, { recursive: true });
    writeFileSync(join(dir, 'templates', 'extra.yaml'), `apiVersion: ${apiVersion}\nkind: ${kind}\nmetadata:\n  name: extra\n`);
    assert.deepEqual(kindViolations(objects([], dir)), [`${kind} extra`]);
  }
});

test('the database URL comes only from a Secret, for every component that needs it', () => {
  for (const [name, values] of Object.entries(TOPOLOGIES)) {
    const wanted = ['anyray-gateway', 'anyray-optimizer', ...(name.startsWith('split') ? ['anyray-inference'] : [])];
    const pods = podSpecs(objects([...values, 'postgres.external.databaseUrlSecretKeyRef.name=synthetic-db', 'postgres.external.databaseUrlSecretKeyRef.key=url']));
    for (const pod of wanted) {
      const env = pods.find(p => p.name === pod).spec.containers[0].env;
      const urls = env.filter(e => /DB_URL$/.test(e.name));
      assert.ok(urls.some(e => e.name === 'ANYRAY_SPEND_DB_URL'), `${name} ${pod}`);
      for (const e of urls) assert.deepEqual(e.valueFrom, { secretKeyRef: { name: 'synthetic-db', key: 'url' } }, `${name} ${pod} ${e.name}`);
    }
  }
});

test('no value takes a secret', () => {
  assert.deepEqual(secretFieldViolations(chart()), []);
  const schema = JSON.parse(read(chart(), 'values.schema.json'));
  assert.equal(schema.additionalProperties, false);
  assert.deepEqual(Object.keys(parse(read(chart(), 'values.yaml'))[0]).filter(k => !(k in schema.properties)), []);
});

test('the secret field check catches a value that would hold a secret', () => {
  const dir = mutate('values.yaml', '\ngateway:\n', '\ngateway:\n  providerApiKey: ""\n');
  assert.deepEqual(secretFieldViolations(dir), ['gateway.providerApiKey']);
});

const rejected = (values, message) => {
  const r = helm(['template', 'mp', chart(), ...sets(values)]);
  assert.notEqual(r.status, 0, `accepted: ${values.join(' ')}`);
  assert.match(r.stderr, message, values.join(' '));
};

test('the schema rejects secrets, removed values and unknown keys by name', () => {
  rejected(['postgres.external.databaseUrl=postgresql://db.example.com/anyray'], /removed: put the URL in a Secret/);
  rejected(['postgres.enabled=true'], /removed: this chart ships no database/);
  rejected(['autoUpdate.enabled=true'], /removed: versions change only through helm upgrade/);
  rejected(['global.imageRegistry=mirror.example.com'], /removed: set images\.<component>\.registry/);
  rejected(['image.tag=v1.10.725'], /removed: set images\.<component>\.tag/);
  rejected(['podSecurityContext.runAsUser=0'], /removed: every container runs as a fixed non-root user/);
  rejected(['containerSecurityContext.privileged=true'], /removed: every container runs/);
  for (const component of ['gateway', 'optimizer', 'proxy']) {
    rejected([`${component}.podSecurityContext.runAsUser=0`], /removed: every container runs/);
    rejected([`${component}.containerSecurityContext.privileged=true`], /removed: every container runs/);
    rejected([`${component}.extraEnv[0].name=SYNTHETIC`, `${component}.extraEnv[0].value=x`], /value/);
  }
  rejected(['proxy.nonRoot.enabled=false'], /removed: every container runs/);
  rejected(['unknownKey=1'], /unknownKey/);
  rejected(['postgres.external.databaseUrlSecretKeyRef.value=postgresql://db'], /value/);
  rejected(['postgres.external.databaseUrlSecretKeyRef.name='], /name/);
  rejected(['gateway.upstreamUrl=https://user:synthetic@upstream.example.com'], /upstreamUrl/);
  rejected(['images.gateway.tag=latest'], /tag/);
  rejected(['images.gateway.tag=policy-stable'], /tag/);
  for (const name of ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN']) {
    rejected([`gateway.extraEnv[0].name=${name}`, 'gateway.extraEnv[0].valueFrom.secretKeyRef.name=s', 'gateway.extraEnv[0].valueFrom.secretKeyRef.key=k'], /name/);
  }
});

test('extraEnv takes references to Secrets and ConfigMaps', () => {
  const values = ['gateway', 'optimizer', 'proxy'].flatMap(c => [`${c}.extraEnv[0].name=HTTPS_PROXY`, `${c}.extraEnv[0].valueFrom.secretKeyRef.name=synthetic-proxy`, `${c}.extraEnv[0].valueFrom.secretKeyRef.key=url`]);
  for (const { name, spec } of podSpecs(objects(values))) assert.ok(spec.containers[0].env.some(e => e.name === 'HTTPS_PROXY' && e.valueFrom.secretKeyRef.name === 'synthetic-proxy'), name);
});

test('every container runs non-root without privilege escalation', () => {
  for (const [name, values] of Object.entries(TOPOLOGIES)) {
    const docs = objects(values);
    assert.deepEqual(securityViolations(docs), [], name);
    for (const { name: pod, spec } of podSpecs(docs)) {
      const uid = pod === 'anyray-proxy' ? 101 : 1000;
      const { runAsUser, runAsGroup, fsGroup, sysctls } = spec.securityContext;
      assert.deepEqual([runAsUser, runAsGroup, fsGroup], [uid, uid, uid], pod);
      assert.equal(Boolean(sysctls), pod === 'anyray-proxy', pod);
    }
  }
});

test('the security check catches a root or escalating container', () => {
  for (const [from, to, message] of [
    ['runAsNonRoot: true', 'runAsNonRoot: false', /runAsNonRoot/],
    ['runAsUser: {{ $uid }}', 'runAsUser: 0', /runAsUser/],
    ['allowPrivilegeEscalation: false', 'allowPrivilegeEscalation: true', /privilege escalation/],
    ['drop: ["ALL"]', 'drop: []', /capabilities/],
    ['type: RuntimeDefault', 'type: Unconfined', /seccomp/],
  ]) {
    assert.match(securityViolations(objects([], mutate('templates/_helpers.tpl', from, to))).join(), message, to);
  }
});

test('the AWS role reaches only the pods that call Bedrock', () => {
  const role = 'arn:aws:iam::123456789012:role/synthetic';
  const docs = objects([...split, ...ingress, 'serviceAccount.create=true', `serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn=${role}`]);
  assert.equal(docs.find(d => d.kind === 'ServiceAccount').metadata.annotations['eks.amazonaws.com/role-arn'], role);
  assert.deepEqual(Object.fromEntries(podSpecs(docs).map(p => [p.name, p.spec.serviceAccountName])), {
    'anyray-gateway': 'anyray', 'anyray-inference': 'anyray', 'anyray-optimizer': 'default', 'anyray-proxy': 'default',
  });
});

const ELSEWHERE = /setup\.sh|docker|compose|cloudformation|quicklaunch|railway|\bECS\b|\bGKE\b|\bAKS\b|azure|google|\bGCP\b|cloud sql|cloudnativepg|public\.ecr|registry\.k8s|crane |kind |minikube/i;

test('NOTES and value comments point at nothing outside this chart', () => {
  const comments = read(chart(), 'values.yaml').split('\n').filter(l => /^\s*#/.test(l)).join('\n');
  assert.ok(comments.length > 0);
  assert.doesNotMatch(comments, ELSEWHERE);
  for (const [name, values] of Object.entries(TOPOLOGIES)) {
    const text = notes(values);
    assert.match(text, /anyray-database/, name);
    assert.doesNotMatch(text, ELSEWHERE, name);
    assert.doesNotMatch(text, /TEST BUILD/, name);
    assert.doesNotMatch(render(values), /^\s*#(?! Source:)/m, `${name}: manifest comments`);
  }
});

test('the chart ships no files the variant does not use', () => {
  assert.deepEqual(files(chart()).filter(f => !f.startsWith('templates/')), ['Chart.yaml', 'files/edgeRoutes.json', 'values.schema.json', 'values.yaml']);
});

test('a test build uses the public registry and says so', () => {
  const dir = built(Object.fromEntries(Object.keys(inputs).filter(k => /registry|repository/.test(k)).map(k => [k, undefined])), ['--test-public-images']);
  const meta = parse(read(dir, 'Chart.yaml'))[0];
  assert.equal(meta.version, `${VERSION}-test`);
  assert.match(meta.description, /^TEST BUILD/);
  const images = podSpecs(objects([], dir)).map(p => p.spec.containers[0].image).sort();
  assert.deepEqual(images, ['gateway', 'optimizer', 'proxy'].map(c => `public.ecr.aws/anyray/${c}:${TAG}`));
  assert.match(notes([], dir), /TEST BUILD/);
});

test('the generator refuses missing or unsafe inputs', () => {
  for (const [overrides, extra, message] of [
    [{ '--registry': undefined }, [], /--registry is required/],
    [{ '--registry': 'public.ecr.aws' }, [], /ECR/],
    [{ '--registry': 'docker.io' }, [], /ECR/],
    [{ '--image-tag': undefined }, [], /--image-tag is required/],
    [{ '--image-tag': 'latest' }, [], /--image-tag/],
    [{ '--image-tag': 'policy-stable' }, [], /--image-tag/],
    [{ '--chart-version': 'next' }, [], /--chart-version/],
    [{ '--proxy-repository': undefined }, [], /--proxy-repository is required/],
    [{ '--proxy-repository': 'a:b' }, [], /--proxy-repository/],
    [{}, ['--test-public-images'], /--test-public-images/],
    [{}, ['--unknown', 'x'], /--unknown/],
  ]) {
    const r = build(overrides, extra);
    assert.notEqual(r.status, 0, JSON.stringify([overrides, extra]));
    assert.match(r.stderr, message);
  }
});

test('the generator will not write over an existing directory', () => {
  const r = generate(Object.entries(inputs).flat(), chart());
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /not empty/);
});

const sourceCopy = () => {
  const dir = scratch();
  cpSync('helm', dir, { recursive: true });
  return dir;
};
const fromSource = dir => build({}, ['--source', dir]);

const stops = (dir, message) => {
  const r = fromSource(dir);
  assert.notEqual(r.status, 0, String(message));
  assert.match(r.stderr, message);
  assert.match(r.stderr, /^build-chart: /);
};

test('an edit that removes what a transform expects stops the build', () => {
  for (const [file, from, to, message] of [
    ['templates/gateway.yaml', 'image: {{ include "anyray.image"', 'image: {{ include "anyray.picture"', /gateway\.yaml: expected one match, found 0/],
    ['templates/proxy.yaml', '{{- if include "anyray.proxyNonRoot" . }}', '{{- if .Values.proxy.nonRoot.enabled }}', /proxy\.yaml: expected one match, found 0/],
    ['templates/_helpers.tpl', 'define "anyray.securityContextFor"', 'define "anyray.contextFor"', /no define "anyray\.securityContextFor"/],
    ['templates/_helpers.tpl', '.Values.postgres.external.databaseUrl | quote', '.Values.postgres.external.url | quote', /_helpers\.tpl: expected one match, found 0/],
    ['templates/proxy.yaml', '          {{- if include "anyray.proxyNonRoot" . }}\n', '          {{- if include "anyray.proxyNonRoot" . }}\n          {{- if include "anyray.proxyNonRoot" . }}\n', /expected one match, found 2/],
    ['templates/_helpers.tpl', '{{- $chosen = $own -}}', '{{- $chosen = merge $own (dict "runAsUser" 2000) -}}', /define "anyray\.securityContextFor" changed/],
    ['values.yaml', '\nautoUpdate:\n', '\nrollout:\n', /no key autoUpdate/],
    ['values.yaml', '\n    databaseUrl: ""\n', '\n    url: ""\n', /postgres\.external\.url is new/],
    ['Chart.yaml', '\nappVersion:', '\nimageVersion:', /no key appVersion/],
  ]) stops(mutate(file, from, to, sourceCopy()), message);
});

test('an addition to the standard chart that the variant cannot carry stops the build', () => {
  const extra = sourceCopy();
  writeFileSync(join(extra, 'files', 'new.json'), '{}');
  stops(extra, /files\/new\.json is new/);
  const template = sourceCopy();
  writeFileSync(join(template, 'templates', 'extra.yaml'), 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: extra\n');
  stops(template, /templates\/extra\.yaml is new/);
  for (const [file, from, to, message] of [
    ['values.yaml', '\nsecretName:', '\nnewThing: 1\nsecretName:', /newThing is new/],
    ['values.yaml', '\ngateway:\n', '\ngateway:\n  providerApiKey: ""\n', /gateway\.providerApiKey looks like it holds a secret/],
    ['values.yaml', '\nimages:\n', '\nimages:\n  sidecar:\n    repository: busybox\n', /images\.sidecar is new/],
    ['templates/proxy.yaml', '      containers:\n', '      initContainers:\n        - name: wait\n          image: busybox:1.36\n      containers:\n', /image not read from values/],
    ['templates/serviceAccount.yaml', 'kind: ServiceAccount', 'kind: CronJob', /ships no CronJob/],
    ['templates/serviceAccount.yaml', 'kind: ServiceAccount', 'kind: ServiceAccount\n# {{ .Values.global.imageRegistry }}', /reads \.Values\.global/],
    ['templates/serviceAccount.yaml', 'kind: ServiceAccount', 'kind: ServiceAccount\nx: {{ include "anyray.isMovingTag" "v1" }}', /includes "anyray\.isMovingTag"/],
  ]) stops(mutate(file, from, to, sourceCopy()), message);
});

test('the standard package leaves the generator out', () => {
  const dir = scratch();
  mkdirSync(dir);
  const r = helm(['package', 'helm', '-d', dir]);
  assert.equal(r.status, 0, r.stderr);
  const list = spawnSync('tar', ['-tzf', join(dir, readdirSync(dir)[0])], { encoding: 'utf8' }).stdout.split('\n');
  assert.ok(list.includes('anyray/values.yaml'));
  assert.deepEqual(list.filter(f => /marketplace|schema/.test(f)), []);
});
