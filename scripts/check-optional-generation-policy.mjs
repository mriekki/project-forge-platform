import { readFile } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const CP = 'mriekki/project-forge-control-plane';
const REF_URL = 'https://api.github.com/repos/' + CP + '/git/ref/heads/main';
const RAW_ROOT = 'https://raw.githubusercontent.com/' + CP + '/';
const CONTENTS_ROOT = 'https://api.github.com/repos/' + CP + '/contents/';
const POLICY_REL_PATH = 'config/optional-generation-approvals.json';
const SHA = /^[0-9a-f]{40}$/;
const VERSION = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;
const OPTIONAL = new Set(['greenfield-household-project', 'greenfield-household-feedback-project']);
const MAX_BYTES = 1024 * 1024;
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

class OptionalPolicyError extends Error {}

function need(condition, message) {
  if (!condition) throw new OptionalPolicyError(message);
}

// A positive allowlist of existing distribution/receipt paths, not a list of
// presumed harmless changes. Unknown or mixed deltas require live proof.
export function isUnrelatedReleaseDelta(paths) {
  return Array.isArray(paths) && paths.length > 0 && paths.every(file =>
    typeof file === 'string' &&
    file.split('/').every(part => part && part !== '.' && part !== '..' && !/[\\\x00-\x1f\x7f]/.test(part)) &&
    (['README.md', 'package.json', 'package-lock.json'].includes(file) ||
      /^(?:assets|bin|src|tools)\/.+/.test(file) ||
      /^release\/(?:native-selections|receipts)\/(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.json$/.test(file)));
}

export function canSkipLiveForReleaseDelta(root, base) {
  if (!exact(base, SHA) || /^0+$/.test(base)) return false;
  const git = (...args) => execFileSync('git', args, {
    cwd: root, encoding: 'utf8', timeout: 10000, maxBuffer: MAX_BYTES,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  try {
    if (git('rev-parse', '--verify', base + '^{commit}').trim() !== base) return false;
    git('merge-base', '--is-ancestor', base, 'HEAD');
    git('diff', '--quiet', 'HEAD', '--');
    const changed = git('diff', '--name-only', '--no-renames', '-z', base, 'HEAD', '--');
    return changed.endsWith('\0') && isUnrelatedReleaseDelta(changed.slice(0, -1).split('\0'));
  } catch {
    return false;
  }
}
function record(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
function keys(value, expected) {
  return record(value) && Object.keys(value).length === expected.length &&
    expected.every(key => Object.hasOwn(value, key));
}
function exact(value, re) {
  return typeof value === 'string' && value === value.trim() && re.test(value);
}

// JSON.parse validates grammar, but does not reject duplicate keys or retain
// integer vs float lexical types. Scan the validated text before using values.
export function parseStrictJson(text, { integerOnly = false } = {}) {
  need(typeof text === 'string' && Buffer.byteLength(text) <= MAX_BYTES, 'Invalid JSON size');
  let value;
  try { value = JSON.parse(text); } catch { throw new OptionalPolicyError('Invalid JSON'); }
  let i = 0;
  const quoted = /"(?:[^"\\\u0000-\u001f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"/y;
  const primitive = /(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)/y;
  function ws() { while (i < text.length && /[ \t\r\n]/.test(text[i])) i++; }
  function take(re) {
    re.lastIndex = i;
    const match = re.exec(text);
    need(match, 'Invalid JSON token');
    i = re.lastIndex;
    return match[0];
  }
  function scan(depth) {
    need(depth <= 64, 'JSON nesting limit exceeded');
    ws();
    if (text[i] === '{') {
      i++; ws();
      const seen = new Set();
      if (text[i] !== '}') {
        while (true) {
          ws();
          const key = JSON.parse(take(quoted));
          need(!seen.has(key), 'Duplicate JSON field');
          seen.add(key);
          ws(); need(text[i++] === ':', 'Invalid JSON object');
          scan(depth + 1); ws();
          if (text[i] !== ',') break;
          i++;
        }
      }
      need(text[i++] === '}', 'Invalid JSON object');
    } else if (text[i] === '[') {
      i++; ws();
      if (text[i] !== ']') {
        while (true) {
          scan(depth + 1); ws();
          if (text[i] !== ',') break;
          i++;
        }
      }
      need(text[i++] === ']', 'Invalid JSON array');
    } else if (text[i] === '"') {
      take(quoted);
    } else {
      const token = take(primitive);
      if (integerOnly && /^-?[0-9]/.test(token)) {
        need(/^-?(?:0|[1-9][0-9]*)$/.test(token), 'Expected JSON integer');
      }
    }
  }
  scan(0); ws(); need(i === text.length, 'Unexpected JSON suffix');
  return value;
}

function advertisement(descriptor) {
  need(record(descriptor) && descriptor.schemaVersion === 1 && descriptor.channel === 'stable' &&
    descriptor.controlPlane?.repository === CP, 'Invalid stable descriptor identity');
  const g = descriptor.generation;
  need(record(g) && g.package === '@mriekki/project-forge' && g.profile === 'greenfield-project' &&
    record(g.bootstrap) && exact(g.bootstrap.revision, SHA) &&
    exact(g.packageVersion, VERSION), 'Invalid stable generation selection');
  const profiles = Object.hasOwn(g, 'optionalProfiles') ? g.optionalProfiles : [];
  need(Array.isArray(profiles) && profiles.every(p => typeof p === 'string' && OPTIONAL.has(p)) &&
    new Set(profiles).size === profiles.length, 'Invalid optional profile advertisement');
  return { revision: g.bootstrap.revision, version: g.packageVersion, profiles: [...profiles] };
}

function compareSemver(left, right) {
  const a = left.split('.').map(BigInt);
  const b = right.split('.').map(BigInt);
  for (let i = 0; i < 3; i++) {
    if (a[i] !== b[i]) return a[i] > b[i] ? 1 : -1;
  }
  return 0;
}

export function validateOptionalPolicy(descriptor, policy, previousDescriptor) {
  const selected = advertisement(descriptor);
  if (previousDescriptor !== undefined) {
    const previous = advertisement(previousDescriptor);
    need(previous.profiles.every(profile => selected.profiles.includes(profile)),
      'Previously advertised optional profile removal requires separate contract reconciliation');
    // Stable must not be downgraded to an earlier tuple, even if it is qualified.
    need(compareSemver(selected.version, previous.version) >= 0, 'Stable package downgrade refused');
  }
  need(record(policy) && Number.isInteger(policy.schemaVersion), 'Invalid qualified profile policy');
  if (policy.schemaVersion === 3) {
    need(keys(policy, ['schemaVersion', 'qualifiedBootstrapProfiles']) &&
      Array.isArray(policy.qualifiedBootstrapProfiles), 'Invalid schema-3 qualified profile policy');
    const byRevision = new Map();
    const allowedKeys = new Set([
      'bootstrapRevision', 'minPackageVersion', 'maxPackageVersion', 'excludedPackageVersions', 'profiles',
    ]);
    for (const item of policy.qualifiedBootstrapProfiles) {
      need(record(item) && Object.keys(item).every(k => allowedKeys.has(k)) &&
        exact(item.bootstrapRevision, SHA) &&
        exact(item.minPackageVersion, VERSION) &&
        Array.isArray(item.profiles) && item.profiles.length > 0 &&
        item.profiles.every(p => typeof p === 'string' && OPTIONAL.has(p)) &&
        new Set(item.profiles).size === item.profiles.length,
        'Invalid schema-3 qualified profile rule');
      need(!byRevision.has(item.bootstrapRevision), 'Duplicate qualified bootstrap revision');
      if (Object.hasOwn(item, 'maxPackageVersion')) {
        need(exact(item.maxPackageVersion, VERSION) &&
          compareSemver(item.maxPackageVersion, item.minPackageVersion) >= 0,
          'Invalid maxPackageVersion');
      }
      if (Object.hasOwn(item, 'excludedPackageVersions')) {
        need(Array.isArray(item.excludedPackageVersions) &&
          item.excludedPackageVersions.every(v => exact(v, VERSION)) &&
          new Set(item.excludedPackageVersions).size === item.excludedPackageVersions.length,
          'Invalid excludedPackageVersions');
      }
      byRevision.set(item.bootstrapRevision, item);
    }
    const rule = byRevision.get(selected.revision);
    for (const profile of selected.profiles) {
      const ok = Boolean(rule) &&
        rule.profiles.includes(profile) &&
        compareSemver(selected.version, rule.minPackageVersion) >= 0 &&
        (!Object.hasOwn(rule, 'maxPackageVersion') || compareSemver(selected.version, rule.maxPackageVersion) <= 0) &&
        !(rule.excludedPackageVersions ?? []).includes(selected.version);
      need(ok, 'Advertised optional profile lacks exact qualification');
    }
    return selected;
  }
  need(keys(policy, ['schemaVersion', 'qualifiedProfiles']) && policy.schemaVersion === 2 &&
    Array.isArray(policy.qualifiedProfiles), 'Invalid schema-2 qualified profile policy');
  const qualified = new Set();
  for (const item of policy.qualifiedProfiles) {
    need(keys(item, ['bootstrapRevision', 'packageVersion', 'profile']) &&
      exact(item.bootstrapRevision, SHA) && exact(item.packageVersion, VERSION) &&
      typeof item.profile === 'string' && OPTIONAL.has(item.profile), 'Invalid qualified profile');
    const tuple = JSON.stringify([item.bootstrapRevision, item.packageVersion, item.profile]);
    need(!qualified.has(tuple), 'Duplicate qualified profile');
    qualified.add(tuple);
  }
  for (const profile of selected.profiles) {
    need(qualified.has(JSON.stringify([selected.revision, selected.version, profile])),
      'Advertised optional profile lacks exact qualification');
  }
  return selected;
}

function isTransientFetchFailure(message) {
  return /: (?:HTTP 50[0234]\b|network or response read failed$)/.test(message);
}

async function sleep(ms, signal) {
  if (ms <= 0) return;
  await new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(new Error('aborted')); return; }
    const id = setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => { clearTimeout(id); reject(new Error('aborted')); }, { once: true });
  });
}

