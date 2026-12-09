import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const envFile = process.env.CLUSTER_DEFAULTS_FILE || 'ci/cluster-defaults.env';
const cluster = Object.fromEntries(readFileSync(envFile, 'utf8').split('\n').filter(l => /^[A-Z_]+=/.test(l)).map(l => l.split('=')));
const node = { cpu: Number(cluster.ANYRAY_NODE_USABLE_CPU_M), mem: Number(cluster.ANYRAY_NODE_USABLE_MEMORY_MI) };
const startNodes = Number(cluster.ANYRAY_NODE_COUNT);
const maxNodes = Number(cluster.ANYRAY_NODE_MAX_COUNT);
const perPodConnections = { gateway: 24, inference: 24, optimizer: 8 };

const helm = (values, extra = []) => spawnSync('helm', ['template', 'fit-test', 'helm', ...extra, '--set', 'host=anyray.example.com', '--set', 'postgres.storage=150Gi', ...values.flatMap(v => ['--set', v])], { encoding: 'utf8' });
const renders = new Map();
const render = values => {
  const key = values.join('\0');
  if (!renders.has(key)) { const r = helm(values); assert.equal(r.status, 0, r.stderr); renders.set(key, r.stdout); }
  return renders.get(key);
};
const docs = out => out.split(/^---$/m).map(d => `\n${d.trim()}\n`).filter(d => d.includes('\nkind: '));
const field = (d, re) => d.match(re)?.[1];
const kindOf = d => field(d, /\nkind: (\S+)/);
const nameOf = d => field(d, /\nmetadata:\n {2}name: (\S+)/);
const ofKind = (out, kind) => docs(out).filter(d => kindOf(d) === kind);
const milli = q => (q.endsWith('m') ? Number(q.slice(0, -1)) : Number(q) * 1000);
const mebi = q => ({ Ki: 1 / 1024, Mi: 1, Gi: 1024 })[q.slice(-2)] * Number(q.slice(0, -2));

const topologies = {
  home: ['topology=single'],
  region: ['topology=region', 'host=eu.anyray.example.com', 'ingress.enabled=true'],
};

const workloads = out => {
  const all = docs(out);
  const hpas = new Map(all.filter(d => kindOf(d) === 'HorizontalPodAutoscaler').map(d => [
    field(d, /scaleTargetRef:[\s\S]*?\n {4}name: (\S+)/),
    { min: Number(field(d, /\n {2}minReplicas: (\d+)/)), max: Number(field(d, /\n {2}maxReplicas: (\d+)/)) },
  ]));
  return all.filter(d => ['Deployment', 'StatefulSet'].includes(kindOf(d))).map(d => {
    const name = nameOf(d);
    const requests = d.match(/requests:\n\s+cpu: "?([^"\n]+)"?\n\s+memory: "?([^"\n]+)"?/);
    const hpa = hpas.get(name);
    const replicas = Number(field(d, /\n {2}replicas: (\d+)/) ?? 1);
    return {
      name,
      component: field(d, /app\.kubernetes\.io\/component: (\S+)/),
      cpu: milli(requests[1]),
      mem: mebi(requests[2]),
      min: hpa?.min ?? replicas,
      max: hpa?.max ?? replicas,
      surge: Number(field(d, /\n\s+maxSurge: (\d+)/) ?? 0),
      priorityClass: field(d, /\n\s+priorityClassName: "?([^"\n]+)"?/),
    };
  });
};

const pods = (list, { max, roll }) => list.flatMap(w => Array.from({ length: (max ? w.max : w.min) + (roll ? w.surge : 0) }, () => w));
const packs = (podList, count) => {
  const free = Array.from({ length: count }, () => ({ ...node }));
  for (const p of [...podList].sort((a, b) => b.cpu - a.cpu)) {
    const slot = free.find(f => f.cpu >= p.cpu && f.mem >= p.mem);
    if (!slot) return false;
    slot.cpu -= p.cpu;
    slot.mem -= p.mem;
  }
  return true;
};
const requested = podList => `${podList.reduce((s, p) => s + p.cpu, 0)}m CPU, ${podList.reduce((s, p) => s + p.mem, 0)}Mi memory in ${podList.length} pods`;

for (const [name, values] of Object.entries(topologies)) {
  test(`${name}: the default pods fit the cluster in ci/cluster-defaults.env at the floor, while rolling and at the autoscaler's maximum`, () => {
    const list = workloads(render(values));
    const fits = (what, podList, nodes) => assert.ok(packs(podList, nodes), `${what} does not fit ${nodes} nodes of ${node.cpu}m CPU and ${node.mem}Mi: ${requested(podList)}`);
    fits('floor', pods(list, { max: false, roll: false }), startNodes);
    for (const w of list.filter(x => x.surge > 0)) {
      fits(`floor plus one rolling ${w.name} pod`, [...pods(list, { max: false, roll: false }), w], startNodes);
    }
    fits("autoscaler's maximum plus one rolling pod of each workload", pods(list, { max: true, roll: true }), maxNodes);
  });

  test(`${name}: the connections the pods can open stay within postgres.maxConnections`, () => {
    const out = render(values);
    const limit = Number(field(out, /max_connections=(\d+)/));
    const needed = pods(workloads(out), { max: true, roll: true }).reduce((sum, p) => sum + (perPodConnections[p.component] ?? 0), 0);
    assert.ok(needed <= limit, `${needed} connections needed at the autoscaler's maximum plus one rolling pod of each kind, postgres.maxConnections is ${limit}`);
  });
}

