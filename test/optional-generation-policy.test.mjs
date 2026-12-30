import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFile, mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { parseStrictJson, validateOptionalPolicy, verifyLiveOptionalPolicy,
  isUnrelatedReleaseDelta, canSkipLiveForReleaseDelta, checkOptionalPolicy,
  optionalPolicyHoldMessage } from '../scripts/check-optional-generation-policy.mjs';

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
function fakeFetch(bodies, authorizationFor = () => undefined) {
  const calls = [];
  const fn = async (url, options) => {
    calls.push(url);
    assert.equal(options.redirect, 'error');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.cache, 'no-store');
    assert.ok(options.signal);
    assert.equal(options.headers.authorization, authorizationFor(url));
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
test('scope excludes only positively identified distribution and receipt paths', () => {
  assert.equal(isUnrelatedReleaseDelta(['release/receipts/4.42.0.json']), true);
  assert.equal(isUnrelatedReleaseDelta(['package.json', 'package-lock.json', 'assets/generated/ASSEMBLY.json',
    'src/cli.mjs', 'release/native-selections/4.42.0.json', 'README.md']), true);
  for (const file of ['chatgpt/current.json', 'chatgpt/contracts/v20/ADMIN.md',
    'scripts/check-optional-generation-policy.mjs', '.github/workflows/ci.yml',
    'scripts/check-chatgpt-contract-alignment.mjs', '.github/workflows/stable-platform-health.yml',
    'test/optional-generation-policy.test.mjs', '.npmrc', 'release/receipts/latest.json',
    'assets/../chatgpt/current.json', 'assets//bad', 'assets/bad\\name', 'docs/unknown.md']) {
    assert.equal(isUnrelatedReleaseDelta(['release/receipts/4.42.0.json', file]), false, file);
  }
  assert.equal(isUnrelatedReleaseDelta([]), false);
  assert.equal(isUnrelatedReleaseDelta(null), false);
});

test('exact Git delta controls CI only; unknown bases and changed inputs require live proof', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pf-policy-scope-'));
  const git = (...args) => execFileSync('git', args, { cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();
  const put = async (file, value) => {
    const target = path.join(root, file);
    await mkdir(path.dirname(target), { recursive: true });
    await writeFile(target, value);
  };
  const commit = message => {
    git('add', '-A');
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', message);
    return git('rev-parse', 'HEAD');
  };
  const unexpected = async () => { throw new Error('unexpected live request'); };
  try {
    git('init', '-q', '-b', 'main');
    await put('chatgpt/current.json', JSON.stringify(descriptor()));
    const base = commit('base');
    await put('release/receipts/4.42.0.json', '{}');
    const receipt = commit('receipt');
    assert.equal(canSkipLiveForReleaseDelta(root, base), true);
    assert.equal((await checkOptionalPolicy(root, undefined, { ciBase: base, fetchImpl: unexpected })).skipped, true);
    assert.equal(canSkipLiveForReleaseDelta(root, receipt), false);
    for (const invalid of ['', '0'.repeat(40), 'f'.repeat(40), 'HEAD']) {
      assert.equal(canSkipLiveForReleaseDelta(root, invalid), false);
      await assert.rejects(checkOptionalPolicy(root, undefined, { ciBase: invalid, fetchImpl: unexpected }));
    }
    const ordinary = fakeFetch([ref(a), policy(), ref(a)]);
    assert.equal((await checkOptionalPolicy(root, undefined, { fetchImpl: ordinary.fn })).controlPlaneCommit, a);
    await put('chatgpt/current.json', JSON.stringify(descriptor('4.36.7')));
    assert.equal(canSkipLiveForReleaseDelta(root, base), false, 'dirty tracked input');
    const stable = commit('stable');
    assert.equal(canSkipLiveForReleaseDelta(root, receipt), false);
    await assert.rejects(checkOptionalPolicy(root, undefined, { ciBase: receipt, fetchImpl: unexpected }));
    const live = fakeFetch([ref(a), policy(tuples('4.36.7')), ref(a)]);
    assert.equal((await checkOptionalPolicy(root, undefined, { ciBase: receipt, fetchImpl: live.fn })).version, '4.36.7');
    await put('.github/workflows/ci.yml', 'changed');
    commit('workflow');
    assert.equal(canSkipLiveForReleaseDelta(root, stable), false);
    git('checkout', '-q', '-b', 'other', base);
    await put('assets/new.txt', 'other');
    const other = commit('other');
    git('checkout', '-q', 'main');
    assert.equal(canSkipLiveForReleaseDelta(root, other), false, 'nonancestor');
    const prior = git('rev-parse', 'HEAD');
    await mkdir(path.join(root, 'assets'), { recursive: true });
    git('mv', '.github/workflows/ci.yml', 'assets/renamed.yml');
    commit('rename');
    assert.equal(canSkipLiveForReleaseDelta(root, prior), false, 'rename cannot hide protected deletion');
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('diagnostics identify stage and HTTP status without leaking arbitrary exception details', async () => {
  const limited = fakeFetch([url => response(url, ref(a), {
    status: 403, headers: new Headers({ 'x-ratelimit-remaining': '0' }),
  })]);
  await assert.rejects(verifyLiveOptionalPolicy(descriptor(), { fetchImpl: limited.fn }), error => {
    assert.match(optionalPolicyHoldMessage(error), /initial main ref: HTTP 403 \(rate-limit remaining is zero\)/);
    return true;
  });
  const unavailable = fakeFetch([ref(a), url => response(url, 'not json', { status: 503 })]);
  await assert.rejects(verifyLiveOptionalPolicy(descriptor(), { fetchImpl: unavailable.fn }), error => {
    assert.match(optionalPolicyHoldMessage(error), /immutable policy: HTTP 503/);
    return true;
  });
  const unknown = fakeFetch([ref(a), policy(), () => { throw new Error('private exception text'); }]);
  await assert.rejects(verifyLiveOptionalPolicy(descriptor(), { fetchImpl: unknown.fn }), error => {
    const message = optionalPolicyHoldMessage(error);
    assert.match(message, /main ref recheck: network or response read failed/);
    assert.doesNotMatch(message, /private exception text/);
    return true;
  });
  assert.doesNotMatch(optionalPolicyHoldMessage(new Error('private path')), /private path/);
});

test('schema-3 bootstrap floor rules qualify routine releases without per-version tuple churn', () => {
  const v3 = {
    schemaVersion: 3,
    qualifiedBootstrapProfiles: [
      { bootstrapRevision: a, minPackageVersion: '4.36.3', maxPackageVersion: '4.36.4', profiles },
      { bootstrapRevision: revision, minPackageVersion: '4.36.4', excludedPackageVersions: ['4.36.5'], profiles },
    ],
  };
  assert.deepEqual(validateOptionalPolicy(descriptor('4.36.4'), v3).profiles, profiles);
  assert.deepEqual(validateOptionalPolicy(descriptor('4.46.0'), v3, descriptor('4.45.0')).profiles, profiles);
  assert.deepEqual(validateOptionalPolicy(descriptor('5.0.0'), v3, descriptor('4.46.0')).profiles, profiles);
  assert.throws(() => validateOptionalPolicy(descriptor('4.36.5'), v3));
  assert.throws(() => validateOptionalPolicy(descriptor('4.36.3'), v3));
  assert.deepEqual(validateOptionalPolicy(descriptor('4.36.4', profiles, a), v3).profiles, profiles);
  assert.throws(() => validateOptionalPolicy(descriptor('4.36.5', profiles, a), v3));
  assert.throws(() => validateOptionalPolicy(descriptor('4.45.0'), v3, descriptor('4.46.0')));
  for (const bad of [
    { schemaVersion: 3, qualifiedBootstrapProfiles: [{ bootstrapRevision: revision, minPackageVersion: '4.36.4', profiles }, { bootstrapRevision: revision, minPackageVersion: '4.37.0', profiles }] },
    { schemaVersion: 3, qualifiedBootstrapProfiles: [{ bootstrapRevision: revision, minPackageVersion: '4.37.0', maxPackageVersion: '4.36.4', profiles }] },
    { schemaVersion: 3, qualifiedBootstrapProfiles: [{ bootstrapRevision: revision, minPackageVersion: '4.36.4', profiles: [] }] },
    { schemaVersion: 3, qualifiedBootstrapProfiles: [{ bootstrapRevision: revision, minPackageVersion: '4.36.4', profiles, extra: true }] },
  ]) {
    assert.throws(() => validateOptionalPolicy(descriptor('4.46.0'), bad));
  }
});

test('transient 503 retries and GitHub contents API raw fallback recover cleanly', async () => {
  const apiUrl = 'https://api.github.com/repos/' + cp + '/contents/config/optional-generation-approvals.json?ref=' + a;
  const { fn, calls } = fakeFetch([
    url => response(url, 'unavailable', { status: 503 }),
    ref(a),
    url => response(url, 'unavailable', { status: 503 }),
    url => response(url, 'unavailable', { status: 503 }),
    url => response(url, policy()),
    ref(a),
  ]);
  const proof = await verifyLiveOptionalPolicy(descriptor(), {
    fetchImpl: fn, maxRetries: 1, retryDelayMs: 1, fallbackToApiContents: true,
  });
  assert.equal(proof.controlPlaneCommit, a);
  assert.deepEqual(calls, [refUrl, refUrl, rawUrl(a), rawUrl(a), apiUrl, refUrl]);
});

test('CI authentication stays on fixed Control Plane API requests, never raw content', async () => {
  const apiUrl = 'https://api.github.com/repos/' + cp + '/contents/config/optional-generation-approvals.json?ref=' + a;
  const { fn, calls } = fakeFetch([
    ref(a),
    url => response(url, 'unavailable', { status: 503 }),
    url => response(url, policy()),
    ref(a),
  ], url => url === refUrl || url === apiUrl ? 'Bearer fixture-token' : undefined);
  const proof = await verifyLiveOptionalPolicy(descriptor(), {
    fetchImpl: fn, fallbackToApiContents: true, githubApiToken: 'fixture-token',
  });
  assert.equal(proof.controlPlaneCommit, a);
  assert.deepEqual(calls, [refUrl, rawUrl(a), apiUrl, refUrl]);
});

test('required CI and existing alignment/health paths invoke the new gate; tests remain offline', async () => {
  const ci = await readFile(new URL('../.github/workflows/ci.yml', import.meta.url), 'utf8');
  const alignment = await readFile(new URL('../scripts/check-chatgpt-contract-alignment.mjs', import.meta.url), 'utf8');
  const health = await readFile(new URL('../.github/workflows/stable-platform-health.yml', import.meta.url), 'utf8');
  assert.match(ci, /if: matrix\.node == '22'[\s\S]*?node scripts\/check-optional-generation-policy\.mjs/);
  assert.match(ci, /git show "\$\{PR_BASE_SHA\}:chatgpt\/current\.json"/);
  assert.match(ci, /--previous-descriptor "\$previous" --ci-base "\$PR_BASE_SHA"/);
  assert.match(ci, /PUSH_BEFORE_SHA: \$\{\{ github\.event\.before \}\}/);
  assert.match(ci, /--ci-base "\$PUSH_BEFORE_SHA"/);
  assert.match(ci, /needs\.test\.result.*success/);
  assert.match(alignment, /await checkOptionalPolicy\(/);
  assert.match(health, /node scripts\/check-chatgpt-contract-alignment\.mjs/);
});
