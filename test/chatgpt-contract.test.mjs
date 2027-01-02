import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { copyFile, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { test } from 'node:test';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadReleaseReceipt } from '../scripts/release-receipt.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const promotionCheck = process.argv[2] === '--check-promotion';
const generationTest = 'generation aligns the published package with the accepted Bootstrap revision';
const predecessorUpper = ['P', 'OC'].join('');
const predecessorLower = predecessorUpper.toLowerCase();
const bootstrapRevision = '649a5dbbd170b4f1261521e62dda14f7238684ef';
const requiredDocuments = [
  'ADMIN.md',
  'EXISTING_PROJECT.md',
  'NEW_PROJECT.md',
  'ONBOARDING.md',
  'PROJECT_INSTRUCTIONS.md',
  'PROJECT_RULES.md',
  'USER_PROFILE.schema.json',
];
const v21Hashes = {
  'ADMIN.md': '199f92e2b001911d605f72d06ef921d2bf6c445854b25602d75e2a819a8e8e14',
  'EXISTING_PROJECT.md': 'b4b7edbee9352dd924212322d8298cc62709bb164758b99f31eedc01863ef03f',
  'NEW_PROJECT.md': '812bdd1e18d81c09a99e3f33ac826bb5dce147d68945c677353e0343a4783082',
  'ONBOARDING.md': '647a1abd74722b5a884261b38de96991fe4c4989aaabec497d6853879622cb00',
  'PROJECT_INSTRUCTIONS.md': '97ac0dee452fd8efd15eaf6319c77c35525dba5b620f5ec90bf5a4035dd7eed9',
  'PROJECT_RULES.md': '49d6428d243ac0c8ee7b0c3a08fbb0da4ccb89fae749260df36ceeb6dba77462',
  'USER_PROFILE.schema.json': 'be449990d84b49c23b336538f9a8995deea063c3bb1c2dcab70e8952456b8538',
};
const learningSection = /(?<=^## Learning\n\n)[\s\S]*?(?=^## )/m;

async function text(relative) {
  return readFile(path.join(root, relative), 'utf8');
}

function canonicalGitBlob(relative) {
  const result = spawnSync('git', ['show', `HEAD:${relative}`], {
    cwd: root,
    encoding: null,
    maxBuffer: 1024 * 1024,
  });
  assert.equal(result.status, 0, `Unable to read canonical Git blob ${relative}: ${result.stderr?.toString() ?? ''}`);
  return result.stdout;
}

async function descriptor() {
  const value = JSON.parse(await text('chatgpt/current.json'));
  if (promotionCheck) {
    assert.equal(process.argv.length, 4, 'expected one candidate version');
    const target = process.argv[3];
    const pkg = JSON.parse(await text('package.json'));
    assert.equal(target, pkg.version, 'candidate version must match the checked-out mirror');
    value.generation.packageVersion = target;
  }
  return value;
}

function contractPath(value, name) {
  return `${value.snapshotPath}/${name}`;
}

function escapeRegex(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function semver(version) {
  const match = /^(\d+)\.(\d+)\.(\d+)$/.exec(version);
  assert.ok(match, `invalid package SemVer: ${version}`);
  return match.slice(1).map(Number);
}

async function verifyGenerationReceipts(generation, mirrorVersion, repositoryRoot = root) {
  const advertised = await loadReleaseReceipt(generation.packageVersion, repositoryRoot);
  assert.equal(advertised.package.name, generation.package);
  const versions = (await readdir(path.join(repositoryRoot, 'release/receipts')))
    .map((name) => /^(\d+)\.(\d+)\.(\d+)\.json$/.exec(name))
    .filter(Boolean)
    .sort((a, b) => Number(a[1]) - Number(b[1])
      || Number(a[2]) - Number(b[2])
      || Number(a[3]) - Number(b[3]));
  assert.ok(versions.length > 0, 'expected a verified published package receipt');
  // The separate receipt suite validates every version and predecessor link.
  const published = versions.at(-1).slice(1).map(Number);
  const mirror = semver(mirrorVersion);
  assert.ok(mirror[0] > published[0] ||
    (mirror[0] === published[0] && mirror[1] > published[1]) ||
    (mirror[0] === published[0] && mirror[1] === published[1] && mirror[2] >= published[2]),
    'candidate package must not be older than the last verified published receipt');
}

function assertGenerationDescriptor(value) {
  semver(value.generation.packageVersion);
  assert.equal(value.generation.manifestFilename, 'PROJECT_BOOTSTRAP.json');
  assert.equal(value.generation.bootstrap.revision, bootstrapRevision);
  assert.equal(value.generation.bootstrap.protocolVersion, 12);
  assert.equal(value.generation.bootstrap.catalogVersion, 14);
  assert.equal(value.generation.bootstrap.portableRequirements.bootstrapRevision, value.generation.bootstrap.revision);
  assert.equal(value.generation.package, '@mriekki/project-forge');
  assert.equal(value.generation.profile, 'greenfield-project');
  assert.equal(value.generation.bootstrapProtocolVersion, 12);
  assert.equal(value.bootstrapUrl, 'https://raw.githubusercontent.com/mriekki/project-forge-platform/main/chatgpt/current.json');
}

test('public ChatGPT descriptor resolves immutable Project Forge contract v23', async () => {
  const value = await descriptor();
  assert.equal(value.schemaVersion, 1);
  assert.equal(value.channel, 'stable');
  assert.equal(value.contractVersion, 23);
  assert.equal(value.snapshotPath, 'chatgpt/contracts/v23');
  assert.deepEqual(value.documents.map((item) => item.path),
    requiredDocuments.map((name) => contractPath(value, name)));

  for (const document of value.documents) {
    assert.equal(document.sha256, createHash('sha256').update(canonicalGitBlob(document.path)).digest('hex'),
      `descriptor hash must match immutable bytes of ${document.path}`);
  }
});

test('v23 recommends app-owned Compose for the supported recipe and preserves unrelated guidance', () => {
  for (const name of requiredDocuments) {
    const previous = canonicalGitBlob(`chatgpt/contracts/v22/${name}`);
    const successor = canonicalGitBlob(`chatgpt/contracts/v23/${name}`);
    if (name === 'NEW_PROJECT.md') {
      const discovery = successor.toString();
      assert.match(discovery, /`dotnet-react-sqlite` web or service Project calls for Docker and persistent Local and Production.*`applicationScaffold\.strategy = "recipe"`/);
      assert.match(discovery, /^- `local`: `placement: "workstation"`, `isolation: "compose-project"`, `exposure: "loopback"`, `targetProfile: "workstation-compose"`\.$/m);
      assert.match(discovery, /^- `production`: `placement: "remote-target"`, `isolation: "compose-project"`, `adapter: "remote-ssh"`, `targetOs: "ubuntu"`, `targetProfile: "ubuntu-compose-host"`, `bindingState: "deferred"`\.$/m);
      assert.match(discovery, /F5 is the disposable development loop, not the persistent Local deployment/);
      assert.match(discovery, /Do not extend this recommendation to mobile, embedded, or other unlike recipes/);
    } else if (name === 'USER_PROFILE.schema.json') {
      const expected = previous.toString().replace('/v22/USER_PROFILE.schema.json', '/v23/USER_PROFILE.schema.json');
      assert.deepEqual(successor, Buffer.from(expected));
    } else {
      assert.deepEqual(successor, previous, name);
    }
    assert.doesNotMatch(successor.toString(), /ubuntu-docker-host|forge-managed deployment/i);
  }
});

test('v22 preserves v21 and changes only the learning guidance and schema ID', () => {
  for (const name of requiredDocuments) {
    const previous = canonicalGitBlob(`chatgpt/contracts/v21/${name}`);
    const successor = canonicalGitBlob(`chatgpt/contracts/v22/${name}`);
    assert.equal(createHash('sha256').update(previous).digest('hex'), v21Hashes[name], name);

    if (name === 'PROJECT_RULES.md') {
      assert.deepEqual(successor.toString().split(learningSection), previous.toString().split(learningSection));
    } else if (name === 'USER_PROFILE.schema.json') {
      const expected = previous.toString().replace('/v21/USER_PROFILE.schema.json', '/v22/USER_PROFILE.schema.json');
      assert.deepEqual(successor, Buffer.from(expected));
    } else {
      assert.deepEqual(successor, previous, name);
    }
  }
});

test('learning routes requested visuals with host fallback and source evidence boundaries', async () => {
  const rules = await text(contractPath(await descriptor(), 'PROJECT_RULES.md'));
  const learning = rules.match(learningSection)?.[0];
  assert.ok(learning, 'expected a Learning section');
  assert.match(learning, /optional and must not block delivery/);
  assert.match(learning, /respond conversationally to `\/learn`, `\/visualize`, and equivalent natural-language requests/);
  assert.match(learning, /Keep ordinary learning nonvisual/);
  assert.match(learning, /`\/visualize` or a visual explanation requested within `\/learn`.*host-native interactive diagram if available; otherwise offer plain text or Mermaid/);
  assert.match(learning, /Do not invoke AI automatically/);
  assert.match(learning, /authorized repository and exact commit and cite relevant file paths and lines/);
  assert.match(learning, /individual connector files do not establish a complete checkout/);
  assert.match(learning, /source evidence, inference, and unobserved runtime behavior/);
  assert.match(learning, /Do not forward private source/);
  assert.match(learning, /conversational explanation, not evidence that an upstream skill or framework was installed or run/);
  assert.match(learning, /upstream rendering, runtime diagnosis, or exports unless the authorized host supports and verifies them/);
  assert.match(learning, /offer the repository's existing native editor\/CLI `\/visualize` workflow where installed/);
});

test('descriptor keeps private foundational source topology out of the active public contract', async () => {
  const value = await descriptor();
  assert.equal(Object.hasOwn(value, 'sourceProvenance'), false);
  assert.equal(Object.hasOwn(value.generation.bootstrap, 'repository'), false);
  assert.equal(Object.hasOwn(value.generation.bootstrap, 'commit'), false);
  assert.match(value.generation.bootstrap.revision, /^[0-9a-f]{40}$/);
  assert.equal(value.generation.bootstrap.revision, bootstrapRevision);
  assert.equal(value.generation.bootstrap.protocolVersion, 12);
  assert.equal(value.generation.bootstrap.catalogVersion, 14);
  assert.equal(Object.hasOwn(value.adoption.kit, 'repository'), false);
  assert.equal(Object.hasOwn(value.adoption.kit, 'commit'), false);
  assert.match(value.adoption.kit.revision, /^[0-9a-f]{40}$/);
  assert.equal(value.adoption.kit.revision, '451f19cd81908ae32c31e0de30517c25ee966484');
  assert.equal(value.adoption.kit.protocolVersion, 1);
});

test(generationTest, async (t) => {
  const value = await descriptor();
  assertGenerationDescriptor(value);
  if (promotionCheck) t.diagnostic(`Checked stable descriptor promotion to ${value.generation.packageVersion}`);
});

test('prepublication runs the normal generation test against the projected version', async (t) => {
  const fixture = await mkdtemp(path.join(tmpdir(), 'pf-contract-promotion-'));
  t.after(() => rm(fixture, { recursive: true }));
  for (const dir of ['chatgpt', 'scripts', 'test']) await mkdir(path.join(fixture, dir));
  for (const relative of ['chatgpt/current.json', 'scripts/release-receipt.mjs', 'scripts/native-source-receipt.mjs']) {
    await copyFile(path.join(root, relative), path.join(fixture, relative));
  }
  const stable = JSON.parse(await text('chatgpt/current.json')).generation.packageVersion;
  const [major, minor, patch] = semver(stable);
  const target = `${major}.${minor}.${patch + 1}`;
  await writeFile(path.join(fixture, 'package.json'), JSON.stringify({ version: target }));
  const script = fileURLToPath(import.meta.url);
  const fixtureScript = path.join(fixture, 'test', path.basename(script));
  const source = await readFile(script, 'utf8');
  const env = { ...process.env };
  delete env.NODE_TEST_CONTEXT;
  const run = () => spawnSync(process.execPath, [
    '--test-reporter=tap', `--test-name-pattern=^${generationTest}$`, fixtureScript, '--check-promotion', target,
  ], { cwd: fixture, env, encoding: 'utf8' });
  await writeFile(fixtureScript, source);
  const passing = run();
  assert.equal(passing.status, 0, passing.stdout || passing.stderr);
  assert.ok(passing.stdout.includes(`# Checked stable descriptor promotion to ${target}\n`), passing.stdout);

  const generationAssertion = '  assertGenerationDescriptor(value);';
  assert.notEqual(source.indexOf(generationAssertion), -1);
  await writeFile(fixtureScript, source.replace(generationAssertion,
    `  assert.equal((await descriptor()).generation.packageVersion, ${JSON.stringify(stable)});\n${generationAssertion}`));
  const pinned = run();
  assert.equal(pinned.status, 1, pinned.stdout || pinned.stderr);
  assert.match(pinned.stdout, /ERR_ASSERTION/);
  assert.ok(pinned.stdout.includes(target));
});

test('stable generation selects a published receipt with an intact chain', async () => {
  const value = await descriptor();
  const pkg = JSON.parse(await text('package.json'));
  await verifyGenerationReceipts(value.generation, pkg.version);
});

test('stable can lag or select a newer receipt, but cannot select missing or invalid receipts', async (t) => {
  const fixture = await mkdtemp(path.join(tmpdir(), 'pf-contract-receipt-'));
  t.after(() => rm(fixture, { recursive: true }));
  const receipts = path.join(fixture, 'release', 'receipts');
  await mkdir(receipts, { recursive: true });
  const stable = '4.36.7';
  const successor = '4.37.3';
  for (const version of [stable, successor]) {
    const bytes = await text(`release/receipts/${version}.json`);
    const previous = JSON.parse(bytes).source.previousVersion;
    await writeFile(path.join(receipts, `${version}.json`), bytes);
    await writeFile(path.join(receipts, `${previous}.json`), await text(`release/receipts/${previous}.json`));
  }

  const generation = { package: '@mriekki/project-forge', packageVersion: stable };
  const promoted = { ...generation, packageVersion: successor };
  await verifyGenerationReceipts(generation, successor, fixture);
  await verifyGenerationReceipts(promoted, successor, fixture);
  await assert.rejects(verifyGenerationReceipts(generation, stable, fixture), /candidate package must not be older/);
  await assert.rejects(verifyGenerationReceipts({ ...generation, packageVersion: '4.37.4' }, successor, fixture),
    /Missing durable release receipt/);
  await writeFile(path.join(receipts, `${successor}.json`), '{');
  await assert.rejects(verifyGenerationReceipts(promoted, successor, fixture), /Unable to read durable release receipt/);
});

async function verifyOptionalGenerationAvailability(value) {
  assert.equal(value.generation.profile, 'greenfield-project');
  assert.deepEqual(value.generation.optionalProfiles, [
    'greenfield-household-project', 'greenfield-household-feedback-project',
  ]);
  assert.equal(value.generation.bootstrap.revision, bootstrapRevision);
  const receipt = await loadReleaseReceipt(value.generation.packageVersion);
  assert.equal(receipt.package.name, value.generation.package);
}

test('optional generation availability is explicit and bounded to the qualified stable release', async () => {
  const value = await descriptor();
  await verifyOptionalGenerationAvailability(value);
  const discovery = await text(contractPath(value, 'NEW_PROJECT.md'));
  for (const marker of ['generation.optionalProfiles', 'google-invite-only', 'accountAuthority', 'generation.feedback.repository', 'runtime-disabled by default', 'No platform maintainer access', 'passkey-first', 'separate optional capability decisions', 'Never silently select Auth or Feedback', 'Feedback without Auth: unsupported', 'implementation detail, not a user-facing creation mode']) {
    assert.ok(discovery.includes(marker), marker);
  }
});

test('optional generation accepts a receipted successor but rejects a missing receipt', async () => {
  const value = await descriptor();
  value.generation.packageVersion = '4.37.3';
  await verifyOptionalGenerationAvailability(value);
  value.generation.packageVersion = '999.999.999';
  await assert.rejects(verifyOptionalGenerationAvailability(value), /Missing durable release receipt/);
});

test('adoption advertises exact manifest, kit and immutable public schema projections', async () => {
  const value = await descriptor();
  assert.equal(value.adoption.manifestFilename, 'PROJECT_ADOPTION.json');
  assert.equal(value.adoption.kit.revision, '451f19cd81908ae32c31e0de30517c25ee966484');
  assert.equal(value.adoption.kit.protocolVersion, 1);

  for (const [name, relative] of [
    ['schema', 'chatgpt/adoption-contracts/project-adoption.schema.json'],
    ['operationsSchema', 'chatgpt/adoption-contracts/project-forge-operations.schema.json'],
  ]) {
    const contract = value.adoption.contract[name];
    assert.match(contract.sha256, /^[0-9a-f]{64}$/);
    assert.match(contract.url, /^https:\/\/raw\.githubusercontent\.com\/mriekki\/project-forge-platform\/[0-9a-f]{40}\//);
    assert.equal(
      createHash('sha256').update(canonicalGitBlob(relative)).digest('hex'),
      contract.sha256,
      `${name} public projection hash must match`,
    );
  }
});

test('stable generation contract preserves a privacy-safe Bootstrap pin boundary', async () => {
  const value = await descriptor();
  const newProject = await text(contractPath(value, 'NEW_PROJECT.md'));

  assert.match(newProject, /generation\.bootstrap\.revision/);
  assert.match(newProject, /protected configuration/);
  assert.match(newProject, /does not expose the private foundational repository/);
  assert.doesNotMatch(newProject, /sourceProvenance/);
  assert.doesNotMatch(newProject, /generation\.bootstrap\.commit/);
});

test('active Project Forge contract uses current public identifiers without private topology', async () => {
  const value = await descriptor();
  const active = await Promise.all([
    'ADMIN.md',
    'EXISTING_PROJECT.md',
    'NEW_PROJECT.md',
    'ONBOARDING.md',
    'PROJECT_INSTRUCTIONS.md',
    'PROJECT_RULES.md',
  ].map((name) => text(contractPath(value, name))));
  const joined = active.join('\n');

  for (const required of [
    'PROJECT_BOOTSTRAP.json',
    'PROJECT_ADOPTION.json',
    'PROJECT_INPUT.json',
    'docs/product/PROJECT_DECISION_LOG.md',
    '@mriekki/project-forge',
    '[generate-project]',
    '[adopt-project]',
    '[invite-project-forge]',
    '/accept-project-forge',
    '/project-forge-doctor',
    'mriekki/project-forge-platform',
    'mriekki/project-forge-control-plane',
  ]) {
    assert.match(joined, new RegExp(escapeRegex(required)));
  }

  for (const forbidden of [
    'mriekki/project-forge-core',
    'mriekki/project-forge-bootstrap',
    'mriekki/project-forge-deployment-kit',
    'mriekki/project-forge-adoption-kit',
    'sourceProvenance',
  ]) {
    assert.doesNotMatch(joined, new RegExp(escapeRegex(forbidden)));
  }

  for (const retired of [
    `${predecessorUpper}_BOOTSTRAP.json`,
    '@mriekki/lean',
    'lean-agentic-core',
    `lean-${predecessorLower}-bootstrap`,
    'lean-platform',
    `[generate-${predecessorLower}]`,
    '[invite-lean]',
    '/accept-lean',
    '/lean-doctor',
    'LEAN_BASELINE.json',
    'Project_INPUT.json',
  ]) {
    assert.doesNotMatch(joined, new RegExp(escapeRegex(retired)));
  }

  assert.match(joined, /New Project/);
  assert.doesNotMatch(joined, /New Project: <idea>/);
  assert.doesNotMatch(joined, /New Project from:/);
});

test('public contract teaches one guided New Project prompt with adoption', async () => {
  const value = await descriptor();
  const newProject = await text(contractPath(value, 'NEW_PROJECT.md'));
  const onboarding = await text(contractPath(value, 'ONBOARDING.md'));
  const instructions = await text(contractPath(value, 'PROJECT_INSTRUCTIONS.md'));
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));
  const joined = `${newProject}\n${onboarding}\n${instructions}\n${rules}`;

  assert.match(newProject, /only user-facing ChatGPT Project-creation prompt/i);
  assert.match(newProject, /```text\r?\nNew Project\r?\n```/);
  assert.match(newProject, /Start from an idea/);
  assert.match(newProject, /Start from an existing product or source/);
  assert.match(newProject, /Adopt an existing repository/);
  assert.match(newProject, /Not sure — recommend a path/);
  assert.match(joined, /Do not teach.*separate greenfield\/import command syntax/is);
  assert.doesNotMatch(joined, /New Project: <idea>/);
  assert.doesNotMatch(joined, /New Project from:/);
});

test('adoption flow is exact-base, reviewed and distinct from generation', async () => {
  const value = await descriptor();
  const newProject = await text(contractPath(value, 'NEW_PROJECT.md'));
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));
  const joined = `${newProject}\n${rules}`;

  for (const required of [
    'Apply adoption [WRITE]?',
    'PROJECT_ADOPTION.json',
    'project-forge/adopt-<opaque-request-id>',
    '[adopt-project] owner/repository <opaque-request-id>',
    'CI NOT OBSERVED',
    'upstreamWrites',
    'MANUAL_DECISION',
    '.github/project-forge-operations.json',
  ]) {
    assert.match(joined, new RegExp(escapeRegex(required)));
  }
  assert.match(joined, /read-only/i);
  assert.match(joined, /exact analyzed/i);
  assert.match(joined, /must change only `PROJECT_ADOPTION\.json`/i);
  assert.match(joined, /Do not force-push/i);
  assert.match(joined, /human merge\/finalize/i);
});

