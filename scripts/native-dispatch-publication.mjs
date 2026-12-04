import {createHash} from 'node:crypto';
import fs from 'node:fs';
import {pathToFileURL} from 'node:url';
import {strictJson} from './strict-json.mjs';

const SHA = /^[0-9a-f]{40}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const VERSION = /^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$/;
const need = (condition, message) => {
  if (!condition) throw new Error(message);
};
const fields = (value, names, label) => {
  need(value !== null && typeof value === 'object' && !Array.isArray(value) &&
    JSON.stringify(Object.keys(value).sort()) === JSON.stringify([...names].sort()),
  `Invalid ${label} fields`);
};
const exact = (value, pattern) => typeof value === 'string' && pattern.test(value);
const digest = value => createHash('sha256').update(value).digest('hex');
const advances = (next, previous) => {
  if (!exact(next, VERSION) || !exact(previous, VERSION)) return false;
  const a = next.split('.').map(Number), b = previous.split('.').map(Number);
  for (let index = 0; index < 3; index += 1) {
    if (a[index] !== b[index]) return a[index] > b[index];
  }
  return false;
};

export function validateNativeReleaseSelection(selection, {
  version,
  packageVersion,
  previousReceiptBytes,
} = {}) {
  fields(selection, ['schemaVersion', 'kind', 'version', 'previousVersion',
    'previousReceiptSha256', 'candidateSha256'], 'native release selection');
  need(selection.schemaVersion === 2 &&
    selection.kind === 'project-forge-native-release-selection' &&
    exact(selection.version, VERSION) && exact(selection.previousVersion, VERSION) &&
    advances(selection.version, selection.previousVersion) &&
    exact(selection.previousReceiptSha256, DIGEST) &&
    exact(selection.candidateSha256, DIGEST),
  'Invalid exact native release selection');
  need(version === undefined || selection.version === version,
    'Selection version differs from request');
  need(packageVersion === undefined || selection.version === packageVersion,
    'Selection version differs from package');
  if (previousReceiptBytes !== undefined) {
    need(Buffer.isBuffer(previousReceiptBytes) &&
      digest(previousReceiptBytes) === selection.previousReceiptSha256,
    'Selected predecessor receipt digest differs');
  }
  return selection;
}

export function resolveDispatchRequest({
  eventName,
  actor,
  owner,
  ref,
  runSha,
  currentMain,
  mode = 'publish',
  version,
  sourceCommit,
  packageVersion,
  selection,
  previousReceiptBytes,
  publicationRunId,
  provenanceUrl,
}) {
  need(eventName === 'workflow_dispatch', 'Only workflow_dispatch may start publication');
  need(typeof owner === 'string' && owner.length > 0 && actor === owner,
    'Publication dispatch must be started by the repository owner');
  need(ref === 'refs/heads/main', 'Publication dispatch must use main');
  need(mode === 'publish' || mode === 'verify', 'Dispatch mode must be publish or verify');
  need(exact(runSha, SHA) && currentMain === runSha &&
    (mode === 'verify' ? exact(sourceCommit, SHA) : sourceCommit === runSha),
  'Dispatch must run on current main; publication source must match it unless verifying an earlier publication');
  need(version === packageVersion, 'Requested version differs from package version');
  validateNativeReleaseSelection(selection, {version, packageVersion, previousReceiptBytes});
  if (mode === 'verify') {
    need(Number.isSafeInteger(publicationRunId) && publicationRunId > 0 &&
      exact(provenanceUrl, /^https:\/\/search\.sigstore\.dev\/\?logIndex=\d+$/),
    'Verification-only dispatch requires the original run ID and signed provenance URL');
  } else {
    need(publicationRunId === undefined && provenanceUrl === undefined,
      'Publication dispatch cannot include recovery-only inputs');
  }
  return Object.freeze({
    mode,
    version,
    sourceCommit,
    previousVersion: selection.previousVersion,
    candidateSha256: selection.candidateSha256,
  });
}

export function requireRegistryState({mode = 'publish', targetStatus, latestVersion, previousVersion, version}) {
  if (mode === 'publish') {
    need(targetStatus === 404, 'Target package version is not absent from npm');
    need(latestVersion === previousVersion,
      'The selected predecessor is no longer npm latest');
  } else if (mode === 'verify') {
    need(targetStatus === 200 && latestVersion === version,
      'Verification-only recovery requires the exact published target to remain npm latest');
  } else {
    need(false, 'Unknown dispatch registry mode');
  }
  return true;
}

function dispatchFromEnvironment() {
  const version = process.env.DISPATCH_VERSION;
  need(exact(version, VERSION), 'An exact stable version is required');
  const selection = strictJson(fs.readFileSync(`release/native-selections/${version}.json`, 'utf8'));
  const packageVersion = JSON.parse(fs.readFileSync('package.json', 'utf8')).version;
  validateNativeReleaseSelection(selection, {version, packageVersion});
  const previousReceiptBytes = fs.readFileSync(`release/receipts/${selection.previousVersion}.json`);
  const rawPublicationRunId = process.env.PUBLICATION_RUN_ID;
  const publicationRunId = rawPublicationRunId === undefined || rawPublicationRunId === ''
    ? undefined
    : exact(rawPublicationRunId, /^[1-9]\d{0,15}$/) ? Number(rawPublicationRunId) : NaN;
  const request = resolveDispatchRequest({
    eventName: process.env.EVENT_NAME,
    actor: process.env.ACTOR,
    owner: process.env.OWNER,
    ref: process.env.REF,
    runSha: process.env.RUN_SHA,
    currentMain: process.env.CURRENT_MAIN,
    mode: process.env.DISPATCH_MODE,
    version,
    sourceCommit: process.env.DISPATCH_SOURCE_COMMIT,
    packageVersion,
    selection,
    previousReceiptBytes,
    publicationRunId,
    provenanceUrl: process.env.PROVENANCE_URL || undefined,
  });
  fs.appendFileSync(process.env.GITHUB_OUTPUT,
    `mode=${request.mode}\nversion=${request.version}\nprevious_version=${request.previousVersion}\n` +
    `candidate_sha256=${request.candidateSha256}\nsource_commit=${request.sourceCommit}\n`);
}

function registryFromEnvironment() {
  requireRegistryState({
    mode: process.env.DISPATCH_MODE,
    targetStatus: Number(process.env.TARGET_STATUS),
    latestVersion: process.env.LATEST_VERSION,
    previousVersion: process.env.PREVIOUS_VERSION,
    version: process.env.VERSION,
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (process.argv[2] === 'dispatch') dispatchFromEnvironment();
    else if (process.argv[2] === 'registry') registryFromEnvironment();
    else throw new Error('Expected dispatch or registry');
  } catch (error) {
    console.error(`Native dispatch refused: ${error.message}`);
    process.exitCode = 2;
  }
}
