import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
import {waitForMetadata, VisibilityTimeout} from '../scripts/wait-registry-visibility.mjs';

const version = '4.37.1';
const pkg = '@mriekki/project-forge';
const raw = JSON.stringify({name: pkg, version,
  dist: {shasum: 'a'.repeat(40), integrity: 'sha512-' + 'A'.repeat(86) + '=='}});
const ok = {status: 0, stdout: raw};
const missing = {status: 1, stderr: 'npm error code E404\nnpm error 404 No match found for version ' +
  version + "\nnpm error 404  '" + pkg + '@' + version + "' is not in this registry.\n"};

function fixture(responses, requestMs = 0) {
  let time = 0;
  const calls = [];
  const opts = {now: () => time, pause: async ms => {time += ms;},
    report: () => {}, query: (v, timeout) => {
      calls.push({v, timeout});
      time += Math.min(timeout, requestMs);
      return responses[Math.min(calls.length - 1, responses.length - 1)];
    }};
  return {opts, calls, elapsed: () => time};
}

test('exact-version E404 then success consumes only valid metadata', async () => {
  const f = fixture([missing, ok]);
  assert.equal(await waitForMetadata(version, f.opts), raw);
  assert.equal(f.calls.length, 2);
  assert.ok(f.calls.every(c => c.v === version && c.timeout <= 15000));
});
test('attempt and total request-inclusive time budgets are bounded', async () => {
  for (const requestMs of [0, 15000]) {
    const f = fixture([missing], requestMs);
    await assert.rejects(waitForMetadata(version, f.opts), VisibilityTimeout);
    assert.ok(f.calls.length <= 36);
    assert.ok(f.elapsed() <= 480000);
  }
});
test('ordinary propagation beyond two minutes can finish without another dispatch', async () => {
  const f = fixture([...Array(12).fill(missing), ok]);
  assert.equal(await waitForMetadata(version, f.opts), raw);
  assert.equal(f.calls.length, 13);
  assert.ok(f.elapsed() > 120000 && f.elapsed() < 480000);
});

test('nonvisibility, malformed, wrong version/name, and timeout fail immediately', async () => {
  for (const response of [
    {status:1, stderr:'npm error code E403'},
    {status:1, stderr:'npm error code E404'},
    {...missing, stderr:missing.stderr + '\nnpm error code E403'},
    {...missing, stderr:missing.stderr.replaceAll(version, '4.37.2')},
    {status:null, error:new Error('timeout')},
    {status:0, stdout:'{}'},
    {status:0, stdout:'not-json'},
    {status:0, stdout:raw.replace(version,'4.37.2')},
    {status:0, stdout:raw.replace(pkg,'other-package')},
    {status:0, stdout:raw.replace('sha512-','invalid-')},
    {status:0, stdout:JSON.stringify({...JSON.parse(raw), dist: {...JSON.parse(raw).dist, shasum: ['a'.repeat(40)]}})}
  ]) {
    const f = fixture([response, ok]);
    await assert.rejects(waitForMetadata(version, f.opts));
    assert.equal(f.calls.length, 1);
  }
});
test('retry is confined to read-only verifier before unchanged latest and archive checks', () => {
  const workflow = fs.readFileSync(new URL('../.github/workflows/npm-publish.yml',import.meta.url),'utf8');
  const start = workflow.indexOf('\n  native-dispatch-verify:');
  const end = workflow.indexOf('\n  native-successor-preflight:', start);
  const verifier = workflow.slice(start,end);
  assert.equal((workflow.match(/wait-registry-visibility\.mjs/g) ?? []).length,1);
  assert.match(verifier,/wait-registry-visibility\.mjs/);
  assert.match(verifier,/latest!==process\.env\.VERSION/);
  assert.match(verifier,/cmp "\$mirror" "\$registry_archive"/);
  assert.match(verifier,/verify-native-publication-provenance\.mjs/);
  assert.doesNotMatch(verifier,/id-token: write|npm publish /);
});

test('CLI uses fresh isolated exact-version npm view, never publish', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pf-registry-test-'));
  try {
    const bin = path.join(dir, 'npm');
    const log = path.join(dir, 'args.json');
    const out = path.join(dir, 'metadata.json');
    const user = path.join(dir, 'user.npmrc');
    const global = path.join(dir, 'global.npmrc');
    fs.writeFileSync(user, '');
    fs.writeFileSync(global, '');
    fs.writeFileSync(bin, '#!/usr/bin/env node\n' +
      'const fs=require("node:fs");fs.writeFileSync(process.env.FIXTURE_LOG,JSON.stringify(process.argv.slice(2)));process.stdout.write(process.env.FIXTURE_METADATA);\n',
      {mode: 0o755});
    const script = new URL('../scripts/wait-registry-visibility.mjs',import.meta.url);
    const run = spawnSync(process.execPath, [script.pathname, version, out, user, global],
      {encoding:'utf8', env:{...process.env, PATH:dir+path.delimiter+process.env.PATH,
        RUNNER_TEMP:dir, FIXTURE_LOG:log, FIXTURE_METADATA:raw}});
    assert.equal(run.status, 0, run.stderr);
    assert.equal(fs.readFileSync(out,'utf8'), raw);
    const args = JSON.parse(fs.readFileSync(log,'utf8'));
    assert.deepEqual(args.slice(0,3), ['view',pkg+'@'+version,'--json']);
    assert.ok(args.includes('--registry=https://registry.npmjs.org/'));
    assert.ok(args.includes('--fetch-retries=0'));
    assert.ok(args.includes('--prefer-online'));
    assert.ok(args.includes('--userconfig='+user));
    assert.ok(args.includes('--globalconfig='+global));
    const cache = args.find(x=>x.startsWith('--cache=')).slice(8);
    assert.equal(fs.existsSync(cache),false);
  } finally {
    fs.rmSync(dir,{recursive:true,force:true});
  }
});

test('unchanged downstream latest guard refuses a different published version', () => {
  const workflow = fs.readFileSync(new URL('../.github/workflows/npm-publish.yml',import.meta.url),'utf8');
  const start = workflow.indexOf('\n  native-dispatch-verify:');
  const end = workflow.indexOf('\n  native-successor-preflight:', start);
  const verifier = workflow.slice(start,end);
  const code = verifier.match(/node -e '([^'\n]+latest!==process\.env\.VERSION[^'\n]+)'/)?.[1];
  assert.ok(code, 'exact verifier latest check');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pf-registry-tags-'));
  try {
    const file = path.join(dir,'tags.json');
    for (const [latest, status] of [[version,0],['4.37.2',2]]) {
      fs.writeFileSync(file,JSON.stringify({latest}));
      const result = spawnSync(process.execPath,['-e',code,file],
        {env:{...process.env, VERSION:version}});
      assert.equal(result.status,status);
    }
  } finally {
    fs.rmSync(dir,{recursive:true,force:true});
  }
});