test('public contract makes repositories authoritative instead of legacy handoffs', async () => {
  const value = await descriptor();
  const existing = await text(contractPath(value, 'EXISTING_PROJECT.md'));
  const onboarding = await text(contractPath(value, 'ONBOARDING.md'));
  const instructions = await text(contractPath(value, 'PROJECT_INSTRUCTIONS.md'));
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));
  const joined = `${existing}\n${onboarding}\n${instructions}\n${rules}`;

  assert.match(existing, /repository is the durable handoff/i);
  assert.match(joined, /legacy\/versioned handoff/i);
  assert.match(joined, /not an onboarding dependency/i);
  assert.match(instructions, /Do not add legacy\/versioned handoff-file references/i);
  assert.match(joined, /authoritative current state/i);
});

test('public contract makes one canonical instruction plus one personal profile explicit', async () => {
  const value = await descriptor();
  const onboarding = await text(contractPath(value, 'ONBOARDING.md'));
  const instructions = await text(contractPath(value, 'PROJECT_INSTRUCTIONS.md'));
  const schema = JSON.parse(await text(contractPath(value, 'USER_PROFILE.schema.json')));

  assert.match(onboarding, /Every Builder uses the same canonical Project Forge Project instruction/);
  assert.match(onboarding, /same ChatGPT Project instructions field/);
  assert.match(onboarding, /Developer Profile is the only Builder-specific part/);
  assert.match(onboarding, /Verify my Project Forge setup\./);
  assert.match(instructions, /Use the Developer Profile in this ChatGPT Project only for identity/);

  assert.equal(schema.title, 'Project Forge Developer Profile');
  assert.equal(schema.additionalProperties, false);
  assert.deepEqual(schema.required, ['schemaVersion', 'githubOwner']);
  assert.equal(schema.$id,
    `https://raw.githubusercontent.com/mriekki/project-forge-platform/main/${contractPath(value, 'USER_PROFILE.schema.json')}`);

  for (const forbidden of ['password', 'token', 'secret', `${predecessorLower}State`, 'projectState', 'workItem', 'commitSha']) {
    assert.equal(Object.hasOwn(schema.properties, forbidden), false);
  }
});

