import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SCRIPT = path.join(ROOT, 'scripts/create-native-dispatch-receipt.mjs');
const VERSION = '4.37.0';
const SHA = 'a'.repeat(40);
const DIGEST = value => createHash('sha256').update(value).digest('hex');

test('receipt CLI constructs only public v3 publication facts from exact inputs', t => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'pf-native-receipt-'));
  t.after(() => fs.rmSync(cwd, {recursive: true, force: true}));

  const writeJson = (relative, value) => {
    const target = path.join(cwd, relative);
    fs.mkdirSync(path.dirname(target), {recursive: true});
    fs.writeFileSync(target, `${JSON.stringify(value, null, 2)}\n`);
  };
  const priorReceiptBytes = fs.readFileSync(path.join(ROOT, 'release/receipts/4.36.7.json'));
  fs.mkdirSync(path.join(cwd, 'release/receipts'), {recursive: true});
  fs.writeFileSync(path.join(cwd, 'release/receipts/4.36.7.json'), priorReceiptBytes);
  const packageInfo = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));
  packageInfo.version = VERSION;
  writeJson('package.json', packageInfo);
  const assembly = JSON.parse(fs.readFileSync(path.join(ROOT, 'assets/components.json'), 'utf8'));
  assembly.version = VERSION;
  writeJson('assets/components.json', assembly);
  writeJson(`release/native-selections/${VERSION}.json`, {
    schemaVersion: 2,
    kind: 'project-forge-native-release-selection',
    version: VERSION,
    previousVersion: '4.36.7',
    previousReceiptSha256: DIGEST(priorReceiptBytes),
    candidateSha256: 'b'.repeat(64),
  });

  const registryMetadataPath = path.join(cwd, 'registry-metadata.json');
  const registryTimesPath = path.join(cwd, 'registry-times.json');
  const outputPath = path.join(cwd, 'receipt.json');
  writeJson('registry-metadata.json', {
    name: '@mriekki/project-forge',
    version: VERSION,
    dist: {
      shasum: 'c'.repeat(40),
      integrity: `sha512-${Buffer.alloc(64, 3).toString('base64')}`,
    },
  });
  writeJson('registry-times.json', {[VERSION]: '2026-03-26T12:00:00.664Z'});

  execFileSync(process.execPath, [SCRIPT], {
    cwd,
    env: {
      ...process.env,
      VERSION,
      GITHUB_SHA: SHA,
      PLATFORM_SOURCE_COMMIT: 'f'.repeat(40),
      GITHUB_RUN_ID: '123',
      PUBLICATION_RUN_ID: '789',
      PLATFORM_CI_RUN_ID: '456',
      PLATFORM_CI_RUN_ATTEMPT: '1',
      PROVENANCE_URL: 'https://search.sigstore.dev/?logIndex=789',
      REGISTRY_METADATA_PATH: registryMetadataPath,
      REGISTRY_TIMES_PATH: registryTimesPath,
      OUTPUT_PATH: outputPath,
    },
    stdio: 'pipe',
  });

  const receipt = JSON.parse(fs.readFileSync(outputPath, 'utf8'));
  assert.equal(receipt.schemaVersion, 3);
  assert.equal(receipt.package.version, VERSION);
  assert.equal(receipt.platformSource, 'f'.repeat(40));
  assert.equal(receipt.source.previousReceiptSha256, DIGEST(priorReceiptBytes));
  assert.equal(receipt.artifact.releaseCandidateSha256, 'b'.repeat(64));
  assert.equal(receipt.artifact.registryIntegrity,
    `sha512-${Buffer.alloc(64, 3).toString('base64')}`);
  assert.equal(receipt.publication.workflowRunId, 789);
  assert.equal(receipt.publication.publishedAt, '2026-03-26T12:00:00Z');
  assert.equal(receipt.ci.platformMain.workflowRunId, 456);
  assert.deepEqual(Object.keys(receipt.source).sort(),
    ['previousReceiptSha256', 'previousVersion']);
  assert.doesNotMatch(JSON.stringify(receipt), /qualificationEvent|issueNumber|sourceCommit|private-monorepo/);

  const publishOutputPath = path.join(cwd, 'published-receipt.json');
  execFileSync(process.execPath, [SCRIPT], {
    cwd,
    env: {
      ...process.env,
      VERSION,
      GITHUB_SHA: SHA,
      PLATFORM_SOURCE_COMMIT: 'f'.repeat(40),
      GITHUB_RUN_ID: '123',
      PUBLICATION_RUN_ID: '',
      PLATFORM_CI_RUN_ID: '456',
      PLATFORM_CI_RUN_ATTEMPT: '1',
      PROVENANCE_URL: 'https://search.sigstore.dev/?logIndex=789',
      REGISTRY_METADATA_PATH: registryMetadataPath,
      REGISTRY_TIMES_PATH: registryTimesPath,
      OUTPUT_PATH: publishOutputPath,
    },
    stdio: 'pipe',
  });
  const publishedReceipt = JSON.parse(fs.readFileSync(publishOutputPath, 'utf8'));
  assert.equal(publishedReceipt.publication.workflowRunId, 123);
  assert.equal(publishedReceipt.publication.publishedAt, '2026-03-26T12:00:00Z');

  writeJson('registry-times.json', {[VERSION]: '2026-02-31T12:00:00.000Z'});
  assert.throws(() => execFileSync(process.execPath, [SCRIPT], {
    cwd,
    env: {
      ...process.env,
      VERSION,
      GITHUB_SHA: SHA,
      PLATFORM_SOURCE_COMMIT: 'f'.repeat(40),
      GITHUB_RUN_ID: '123',
      PUBLICATION_RUN_ID: '789',
      PLATFORM_CI_RUN_ID: '456',
      PLATFORM_CI_RUN_ATTEMPT: '1',
      PROVENANCE_URL: 'https://search.sigstore.dev/?logIndex=789',
      REGISTRY_METADATA_PATH: registryMetadataPath,
      REGISTRY_TIMES_PATH: registryTimesPath,
      OUTPUT_PATH: path.join(cwd, 'invalid-receipt.json'),
    },
    stdio: 'pipe',
  }));
});
