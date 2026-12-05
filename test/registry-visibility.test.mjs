import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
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
    assert.ok(f.calls.length <= 10);
    assert.ok(f.elapsed() <= 120000);
  }
});
test('nonvisibility, malformed, wrong version/name, and timeout fail immediately', async () => {
  for (const response of [
    {status:1, stderr:'npm error code E403'},
    {status:1, stderr:'npm error code E404'},
    {...missing, stderr:missing.stderr.replaceAll(version, '4.37.2')},
    {status:null, error:new Error('timeout')},
    {status:0, stdout:'{}'},
    {status:0, stdout:'not-json'},
    {status:0, stdout:raw.replace(version,'4.37.2')},
    {status:0, stdout:raw.replace(pkg,'other-package')},
    {status:0, stdout:raw.replace('sha512-','invalid-')}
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
