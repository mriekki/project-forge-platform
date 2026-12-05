// Read-only exact-version npm metadata visibility check. Never publishes.
import {spawnSync} from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import {performance} from 'node:perf_hooks';
import {setTimeout as sleep} from 'node:timers/promises';
import {pathToFileURL} from 'node:url';
import {strictJson} from './strict-json.mjs';

const PKG = '@mriekki/project-forge';
const VERSION = /^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$/;
const REGISTRY = 'https://registry.npmjs.org/';
// Permit ordinary registry propagation to finish within the existing 15-minute verifier job.
const MAX_MS = 480_000;
const MAX_ATTEMPTS = 36;

export class VisibilityTimeout extends Error {}

export function queryMetadata(version, timeout, {userConfig, globalConfig, temp}) {
  const cache = fs.mkdtempSync(path.join(temp, 'pf-registry-cache-'));
  try {
    return spawnSync('npm', ['view', PKG + '@' + version, '--json',
      '--registry=' + REGISTRY, '--userconfig=' + userConfig,
      '--globalconfig=' + globalConfig, '--cache=' + cache,
      '--prefer-online', '--fetch-retries=0', '--fetch-timeout=' + timeout],
    {encoding: 'utf8', timeout, killSignal: 'SIGKILL', maxBuffer: 1024 * 1024,
      stdio: ['ignore', 'pipe', 'pipe']});
  } finally {
    fs.rmSync(cache, {recursive: true, force: true});
  }
}

function isExactVisibilityError(result, version) {
  if (result.error || result.signal || result.status !== 1 ||
      typeof result.stderr !== 'string') return false;
  const lines = result.stderr.split(/\r?\n/).map(line => line.trim());
  // Match the observed npm 10 exact-version propagation error, not generic 404s.
  return lines.filter(line => line.startsWith('npm error code ')).length === 1 &&
    lines.includes('npm error code E404') &&
    lines.includes('npm error 404 No match found for version ' + version) &&
    lines.includes("npm error 404  '" + PKG + '@' + version + "' is not in this registry.");
}

export async function waitForMetadata(version, {query, now = () => performance.now(),
    pause = sleep, report = console.log} = {}) {
  if (typeof version !== 'string' || !VERSION.test(version))
    throw new Error('Exact stable version required');
  const deadline = now() + MAX_MS;
  let delay = 2_000;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    const remaining = Math.floor(deadline - now());
    if (remaining <= 0) break;
    const result = query(version, Math.min(15_000, remaining));
    if (now() >= deadline) break;
    if (result.status === 0 && !result.error && !result.signal) {
      const metadata = strictJson(result.stdout);
      if (metadata?.name !== PKG || metadata?.version !== version ||
          typeof metadata?.dist?.shasum !== 'string' ||
          typeof metadata?.dist?.integrity !== 'string' ||
          !/^[0-9a-f]{40}$/.test(metadata.dist.shasum) ||
          !/^sha512-[A-Za-z0-9+/]{86}==$/.test(metadata.dist.integrity))
        throw new Error('Registry metadata identity or integrity fields differ');
      if (now() >= deadline) break;
      return result.stdout;
    }
    if (!isExactVisibilityError(result, version))
      throw new Error('Exact registry metadata query failed; not a retryable visibility E404');
    report('Exact npm version not yet visible; attempt ' + attempt + '/' + MAX_ATTEMPTS);
    if (attempt === MAX_ATTEMPTS) break;
    const wait = Math.min(delay, Math.floor(deadline - now()));
    if (wait <= 0) break;
    await pause(wait);
    delay = Math.min(15_000, delay * 2);
  }
  throw new VisibilityTimeout('Registry visibility budget exhausted');
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [version, output, userConfig, globalConfig] = process.argv.slice(2);
  try {
    if (!output || !userConfig || !globalConfig || !process.env.RUNNER_TEMP)
      throw new Error('Missing isolated verifier paths');
    const raw = await waitForMetadata(version, {
      query: (v, timeout) => queryMetadata(v, timeout, {
        userConfig, globalConfig, temp: process.env.RUNNER_TEMP
      })
    });
    fs.writeFileSync(output, raw, {flag: 'wx', mode: 0o600});
  } catch (error) {
    console.error(error instanceof VisibilityTimeout ? error.message :
      'Registry visibility verification refused; inspect exact verification evidence.');
    const {SOURCE_COMMIT, PUBLICATION_RUN_ID, PROVENANCE_URL} = process.env;
    if (VERSION.test(version ?? '') && /^[0-9a-f]{40}$/.test(SOURCE_COMMIT ?? '') &&
        /^[1-9]\d*$/.test(PUBLICATION_RUN_ID ?? '') &&
        /^https:\/\/search\.sigstore\.dev\/\?logIndex=\d+$/.test(PROVENANCE_URL ?? '')) {
      console.error('Never republish. After verifying the registry, use owner workflow_dispatch on current main: mode=verify version=' +
        version + ' source_commit=' + SOURCE_COMMIT + ' publication_run_id=' +
        PUBLICATION_RUN_ID + ' provenance_url=' + PROVENANCE_URL);
    }
    process.exitCode = 2;
  }
}
