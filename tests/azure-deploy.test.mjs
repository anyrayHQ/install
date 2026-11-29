import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';

const script = readFileSync('azure/deploy.sh', 'utf8');
const fn = script.slice(script.indexOf('release_priority_classes() {'), script.indexOf('PRIORITY_CLASSES="$('));

// A fake helm: `status` succeeds only when RELEASE is set, `get values` prints VALUES.
const run = ({ release, values = '' }) => {
  const dir = mkdtempSync(join(tmpdir(), 'azure-deploy-'));
  writeFileSync(join(dir, 'helm'), '#!/bin/sh\ncase "$1" in\n  status) [ -n "$RELEASE" ] ;;\n  get) printf "%s" "$VALUES" ;;\nesac\n');
  chmodSync(join(dir, 'helm'), 0o755);
  const r = spawnSync('bash', ['-c', `NAMESPACE=anyray\n${fn}\nrelease_priority_classes`], {
    encoding: 'utf8', env: { ...process.env, PATH: `${dir}:${process.env.PATH}`, RELEASE: release ? '1' : '', VALUES: values },
  });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout.trim();
};

test('a new release gets Postgres-first scheduling', () => {
  assert.equal(run({ release: false }), 'true');
});

test('a release that has none keeps none, so a re-run restarts nothing', () => {
  assert.equal(run({ release: true, values: 'host: a.example.com\ngateway:\n  defaultModel: x\n' }), '');
  assert.equal(run({ release: true, values: 'priorityClasses:\n  enabled: false\n' }), 'false');
});

test('a release that has them keeps them', () => {
  assert.equal(run({ release: true, values: 'host: a\npriorityClasses:\n  enabled: true\nproxy:\n  enabled: false\n' }), 'true');
});

test('an existing pool keeps the bounds earlier versions of the script used', () => {
  assert.match(script, /^EXISTING_POOL_MIN="\$\{NODE_COUNT:-3\}"$/m);
  assert.match(script, /^EXISTING_POOL_MAX="\$\{NODE_MAX_COUNT:-6\}"$/m);
  const pool = script.slice(script.indexOf('az aks show'), script.indexOf('az aks create'));
  assert.ok(!/NODE_COUNT|NODE_MAX_COUNT/.test(pool.replace(/EXISTING_POOL_\w+/g, '')), 'the existing-pool branch must not read the new-cluster defaults');
});