test('public contract carries current bounded-decision and work-item guidance', async () => {
  const value = await descriptor();
  const newProject = await text(contractPath(value, 'NEW_PROJECT.md'));
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));
  const joined = `${newProject}\n${rules}`;

  assert.match(joined, /\[RECOMMENDED\]/);
  assert.match(joined, /default\/preselected/i);
  assert.match(joined, /one material question at a time/i);
  assert.match(joined, /capability-sized coherent slices/i);
  assert.match(joined, /Do not split merely by screen/i);
});

test('public contract carries acknowledged Project Forge drift continuation safety', async () => {
  const value = await descriptor();
  const existing = await text(contractPath(value, 'EXISTING_PROJECT.md'));
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));
  const joined = `${existing}\n${rules}`;

  assert.match(joined, /\.project-forge\/UPSTREAM_FIX_HANDOFF\.md/);
  assert.match(joined, /Continue consumer work with acknowledged Project Forge drift/);
  assert.match(joined, /unexplained managed drift/i);
  assert.match(joined, /Keep the workaround and handoff unstaged/i);
  assert.match(joined, /does not authorize committing shared-managed paths/i);
});

test('public contract bounds engineering authority and retains visible progress', async () => {
  const value = await descriptor();
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));

  assert.match(rules, /Default Project Forge lifecycle/);
  assert.match(rules, /Do not require magic wording such as `end-to-end`/);
  assert.match(rules, /determine whether the public `@mriekki\/project-forge` package actually needs a release/);
  assert.match(rules, /does not implicitly authorize merge, release\/publication or Production/);
  assert.match(rules, /independent exact-head review and meaningful pre-PR acceptance/);
  assert.match(rules, /only the human Owner may perform it/);
  assert.match(rules, /Progress visibility/);
  assert.match(rules, /\*\*Working:\*\*/);
  assert.match(rules, /\*\*GitHub running:\*\*/);
  assert.match(rules, /\*\*Passed → continuing:\*\*/);
  assert.match(rules, /\*\*Blocked:\*\*/);
  assert.match(rules, /\*\*Complete:\*\*/);
  assert.match(rules, /current stage, who or what is doing the work, and what happens automatically next/);
  assert.match(rules, /Project Forge release: Bootstrap ✅ → Platform ✅ → Release prep 🔄 → npm ⏳ → Alignment ⏳/);
  assert.match(rules, /only finalizing cleanup or an aggregate job/);
});

