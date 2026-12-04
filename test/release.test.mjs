import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { npmPackArgs, parseArgs, resolveNpmInvocation } from '../scripts/prepare-release.mjs';
import {
  assertVersionIncrease,
  originMatchesRepositories,
  parseArgs as parseUpdateArgs,
  parseSemver
} from '../scripts/prepare-package-update.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function runNpm(args, cwd) {
  const invocation = resolveNpmInvocation(args);
  return execFileSync(invocation.command, invocation.args, {
    cwd,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe']
  });
}

test('release preparation requires both canonical source roots', () => {
  assert.deepEqual(parseArgs(['--core-root', 'core', '--deployment-root', 'deployment']), { core: 'core', deployment: 'deployment' });
  assert.throws(() => parseArgs(['--core-root', 'core']), /--core-root and --deployment-root are required/);
  assert.throws(() => parseArgs(['--deployment-root', 'deployment']), /--core-root and --deployment-root are required/);
});

test('release preparation accepts an explicit artifact output root', () => {
  assert.deepEqual(parseArgs(['--core-root', 'core', '--deployment-root', 'deployment', '--output', 'dist/custom']), {
    core: 'core', deployment: 'deployment', output: 'dist/custom'
  });
});

test('release preparation runs npm through Node on Windows', () => {
  const invocation = resolveNpmInvocation(['pack', '--json'], {
    platform: 'win32', execPath: 'C:\\Program Files\\nodejs\\node.exe', existsSync: () => true
  });
  assert.equal(invocation.command, 'C:\\Program Files\\nodejs\\node.exe');
  assert.deepEqual(invocation.args, ['C:\\Program Files\\nodejs\\node_modules\\npm\\bin\\npm-cli.js', 'pack', '--json']);
});

test('release npm pack disables lifecycle scripts after explicit asset verification', () => {
  assert.deepEqual(npmPackArgs('dist/pack'), ['pack', '--json', '--ignore-scripts', '--pack-destination', 'dist/pack']);
});

