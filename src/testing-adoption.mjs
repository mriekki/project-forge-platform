// Bounded companion of the existing whole-profile update. No standalone
// updater, new authorization, or runtime/test invocation.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { resolveUnder, sha256File } from './engine.mjs';

const HELPER = 'assets/bootstrap-migrations/application-testing/adoption.py';
const DIGEST = /^[0-9a-f]{64}$/;
const MAX_FILE = 8 * 1024 * 1024;
const FIXED = new Set([
  '.gitignore', '.vscode/tasks.json', '.vscode/extensions.json',
  '.github/workflows/ci.yml', 'Project.sln', 'web/app/package.json',
  'web/app/package-lock.json', 'web/app/FrontendTesting.md', 'web/app/vitest.config.ts',
  'web/app/src/App.tsx', 'web/app/src/App.test.tsx', 'web/app/src/counter.ts',
  'web/app/src/counter.test.ts', 'tests/Backend.runsettings', 'tests/BackendTesting.md',
  'src/App.Web/Program.cs', 'src/App.Web/Components/_Imports.razor',
  'src/App.Web/Components/Pages/Weather.razor',
  ...['App.Api', 'App.Web'].flatMap(a => ['TestAccess.cs', 'packages.lock.json'].map(f => 'src/'+a+'/'+f)),
  ...['App.UnitTests','App.IntegrationTests'].flatMap(a => [a+'.csproj','StarterTests.cs','packages.lock.json'].map(f => 'tests/'+a+'/'+f)),
  ...['.gitignore','README.md','package.json','package-lock.json','stack.json',
    'playwright.config.mjs','fixtures.mjs','specs/starter.browser.spec.mjs',
    'specs/starter.accessibility.spec.mjs'].map(f => 'tests/browser/'+f),
]);

function empty(state, detail) {
  return {rows:[{capability:'application testing', state, detail}],paths:[],fingerprint:null};
}

function invoke(packageData, root, operation, fingerprint) {
  const helper = resolveUnder(packageData.root, HELPER, 'bundled testing companion');
  const args = ['-I','-B','-S',helper,operation,root,...(fingerprint ? [fingerprint] : [])];
  const interpreters = process.platform === 'win32' ? [['python'],['py','-3']] : [['python3'],['python']];
  for (const [executable,...prefix] of interpreters) {
    try {
      const raw = execFileSync(executable,[...prefix,...args],{
        cwd:packageData.root, encoding:'utf8', stdio:['ignore','pipe','pipe'],
        timeout:420000, maxBuffer:64*1024*1024,
      });
      return JSON.parse(raw);
    } catch (error) {
      if (error.code === 'ENOENT') continue;
      // Never expose arbitrary subprocess output, environment or local paths.
      const safe = String(error.stderr??'').trim().match(/^APPLICATION_TESTING_REFUSED ([A-Z0-9_]{1,120})$/);
      throw new Error('Application testing companion refused or native dependency preparation failed'+(safe?' ('+safe[1]+')':''));
    }
  }
  throw new Error('Python is unavailable for application testing integration');
}

function observed(root, relative) {
  if (!FIXED.has(relative)) throw new Error('Unexpected application testing destination');
  const file = resolveUnder(root, relative, 'application testing destination');
  try {
    const info = fs.lstatSync(file);
    if (!info.isFile() || info.size > MAX_FILE) throw new Error('Unsafe application testing destination');
    return sha256File(file);
  } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
}

function checkPlan(root, result) {
  if (!result || !DIGEST.test(result.fingerprint ?? '') ||
      !Array.isArray(result.rows) || !Array.isArray(result.paths) ||
      result.rows.some(row => !row || typeof row.capability !== 'string' ||
        !['ADD','PRESERVED','CONFLICT','PENDING','NOT_APPLICABLE'].includes(row.state) ||
        typeof row.detail !== 'string') ||
      result.paths.length > FIXED.size ||
      new Set(result.paths.map(row=>row.path)).size !== result.paths.length) {
    throw new Error('Invalid application testing plan');
  }
  for (const row of result.paths) {
    if ((row.before !== null && !DIGEST.test(row.before ?? '')) || observed(root,row.path) !== row.before)
      throw new Error('Application testing input changed');
  }
  return result;
}

