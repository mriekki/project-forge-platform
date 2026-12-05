import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const root = path.resolve(import.meta.dirname, '..');

function read(relative) {
  return fs.readFileSync(path.join(root, relative), 'utf8');
}

test('native package release uses one dispatch and keeps stable alignment separate', () => {
  const skill = read('.github/skills/release-project-forge/SKILL.md');

  assert.match(skill, /single publication authorization/);
  assert.match(skill, /repository owner personally dispatches/);
  assert.match(skill, /ordinary development acceptance/);
  assert.match(skill, /this skill does not authorize merge, stable alignment/i);
  assert.match(skill, /report package publication separately from stable alignment/i);
  assert.match(skill, /public stable package pointer needs to advance.*qualification gates/is);
  assert.match(skill, /Existing consumers update separately/);
  assert.doesNotMatch(skill, /End-to-end release authorization/);
});

test('ordinary integration is an exact scope exception, not a new publication authority', () => {
  const doc = read('docs/RELEASE_PROCESS.md');
  const skill = read('.github/skills/release-project-forge/SKILL.md');
  assert.match(doc, /ordinary mechanical release integration/i);
  for (const phrase of ['version-only lockfile update', 'strict v3 receipt identical to the artifact',
    'only generation.packageVersion', 'exact live optional-profile qualification',
    'guard is evidence, not authority', 'no concurrent main writer', 'head guard is not an atomic base lease',
    'Do not infer new Control Plane qualification tuples', 'owner personally dispatches the exact publisher once']) {
    assert.ok(doc.includes(phrase), phrase);
  }
  assert.match(skill, /separate .*ordinary mechanical release integration exception/);
  assert.match(skill, /Do not infer authority from this skill or green CI/);
});
