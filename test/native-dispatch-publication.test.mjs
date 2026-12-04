import test from 'node:test';
import assert from 'node:assert/strict';
import {resolveDispatchRequest, requireRegistryState,
  validateNativeReleaseSelection} from '../scripts/native-dispatch-publication.mjs';
import {createHash} from 'node:crypto';

const sha = 'a'.repeat(40);
const digest = value => createHash('sha256').update(value).digest('hex');
const priorReceiptBytes = Buffer.from('{"package":{"version":"4.36.7"}}\n');
const selection = {
  schemaVersion: 2,
  kind: 'project-forge-native-release-selection',
  version: '4.37.0',
  previousVersion: '4.36.7',
  previousReceiptSha256: digest(priorReceiptBytes),
  candidateSha256: 'b'.repeat(64),
};
function request(overrides = {}) {
  return {
    eventName: 'workflow_dispatch',
    actor: 'owner',
    owner: 'owner',
    ref: 'refs/heads/main',
    runSha: sha,
    currentMain: sha,
    version: selection.version,
    sourceCommit: sha,
    packageVersion: selection.version,
    selection,
    previousReceiptBytes: priorReceiptBytes,
    ...overrides,
  };
}

test('owner dispatch binds exact main commit, package version, selection and predecessor bytes', () => {
  assert.deepEqual(resolveDispatchRequest(request()), {
    mode: 'publish',
    version: '4.37.0',
    sourceCommit: sha,
    previousVersion: '4.36.7',
    candidateSha256: 'b'.repeat(64),
  });
  assert.deepEqual(validateNativeReleaseSelection(selection, {
    version: '4.37.0',
    packageVersion: '4.37.0',
    previousReceiptBytes: priorReceiptBytes,
  }), selection);
});

test('verification-only dispatch is bound to the existing publication run and provenance URL', () => {
  const result = resolveDispatchRequest(request({
    mode: 'verify',
    runSha: 'c'.repeat(40),
    currentMain: 'c'.repeat(40),
    publicationRunId: 12345,
    provenanceUrl: 'https://search.sigstore.dev/?logIndex=67890',
  }));
  assert.equal(result.mode, 'verify');
  assert.equal(result.sourceCommit, sha);
  for (const change of [
    {publicationRunId: undefined},
    {publicationRunId: 0},
    {publicationRunId: Number.MAX_SAFE_INTEGER + 1},
    {provenanceUrl: 'https://example.test/?logIndex=67890'},
    {provenanceUrl: 'https://search.sigstore.dev/?logIndex=not-a-number'},
  ]) {
    assert.throws(() => resolveDispatchRequest(request({
      mode: 'verify',
      publicationRunId: 12345,
      provenanceUrl: 'https://search.sigstore.dev/?logIndex=67890',
      ...change,
    })));
  }
  assert.throws(() => resolveDispatchRequest(request({
    publicationRunId: 12345,
    provenanceUrl: 'https://search.sigstore.dev/?logIndex=67890',
  })));
});

test('dispatch refuses issue events, non-owner, wrong ref, stale SHA and mismatched version', () => {
  for (const change of [
    {eventName: 'issues'},
    {actor: 'other'},
    {ref: 'refs/heads/release'},
    {currentMain: 'c'.repeat(40)},
    {runSha: 'c'.repeat(40)},
    {sourceCommit: 'c'.repeat(40)},
    {version: '4.38.0'},
    {packageVersion: '4.36.7'},
  ]) {
    assert.throws(() => resolveDispatchRequest(request(change)));
  }
});

test('selection rejects private authorization fields and incorrect predecessor bytes', () => {
  for (const change of [
    {workflowRunId: 123},
    {issueNumber: 123},
    {sourceCommit: sha},
    {previousReceiptSha256: 'c'.repeat(64)},
  ]) {
    assert.throws(() => validateNativeReleaseSelection({...selection, ...change}, {
      version: '4.37.0',
      packageVersion: '4.37.0',
      previousReceiptBytes,
    }));
  }
});

test('only an absent target and the selected latest predecessor permit publication', () => {
  assert.equal(requireRegistryState({
    targetStatus: 404,
    latestVersion: '4.36.7',
    previousVersion: '4.36.7',
  }), true);
  for (const state of [
    {targetStatus: 200, latestVersion: '4.36.7', previousVersion: '4.36.7'},
    {targetStatus: 403, latestVersion: '4.36.7', previousVersion: '4.36.7'},
    {targetStatus: 429, latestVersion: '4.36.7', previousVersion: '4.36.7'},
    {targetStatus: 404, latestVersion: '4.36.6', previousVersion: '4.36.7'},
  ]) assert.throws(() => requireRegistryState(state));
});

test('verification-only recovery requires the exact published version to remain latest', () => {
  assert.equal(requireRegistryState({
    mode: 'verify',
    targetStatus: 200,
    latestVersion: '4.37.0',
    version: '4.37.0',
    previousVersion: '4.36.7',
  }), true);
  for (const state of [
    {mode: 'verify', targetStatus: 404, latestVersion: '4.37.0', version: '4.37.0'},
    {mode: 'verify', targetStatus: 200, latestVersion: '4.36.7', version: '4.37.0'},
    {mode: 'unknown', targetStatus: 200, latestVersion: '4.37.0', version: '4.37.0'},
  ]) assert.throws(() => requireRegistryState(state));
});