export function planApplicationTesting(packageData, root, profilePlan={plans:[]}, migrations={rows:[]}) {
  // Package-only consumers can bind recognized existing suites, while
  // scaffold adoption requires actual generated provenance and inputs.
  try {
    if (!['PROJECT_BOOTSTRAP.json','web/app/package.json','tests/App.UnitTests/App.UnitTests.csproj',
      'tests/App.IntegrationTests/App.IntegrationTests.csproj','tests/browser/package.json',
      'src/App.Api/App.Api.csproj','src/App.Web/App.Web.csproj'].some(p =>
        fs.existsSync(path.join(root,p)))) return empty('NOT_APPLICABLE','No recognized testing topology');
    if (!fs.existsSync(path.join(packageData.root,HELPER))) {
      return empty('PENDING','Compatible testing companion unavailable');
    }
    const result = checkPlan(root,invoke(packageData,root,'plan'));
    const managed = new Set([
      ...profilePlan.plans.flatMap(p=>[...p.rows,...p.retired].map(r=>r.path)),
      ...migrations.rows.map(r=>r.path),
    ]);
    if (result.paths.some(row=>managed.has(row.path))) {
      return empty('CONFLICT','Testing integration overlaps a managed or generated migration path; preserve and review ownership');
    }
    return result;
  } catch {
    return empty('CONFLICT','Testing inputs or helper unavailable; preserve existing configuration and review missing capabilities');
  }
}

export function printApplicationTestingPlan(plan) {
  console.log('\nAPPLICATION TESTING (Project-owned companion)');
  for (const row of plan.rows) console.log('  '+row.state+' '+row.capability+' — '+row.detail);
  for (const row of plan.paths) console.log('  '+(row.before === null ? 'ADD' : 'INTEGRATE')+' '+row.path);
  if (plan.paths.length) console.log('  Native lock preparation occurs only after update approval; tests and browsers are not run here.');
}

export function prepareApplicationTesting(packageData, root, plan) {
  if (!plan.paths.length) return [];
  checkPlan(root,plan);
  const result = invoke(packageData,root,'prepare',plan.fingerprint);
  if (!result || result.fingerprint !== plan.fingerprint || !Array.isArray(result.writes) ||
      result.writes.length !== plan.paths.length) throw new Error('Application testing preparation changed; preview again');
  const expected = new Map(plan.paths.map(row=>[row.path,row.before]));
  const prepared = result.writes.map(row=>{
    if (!expected.has(row.path) || expected.get(row.path) !== row.before ||
        typeof row.content !== 'string' || row.content.length > Math.ceil(MAX_FILE/3)*4)
      throw new Error('Unexpected application testing write');
    expected.delete(row.path);
    const bytes = Buffer.from(row.content,'base64');
    if (bytes.toString('base64') !== row.content || bytes.length > MAX_FILE)
      throw new Error('Invalid application testing write bytes');
    return {path:row.path,before:row.before,bytes};
  });
  if (expected.size) throw new Error('Incomplete application testing preparation');
  verifyTestingWrites(root,prepared);
  return prepared;
}

export function verifyTestingWrites(root, prepared) {
  for (const row of prepared) {
    if (observed(root,row.path) !== row.before) throw new Error('Application testing destination changed; preserve work and preview again');
  }
}

export function applyApplicationTesting(root, prepared) {
  verifyTestingWrites(root,prepared);
  for (const row of prepared) {
    const target = resolveUnder(root,row.path,'application testing destination');
    fs.mkdirSync(path.dirname(target),{recursive:true});
    resolveUnder(root,row.path,'application testing destination');
    if (observed(root,row.path) !== row.before) throw new Error('Application testing destination changed');
    if (row.before === null) {
      fs.writeFileSync(target,row.bytes,{flag:'wx'});
    } else if (!fs.readFileSync(target).equals(row.bytes)) {
      // Single-file atomic replacement, preserving mode. The normal update
      // Git review/recovery remains authoritative; never remove owner data.
      const temp = target+'.pf-testing-'+crypto.randomUUID();
      let created = false;
      try {
        fs.writeFileSync(temp,row.bytes,{flag:'wx',mode:fs.statSync(target).mode & 0o777});
        created = true;
        if (observed(root,row.path) !== row.before) throw new Error('Application testing destination changed');
        fs.renameSync(temp,target);
      } finally {
        if (created && fs.existsSync(temp)) fs.unlinkSync(temp);
      }
    }
    if (sha256File(target) !== crypto.createHash('sha256').update(row.bytes).digest('hex'))
      throw new Error('Application testing write verification failed');
  }
  if (prepared.length) console.log('Application testing: '+prepared.length+' reviewed path(s) integrated; ordinary test execution remains separate.');
}