test('packed CLI resolves through npm exec from a neutral directory', () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'project-forge-npm-bin-test-'));
  try {
    const packDir = path.join(temp, 'pack');
    fs.mkdirSync(packDir);
    const packed = JSON.parse(runNpm(npmPackArgs(packDir), ROOT));
    assert.equal(packed.length, 1);
    const tarball = path.join(packDir, packed[0].filename);
    const consumer = path.join(temp, 'consumer');
    fs.mkdirSync(consumer);
    fs.writeFileSync(path.join(consumer, 'package.json'), JSON.stringify({ private: true }) + '\n');
    runNpm(['install', '--ignore-scripts', '--no-audit', '--no-fund', tarball], consumer);
    const actual = runNpm(['exec', '--', 'project-forge', 'version'], consumer).trim();
    const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));
    assert.equal(actual, `${pkg.name} ${pkg.version}`);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('native dispatch is the sole publisher and issue jobs remain verification-only', () => {
  const workflow = fs.readFileSync(path.join(ROOT, '.github', 'workflows', 'npm-publish.yml'), 'utf8');
  assert.match(workflow, /workflow_dispatch:/);
  assert.match(workflow, /issues:\s*\n\s*types: \[opened\]/);
  assert.match(workflow, /github\.event\.issue\.user\.login == github\.repository_owner/);
  assert.match(workflow, /\[project-forge-publish\]/);
  assert.match(workflow, /\[project-forge-publish-verify\]/);
  assert.match(workflow, /Legacy new publication is retired/);
  assert.match(workflow, /source_commit:/);
  assert.match(workflow, /version:/);
  assert.match(workflow, /publicationRunId/);
  assert.match(workflow, /provenanceUrl/);
  assert.match(workflow, /search\\\.sigstore\\\.dev/);
  assert.equal((workflow.match(/id-token:\s*write/g) || []).length, 1);
  assert.match(workflow, /native-dispatch-preflight:/);
  assert.match(workflow, /native-dispatch-publish:/);
  assert.match(workflow, /native-dispatch-verify:/);
  assert.match(workflow, /github\.actor == github\.repository_owner/);
  assert.match(workflow, /github\.ref == 'refs\/heads\/main'/);
  assert.match(workflow, /native-dispatch-publication\.mjs" dispatch/);
  assert.match(workflow, /native-dispatch-publication\.mjs registry/);
  assert.match(workflow, /create-native-dispatch-receipt\.mjs/);
  assert.match(workflow, /native-release-receipt-/);
  assert.match(workflow, /actions:\s*read/);
  assert.match(workflow, /actions\/checkout@d23441a48e516b6c34aea4fa41551a30e30af803/);
  assert.match(workflow, /secrets\.CORE_SOURCE_REPOSITORY/);
  assert.match(workflow, /secrets\.DEPLOYMENT_SOURCE_REPOSITORY/);
  assert.match(workflow, /steps\.sources\.outputs\.core/);
  assert.match(workflow, /steps\.sources\.outputs\.deployment/);
  assert.match(workflow, /::add-mask::/);
  assert.match(workflow, /data\.components\?\.\[id\]\?\.revision/);
  assert.doesNotMatch(workflow, /data\.components\.(?:core|deployment)\.commit/);
  assert.match(workflow, /actions\/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38/);
  assert.doesNotMatch(workflow, /uses:\s+actions\/(?:checkout|setup-node)@v\d+/);
  assert.match(workflow, /npm install --global npm@11\.21\.0/);
  assert.match(workflow, /Verify exact post-merge Platform CI/);
  assert.match(workflow, /actions\/workflows\/ci\.yml\/runs/);
  assert.match(workflow, /check-package-release-drift\.mjs --baseline/);
  assert.match(workflow, /Cannot recover publication verification after shipped payload drift/);
  assert.match(workflow, /if: steps\.request\.outputs\.mode == 'publish'/);
  assert.match(workflow, /Cannot recover verification because .* is not published/);
  assert.match(workflow, /prepare-release\.mjs/);
  assert.match(workflow, /npm publish .*--access public/);
  assert.match(workflow, /npm view/);
  assert.match(workflow, /DEADLINE=\$\(\(SECONDS \+ 600\)\)/);
  assert.match(workflow, /DELAY=5/);
  assert.match(workflow, /DELAY=30/);
  assert.match(workflow, /after 10 minutes/);
  assert.match(workflow, /Last npm registry query error/);
  assert.match(workflow, /npx --yes/);
  assert.match(workflow, /npm_config_cache="\$CACHE_DIR"/);
  assert.match(workflow, /Waiting for neutral npm install visibility/);
  assert.match(workflow, /Published version did not pass a neutral npm install after 10 minutes/);
  assert.match(workflow, /Last neutral npm install error/);
  assert.match(workflow, /PROJECT_FORGE_PUBLICATION_EVIDENCE_BEGIN/);
  assert.match(workflow, /transparencyLogUrl/);
  assert.match(workflow, /publication recovery verification completed successfully/);
  assert.doesNotMatch(workflow, /environment:\s*npm-production/);
  assert.doesNotMatch(workflow, /npm stage publish|npm stage approve/);
  assert.equal(fs.existsSync(path.join(ROOT, '.github', 'workflows', 'npm-stage.yml')), false);
});

test('release skill documents native version selection, owner dispatch, recovery, and consumer handoff', () => {
  const skill = fs.readFileSync(path.join(ROOT, '.github', 'skills', 'release-project-forge', 'SKILL.md'), 'utf8');
  assert.match(skill, /name: release-project-forge/);
  assert.doesNotMatch(skill, /^argument-hint:/m);
  assert.match(skill, /Default invocation is `\/release-project-forge` without a version argument/);
  assert.match(skill, /Choose the next unused advancing SemVer/);
  assert.match(skill, /Unchanged component revisions alone do not prove that no package release is needed/);
  assert.match(skill, /existing native assembler and mapped-input planner/);
  assert.match(skill, /repository owner personally dispatches/);
  assert.match(skill, /exact current public Platform `source_commit`/);
  assert.match(skill, /single publication authorization/);
  assert.match(skill, /Do not use an issue-based publication request/);
  assert.match(skill, /dispatch `mode=verify`/);
  assert.match(skill, /no publishing step or OIDC permission in its verifier job/);
  assert.match(skill, /never publish again/i);
  assert.match(skill, /strict v3 receipt/);
  assert.doesNotMatch(skill, /End-to-end release authorization/);
  assert.doesNotMatch(skill, /protected source-repository mappings/i);
  assert.doesNotMatch(skill, /\[project-forge-publish\] <version>/);
  assert.match(skill, /\/project-forge-update/);
});

test('package update origin matching is retained only for the public Platform checkout', () => {
  assert.equal(originMatchesRepositories('git@github.com:mriekki/project-forge-platform.git', ['mriekki/project-forge-platform']), true);
  assert.equal(originMatchesRepositories('https://github.com/example/unrelated.git', ['mriekki/project-forge-platform']), false);
});

test('package update preparation requires an exact increasing semantic version and both component roots', () => {
  assert.deepEqual(parseSemver('4.5.0'), [4, 5, 0]);
  assert.doesNotThrow(() => assertVersionIncrease('4.4.2', '4.5.0'));
  assert.throws(() => assertVersionIncrease('4.4.2', '4.4.2'), /must increase/);
  assert.throws(() => assertVersionIncrease('4.4.2', '4.4.1'), /must increase/);
  assert.throws(() => parseSemver('4.5'), /Expected semantic version/);
  assert.deepEqual(parseUpdateArgs(['--version', '4.5.0', '--core-root', 'core', '--deployment-root', 'deployment']), {
    version: '4.5.0', coreRoot: 'core', deploymentRoot: 'deployment'
  });
  assert.throws(
    () => parseUpdateArgs(['--version', '4.5.0', '--core-root', 'core']),
    /--version, --core-root, and --deployment-root are required/
  );
});

test('package update preparation validates all canonical descriptors before metadata writes', () => {
  const script = fs.readFileSync(path.join(ROOT, 'scripts', 'prepare-package-update.mjs'), 'utf8');
  const validation = script.indexOf('const descriptorUpdates = []');
  const packageWrite = script.indexOf('writeJson(packageFile, nextPackage)');
  assert.notEqual(validation, -1);
  assert.notEqual(packageWrite, -1);
  assert(validation < packageWrite);
  assert.match(script, /Missing canonical descriptor/);
  assert.match(script, /components\.schemaVersion !== 2/);
  assert.match(script, /components\.core\.revision/);
  assert.doesNotMatch(script, /components\.core\.commit/);
});

test('release preparation uses npm directly outside Windows', () => {
  assert.deepEqual(resolveNpmInvocation(['test'], { platform: 'linux' }), { command: 'npm', args: ['test'] });
});

test('release preparation fails closed when the Windows npm CLI cannot be resolved', () => {
  assert.throws(
    () => resolveNpmInvocation(['test'], { platform: 'win32', execPath: 'C:\\Node\\node.exe', existsSync: () => false }),
    /Unable to locate npm CLI next to the Node executable/
  );
});