test('control-plane command descriptor matches the current public contract', async () => {
  const value = await descriptor();
  assert.equal(value.controlPlane.repository, 'mriekki/project-forge-control-plane');
  assert.equal(value.controlPlane.inviteIssuePrefix, '[invite-project-forge]');
  assert.equal(value.controlPlane.revokeIssuePrefix, '[revoke-project-forge]');
  assert.equal(value.controlPlane.doctorIssuePrefix, '[project-forge-doctor]');
  assert.equal(value.controlPlane.generateIssuePrefix, '[generate-project]');
  assert.equal(value.controlPlane.adoptIssuePrefix, '[adopt-project]');
  assert.equal(value.controlPlane.acceptCommand, '/accept-project-forge');
  assert.equal(value.controlPlane.declineCommand, '/decline-project-forge');
  assert.equal(value.controlPlane.doctorCommand, '/project-forge-doctor');
});

test('active public Builder pages use current Project Forge onboarding vocabulary', async () => {
  const welcome = await text('WELCOME.md');
  const setup = await text('chatgpt/SETUP.md');
  const startHere = await text('chatgpt/START_HERE.md');
  const readme = await text('README.md');
  const joined = [welcome, setup, startHere, readme].join('\n');

  assert.match(welcome, /Build real software\. Learn the engineering behind it\./);
  assert.match(joined, /Project Forge Builder/);
  assert.match(joined, /\/accept-project-forge/);
  assert.match(joined, /\/project-forge-doctor/);
  assert.match(joined, /```text\r?\nNew Project\r?\n```/);
  assert.match(joined, /supported start mode/i);
  assert.doesNotMatch(joined, /New Project: <idea>/);
  assert.doesNotMatch(joined, /New Project from:/);
  assert.doesNotMatch(joined, new RegExp(predecessorUpper));

  for (const retired of ['accept-lean', 'lean-doctor', 'lean-platform']) {
    assert.doesNotMatch(joined, new RegExp(retired));
  }
});
test('Workflow v2 pages use installed lifecycle and preserve predecessor boundaries', async () => {
  const value = await descriptor();
  const existing = await text(contractPath(value, 'EXISTING_PROJECT.md'));
  const rules = await text(contractPath(value, 'PROJECT_RULES.md'));
  const discovery = await text(contractPath(value, 'NEW_PROJECT.md'));
  const setup = await text('chatgpt/SETUP.md');
  const welcome = await text('WELCOME.md');
  const active = [existing, rules, discovery, setup, welcome].join('\n');
  for (const retired of ['/start-work', '/deliver', '/upstream-fix', '/db-lab', '/system-lab', '/next-step', '/wait-what']) assert.doesNotMatch(active, new RegExp(escapeRegex(retired) + "(?![a-z-])"), retired);
  for (const supported of ['/design', '/plan-work-item', '/implement-work-item', '/review-work-item', '/learn']) assert.ok(active.includes(supported), supported);
  assert.match(existing, /repository's native preflight/);
  assert.match(existing, /do not assume another repository's CLI/);
  assert.match(existing, /explicit exact-head approval/);
  assert.match(existing, /Keep the workaround and handoff unstaged/);
  assert.match(setup, /installed WORKFLOW\.md/);
  const previous = JSON.parse(await text('chatgpt/contracts/v20/USER_PROFILE.schema.json'));
  const successor = JSON.parse(await text('chatgpt/contracts/v21/USER_PROFILE.schema.json'));
  assert.equal(successor.$id, previous.$id.replace('/v20/', '/v21/'));
  successor.$id = previous.$id;
  assert.deepEqual(successor, previous);
  for (const name of ['ADMIN.md', 'ONBOARDING.md']) assert.deepEqual(canonicalGitBlob(`chatgpt/contracts/v21/${name}`), canonicalGitBlob(`chatgpt/contracts/v20/${name}`));
});
