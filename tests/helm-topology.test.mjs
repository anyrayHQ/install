import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const helm = values => spawnSync('helm', ['template', 'topology-test', 'helm', '--set', 'host=anyray.example.com', '--set', 'postgres.storage=150Gi', ...values.flatMap(v => ['--set', v])], { encoding: 'utf8' });
const render = values => { const r = helm(values); assert.equal(r.status, 0, r.stderr); return r.stdout; };
const doc = (s, kind, name) => s.split(/^---$/m).find(d => d.includes(`\nkind: ${kind}\n`) && d.includes(`\n  name: ${name}\n`)) || '';
const selectsInference = (d, key) => d.split(`${key}:\n`)[1]?.includes('app.kubernetes.io/component: inference\n');
const split = ['topology=split', 'inference.host=inference.anyray.example.com', 'ingress.enabled=true'];
const httpRoute = ['topology=split', 'inference.host=inference.anyray.example.com', 'httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway'];
const backend = target => ({ inference: 'gateway-inference', console: 'anyray-proxy' })[target] || 'gateway';

test('split refuses settings it cannot run safely', () => {
  for (const [values, message] of [
    [['topology=other'], /topology.*single.*split/],
    [['topology=split'], /requires.*[Ii]ngress.*HTTPRoute/],
    [[...split, 'inference.host=anyray.example.com'], /inference.host.*existing/],
    [[...split, 'ingress.hosts[0].host=inference.anyray.example.com'], /inference.host.*existing/],
    [[...split, 'httpRoute.hostnames[0]=inference.anyray.example.com'], /inference.host.*existing/],
    [[...split, 'gateway.autoscaling.enabled=true'], /gateway.autoscaling.enabled/],
    [[...split, 'gateway.persistence.enabled=true'], /gateway.persistence.enabled/],
    [[...split, 'gateway.service.type=LoadBalancer'], /gateway.service.type/],
    [[...split, 'gateway.service.type=NodePort'], /gateway.service.type/],
    [[...split, 'images.gateway.tag=v1.10.562'], /v1\.10\.563/],
    [[...split, 'inference.terminationGracePeriodSeconds=90'], /drain/],
  ]) {
    const r = helm(values);
    assert.notEqual(r.status, 0, values.join(' '));
    assert.match(r.stderr, message);
  }
  for (const tag of ['v1.10.563', 'policy-stable']) render([...split, `images.gateway.tag=${tag}`]);
});

