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

test('release skill supports equivalent cloud and local preparation with optional one-approval completion', () => {
  const skill = read('.github/skills/release-project-forge/SKILL.md');

  assert.match(skill, /\*\*Cloud preparation\*\*/);
  assert.match(skill, /\*\*Local preparation\*\*/);
  assert.match(skill, /prepare-package-release\.yml/);
  assert.match(skill, /\[project-forge-release\] <version>/);
  assert.match(skill, /local checkout dirtiness must not block cloud preparation/i);
  assert.match(skill, /End-to-end release authorization/);
  assert.match(skill, /Granular authorization/);
  assert.match(skill, /bare `\/release-project-forge` invocation is read-only unless a bounded action is authorized/i);
  assert.match(skill, /Obtain explicit exact-candidate owner publication authorization and the dedicated one-use native authorization record/i);
  assert.match(skill, /historical authorization modes above cannot supply native exact-candidate publication authorization/i);
  assert.match(skill, /cloud agent's GitHub connection is the live CI-evidence authority for changed private components/i);
  assert.match(skill, /changed.*component revision must have live green post-merge CI/i);
  assert.match(skill, /unchanged.*component revision.*validated durable receipt/i);
  assert.match(skill, /least-privilege private-source checkout credential/i);
  assert.match(skill, /Changed component revisions require live green CI; unchanged revisions may use the validated current-published durable receipt/i);
});

test('release process documents cloud/local preparation and bounded end-to-end authorization', () => {
  const process = read('docs/RELEASE_PROCESS.md');

  assert.match(process, /## Two first-class preparation modes/);
  assert.match(process, /### Cloud preparation/);
  assert.match(process, /### Local preparation/);
  assert.match(process, /prepare-package-release\.yml/);
  assert.match(process, /end-to-end release authorization/i);
  assert.match(process, /\[project-forge-publish\] <version>/);
  assert.match(process, /Dirty or stale local component checkouts block only local preparation/);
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
  assert.match(read('.github/skills/release-project-forge/SKILL.md'), /NATIVE RELEASE QUALIFICATION REQUIRED/);
});