const prioritized = ['priorityClasses.enabled=true'];

test('with priorityClasses enabled, Postgres is scheduled ahead of every serving pod', () => {
  const out = render(prioritized);
  const classDocs = ofKind(out, 'PriorityClass');
  assert.equal(classDocs.length, 2);
  const classes = new Map(classDocs.map(d => [nameOf(d), Number(field(d, /\nvalue: (-?\d+)/))]));
  const list = workloads(out);
  const priority = w => classes.get(w.priorityClass);
  const postgres = list.find(w => w.component === 'postgres');
  assert.ok(priority(postgres) !== undefined, 'the Postgres pod has no PriorityClass');
  for (const w of list.filter(x => x.component !== 'postgres')) {
    assert.ok(priority(w) !== undefined, `${w.name} has no PriorityClass`);
    assert.ok(priority(postgres) > priority(w), `${w.name} (${priority(w)}) is not below Postgres (${priority(postgres)})`);
  }
  for (const d of classDocs.filter(x => !nameOf(x).endsWith('-database'))) assert.match(d, /\npreemptionPolicy: Never\n/);
});

test('by default the chart adds no PriorityClass, no pod priority and nothing else cluster-wide', () => {
  const out = render([]);
  const clusterWide = docs(out).map(kindOf)
    .filter(k => ['PriorityClass', 'ClusterRole', 'ClusterRoleBinding', 'Namespace', 'StorageClass', 'PersistentVolume', 'CustomResourceDefinition', 'IngressClass'].includes(k));
  assert.deepEqual(clusterWide, []);
  assert.ok(!out.includes('priorityClassName'));
});

test('values from an older release (no priorityClasses map, as --reuse-values gives) still render, with and without the switch', () => {
  assert.ok(!render(['priorityClasses=null']).includes('priorityClassName'));
  const out = render(['priorityClasses.database=null', 'priorityClasses.serving=null', 'priorityClasses.enabled=true']);
  assert.ok(out.includes('priorityClassName'));
  assert.match(out, /\nvalue: 1000\n/);
});

test('a priority value of 0 is kept, not replaced by the default', () => {
  const values = ofKind(render([...prioritized, 'priorityClasses.database.value=0', 'priorityClasses.serving.value=0']), 'PriorityClass').map(d => field(d, /\nvalue: (-?\d+)/));
  assert.deepEqual(values, ['0', '0']);
});

test('a set priorityClassName still wins over the chart classes', () => {
  const out = render(['priorityClassName=synthetic-class', ...prioritized]);
  assert.ok(workloads(out).every(w => w.priorityClass === 'synthetic-class'));
});

test('an external database limit refuses a render that needs more connections and says how many', () => {
  const external = ['postgres.enabled=false', 'postgres.external.databaseUrl=postgres://synthetic@db.example.com/anyray'];
  render(external);
  render([...external, 'postgres.external.maxConnections=288']);
  for (const [extra, needed] of [
    [['postgres.external.maxConnections=287'], 288],
    [['postgres.external.maxConnections=288', 'gateway.autoscaling.maxReplicas=20'], 528],
    [['postgres.external.maxConnections=288', 'optimizer.autoscaling.enabled=true', 'optimizer.autoscaling.maxReplicas=4'], 304],
  ]) {
    const r = helm([...external, ...extra]);
    assert.notEqual(r.status, 0, extra.join(' '));
    assert.match(r.stderr, new RegExp(`postgres\\.external\\.maxConnections.*\\b${needed}\\b`), extra.join(' '));
  }
});

test('an older optimizer image raises the connections needed even with a current gateway', () => {
  const r = helm(['postgres.enabled=false', 'postgres.external.databaseUrl=postgres://synthetic@db.example.com/anyray', 'postgres.external.maxConnections=288', 'images.optimizer.tag=v1.10.420']);
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /postgres\.external\.maxConnections.*\b324\b/);
});

test('the two PriorityClass names stay distinct for the longest namespace', () => {
  const namespace = 'n'.repeat(63);
  const r = helm(prioritized, ['--namespace', namespace]);
  assert.equal(r.status, 0, r.stderr);
  const names = ofKind(r.stdout, 'PriorityClass').map(nameOf);
  assert.equal(new Set(names).size, 2);
  assert.ok(names.every(n => n.includes(namespace)));
});
