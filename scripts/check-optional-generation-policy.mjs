import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const CP = 'mriekki/project-forge-control-plane';
const REF_URL = 'https://api.github.com/repos/' + CP + '/git/ref/heads/main';
const RAW_ROOT = 'https://raw.githubusercontent.com/' + CP + '/';
const SHA = /^[0-9a-f]{40}$/;
const VERSION = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;
const OPTIONAL = new Set(['greenfield-household-project', 'greenfield-household-feedback-project']);
const MAX_BYTES = 1024 * 1024;
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function need(condition, message) {
  if (!condition) throw new Error(message);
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
  try { value = JSON.parse(text); } catch { throw new Error('Invalid JSON'); }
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

export function validateOptionalPolicy(descriptor, policy, previousDescriptor) {
  const selected = advertisement(descriptor);
  if (previousDescriptor !== undefined) {
    const previous = advertisement(previousDescriptor);
    need(previous.profiles.every(profile => selected.profiles.includes(profile)),
      'Previously advertised optional profile removal requires separate contract reconciliation');
    // Stable must not be downgraded to an earlier tuple, even if it is qualified.
    const current = selected.version.split('.').map(BigInt);
    const prior = previous.version.split('.').map(BigInt);
    const first = current.findIndex((part, index) => part !== prior[index]);
    need(first === -1 || current[first] > prior[first], 'Stable package downgrade refused');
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

// No caller-supplied URL or credential. One total deadline includes all body
// reads; a bounded stream avoids allocating an unbounded response.
async function fetchJson(url, fetchImpl, signal) {
  const response = await fetchImpl(url, {
    redirect: 'error', credentials: 'omit', cache: 'no-store', signal,
    headers: { 'cache-control': 'no-cache', 'user-agent': 'project-forge-optional-policy',
      accept: url === REF_URL ? 'application/vnd.github+json' : 'application/json' },
  });
  need(response.status === 200 && response.url === url && !response.redirected,
    'Canonical Control Plane response unavailable');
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
}

async function resolveMain(fetchImpl, signal) {
  const ref = await fetchJson(REF_URL, fetchImpl, signal);
  need(record(ref) && ref.ref === 'refs/heads/main' && ref.url === 'https://api.github.com/repos/' + CP + '/git/refs/heads/main' &&
    record(ref.object) && ref.object.type === 'commit' && exact(ref.object.sha, SHA) &&
    ref.object.url === 'https://api.github.com/repos/' + CP + '/git/commits/' + ref.object.sha,
    'Invalid canonical Control Plane main identity');
  return ref.object.sha;
}

export async function verifyLiveOptionalPolicy(descriptor, {
  previousDescriptor, fetchImpl = fetch, timeoutMs = 15000,
} = {}) {
  const controller = new AbortController();
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      reject(new Error('Control Plane verification deadline exceeded'));
      controller.abort();
    }, timeoutMs);
  });
  try {
    return await Promise.race([deadline, (async () => {
      // Validate the descriptor before making any request.
      advertisement(descriptor);
      const commit = await resolveMain(fetchImpl, controller.signal);
      const policy = await fetchJson(RAW_ROOT + commit + '/config/optional-generation-approvals.json',
        fetchImpl, controller.signal);
      const selected = validateOptionalPolicy(descriptor, policy, previousDescriptor);
      need(await resolveMain(fetchImpl, controller.signal) === commit,
        'Control Plane main moved during verification');
      return { controlPlaneCommit: commit, ...selected };
    })()]);
  } finally {
    clearTimeout(timer);
    controller.abort();
  }
}

export async function checkOptionalPolicy(repositoryRoot = ROOT, previousPath) {
  const read = async file => parseStrictJson(await readFile(file, 'utf8'), { integerOnly: true });
  const descriptor = await read(path.join(repositoryRoot, 'chatgpt/current.json'));
  const previousDescriptor = previousPath === undefined ? undefined : await read(previousPath);
  return verifyLiveOptionalPolicy(descriptor, { previousDescriptor });
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const args = process.argv.slice(2);
    need(args.length === 0 || (args.length === 2 && args[0] === '--previous-descriptor'),
      'Invalid argument');
    const result = await checkOptionalPolicy(ROOT, args[1]);
    console.log('Exact advertised optional generation tuples verified at Control Plane main ' +
      result.controlPlaneCommit + ' (' + result.profiles.length + ' optional profiles).');
  } catch {
    console.error('HOLD: canonical Control Plane optional generation qualification unavailable, invalid, changed, or unmatched.');
    process.exitCode = 1;
  }
}