// Fixed URLs and no redirects. One total deadline includes all body reads;
// a bounded stream avoids allocating an unbounded response.
async function fetchJsonOnce(url, fetchImpl, signal, stage, acceptHeader) {
  try {
    const response = await fetchImpl(url, {
      redirect: 'error', credentials: 'omit', cache: 'no-store', signal,
      headers: { 'cache-control': 'no-cache', 'user-agent': 'project-forge-optional-policy',
        accept: acceptHeader },
    });
    const status = Number.isInteger(response.status) && response.status >= 100 && response.status <= 599
      ? response.status : 'unknown';
    const exhausted = (status === 403 || status === 429) &&
      response.headers.get('x-ratelimit-remaining') === '0';
    need(status === 200, 'HTTP ' + status + (exhausted ? ' (rate-limit remaining is zero)' : ''));
    need(response.url === url && !response.redirected, 'Unexpected response origin or redirect');
    const length = response.headers.get('content-length');
    need(length === null || (/^[0-9]+$/.test(length) && Number(length) <= MAX_BYTES),
      'Control Plane response exceeds limit');
    need(response.body, 'Control Plane response body missing');
    const reader = response.body.getReader();
    const chunks = [];
    let bytes = 0;
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        need(value instanceof Uint8Array, 'Invalid Control Plane response body');
        bytes += value.byteLength;
        need(bytes <= MAX_BYTES, 'Control Plane response exceeds limit');
        chunks.push(value);
      }
    } finally {
      reader.releaseLock();
    }
    const text = new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks, bytes));
    return parseStrictJson(text, { integerOnly: true });
  } catch (error) {
    // Only fixed messages created here (or numeric HTTP status) may escape.
    throw new OptionalPolicyError(stage + ': ' +
      (error instanceof OptionalPolicyError ? error.message : 'network or response read failed'));
  }
}

