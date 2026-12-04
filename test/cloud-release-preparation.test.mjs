import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function read(relative) {
  return fs.readFileSync(path.join(ROOT, relative), 'utf8');
}

test('cloud release preparation is owner-gated, exact-source, and non-publishing', () => {
  const workflow = read('.github/workflows/prepare-package-release.yml');

  assert.match(workflow, /workflow_dispatch:/);
  assert.match(workflow, /issues:\s*\n\s*types: \[opened\]/);
  assert.match(workflow, /github\.event\.issue\.user\.login == github\.repository_owner/);
  assert.match(workflow, /\[project-forge-release\]/);

  for (const input of ['version', 'source_commit', 'core_revision', 'deployment_revision']) {
    assert.match(workflow, new RegExp(`\\b${input}:`));
  }

  assert.match(workflow, /actions\/checkout@d23441a48e516b6c34aea4fa41551a30e30af803/);
  assert.match(workflow, /actions\/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38/);
  assert.doesNotMatch(workflow, /uses:\s+actions\/(?:checkout|setup-node)@v\d+/);

  assert.match(workflow, /secrets\.CORE_SOURCE_REPOSITORY/);
  assert.match(workflow, /secrets\.DEPLOYMENT_SOURCE_REPOSITORY/);
  assert.match(workflow, /secrets\.PROJECT_FORGE_SOURCE_TOKEN/);
  assert.match(workflow, /::add-mask::/);
  assert.doesNotMatch(workflow, /mriekki\/project-forge-core/);
  assert.doesNotMatch(workflow, /mriekki\/project-forge-deployment-kit/);

  assert.match(workflow, /git rev-parse origin\/main/);
  assert.match(workflow, /Verify exact component main revisions/);
  assert.doesNotMatch(workflow, /actions\/runs\?head_sha=/);
  assert.doesNotMatch(workflow, /GH_TOKEN:\s*\$\{\{ secrets\.PROJECT_FORGE_SOURCE_TOKEN \}\}/);
  assert.match(workflow, /prepare-package-update\.mjs/);
  assert.match(workflow, /assemble-assets\.mjs/);
  assert.match(workflow, /verify-assets\.mjs/);
  assert.match(workflow, /npm test/);
  assert.match(workflow, /git diff --check/);
  assert.match(workflow, /release\/project-forge-\$\{VERSION\}/);
  assert.match(workflow, /git push origin/);

  assert.doesNotMatch(workflow, /npm publish/);
  assert.doesNotMatch(workflow, /gh pr create/);
});

test('release skill uses accepted native assembly and one exact owner dispatch', () => {
  const skill = read('.github/skills/release-project-forge/SKILL.md');

  assert.match(skill, /existing native assembler and mapped-input planner/i);
  assert.match(skill, /reviewed component revision identities, CI, or required compatibility evidence/i);
  assert.match(skill, /privacy-safe `release\/native-selections\/<version>\.json`/);
  assert.match(skill, /single publication authorization/i);
  assert.match(skill, /owner personally dispatches/i);
  assert.match(skill, /exact current public Platform `source_commit`/);
  assert.doesNotMatch(skill, /prepare-package-release\.yml/);
  assert.doesNotMatch(skill, /\[project-forge-release\] <version>/);
  assert.doesNotMatch(skill, /one-use native authorization record/i);
});

test('release process separates current native dispatch from historical preparation', () => {
  const process = read('docs/RELEASE_PROCESS.md');

  assert.match(process, /## Historical preparation modes/);
  assert.match(process, /retired pre-native preparation route/i);
  assert.match(process, /### Cloud preparation/);
  assert.match(process, /### Local preparation/);
  assert.match(process, /prepare-package-release\.yml/);
  assert.match(process, /## Exact publication authorization/);
  assert.match(process, /repository owner then personally dispatches/i);
  assert.match(process, /single publication authorization/i);
  assert.doesNotMatch(process, /\[project-forge-publish\] <version>/);
  assert.match(process, /changed component revision requires successful live post-merge CI/i);
  assert.match(process, /unchanged component revision.*validated durable receipt/i);
  assert.match(process, /does not need private Actions API access/i);
  assert.match(process, /## Actions retention boundary/);
});

test('legacy cloud preparation fails closed before setup, credentials or branch writes', () => {
  const workflow = read('.github/workflows/prepare-package-release.yml');
  const guard = workflow.indexOf('- name: Refuse legacy preparation after native release cutover');
  assert.ok(guard > 0 && guard < workflow.indexOf('- name: Setup Node'));
  assert.match(workflow.slice(guard, workflow.indexOf('- name: Setup Node')), /exit 2/);
  const skill = read('.github/skills/release-project-forge/SKILL.md');
  assert.match(skill, /native assembler/);
  assert.doesNotMatch(skill, /prepare-package-release\.yml/);
});
