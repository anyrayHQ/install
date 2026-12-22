import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, basename } from 'node:path';
import { test } from 'node:test';
import { compareVersions, publishFeed } from './publish-desktop-feed.mjs';
import { STABLE_DOWNLOADS, channelConfig, feedFiles } from './desktop-channel.mjs';

const names = ['connect-desktop-staging.json', 'connect-desktop-staging.json.asc'];
function fixture(t, { current = '1.0.0', fail = () => false, exists = true, channel = 'staging' } = {}) {
  const directory = mkdtempSync(join(tmpdir(), 'feed-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const { feed, tagPrefix } = channelConfig(channel);
  const manifest = { version: '2.0.0', tag: `${tagPrefix}2.0.0-abcdef` };
  const files = feedFiles(channel, manifest.version);
  for (const { source } of files) writeFileSync(join(directory, source), JSON.stringify(manifest));
  const assets = files.map(({ name }, index) => ({ id: index + 1, name }));
  const calls = [];
  const run = (args) => {
    calls.push(args);
    if (fail(args)) throw new Error('simulated failure');
    if (args[0] === 'release') {
      if (args[1] === 'upload') {
        for (const path of args.slice(5)) assets.push({ id: assets.length + 1, name: basename(path) });
      }
      return '';
    }
    const path = args[1];
    if (path.endsWith('/releases')) return JSON.stringify([exists ? [{ id: 10, tag_name: feed, prerelease: true }] : []]);
    if (path.endsWith('/10/assets')) return JSON.stringify([assets]);
    const id = Number(path.split('/').at(-1));
    const asset = assets.find((item) => item.id === id);
    assert.ok(asset);
    if (args.includes('PATCH')) {
      const name = args.at(-1).slice(5);
      assert.ok(!assets.some((item) => item.id !== id && item.name === name), 'duplicate asset name');
      asset.name = name;
      return '{}';
    }
    if (args.includes('DELETE')) {
      assets.splice(assets.indexOf(asset), 1);
      return '';
    }
    return JSON.stringify(id === 1 ? { version: current } : manifest);
  };
  return { assets, calls, names: files.map(({ name }) => name), publish: () => publishFeed({
    repo: 'anyrayHQ/install', version: manifest.version, tag: manifest.tag, channel, assetsDir: directory }, run) };
}

test('version comparison is numeric and rejects missing/malformed versions', () => {
  assert.equal(compareVersions('1.10.0', '1.9.0'), 1);
  assert.equal(compareVersions('2.0.0', '2.0.0'), 0);
  for (const value of [null, undefined, 0, '', '1.0', '1.0.0-beta', 'v1.0.0']) {
    assert.throws(() => compareVersions(value, '2.0.0'));
  }
});

for (const current of ['3.0.0', null, 'bad']) {
  test(`invalid or newer feed ${current} aborts before writes`, (t) => {
    const f = fixture(t, { current });
    assert.throws(f.publish);
    assert.ok(f.calls.every((args) => args[0] === 'api' && !args.includes('-X')));
  });
}

for (const endpoint of ['/releases', '/releases/assets/1']) {
  test(`lookup failure at ${endpoint} aborts before writes`, (t) => {
    const f = fixture(t, { fail: (args) => args[1].endsWith(endpoint) });
    assert.throws(f.publish);
    assert.deepEqual(f.assets.map((asset) => asset.name), names);
    assert.ok(!f.calls.some((args) => args[0] === 'release'));
  });
}

test('upload failure leaves both original assets untouched', (t) => {
  const f = fixture(t, { fail: (args) => args[1] === 'upload' });
  assert.throws(f.publish);
  assert.deepEqual(f.assets.map((asset) => asset.name), names);
});

test('successful switch stages both files before renaming and removes backups last', (t) => {
  const f = fixture(t);
  f.publish();
  assert.deepEqual(f.assets.map((asset) => asset.name), names);
  assert.ok(f.assets.every((asset) => asset.id > 2));
  assert.ok(f.calls.findIndex((args) => args[1] === 'upload') < f.calls.findIndex((args) => args.includes('PATCH')));
  assert.ok(f.calls.findIndex((args) => args[1] === 'edit') < f.calls.findIndex((args) => args.includes('DELETE')));
});

test('failed switch restores old names and retains candidates for recovery', (t) => {
  let failed = false;
  const f = fixture(t, { fail: (args) => {
    if (!failed && args.includes('PATCH') && args[1].endsWith('/4')) { failed = true; return true; }
    return false;
  } });
  assert.throws(f.publish);
  assert.deepEqual(f.assets.slice(0, 2).map((asset) => asset.name), names);
  assert.ok(f.assets.slice(2).every((asset) => asset.name.endsWith('.pending')));
  assert.throws(f.publish, /Incomplete feed publication/);
});

test('first publication requires a successful empty release listing', (t) => {
  const f = fixture(t, { exists: false });
  f.publish();
  assert.ok(f.calls.some((args) => args[1] === 'create' && args.includes('--latest=false')));
});

test('partial upload preserves the live pair and blocks unattended retry', (t) => {
  const f = fixture(t, { fail: (args) => {
    if (args[1] !== 'upload') return false;
    f.assets.push({ id: 3, name: `${names[0]}.pending` });
    return true;
  } });
  assert.throws(f.publish);
  assert.deepEqual(f.assets.slice(0, 2).map((asset) => asset.name), names);
  assert.throws(f.publish, /Incomplete feed publication/);
});

test('failed rollback retains old bytes and blocks subsequent publication', (t) => {
  let switchingFailed = false;
  const f = fixture(t, { fail: (args) => {
    if (!args.includes('PATCH')) return false;
    if (args[1].endsWith('/4')) switchingFailed = true;
    return switchingFailed;
  } });
  assert.throws(f.publish, /Feed rollback failed/);
  assert.ok(f.assets.some((asset) => asset.id === 1 && asset.name.endsWith('.previous')));
  assert.ok(f.assets.some((asset) => asset.id === 2 && asset.name.endsWith('.previous')));
  assert.throws(f.publish, /Incomplete feed publication/);
});

test('failure after switching both assets rolls back the complete pair', (t) => {
  const f = fixture(t, { fail: (args) => args[1] === 'edit' });
  assert.throws(f.publish);
  assert.deepEqual(f.assets.slice(0, 2).map((asset) => asset.name), names);
  assert.ok(!f.calls.some((args) => args.includes('DELETE')));
});

test('a failed candidate rollback does not skip restoring the remaining old assets', (t) => {
  const f = fixture(t, { fail: (args) => args.includes('PATCH') && args[1].endsWith('/4') });
  assert.throws(f.publish, (error) => {
    assert.ok(error instanceof AggregateError);
    assert.equal(error.errors.length, 2);
    return true;
  });
  assert.deepEqual(f.assets.slice(0, 2).map((asset) => asset.name), names);
  assert.deepEqual(f.calls.filter((args) => args.includes('PATCH')).slice(-4)
    .map((args) => Number(args[1].split('/').at(-1))), [4, 2, 3, 1]);
  assert.ok(!f.calls.some((args) => args.includes('DELETE')));
});

test('rollback reports every failure after attempting every restoration', (t) => {
  let failed = false;
  const f = fixture(t, { fail: (args) => {
    if (!args.includes('PATCH')) return false;
    if (args[1].endsWith('/4')) failed = true;
    return failed;
  } });
  assert.throws(f.publish, (error) => {
    assert.ok(error instanceof AggregateError);
    assert.equal(error.errors.length, 5); // Publication error and all four rollback errors.
    return true;
  });
  assert.deepEqual(f.calls.filter((args) => args.includes('PATCH')).slice(-4)
    .map((args) => Number(args[1].split('/').at(-1))), [4, 2, 3, 1]);
});

test('the stable feed serves its signed manifest plus one unversioned installer per OS', (t) => {
  const directory = mkdtempSync(join(tmpdir(), 'feed-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const version = '2.0.0';
  const manifest = { version, tag: 'connect-desktop-v2.0.0-abcdef' };
  for (const name of ['connect-desktop.json', 'connect-desktop.json.asc']) {
    writeFileSync(join(directory, name), JSON.stringify(manifest));
  }
  for (const suffix of Object.keys(STABLE_DOWNLOADS)) {
    writeFileSync(join(directory, `anyray-connect-desktop-${version}${suffix}`), suffix);
  }
  const calls = [];
  const run = (args) => {
    calls.push(args);
    if (args[0] === 'api') return JSON.stringify([[{ id: 10, tag_name: 'connect-desktop-staging', prerelease: true }]]);
    // The files are copied to a temp dir that is removed after create; read them now.
    if (args[1] === 'create') calls.uploaded = args.slice(args.indexOf('--latest=false') + 1)
      .map((path) => [basename(path), readFileSync(path, 'utf8')]);
    return '';
  };
  publishFeed({ repo: 'anyrayHQ/install', version, tag: manifest.tag, channel: 'stable', assetsDir: directory }, run);
  const create = calls.find((args) => args[0] === 'release' && args[1] === 'create');
  assert.equal(create[2], 'connect-desktop');
  assert.ok(create.includes('--latest=false'));
  assert.deepEqual(calls.uploaded.map(([name]) => name), feedFiles('stable', version).map(({ name }) => name));
  assert.deepEqual(calls.uploaded.slice(2, 6).map(([, body]) => body), Object.keys(STABLE_DOWNLOADS));
  assert.ok(calls.uploaded.slice(2).every(([name]) => !name.includes(version)));
  assert.ok(calls.uploaded.slice(6).every(([, body]) => body === JSON.stringify(manifest)), "each OS's own feed is the signed manifest");
});

test('the staging feed never carries installers, only the signed manifest pair', () => {
  assert.deepEqual(feedFiles('staging', '2.0.0').map(({ name }) => name), names);
  assert.throws(() => feedFiles('production', '2.0.0'), /Unknown desktop channel/);
});

test('updating an existing stable feed switches every asset and removes backups last', (t) => {
  const f = fixture(t, { channel: 'stable' });
  assert.equal(f.names.length, 12);
  f.publish();
  assert.deepEqual(f.assets.map((asset) => asset.name), f.names);
  assert.ok(f.assets.every((asset) => asset.id > 12), 'every live asset is a new upload');
  assert.ok(f.calls.findIndex((args) => args[1] === 'upload') < f.calls.findIndex((args) => args.includes('PATCH')));
  assert.ok(f.calls.findIndex((args) => args[1] === 'edit') < f.calls.findIndex((args) => args.includes('DELETE')));
});

test('a stable switch failing on an installer restores every old asset', (t) => {
  // Asset 16 is the second installer's candidate: manifest pair and one installer already switched.
  const f = fixture(t, { channel: 'stable', fail: (args) => args.includes('PATCH') && args[1].endsWith('/16') });
  assert.throws(f.publish);
  assert.deepEqual(f.assets.slice(0, 12).map((asset) => asset.name), f.names);
  assert.ok(f.assets.slice(12).every((asset) => asset.name.endsWith('.pending')));
  assert.ok(!f.calls.some((args) => args.includes('DELETE')));
  assert.throws(f.publish, /Incomplete feed publication/);
});

test('feedFiles keeps only the installer downloads whose source file is available', () => {
  const version = '2.0.0';
  const available = [`anyray-connect-desktop-${version}-macos-universal.pkg`];
  assert.deepEqual(
    feedFiles('stable', version, available).map(({ name }) => name),
    [
      'connect-desktop.json',
      'connect-desktop.json.asc',
      'anyray-connect-desktop-macos-universal.pkg',
      'connect-desktop-macos.json',
      'connect-desktop-macos.json.asc',
    ]
  );
  assert.equal(feedFiles('stable', version, []).length, 2);
  assert.equal(feedFiles('stable', version).length, 12);
});

test("Linux's own feed moves only when the release has both of its packages", () => {
  const version = '2.0.0';
  const linux = (...suffixes) => feedFiles('stable', version, suffixes.map((suffix) => `anyray-connect-desktop-${version}${suffix}`))
    .some(({ name }) => name === 'connect-desktop-linux.json');
  assert.equal(linux('-linux-x64.deb'), false);
  assert.equal(linux('-linux-x64.rpm'), false);
  assert.equal(linux('-linux-x64.deb', '-linux-x64.rpm'), true);
});

test('a partial stable feed swaps the OSes it has and leaves the feed of a missing OS alone', (t) => {
  const directory = mkdtempSync(join(tmpdir(), 'feed-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const version = '2.0.0';
  const manifest = { version, tag: 'connect-desktop-v2.0.0-abcdef' };
  const present = ['-macos-universal.pkg', '-windows-x64.msi'].map((suffix) => `anyray-connect-desktop-${version}${suffix}`);
  for (const name of ['connect-desktop.json', 'connect-desktop.json.asc', ...present]) writeFileSync(join(directory, name), JSON.stringify(manifest));
  // The live feed serves the manifest pair, the macOS download and feed, and the Linux feed of an older release.
  const assets = ['connect-desktop.json', 'connect-desktop.json.asc', 'anyray-connect-desktop-macos-universal.pkg',
    'connect-desktop-macos.json', 'connect-desktop-macos.json.asc', 'connect-desktop-linux.json', 'connect-desktop-linux.json.asc']
    .map((name, index) => ({ id: index + 1, name }));
  const run = (args) => {
    if (args[0] === 'release') {
      if (args[1] === 'upload') for (const path of args.slice(5)) assets.push({ id: assets.length + 1, name: basename(path) });
      return '';
    }
    const path = args[1];
    if (path.endsWith('/releases')) return JSON.stringify([[{ id: 10, tag_name: 'connect-desktop', prerelease: true }]]);
    if (path.endsWith('/10/assets')) return JSON.stringify([assets]);
    const id = Number(path.split('/').at(-1));
    const asset = assets.find((item) => item.id === id);
    if (args.includes('PATCH')) { asset.name = args.at(-1).slice(5); return '{}'; }
    if (args.includes('DELETE')) { assets.splice(assets.indexOf(asset), 1); return ''; }
    return JSON.stringify(id === 1 ? { version: '1.0.0' } : manifest);
  };
  publishFeed({ repo: 'anyrayHQ/install', version, tag: manifest.tag, channel: 'stable', assetsDir: directory, available: present }, run);
  assert.deepEqual(assets.map((asset) => asset.name).sort(), [
    'anyray-connect-desktop-macos-universal.pkg',
    'anyray-connect-desktop-windows-x64.msi',
    'connect-desktop-linux.json',
    'connect-desktop-linux.json.asc',
    'connect-desktop-macos.json',
    'connect-desktop-macos.json.asc',
    'connect-desktop-windows.json',
    'connect-desktop-windows.json.asc',
    'connect-desktop.json',
    'connect-desktop.json.asc',
  ]);
  // The old assets keep their ids; every swapped one is a new upload.
  assert.deepEqual(assets.filter(({ id }) => id <= 7).map(({ name }) => name), ['connect-desktop-linux.json', 'connect-desktop-linux.json.asc']);
});