async function fetchJson(url, fetchImpl, signal, stage, {
  maxRetries = 0, retryDelayMs = 1000, acceptHeader,
} = {}) {
  const accept = acceptHeader ?? (url === REF_URL ? 'application/vnd.github+json' : 'application/json');
  let lastError;
  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    try {
      return await fetchJsonOnce(url, fetchImpl, signal, stage, accept);
    } catch (error) {
      lastError = error;
      if (attempt === maxRetries || !isTransientFetchFailure(error?.message ?? '')) {
        throw error;
      }
      await sleep(retryDelayMs * (attempt + 1), signal);
    }
  }
  throw lastError;
}

async function fetchImmutablePolicy(commit, fetchImpl, signal, {
  maxRetries = 0, retryDelayMs = 1000, fallbackToApiContents = false,
} = {}) {
  const rawUrl = RAW_ROOT + commit + '/' + POLICY_REL_PATH;
  try {
    return await fetchJson(rawUrl, fetchImpl, signal, 'immutable policy', { maxRetries, retryDelayMs });
  } catch (error) {
    if (!fallbackToApiContents || !isTransientFetchFailure(error?.message ?? '')) {
      throw error;
    }
    const apiUrl = CONTENTS_ROOT + POLICY_REL_PATH + '?ref=' + commit;
    return fetchJson(apiUrl, fetchImpl, signal, 'immutable policy', {
      maxRetries, retryDelayMs, acceptHeader: 'application/vnd.github.raw+json',
    });
  }
}

