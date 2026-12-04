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
