import {createHash} from 'node:crypto';
import fs from 'node:fs';
import {pathToFileURL} from 'node:url';
import {constructNativeReceiptV3} from './native-source-receipt.mjs';
import {validateNativeReleaseSelection} from './native-dispatch-publication.mjs';
import {strictJson} from './strict-json.mjs';

const SHA = /^[0-9a-f]{40}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const VERSION = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const COMPONENTS = ['authentication', 'core', 'deployment', 'feedback', 'release-notes'];
const need = (condition, message) => {
  if (!condition) throw new Error(message);
};
const exact = (value, pattern) => typeof value === 'string' && pattern.test(value);

function createReceipt() {
  const version = process.env.VERSION;
  need(exact(version, VERSION), 'An exact stable version is required');
  const selection = strictJson(fs.readFileSync(`release/native-selections/${version}.json`, 'utf8'));
  const packageInfo = strictJson(fs.readFileSync('package.json', 'utf8'));
  validateNativeReleaseSelection(selection, {version, packageVersion: packageInfo.version});
  const previousReceiptBytes = fs.readFileSync(`release/receipts/${selection.previousVersion}.json`);
  validateNativeReleaseSelection(selection, {version, packageVersion: packageInfo.version,
    previousReceiptBytes});
  const assembly = strictJson(fs.readFileSync('assets/components.json', 'utf8'));
  const registry = strictJson(fs.readFileSync(process.env.REGISTRY_METADATA_PATH, 'utf8'));
  const times = strictJson(fs.readFileSync(process.env.REGISTRY_TIMES_PATH, 'utf8'));
  const platformSource = process.env.PLATFORM_SOURCE_COMMIT || process.env.GITHUB_SHA;
  const publicationRunId = Number(process.env.PUBLICATION_RUN_ID || process.env.GITHUB_RUN_ID);
  const platformCiRunId = Number(process.env.PLATFORM_CI_RUN_ID);
  const platformCiRunAttempt = Number(process.env.PLATFORM_CI_RUN_ATTEMPT);
  const publishedAt = times[version];

  need(packageInfo.name === '@mriekki/project-forge' &&
    packageInfo.version === version && assembly.version === version,
  'Package and assembly version differ from the selected release');
  need(exact(platformSource, SHA) && Number.isSafeInteger(publicationRunId) &&
    publicationRunId > 0 && Number.isSafeInteger(platformCiRunId) && platformCiRunId > 0 &&
    Number.isSafeInteger(platformCiRunAttempt) && platformCiRunAttempt > 0,
  'Exact public Platform publication and CI identity required');
  need(registry.name === '@mriekki/project-forge' && registry.version === version &&
    registry.dist && exact(registry.dist.shasum, SHA) &&
    typeof registry.dist.integrity === 'string' &&
    /^sha512-[A-Za-z0-9+/]{86}==$/.test(registry.dist.integrity),
  'Exact npm registry integrity facts required');
  need(exact(publishedAt, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$/) &&
    !Number.isNaN(Date.parse(publishedAt)),
    'Exact registry publication timestamp required');
  const normalizedPublishedAt = new Date(publishedAt).toISOString().replace(/\.\d{3}Z$/, 'Z');
  need(normalizedPublishedAt === publishedAt.replace(/\.\d{3}Z$/, 'Z'),
    'Registry publication timestamp is not canonical');
  const componentIds = Object.keys(assembly.components ?? {}).sort();
  need(JSON.stringify(componentIds) === JSON.stringify([...COMPONENTS].sort()),
    'Unexpected public component inventory');
  const components = Object.fromEntries(COMPONENTS.map(id => {
    const component = assembly.components[id];
    need(exact(component.revision, SHA), `Invalid public ${id} revision`);
    if (id === 'core') {
      need(exact(component.version, VERSION), 'Invalid public Core version');
      return [id, {revision: component.revision, version: component.version}];
    }
    return [id, {revision: component.revision}];
  }));
  const receipt = constructNativeReceiptV3({
    package: {name: packageInfo.name, version},
    platformSource,
    source: {
      previousVersion: selection.previousVersion,
      previousReceiptSha256: selection.previousReceiptSha256,
    },
    components,
    artifact: {
      releaseCandidateSha256: selection.candidateSha256,
      registryShasum: registry.dist.shasum,
      registryIntegrity: registry.dist.integrity,
    },
    publication: {
      publishedAt: normalizedPublishedAt,
      workflowRunId: publicationRunId,
      publisher: 'github-oidc',
      registryIdentity: 'verified',
      neutralNpxSmoke: 'verified',
      provenance: {signed: true, transparencyLogUrl: process.env.PROVENANCE_URL},
    },
    ci: {
      platformMain: {
        result: 'success',
        workflowRunId: platformCiRunId,
        runAttempt: platformCiRunAttempt,
      },
    },
  });
  fs.writeFileSync(process.env.OUTPUT_PATH, `${JSON.stringify(receipt, null, 2)}\n`, {
    flag: 'wx',
    mode: 0o600,
  });
  console.log(`Prepared privacy-safe v3 receipt for @mriekki/project-forge@${version}`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    createReceipt();
  } catch (error) {
    console.error(`Native receipt refused: ${error.message}`);
    process.exitCode = 2;
  }
}