test('inference pods match the gateway pods apart from name, start command and replica count', () => {
  const optional = ['gateway.trustProxy=true', 'gateway.customHostAllowlist=anyray.example.com', 'gateway.extraEnv[0].name=SYNTHETIC_SECRET', 'gateway.extraEnv[0].valueFrom.secretKeyRef.name=synthetic-secret', 'gateway.extraEnv[0].valueFrom.secretKeyRef.key=value'];
  const volumes = ['gateway.extraVolumes[0].name=ca', 'gateway.extraVolumes[0].secret.secretName=ca', 'gateway.extraVolumeMounts[0].name=ca', 'gateway.extraVolumeMounts[0].mountPath=/etc/anyray/ca'];
  const args = 'args: ["node", "build/start-server.js", "--inference-only"]';
  const strip = d => d.split('\n').filter(l => !/^\s*#/.test(l) && !/^  replicas: /.test(l) && !l.includes(args)).join('\n').replace(/(requests:\n\s+cpu: )\S+/, '$1X')
    .replaceAll('anyray-inference', 'anyray-gateway').replaceAll('component: inference', 'component: gateway').replace('        - name: inference\n', '        - name: gateway\n');
  for (const extra of [[], optional, volumes]) {
    const s = render([...split, ...extra]);
    assert.ok(doc(s, 'Deployment', 'anyray-inference').includes(args));
    assert.equal(strip(doc(s, 'Deployment', 'anyray-inference')), strip(doc(s, 'Deployment', 'anyray-gateway')), extra.join(' '));
  }
});

test('split wiring: gateway stays at two, inference scales, is protected, reaches the optimizer and updates with the gateway', () => {
  const s = render([...split, 'gateway.replicas=1', 'networkPolicy.enabled=true', 'image.tag=policy-stable']);
  assert.match(doc(s, 'Deployment', 'anyray-gateway'), /\n  replicas: 2\n/);
  assert.ok(doc(s, 'PodDisruptionBudget', 'anyray-gateway'));
  assert.equal(doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway'), '');
  assert.match(doc(s, 'HorizontalPodAutoscaler', 'anyray-inference'), /kind: Deployment\n\s+name: anyray-inference\n\s+minReplicas: 2\n\s+maxReplicas: 10\n/);
  assert.ok(selectsInference(doc(s, 'PodDisruptionBudget', 'anyray-inference'), 'matchLabels'));
  assert.ok(selectsInference(doc(s, 'Service', 'gateway-inference'), 'selector'));
  assert.match(doc(s, 'NetworkPolicy', 'anyray-optimizer'), /component: inference/);
  const pins = JSON.parse(JSON.parse(doc(s, 'CronJob', 'anyray-autoupdate').split('name: AUTOUPDATE_PINS')[1].split('\n')[1].trim().slice(7)));
  assert.deepEqual(pins.find(p => p.container === 'inference'), { ...pins.find(p => p.container === 'gateway'), deployment: 'anyray-inference', container: 'inference' });
});

test('split routes model paths to inference on both hosts and everything on the inference host', () => {
  const edge = JSON.parse(readFileSync('helm/files/edgeRoutes.json', 'utf8'));
  const ing = doc(render([...split, 'inference.host=*.inference.example.com']), 'Ingress', 'anyray');
  const existing = ing.split('    - host: anyray.example.com\n')[1].split('    - host:')[0];
  for (const r of edge.ingress) {
    assert.ok(existing.split(`          - path: ${r.path}\n            pathType: ${r.pathType}\n`)[1]?.split('          - path:')[0].includes(`name: ${backend(r.target)}\n`), r.path);
  }
  const inference = ing.split('    - host: "*.inference.example.com"\n')[1];
  assert.deepEqual(inference.match(/- path: .+/g), ['- path: /']);
  assert.ok(inference.includes('name: gateway-inference\n'));
  const h = render(httpRoute);
  const main = doc(h, 'HTTPRoute', 'anyray');
  for (const r of edge.httpRoute) {
    const rule = main.split('    - matches:').find(b => r.matches.every(m => b.includes(`value: ${m.path.value}\n`)));
    assert.ok(rule?.includes(`name: ${backend(r.target)}\n`), r.target);
  }
  const rules = doc(h, 'HTTPRoute', 'anyray-inference').split('    - matches:');
  assert.equal(rules.length, 2);
  assert.ok(rules[0].includes('- "inference.anyray.example.com"') && rules[0].includes('name: synthetic-gateway'));
  assert.match(rules[1], /value: \/\n\s+timeouts:\n\s+request: 0s\n\s+backendRefs:\n\s+- name: gateway-inference\n/);
});

test('split without inference.host routes model paths to inference on the existing host only', () => {
  const edge = JSON.parse(readFileSync('helm/files/edgeRoutes.json', 'utf8'));
  const ing = doc(render(['topology=split', 'ingress.enabled=true']), 'Ingress', 'anyray');
  assert.equal(ing.match(/    - host: .+/g).length, 1);
  const r = edge.ingress.find(r => r.target === 'inference');
  assert.ok(ing.split(`          - path: ${r.path}\n`)[1].split('          - path:')[0].includes('name: gateway-inference\n'));
  const h = render(['topology=split', 'httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway']);
  assert.ok(doc(h, 'HTTPRoute', 'anyray').includes('name: gateway-inference\n'));
  assert.equal(doc(h, 'HTTPRoute', 'anyray-inference'), '');
});
test('split hands both pods the inference URL only when inference.host is set', () => {
  const s = render(split);
  for (const name of ['anyray-gateway', 'anyray-inference']) {
    assert.match(doc(s, 'Deployment', name), /- name: ANYRAY_INFERENCE_PUBLIC_URL\n\s+value: "https:\/\/inference\.anyray\.example\.com"\n/, name);
  }
  assert.doesNotMatch(render(['topology=split', 'ingress.enabled=true']), /ANYRAY_INFERENCE_PUBLIC_URL/);
  assert.doesNotMatch(render(['inference.host=inference.anyray.example.com']), /ANYRAY_INFERENCE_PUBLIC_URL/);
  assert.doesNotMatch(render([...split, 'inference.host=*.inference.anyray.example.com']), /ANYRAY_INFERENCE_PUBLIC_URL/, 'a wildcard is not a URL a client can connect to');
  assert.doesNotMatch(render([...split, 'gateway.publicUrl=http://anyray.example.com']), /ANYRAY_INFERENCE_PUBLIC_URL/, 'a plain-HTTP install keeps its gateway URL');
  for (const route of [['ingress.hosts[0].host=mgmt.anyray.example.com'], ['ingress.enabled=false', 'httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway', 'httpRoute.hostnames[0]=mgmt.anyray.example.com']]) {
    assert.match(render([...split, 'host=', ...route]), /- name: ANYRAY_INFERENCE_PUBLIC_URL\n\s+value: "https:\/\/inference\.anyray\.example\.com"\n/, route.join(' '));
  }
});

const region = ['topology=region', 'ingress.enabled=true', 'image.tag=policy-stable'];
const regionForbidden = /ANYRAY_ADMIN_TOKEN|ANYRAY_DEPLOYMENT_TOKEN|ANYRAY_CONTENT_KEY|ANYRAY_METERING_ENABLED|ANYRAY_PSEUDONYM_SALT|ANYRAY_OBSERVABILITY_DB_URL/;

test('region: the gateway pod runs the region entry with region env only', () => {
  const g = doc(render(region), 'Deployment', 'anyray-gateway');
  assert.match(g, /args: \["node", "build\/region-server\.js"\]/);
  assert.match(g, /- name: ANYRAY_REGION_TOKEN\n\s+valueFrom:\n\s+secretKeyRef:\n\s+name: anyray-secrets\n\s+key: ANYRAY_REGION_TOKEN\n/);
  assert.match(g, /- name: ANYRAY_OPTIMIZER_URL\n\s+value: "http:\/\/optimizer:8088"\n/);
  assert.match(g, /key: ANYRAY_OPTIMIZER_TOKEN\n/);
  assert.match(g, /- name: ANYRAY_SPEND_DB_URL\n/);
  assert.match(g, /- name: ANYRAY_GATEWAY_PUBLIC_URL\n\s+value: "https:\/\/anyray\.example\.com"\n/);
  assert.doesNotMatch(g, regionForbidden);
  assert.match(g, /livenessProbe:\n\s+httpGet:\n\s+path: \/livez\n\s+port: 8787\n/);
  assert.match(g, /- containerPort: 8789\n/);
  const opt = ['gateway.trustProxy=true', 'gateway.rateLimitRpm=60', 'gateway.maxBodyBytes=1000', 'gateway.extraEnv[0].name=SYNTHETIC_FLAG', 'gateway.extraEnv[0].value=on'];
  const withOpt = doc(render([...region, ...opt]), 'Deployment', 'anyray-gateway');
  for (const name of ['ANYRAY_TRUST_PROXY', 'ANYRAY_RATE_LIMIT_RPM', 'ANYRAY_MAX_BODY_BYTES', 'SYNTHETIC_FLAG']) assert.match(withOpt, new RegExp(`- name: ${name}\n`), name);
});

test('region: the optimizer pulls from the internal service and holds no home secret', () => {
  const o = doc(render(region), 'Deployment', 'anyray-optimizer');
  assert.match(o, /- name: ANYRAY_REGION_GATEWAY_URL\n\s+value: "http:\/\/gateway-internal:8789"\n/);
  assert.match(o, /key: ANYRAY_OPTIMIZER_TOKEN\n/);
  assert.match(o, /- name: ANYRAY_SPEND_DB_URL\n/);
  assert.doesNotMatch(o, /ANYRAY_ADMIN_TOKEN|ANYRAY_CONTENT_KEY|ANYRAY_CONTENT_MODE|ANYRAY_ALLOW_PLAINTEXT|ANYRAY_OBSERVABILITY_DB_URL/);
});

test('region: gateway-internal is ClusterIP, publishes not-ready endpoints, never on the edge', () => {
  const s = render(region);
  const svc = doc(s, 'Service', 'gateway-internal');
  assert.match(svc, /type: ClusterIP\n/);
  assert.match(svc, /publishNotReadyAddresses: true\n/);
  assert.match(svc, /- port: 8789\n\s+targetPort: 8789\n/);
  assert.match(svc, /selector:\n\s+app\.kubernetes\.io\/name: anyray\n\s+app\.kubernetes\.io\/component: gateway\n/);
  assert.doesNotMatch(doc(s, 'Ingress', 'anyray'), /gateway-internal|8789/);
  const h = render([...region, 'ingress.enabled=false', 'httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway']);
  assert.doesNotMatch(doc(h, 'HTTPRoute', 'anyray'), /gateway-internal|8789/);
  assert.equal(doc(render(['ingress.enabled=true']), 'Service', 'gateway-internal'), '');
});

test('region: no proxy is rendered and every edge target is the gateway', () => {
  const s = render([...region, 'proxy.autoscaling.enabled=true', 'networkPolicy.enabled=true']);
  assert.equal(doc(s, 'Deployment', 'anyray-proxy'), '');
  assert.doesNotMatch(s, /anyray-proxy|component: proxy/);
  const ing = doc(s, 'Ingress', 'anyray');
  assert.deepEqual([...new Set(ing.match(/name: \S+\n\s+port:\n\s+number: \d+/g).map(b => b.replace(/\s+/g, ' ')))], ['name: gateway port: number: 8787']);
  const h = doc(render([...region, 'ingress.enabled=false', 'httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway']), 'HTTPRoute', 'anyray');
  assert.deepEqual([...new Set(h.match(/- name: \S+\n\s+port: \d+/g).map(b => b.replace(/\s+/g, ' ')))], ['- name: gateway port: 8787']);
  const pins = JSON.parse(JSON.parse(doc(s, 'CronJob', 'anyray-autoupdate').split('name: AUTOUPDATE_PINS')[1].split('\n')[1].trim().slice(7)));
  assert.deepEqual(pins.map(p => p.container), ['gateway', 'optimizer']);
});

test('region: with networkPolicy, gateway takes 8787 from anywhere and 8789 from this release\'s optimizer and update job only', () => {
  const np = doc(render([...region, 'networkPolicy.enabled=true']), 'NetworkPolicy', 'anyray-gateway');
  assert.match(np, /podSelector:\n\s+matchLabels:\n\s+app\.kubernetes\.io\/name: anyray\n\s+app\.kubernetes\.io\/component: gateway\n/);
  assert.match(np, /ingress:\n\s+- ports:\n\s+- protocol: TCP\n\s+port: 8787\n\s+- from:\n\s+- podSelector:\n\s+matchLabels:\n\s+app\.kubernetes\.io\/name: anyray\n\s+app\.kubernetes\.io\/component: optimizer\n\s+app\.kubernetes\.io\/instance: topology-test\n\s+- podSelector:\n\s+matchLabels:\n\s+app\.kubernetes\.io\/name: anyray\n\s+app\.kubernetes\.io\/component: updater\n\s+app\.kubernetes\.io\/instance: topology-test\n\s+ports:\n\s+- protocol: TCP\n\s+port: 8789\n/);
  assert.equal(doc(render(['networkPolicy.enabled=true']), 'NetworkPolicy', 'anyray-gateway'), '');
});

test('region: with request signing, the gateway holds the private key and the optimizer never does', () => {
  const s = render([...region, 'optimizerRequestSigning.enabled=true', 'optimizerRequestSigning.enforce=true']);
  assert.match(doc(s, 'Deployment', 'anyray-gateway'), /- name: ANYRAY_OPTIMIZER_SIGNING_KEY\n\s+valueFrom:\n\s+secretKeyRef:\n\s+name: anyray-secrets\n\s+key: ANYRAY_OPTIMIZER_SIGNING_KEY\n\s+optional: true\n/);
  const o = doc(s, 'Deployment', 'anyray-optimizer');
  assert.doesNotMatch(o, /ANYRAY_OPTIMIZER_SIGNING_KEY/);
  assert.match(o, /key: ANYRAY_OPTIMIZER_VERIFY_KEY\n/);
  assert.doesNotMatch(doc(render(region), 'Deployment', 'anyray-gateway'), /ANYRAY_OPTIMIZER_SIGNING_KEY/);
});

test('region: the gateway holds idle connections past a 3600 s load balancer idle timeout', () => {
  const g = doc(render(region), 'Deployment', 'anyray-gateway');
  assert.match(g, /- name: ANYRAY_KEEPALIVE_TIMEOUT_MS\n\s+value: "3700000"\n/);
  assert.match(g, /- name: ANYRAY_HEADERS_TIMEOUT_MS\n\s+value: "3705000"\n/);
  const own = doc(render([...region, 'gateway.extraEnv[0].name=ANYRAY_KEEPALIVE_TIMEOUT_MS', 'gateway.extraEnv[0].value=7200000', 'gateway.extraEnv[1].name=ANYRAY_HEADERS_TIMEOUT_MS', 'gateway.extraEnv[1].value=7205000']), 'Deployment', 'anyray-gateway');
  assert.equal(own.match(/- name: ANYRAY_KEEPALIVE_TIMEOUT_MS\n/g)?.length, 1);
  assert.equal(own.match(/- name: ANYRAY_HEADERS_TIMEOUT_MS\n/g)?.length, 1);
  assert.match(own, /- name: ANYRAY_KEEPALIVE_TIMEOUT_MS\n\s+value: "?7200000"?\n/);
  assert.match(own, /- name: ANYRAY_HEADERS_TIMEOUT_MS\n\s+value: "?7205000"?\n/);
  assert.doesNotMatch(doc(render(['ingress.enabled=true']), 'Deployment', 'anyray-gateway'), /ANYRAY_KEEPALIVE_TIMEOUT_MS|ANYRAY_HEADERS_TIMEOUT_MS/);
});

test('region: the gateway keeps the concurrency cap and auth-fail limit', () => {
  const g = doc(render([...region, 'gateway.maxConcurrentRequests=7', 'gateway.authFailLimit=8']), 'Deployment', 'anyray-gateway');
  assert.match(g, /- name: ANYRAY_MAX_CONCURRENT_REQUESTS\n\s+value: "7"\n/);
  assert.match(g, /- name: ANYRAY_AUTH_FAIL_LIMIT\n\s+value: "8"\n/);
});

for (const [values, err] of [
  [[...region, 'gateway.extraEnv[0].name=ANYRAY_ADMIN_TOKEN', 'gateway.extraEnv[0].value=x'], /ANYRAY_ADMIN_TOKEN is forbidden in a region/],
  [[...region, 'gateway.extraEnv[0].name=ANYRAY_OBSERVABILITY_DB_URL', 'gateway.extraEnv[0].value=x'], /forbidden in a region/],
  [[...region, 'optimizer.extraEnv[0].name=ANYRAY_CONTENT_KEY', 'optimizer.extraEnv[0].value=x'], /ANYRAY_CONTENT_KEY is forbidden in a region/],
  [[...region, 'image.tag=v1.10.636'], /region needs gateway image v1\.10\.637 or newer \(this renders v1\.10\.636\): older images serve without checking home's build/],
  [[...region, 'images.optimizer.tag=v1.10.636'], /region needs optimizer image v1\.10\.637 or newer \(this renders v1\.10\.636\): older images serve without checking home's build/],
]) test(`region refuses ${values.slice(region.length).join(' ')}`, () => { const r = helm(values); assert.notEqual(r.status, 0); assert.match(r.stderr, err); });

for (const [topology, base] of [['single', []], ['split', split], ['region', region]]) {
  for (const component of ['gateway', 'optimizer']) {
    for (const name of ['ANYRAY_REGION_TOKEN', 'ANYRAY_REGION_GATEWAY_URL']) {
      test(`${topology} refuses ${name} in ${component}.extraEnv`, () => {
        const r = helm([...base, `${component}.extraEnv[0].name=${name}`, `${component}.extraEnv[0].value=x`]);
        assert.notEqual(r.status, 0);
        assert.match(r.stderr, new RegExp(`${component}\\.extraEnv: ${name} is set by the chart`));
      });
    }
  }
}

const cronJob = values => doc(render(values), 'CronJob', 'anyray-autoupdate');
const follows = d => JSON.parse(JSON.parse(d.match(/name: AUTOUPDATE_PINS\n\s+value: (".*")\n/)[1]));

test('region: the update job follows home every 5 minutes, reading home\'s build on the internal listener', () => {
  const s = render(region);
  const job = doc(s, 'CronJob', 'anyray-autoupdate');
  assert.match(job, /\n  schedule: "\*\/5 \* \* \* \*"\n/);
  assert.match(job, /\n  concurrencyPolicy: Forbid\n/);
  assert.match(job, /\n  successfulJobsHistoryLimit: 3\n  failedJobsHistoryLimit: 3\n/);
  assert.doesNotMatch(job, /initContainers|rollout|kubectl/);
  assert.match(job, /- name: follow-home\n\s+image: public\.ecr\.aws\/anyray\/gateway:policy-stable\n\s+imagePullPolicy: IfNotPresent\n\s+command: \["node", "\/pin\/autoupdate-pin\.mjs", "follow-home", "http:\/\/gateway-internal:8789\/v1\/region-home-build"\]\n/);
  assert.deepEqual(follows(job), [
    { deployment: 'anyray-gateway', container: 'gateway', image: 'public.ecr.aws/anyray/gateway:policy-stable' },
    { deployment: 'anyray-optimizer', container: 'optimizer', image: 'public.ecr.aws/anyray/optimizer:policy-stable' },
  ]);
  const role = doc(s, 'Role', 'anyray-updater');
  assert.match(role, /rules:\n\s+- apiGroups: \["apps"\]\n\s+resources: \["deployments"\]\n\s+resourceNames: \["anyray-gateway","anyray-optimizer"\]\n\s+verbs: \["get", "patch"\]\n?$/);
});

test('region: an explicit schedule wins, and an optimizer pinned to its own tag is not followed', () => {
  const job = cronJob([...region, 'autoUpdate.schedule=0 */6 * * *', 'images.optimizer.tag=v1.10.637']);
  assert.match(job, /\n  schedule: "0 \*\/6 \* \* \*"\n/);
  assert.deepEqual(follows(job).map(p => p.container), ['gateway']);
});

test('region: a pinned image tag renders no update job, as on home', () => {
  assert.equal(cronJob([...region.filter(v => !v.startsWith('image.tag=')), 'image.tag=v1.10.637']), '');
});

test('home keeps its nightly channel roll', () => {
  const job = cronJob(['image.tag=policy-stable']);
  assert.match(job, /\n  schedule: "30 3 \* \* \*"\n/);
  assert.match(job, /initContainers:/);
  assert.match(job, /- name: kubectl\n/);
  assert.doesNotMatch(job, /follow-home/);
  assert.match(doc(render(['image.tag=policy-stable']), 'Role', 'anyray-updater'), /verbs: \["get", "list", "patch"\]\n\s+- apiGroups: \[""\]\n\s+resources: \["pods"\]/);
});

test('region renders on the image floor', () => {
  render([...region, 'image.tag=v1.10.637']);
});

test('single render is unchanged by the region work', () => {
  // Frozen with CI's helm 3; helm 4 adds blank lines between documents.
  // Every release bump moves the chart version and the image tags, so both sides drop them.
  const unversioned = l => l.replace(/(helm\.sh\/chart: anyray-)[\d.]+$/, '$1X').replace(/(image: public\.ecr\.aws\/anyray\/[a-z-]+:)v[\d.]+$/, '$1X');
  const lines = s => s.split('\n').filter(l => l.trim()).map(unversioned);
  assert.deepEqual(lines(render([])), lines(readFileSync('tests/fixtures/single-render.yaml', 'utf8')));
});

test('the console URL defaults to the gateway origin only when the chart routes that host to the console', () => {
  const consoleUrl = d => d.match(/- name: ANYRAY_CONSOLE_PUBLIC_URL\n\s+value: "([^"]*)"\n/g)?.map(m => m.match(/value: "([^"]*)"/)[1]);
  const gw = values => consoleUrl(doc(render(values), 'Deployment', 'anyray-gateway'));
  const route = ['httpRoute.enabled=true', 'httpRoute.parentRefs[0].name=synthetic-gateway'];
  for (const [values, want] of [
    [['ingress.enabled=true'], 'https://anyray.example.com'],
    [route, 'https://anyray.example.com'],
    [['ingress.enabled=true', 'gateway.publicUrl=https://anyray.example.com/'], 'https://anyray.example.com'],
    [['ingress.enabled=true', 'gateway.publicUrl=http://anyray.example.com'], 'http://anyray.example.com'],
    [['ingress.enabled=true', 'ingress.hosts[0].host=other.anyray.example.com', 'ingress.hosts[1].host=anyray.example.com'], 'https://anyray.example.com'],
    [['ingress.enabled=true', 'ingress.hosts[0].host=other.anyray.example.com', 'ingress.hosts[1].className=synthetic'], 'https://anyray.example.com'],
    [[...route, 'httpRoute.hostnames[0]=other.anyray.example.com', 'httpRoute.hostnames[1]=anyray.example.com'], 'https://anyray.example.com'],
    [['ingress.enabled=true', 'gateway.consolePublicUrl=https://console.anyray.example.com'], 'https://console.anyray.example.com'],
    [['gateway.consolePublicUrl=https://console.anyray.example.com'], 'https://console.anyray.example.com'],
  ]) assert.deepEqual(gw(values), [want], values.join(' '));
  const s = render(split);
  for (const name of ['anyray-gateway', 'anyray-inference']) assert.deepEqual(consoleUrl(doc(s, 'Deployment', name)), ['https://anyray.example.com'], name);
  for (const values of [
    [],
    ['ingress.enabled=true', 'gateway.publicUrl=http://anyray.example.com:30787'],
    ['ingress.enabled=true', 'gateway.publicUrl=https://anyray.example.com/gateway'],
    ['ingress.enabled=true', 'gateway.publicUrl=https://gw.anyray.example.com'],
    [...route, 'host=*.anyray.example.com'],
    ['ingress.enabled=true', 'ingress.hosts[0].host=other.anyray.example.com'],
    [...route, 'httpRoute.hostnames[0]=other.anyray.example.com'],
    ['proxy.service.type=LoadBalancer'],
    ['ingress.hosts[0].host=anyray.example.com', 'httpRoute.hostnames[0]=anyray.example.com'],
  ]) assert.equal(gw(values), undefined, values.join(' '));
  assert.equal(gw(region), undefined, 'a region serves no console');
});

const gateway = values => doc(render(values), 'Deployment', 'anyray-gateway');
const gatewayHpa = values => doc(render(values), 'HorizontalPodAutoscaler', 'anyray-gateway');

test('gateway autoscaling is on by default, so the Deployment leaves the replica count to the HPA', () => {
  const s = render([]);
  assert.doesNotMatch(doc(s, 'Deployment', 'anyray-gateway'), /\n  replicas: /);
  const h = doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway');
  assert.match(h, /name: anyray-gateway\n\s+minReplicas: 2\n\s+maxReplicas: 10\n/);
  assert.match(h, /averageUtilization: 70\n/);
  assert.ok(doc(s, 'PodDisruptionBudget', 'anyray-gateway'));
  assert.match(doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway'), /kind: Deployment\n/);
});

test('gateway CPU request is near real use so the 70% target means something', () => {
  assert.match(gateway([]), /limits:\n\s+cpu: 1000m\n\s+memory: 2Gi\n\s+requests:\n\s+cpu: 1000m\n\s+memory: 512Mi\n/);
});

test('gateway scales in one pod at a time after a long quiet period, and out without a brake', () => {
  const h = gatewayHpa([]);
  assert.match(h, /behavior:\n\s+scaleDown:\n\s+policies:\n\s+- periodSeconds: 300\n\s+type: Pods\n\s+value: 1\n\s+stabilizationWindowSeconds: 600\n/);
  assert.doesNotMatch(h, /scaleUp/);
});

test('an explicit gateway.replicas keeps a fixed count and gets no HPA', () => {
  assert.match(gateway(['gateway.replicas=3']), /\n  replicas: 3\n/);
  assert.equal(gatewayHpa(['gateway.replicas=3']), '');
  assert.match(gateway(['gateway.replicas=1']), /\n  replicas: 1\n/);
});

test('an explicit gateway.autoscaling.enabled wins over gateway.replicas', () => {
  const s = render(['gateway.replicas=3', 'gateway.autoscaling.enabled=true']);
  assert.doesNotMatch(doc(s, 'Deployment', 'anyray-gateway'), /\n  replicas: /);
  assert.ok(doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway'));
  const off = render(['gateway.autoscaling.enabled=false']);
  assert.match(doc(off, 'Deployment', 'anyray-gateway'), /\n  replicas: 2\n/);
  assert.equal(doc(off, 'HorizontalPodAutoscaler', 'anyray-gateway'), '');
});

test('a data volume or the split topology keeps the fixed gateway and renders as before', () => {
  const persisted = render(['gateway.persistence.enabled=true', 'gateway.replicas=1']);
  assert.match(doc(persisted, 'Deployment', 'anyray-gateway'), /\n  replicas: 1\n/);
  assert.equal(doc(persisted, 'HorizontalPodAutoscaler', 'anyray-gateway'), '');
  const s = render(split);
  assert.match(doc(s, 'Deployment', 'anyray-gateway'), /\n  replicas: 2\n/);
  assert.equal(doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway'), '');
  assert.ok(doc(s, 'PodDisruptionBudget', 'anyray-gateway'));
});

test('an image that opens about 47 connections per pod keeps the fixed gateway', () => {
  for (const [tag, hpa] of [['v1.10.430', false], ['v1.10.431', true], ['policy-stable', true]]) {
    const s = render([`image.tag=${tag}`]);
    assert.equal(!!doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway'), hpa, tag);
    assert.equal(/\n  replicas: 2\n/.test(doc(s, 'Deployment', 'anyray-gateway')), !hpa, tag);
  }
  assert.ok(render(['image.tag=v1.10.430', 'gateway.autoscaling.enabled=true']).includes('kind: HorizontalPodAutoscaler'));
});

test('a region gateway scales with the same defaults', () => {
  const s = render(region);
  assert.doesNotMatch(doc(s, 'Deployment', 'anyray-gateway'), /\n  replicas: /);
  assert.match(doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway'), /minReplicas: 2\n\s+maxReplicas: 10\n/);
  assert.match(doc(s, 'Deployment', 'anyray-gateway'), /requests:\n\s+cpu: 1000m\n/);
});

test('gateway and inference readiness probes time out after 5 seconds, not the 1 second default', () => {
  for (const d of [gateway([]), doc(render(split), 'Deployment', 'anyray-inference')]) {
    assert.match(d, /readinessProbe:\n\s+httpGet:\n\s+path: \/\n\s+port: 8787\n\s+initialDelaySeconds: 5\n\s+periodSeconds: 5\n\s+timeoutSeconds: 5\n\s+failureThreshold: 10\n/);
  }
});

test('the HPA ceiling, the optimizers and one surge pod of each stay under the bundled Postgres connection limit', () => {
  const s = render([]);
  const max = Number(doc(s, 'HorizontalPodAutoscaler', 'anyray-gateway').match(/maxReplicas: (\d+)/)[1]);
  const optimizers = Number(doc(s, 'Deployment', 'anyray-optimizer').match(/\n  replicas: (\d+)/)[1]);
  const limit = Number(doc(s, 'StatefulSet', 'anyray-postgres').match(/max_connections=(\d+)/)[1]);
  const surge = 1;
  const used = (max + surge) * 24 + (optimizers + surge) * 8;
  assert.ok(used < limit, `${max}+${surge} gateways x 24 + ${optimizers}+${surge} optimizers x 8 = ${used} vs ${limit}`);
});

test('a spend retention of 0 reaches the gateway and the optimizer, quoted or not', () => {
  const windows = values => {
    const s = render(values);
    return ['anyray-gateway', 'anyray-optimizer'].map(name => doc(s, 'Deployment', name).match(/- name: ANYRAY_SPEND_RETENTION_DAYS\n\s+value: (.+)\n/)?.[1]);
  };
  assert.deepEqual(windows(['gateway.spendRetentionDays=0']), ['"0"', '"0"']);
  assert.deepEqual(windows(['gateway.spendRetentionDays=365']), ['"365"', '"365"']);
  assert.deepEqual(windows([]), [undefined, undefined]);
  assert.deepEqual(windows(['gateway.spendRetentionDays=null']), [undefined, undefined]);
});
