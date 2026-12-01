import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFile } from 'node:fs/promises';
import { parseStrictJson, validateOptionalPolicy, verifyLiveOptionalPolicy } from '../scripts/check-optional-generation-policy.mjs';

const cp = 'mriekki/project-forge-control-plane';
const refUrl = 'https://api.github.com/repos/' + cp + '/git/ref/heads/main';
const a = 'a'.repeat(40), b = 'b'.repeat(40), revision = 'c'.repeat(40);
const profiles = ['greenfield-household-project', 'greenfield-household-feedback-project'];
const descriptor = (version = '4.36.6', advertised = profiles, rev = revision) => ({
  schemaVersion: 1, channel: 'stable', controlPlane: { repository: cp },
  generation: { package: '@mriekki/project-forge', profile: 'greenfield-project',
    packageVersion: version, bootstrap: { revision: rev }, optionalProfiles: advertised },
});
const tuples = (version = '4.36.6', rev = revision, ps = profiles) =>
  ps.map(profile => ({ bootstrapRevision: rev, packageVersion: version, profile }));
const policy = (qualifiedProfiles = tuples()) => ({ schemaVersion: 2, qualifiedProfiles });
const ref = sha => ({ ref: 'refs/heads/main', url: 'https://api.github.com/repos/' + cp + '/git/refs/heads/main', object: { type: 'commit', sha,
  url: 'https://api.github.com/repos/' + cp + '/git/commits/' + sha } });
const rawUrl = sha => 'https://raw.githubusercontent.com/' + cp + '/' + sha + '/config/optional-generation-approvals.json';

function response(url, body, overrides = {}) {
  const res = new Response(typeof body === 'string' ? body : JSON.stringify(body));
  return { status: 200, url, redirected: false, headers: res.headers, body: res.body, ...overrides };
}
function fakeFetch(bodies) {
  const calls = [];
  const fn = async (url, options) => {
    calls.push(url);
    assert.equal(options.redirect, 'error');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.cache, 'no-store');
    assert.ok(options.signal);
    assert.equal(Object.hasOwn(options.headers, 'authorization'), false);
    assert.ok(bodies.length, 'unexpected network call');
    const body = bodies.shift();
    return typeof body === 'function' ? body(url, options) : response(url, body);
  };
  return { fn, calls };
}

test('strict JSON rejects duplicate escaped keys, nested duplicates and noninteger schema', () => {
  for (const text of ['{"schemaVersion":2,"schemaVersion":2}', '{"a":1,"\\u0061":2}',
    '{"x":[{"a":0,"a":1}]}', '{"schemaVersion":2.0}', '{"schemaVersion":2e0}']) {
    assert.throws(() => parseStrictJson(text, { integerOnly: true }));
  }
  assert.deepEqual(parseStrictJson('{"x":[{"a":1},{"a":2}],"s":"a\\\"b"}'),
    { x: [{ a: 1 }, { a: 2 }], s: 'a"b' });
});
test('exact current and proposed tuples; historical and staged future tuples remain valid', () => {
  const p = policy([...tuples('4.36.4'), ...tuples(), ...tuples('4.36.7')]);
  assert.deepEqual(validateOptionalPolicy(descriptor(), p).profiles, profiles);
  assert.equal(validateOptionalPolicy(descriptor('4.36.7'), p, descriptor()).version, '4.36.7');
  assert.throws(() => validateOptionalPolicy(descriptor('4.36.5'), p));
  assert.throws(() => validateOptionalPolicy(descriptor('4.36.4'), p, descriptor()));
});
test('no optional is valid only without a previously supported advertisement', () => {
  assert.deepEqual(validateOptionalPolicy(descriptor('4.36.6', []), policy([])).profiles, []);
  const absent = descriptor(); delete absent.generation.optionalProfiles;
  assert.deepEqual(validateOptionalPolicy(absent, policy()).profiles, []);
  assert.throws(() => validateOptionalPolicy(absent, policy(), descriptor()));
  assert.throws(() => validateOptionalPolicy(descriptor('4.36.7', [profiles[0]]), policy(tuples('4.36.7')), descriptor()));
});
test('reject missing one/both tuples, wrong version/revision and invalid ads or policy shapes', () => {
  for (const p of [policy([]), policy([tuples()[0]]), policy(tuples('4.36.5')),
    policy(tuples('4.36.6', b)), policy([...tuples(), tuples()[0]]),
    { schemaVersion: 1, qualifiedProfiles: tuples() }, { ...policy(), extra: true },
    policy([{ ...tuples()[0], extra: true }]), policy([{ ...tuples()[0], packageVersion: '04.36.6' }]),
    policy([{ ...tuples()[0], bootstrapRevision: 'A'.repeat(40) }]),
    policy([{ ...tuples()[0], profile: 'unknown' }]), policy([null])]) {
    assert.throws(() => validateOptionalPolicy(descriptor(), p));
  }
  for (const d of [descriptor('04.36.6'), descriptor('4.36.6\n'), descriptor('4.36.6', [profiles[0], profiles[0]]),
    descriptor('4.36.6', ['greenfield-project']), descriptor('4.36.6', null),
    descriptor('4.36.6', profiles, 'A'.repeat(40))]) {
    assert.throws(() => validateOptionalPolicy(d, policy()));
  }
});
test('live read pins canonical immutable policy and rechecks main without credentials', async () => {
  const { fn, calls } = fakeFetch([ref(a), policy(), ref(a)]);
  const proof = await verifyLiveOptionalPolicy(descriptor(), { fetchImpl: fn });
  assert.equal(proof.controlPlaneCommit, a);
  assert.deepEqual(calls, [refUrl, rawUrl(a), refUrl]);
});
test('live failures: ref movement, wrong identity, redirects, status, duplicate JSON, oversize, network and body deadline', async () => {
  for (const bodies of [
    [ref(a), policy(), ref(b)],
    [{ ...ref(a), ref: 'refs/heads/other' }],
    [url => response(url, ref(a), { redirected: true })],
    [url => response(url, ref(a), { url: 'https://example.invalid/' })],
    [url => response(url, ref(a), { status: 404 })],
    [ref(a), '{"schemaVersion":2,"schemaVersion":2,"qualifiedProfiles":[]}'],
    [ref(a), url => response(url, 'x'.repeat(1024 * 1024 + 1))],
    [() => { throw new Error('network failure'); }],
    [url => response(url, ref(a), { body: new ReadableStream({ pull() { return new Promise(() => {}); } }) })],
  ]) {
    const { fn } = fakeFetch([...bodies]);
    await assert.rejects(verifyLiveOptionalPolicy(descriptor(), { fetchImpl: fn, timeoutMs: 25 }));
  }
});
test('required CI and existing alignment/health paths invoke the new gate; tests remain offline', async () => {
  const ci = await readFile(new URL('../.github/workflows/ci.yml', import.meta.url), 'utf8');
  const alignment = await readFile(new URL('../scripts/check-chatgpt-contract-alignment.mjs', import.meta.url), 'utf8');
  const health = await readFile(new URL('../.github/workflows/stable-platform-health.yml', import.meta.url), 'utf8');
  assert.match(ci, /if: matrix\.node == '22'[\s\S]*?node scripts\/check-optional-generation-policy\.mjs/);
  assert.match(ci, /git show "\$\{PR_BASE_SHA\}:chatgpt\/current\.json"/);
  assert.match(ci, /needs\.test\.result.*success/);
  assert.match(alignment, /await checkOptionalPolicy\(/);
  assert.match(health, /node scripts\/check-chatgpt-contract-alignment\.mjs/);
});