async function resolveMain(fetchImpl, signal, stage, retryOpts) {
  const ref = await fetchJson(REF_URL, fetchImpl, signal, stage, retryOpts);
  need(record(ref) && ref.ref === 'refs/heads/main' && ref.url === 'https://api.github.com/repos/' + CP + '/git/refs/heads/main' &&
    record(ref.object) && ref.object.type === 'commit' && exact(ref.object.sha, SHA) &&
    ref.object.url === 'https://api.github.com/repos/' + CP + '/git/commits/' + ref.object.sha,
    'Invalid canonical Control Plane main identity');
  return ref.object.sha;
}

export async function verifyLiveOptionalPolicy(descriptor, {
  previousDescriptor,
  fetchImpl = fetch,
  githubApiToken,
  timeoutMs = 20000,
  maxRetries = fetchImpl === fetch ? 3 : 0,
  retryDelayMs = 1000,
  fallbackToApiContents = fetchImpl === fetch,
} = {}) {
  const request = (url, options) => {
    const isControlPlaneApi = url === REF_URL ||
      url.startsWith(CONTENTS_ROOT + POLICY_REL_PATH + '?ref=');
    return fetchImpl(url, githubApiToken && isControlPlaneApi
      ? { ...options, headers: { ...options.headers, authorization: `Bearer ${githubApiToken}` } }
      : options);
  };
  const controller = new AbortController();
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      reject(new OptionalPolicyError('Control Plane verification deadline exceeded'));
      controller.abort();
    }, timeoutMs);
  });
  const retryOpts = { maxRetries, retryDelayMs };
  try {
    return await Promise.race([deadline, (async () => {
      // Validate the descriptor before making any request.
      advertisement(descriptor);
      const commit = await resolveMain(request, controller.signal, 'initial main ref', retryOpts);
      const policy = await fetchImmutablePolicy(commit, request, controller.signal,
        { maxRetries, retryDelayMs, fallbackToApiContents });
      const selected = validateOptionalPolicy(descriptor, policy, previousDescriptor);
      need(await resolveMain(request, controller.signal, 'main ref recheck', retryOpts) === commit,
        'Control Plane main moved during verification');
      return { controlPlaneCommit: commit, ...selected };
    })()]);
  } finally {
    clearTimeout(timer);
    controller.abort();
  }
}

export async function checkOptionalPolicy(repositoryRoot = ROOT, previousPath, {
  ciBase, fetchImpl = fetch, githubApiToken,
} = {}) {
  const read = async file => parseStrictJson(await readFile(file, 'utf8'), { integerOnly: true });
  const descriptor = await read(path.join(repositoryRoot, 'chatgpt/current.json'));
  const previousDescriptor = previousPath === undefined ? undefined : await read(previousPath);
  if (ciBase !== undefined && canSkipLiveForReleaseDelta(repositoryRoot, ciBase) &&
      (previousDescriptor === undefined || JSON.stringify(previousDescriptor) === JSON.stringify(descriptor))) {
    return { skipped: true, ...advertisement(descriptor) };
  }
  return verifyLiveOptionalPolicy(descriptor, { previousDescriptor, fetchImpl, githubApiToken });
}

export function optionalPolicyHoldMessage(error) {
  return 'HOLD: canonical Control Plane optional generation qualification — ' +
    (error instanceof OptionalPolicyError ? error.message : 'local input or verification unavailable');
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const args = process.argv.slice(2);
    const options = new Map();
    for (let i = 0; i < args.length; i += 2) {
      need(['--previous-descriptor', '--ci-base'].includes(args[i]) &&
        i + 1 < args.length && !options.has(args[i]), 'Invalid argument');
      options.set(args[i], args[i + 1]);
    }
    const result = await checkOptionalPolicy(ROOT, options.get('--previous-descriptor'),
      { ciBase: options.get('--ci-base') });
    if (result.skipped) {
      console.log('Live optional generation qualification not applicable: exact unchanged-contract distribution/receipt delta.');
    } else {
      console.log('Exact advertised optional generation tuples verified at Control Plane main ' +
        result.controlPlaneCommit + ' (' + result.profiles.length + ' optional profiles).');
    }
  } catch (error) {
    console.error(optionalPolicyHoldMessage(error));
    process.exitCode = 1;
  }
}
