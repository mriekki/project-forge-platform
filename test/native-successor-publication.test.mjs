import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createHash} from 'node:crypto';
import {execFileSync,spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {resolveSuccessorPublication,requireRegistryState,verifyAdmissionWitness,decodeAdmissionWitnessPayload} from '../scripts/native-successor-publication.mjs';
const sha='a'.repeat(40),digest='b'.repeat(64),version='4.36.1';
function fixture(){
 const selection={schemaVersion:1,kind:'project-forge-reviewed-native-successor-selection',
 source:{sourceCommit:sha,workflowRunId:12,runAttempt:1,previousVersion:'4.36.0',previousReceiptSha256:digest,version,manifestSha256:digest,candidateSha256:digest},
 preview:{platformCommit:sha,workflowId:13,runId:14,runAttempt:1},authorization:{issueNumber:44,issueId:55}};
 const selectionBytes=Buffer.from(JSON.stringify(selection));
 const event={action:'opened',sender:{login:'owner'},issue:{state:'open',user:{login:'owner'},title:'[project-forge-native-successor-publish] '+version,
 body:JSON.stringify({version,platformCommit:sha,selectionSha256:createHash('sha256').update(selectionBytes).digest('hex'),
  publicationRunId:16,publicationRunAttempt:1,provenanceUrl:'https://search.sigstore.dev/?logIndex=17'})}};
 return {selection,selectionBytes,event,owner:'owner',platformSha:sha,currentRunId:15,currentRunAttempt:1};
}
test('issue requests are verification-only and exact owner publication issues are refused',()=>{
 const x=fixture();
 x.event.issue.title='[project-forge-native-successor-publish-verify] '+version;
 assert.equal(resolveSuccessorPublication(x).mode,'verify');
 // Verification of a signed original publish must remain possible after an
 // unrelated workflow-only recovery fix advances current Platform main.
 const historical=fixture();
 historical.platformSha='c'.repeat(40);
 historical.event.issue.title='[project-forge-native-successor-publish-verify] '+version;
 assert.equal(resolveSuccessorPublication(historical).platformCommit,sha);
 historical.event.issue.title='[project-forge-native-successor-publish] '+version;
 assert.throws(()=>resolveSuccessorPublication(historical),/Issue-based new publication is retired/);
 const publish=fixture();
 assert.throws(()=>resolveSuccessorPublication(publish),/Issue-based new publication is retired/);
 for(const mutate of [x=>x.event.sender.login='other',x=>x.currentRunAttempt=0,
 x=>x.event.issue.body=JSON.stringify({...JSON.parse(x.event.issue.body),extra:1}),
 x=>x.event.issue.body=x.event.issue.body.slice(0,-1)+',"version":"4.36.1"}',x=>x.selectionBytes=Buffer.from('{}')]){
  const y=fixture();mutate(y);assert.throws(()=>resolveSuccessorPublication(y));
 }
});
test('historical recovery requires the exact published registry version',()=>{
 requireRegistryState({mode:'verify',targetStatus:200,latest:version,previousVersion:'4.36.0',version});
 for(const status of [404,403,429,500])assert.throws(()=>requireRegistryState({mode:'verify',targetStatus:status,latest:version,previousVersion:'4.36.0',version}));
 assert.throws(()=>requireRegistryState({mode:'verify',targetStatus:404,latest:version,previousVersion:'4.36.0',version}));
 assert.throws(()=>requireRegistryState({mode:'publish',targetStatus:404,latest:'4.36.0',previousVersion:'4.36.0',version}));
});
test('dispatch workflow isolates OIDC publication and preserves verification-only recovery',()=>{
 const workflow=fs.readFileSync(new URL('../.github/workflows/npm-publish.yml',import.meta.url),'utf8');
 const pre=workflow.slice(workflow.indexOf('\n  native-dispatch-preflight:'),workflow.indexOf('\n  native-dispatch-publish:'));
 const publish=workflow.slice(workflow.indexOf('\n  native-dispatch-publish:'),workflow.indexOf('\n  native-dispatch-verify:'));
 const verify=workflow.slice(workflow.indexOf('\n  native-dispatch-verify:'),workflow.indexOf('\n  native-successor-preflight:'));
 const recovery=workflow.slice(workflow.indexOf('\n  native-successor-preflight:'),workflow.indexOf('\n  native-successor-verify:'));
 assert.match(pre,/github\.actor == github\.repository_owner/);
 assert.match(pre,/github\.ref == 'refs\/heads\/main'/);
 assert.match(pre,/native-dispatch-publication\.mjs" dispatch/);
 assert.match(pre,/actions\/workflows\/ci\.yml\/runs/);
 assert.match(pre,/check-qualified-native-mirror\.mjs/);
 assert.match(pre,/native-dispatch-publication\.mjs registry/);
 assert.match(pre,/DISPATCH_MODE: \$\{\{ inputs\.mode \}\}/);
 assert.doesNotMatch(pre,/id-token: write|secrets\./);
 assert.match(publish,/inputs\.mode == 'publish'/);
 assert.match(publish,/id-token: write/);
 assert.match(publish,/Resolve signed provenance evidence/);
 assert.match(publish,/sha512-Zov8KhamNneiLdEL/);
 assert.match(publish,/native-dispatch-publication\.mjs registry/);
 assert.match(publish,/npm-cli\.js" publish "\$archive" \\\s+--access public --provenance --ignore-scripts/);
 assert.doesNotMatch(publish,/secrets\.|npm run|npm ci/);
 assert.doesNotMatch(verify,/id-token: write|npm publish |secrets\./);
 assert.match(verify,/inputs\.mode == 'verify' \|\| needs\.native-dispatch-publish\.result == 'success'/);
 assert.match(verify,/create-native-dispatch-receipt\.mjs/);
 assert.match(verify,/verify-native-publication-provenance\.mjs/);
 assert.match(verify,/Check out the exact selected public source commit/);
 assert.match(verify,/actions\/upload-artifact@/);
 assert.match(recovery,/publish-verify/);
 assert.doesNotMatch(recovery,/native-successor-publish\] |mode == 'publish'/);
 assert.doesNotMatch(workflow,/native-successor-claim:|native-successor-publish:/);
 assert.equal((workflow.match(/id-token: write/g)||[]).length,1);
 if(process.platform!=='win32')for(const match of (pre+publish+verify+recovery).matchAll(/^        run: \|\n((?:^          .*\n|^\n)+)/gm)){
  execFileSync('bash',['-n'],{input:match[1].split('\n').map(s=>s.startsWith('          ')?s.slice(10):s).join('\n')});
 }
});


test('admission witness survives GitHub masking without weakening exact identity checks',()=>{
 const source={
   schemaVersion:1,kind:'project-forge-successor-admission-witness',
   selection:{sourceCommit:'a'.repeat(40),version:'4.36.1',
     candidateSha256:'b'.repeat(64)},releaseAuthorized:false,published:false
 };
 const text=JSON.stringify(source),encoded=Buffer.from(text,'utf8').toString('base64url');
 assert.doesNotMatch(encoded,/[{}]/);
 assert.deepEqual(decodeAdmissionWitnessPayload(encoded),source);
 for(const invalid of [
   text,'***"schemaVersion":1***','',encoded+'=',encoded+'*',encoded+'\\n',
   'A', 'A'.repeat(24001),Buffer.from([0xff,0xfe]).toString('base64url'),
   Buffer.from('{"duplicate":1,"duplicate":2}').toString('base64url')
 ])assert.throws(()=>decodeAdmissionWitnessPayload(invalid));
});

test('dispatch publisher and verifier use isolated empty npm configs',()=>{
 const workflow=fs.readFileSync(new URL('../.github/workflows/npm-publish.yml',import.meta.url),'utf8');
 const publish=workflow.slice(workflow.indexOf('\n  native-dispatch-publish:'),workflow.indexOf('\n  native-dispatch-verify:'));
 const verify=workflow.slice(workflow.indexOf('\n  native-dispatch-verify:'),workflow.indexOf('\n  native-successor-preflight:'));
 for(const [name,job] of [['publish',publish],['verify',verify]]){
   assert.ok(job.length>0,name+' workflow job present');
   assert.match(job,/umask 077/);
   assert.match(job,/user_config="\$RUNNER_TEMP\/pf-native-user\.npmrc"|user_config="\$RUNNER_TEMP\/pf-dispatch-publish-user\.npmrc"/);
   assert.match(job,/global_config="\$RUNNER_TEMP\/pf-native-global\.npmrc"|global_config="\$RUNNER_TEMP\/pf-dispatch-publish-global\.npmrc"/);
   assert.doesNotMatch(job,/npm pack[^\n]*--userconfig \/dev\/null --globalconfig \/dev\/null/);
 }
 assert.match(publish,/test "\$user_config" != "\$global_config"/);
});

test('standard owner dispatch retains the pinned npm OIDC publisher',()=>{
 const workflow=fs.readFileSync(new URL('../.github/workflows/npm-publish.yml',import.meta.url),'utf8');
 const publish=workflow.slice(workflow.indexOf('\n  native-dispatch-publish:'),workflow.indexOf('\n  native-dispatch-verify:'));
 assert.match(publish,/npm-11\.21\.0\.tgz/);
 assert.match(publish,/node "\$RUNNER_TEMP\/pf-publisher\/package\/bin\/npm-cli\.js" --version/);
 assert.doesNotMatch(publish,/npm_config_(?:userconfig|globalconfig)=\/dev\/null/);
 assert.doesNotMatch(publish,/github\.event\.name == 'issues'/);
});

test('regression: successor preflight import does not execute legacy 4.36.0 CLI',()=>{
 const root=fileURLToPath(new URL('../',import.meta.url));
 for (const mode of ['prepare','finalize','check-recovery','check-absence']) {
  const source=`process.argv[2]=${JSON.stringify(mode)}; await import('./scripts/native-successor-publication.mjs'); console.log('SUCCESSOR_IMPORT_SAFE')`;
  const child=spawnSync(process.execPath,['--input-type=module','--eval',source],{
   cwd:root,encoding:'utf8',timeout:15000,env:{...process.env,RUNNER_TEMP:'/nonexistent-pf-import-test'}});
  assert.equal(child.status,0,`successor import with ${mode} unexpectedly executed old entrypoint: ${child.stderr}`);
  assert.match(child.stdout,/SUCCESSOR_IMPORT_SAFE/);
  assert.doesNotMatch(child.stderr,/pf-source-release-run\\.json|ENOENT/);
 }
});

test('historical publisher remains directly invokable but cannot run from import',()=>{
 const root=fileURLToPath(new URL('../',import.meta.url));
 const imported=spawnSync(process.execPath,['--input-type=module','--eval',
  "process.argv[2]='prepare'; await import('./scripts/first-native-publication.mjs'); console.log('LEGACY_IMPORT_SAFE')"],{
  cwd:root,encoding:'utf8',timeout:15000,env:{...process.env,RUNNER_TEMP:'/nonexistent-pf-import-test'}});
 assert.equal(imported.status,0,imported.stderr);
 assert.match(imported.stdout,/LEGACY_IMPORT_SAFE/);
 const direct=spawnSync(process.execPath,['scripts/first-native-publication.mjs','prepare'],{
  cwd:root,encoding:'utf8',timeout:15000,env:{...process.env,RUNNER_TEMP:'/nonexistent-pf-import-test'}});
 assert.notEqual(direct.status,0,'historical direct entrypoint was unintentionally disabled');
 assert.match(direct.stderr,/ENOENT|ERR_INVALID_ARG_TYPE/);
});
