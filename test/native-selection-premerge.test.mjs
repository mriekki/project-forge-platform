import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {execFileSync,spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import {readQualifiedMirror,validateSelectionDelta,verifyPublicationAuthority} from '../scripts/validate-native-selection-pr.mjs';

const cli=fileURLToPath(new URL('../scripts/validate-native-selection-pr.mjs',import.meta.url));
const VERSION='4.36.8',FILE='release/native-selections/'+VERSION+'.json',POLICY='release/native-policies/'+VERSION+'.json';
const digest='c'.repeat(64),sha='a'.repeat(40);
const selection=()=>({schemaVersion:2,kind:'project-forge-reviewed-native-successor-selection',
 source:{schemaVersion:2,sourceCommit:sha,workflowRunId:10,runAttempt:1,previousVersion:'4.36.7',
 previousReceiptSha256:digest,version:VERSION,manifestSha256:digest,candidateSha256:digest,runnableEvidenceSha256:digest},
 preview:{platformCommit:sha,workflowId:40,runId:41,runAttempt:1,previewEvidenceSha256:digest},authorization:{issueNumber:42,issueId:43}});
const standardSelection=(previousReceiptSha256=digest)=>({schemaVersion:2,
 kind:'project-forge-native-release-selection',version:VERSION,previousVersion:'4.36.7',
 previousReceiptSha256,candidateSha256:'d'.repeat(64)});
function fixture(t){
 const cwd=fs.mkdtempSync(path.join(tmpdir(),'pf-selection-'));
 t.after(()=>fs.rmSync(cwd,{recursive:true,force:true}));
 const git=(...args)=>execFileSync('git',args,{cwd,stdio:['ignore','pipe','pipe']}).toString().trim();
 git('init','-q');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid');
 git('commit','--allow-empty','-qm','base');const base=git('rev-parse','HEAD');
 const write=(file,value)=>{fs.mkdirSync(path.dirname(path.join(cwd,file)),{recursive:true});
 fs.writeFileSync(path.join(cwd,file),typeof value==='string'?value:JSON.stringify(value)+'\n');};
 const commit=()=>{git('add','-A');git('commit','-qm','fixture');return git('rev-parse','HEAD');};
 const pair=(s=selection())=>{write(FILE,s);write(POLICY,{schemaVersion:2,selection:s});};
 const run=(head)=>spawnSync(process.execPath,[cli],{cwd,env:{...process.env,PR_BASE_SHA:base,PR_HEAD_SHA:head},encoding:'utf8'});
 return {cwd,git,base,write,commit,pair,run};
}
test('actual exact Git premerge CLI and verification gate accept matching v2 pair',t=>{
 const f=fixture(t);f.pair();const head=f.commit();
 assert.equal(f.run(head).status,0);
 assert.equal(validateSelectionDelta({...f,head}).length,1);
 const bytes=fs.readFileSync(path.join(f.cwd,FILE));
 const request={mode:'verify',version:VERSION,platformCommit:head,selection:selection(),
 referencePolicy:{schemaVersion:2,selection:selection()},selectionSha256:createHash('sha256').update(bytes).digest('hex')};
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request}),true);
 assert.throws(()=>verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request:{...request,mode:'publish'}}));
 const scratch=path.join(f.cwd,'scratch');fs.mkdirSync(scratch);
 fs.writeFileSync(path.join(scratch,'pf-successor-publish-request.json'),JSON.stringify(request));
 const run=()=>spawnSync(process.execPath,[cli,'publication'],{cwd:f.cwd,env:{...process.env,RUNNER_TEMP:scratch,GITHUB_SHA:head},encoding:'utf8'});
 assert.equal(run().status,0);
 fs.writeFileSync(path.join(scratch,'pf-successor-publish-request.json'),JSON.stringify({...request,referencePolicy:undefined}));
 assert.notEqual(run().status,0);
 fs.rmSync(scratch,{recursive:true});f.write('other.txt','advance');const newer=f.commit();
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head:newer,approved:head,request:{...request,mode:'verify'}}),true);
 f.write(POLICY,{schemaVersion:2,selection:{...selection(),authorization:{issueNumber:99,issueId:43}}});
 const changed=f.commit();
 assert.throws(()=>verifyPublicationAuthority({cwd:f.cwd,head:changed,approved:head,request:{...request,mode:'verify'}}));
});
for(const [name,prepare] of [
 ['missing policy',f=>f.write(FILE,selection())],
 ['orphan policy',f=>f.write(POLICY,{schemaVersion:2,selection:selection()})],
 ['mismatched policy',f=>{f.pair();f.write(POLICY,{schemaVersion:2,selection:{...selection(),authorization:{issueNumber:99,issueId:43}}});}],
 ['legacy new selection',f=>{const s=selection();s.schemaVersion=1;delete s.source.schemaVersion;delete s.source.runnableEvidenceSha256;delete s.preview.previewEvidenceSha256;f.pair(s);}],
 ['duplicate field',f=>{f.pair();f.write(POLICY,'{"schemaVersion":2,"schemaVersion":2,"selection":'+JSON.stringify(selection())+'}');}],
 ['malformed digest',f=>{const s=selection();s.source.candidateSha256='c'.repeat(61);f.pair(s);}],
 ['wrong version',f=>{const s=selection();s.source.version='4.36.9';f.pair(s);}],
 ['wrong mode',f=>{f.pair();fs.chmodSync(path.join(f.cwd,POLICY),0o755);}],
 ['linked policy',f=>{f.pair();fs.unlinkSync(path.join(f.cwd,POLICY));fs.symlinkSync('../native-selections/'+VERSION+'.json',path.join(f.cwd,POLICY));}],
 ['reintroduced pair',f=>{f.pair();f.commit();fs.unlinkSync(path.join(f.cwd,FILE));fs.unlinkSync(path.join(f.cwd,POLICY));f.commit();f.pair();}],
 ['edited then restored policy',f=>{f.pair();f.commit();f.write(POLICY,'{}');f.commit();f.pair();}]
])test('actual premerge rejects '+name,t=>{const f=fixture(t);prepare(f);assert.notEqual(f.run(f.commit()).status,0);});
test('immutable existing selection and policy cannot be edited or deleted even if restored',t=>{
 const f=fixture(t);f.pair();const base=f.commit();f.write(POLICY,'{}');const changed=f.commit();
 assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base,head:changed}));
 f.pair();const restored=f.commit();assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base,head:restored}));
 fs.unlinkSync(path.join(f.cwd,FILE));assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base,head:f.commit()}));
});
test('fresh mirror uses its exact v2 pair and predecessor bytes, not a hard-coded candidate',t=>{
 const f=fixture(t),s=selection(),prior='{"fixture":true}\n';
 const priorPath='release/receipts/'+s.source.previousVersion+'.json';
 s.source.previousReceiptSha256=createHash('sha256').update(prior).digest('hex');
 f.pair(s);const missing=f.commit();
 assert.throws(()=>readQualifiedMirror({cwd:f.cwd,ref:missing,version:VERSION}),/predecessor receipt/);
 f.write(priorPath,prior);const complete=f.commit();
 assert.deepEqual(readQualifiedMirror({cwd:f.cwd,ref:complete,version:VERSION}),
  {version:VERSION,candidateSha256:s.source.candidateSha256});
 assert.throws(()=>readQualifiedMirror({cwd:f.cwd,ref:complete,version:'4.37.0'}),/Missing immutable release selection/);
 f.write(priorPath,prior+' ');const changed=f.commit();
 assert.throws(()=>readQualifiedMirror({cwd:f.cwd,ref:changed,version:VERSION}),/authority|predecessor receipt/i);
});
for(const topicFirst of [false,true])test(`unchanged conventional merge preserves authority in both parent orders (${topicFirst})`,t=>{
 const f=fixture(t),s=selection(),prior='{"fixture":true}\n';
 s.source.previousReceiptSha256=createHash('sha256').update(prior).digest('hex');
 const main=f.git('branch','--show-current');
 f.git('checkout','-qb','topic');f.pair(s);f.write('release/receipts/4.36.7.json',prior);
 const introduced=f.commit();
 f.git('checkout','-q',main);f.write('unrelated','main');f.commit();
 if(topicFirst)f.git('checkout','-q','topic');
 f.git('merge','--no-ff','-qm','merge',topicFirst?main:'topic');
 const head=f.git('rev-parse','HEAD');
 assert.equal(validateSelectionDelta({cwd:f.cwd,base:f.base,head}).length,1);
 assert.deepEqual(readQualifiedMirror({cwd:f.cwd,ref:head,version:VERSION}),
  {version:VERSION,candidateSha256:s.source.candidateSha256});
 const request={mode:'verify',version:VERSION,platformCommit:introduced,selection:s,
  referencePolicy:{schemaVersion:2,selection:s},
  selectionSha256:createHash('sha256').update(fs.readFileSync(path.join(f.cwd,FILE))).digest('hex')};
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head,approved:introduced,request}),true);
});
test('PR delta accepts integration of an existing unchanged authority',t=>{
 const f=fixture(t),main=f.git('branch','--show-current');
 f.git('checkout','-qb','topic');f.write('topic','topic');f.commit();
 f.git('checkout','-q',main);f.pair();const base=f.commit();
 f.git('merge','--no-ff','-qm','merge','topic');
 assert.deepEqual(validateSelectionDelta({cwd:f.cwd,base,head:f.git('rev-parse','HEAD')}),[]);
});
test('rejects a changed and restored predecessor receipt integrated by merge',t=>{
 const f=fixture(t),s=selection(),prior='{"fixture":true}\n',file='release/receipts/4.36.7.json';
 s.source.previousReceiptSha256=createHash('sha256').update(prior).digest('hex');
 const main=f.git('branch','--show-current');
 f.git('checkout','-qb','topic');f.pair(s);f.write(file,prior);f.commit();
 f.write(file,prior+' ');f.commit();f.write(file,prior);f.commit();
 f.git('checkout','-q',main);f.write('main','main');f.commit();
 f.git('merge','--no-ff','-qm','merge','topic');
 assert.throws(()=>readQualifiedMirror({cwd:f.cwd,ref:f.git('rev-parse','HEAD'),version:VERSION}),/authority/i);
});
test('refuses incomplete shallow authority history',t=>{
 const f=fixture(t);f.pair();f.commit();
 f.write('other','advance');f.commit();
 const shallow=path.join(f.cwd,'shallow');
 execFileSync('git',['clone','-q','--depth=1','file://'+f.cwd,shallow],{stdio:['ignore','pipe','pipe']});
 const head=execFileSync('git',['rev-parse','HEAD'],{cwd:shallow}).toString().trim();
 assert.throws(()=>readQualifiedMirror({cwd:shallow,ref:head,version:VERSION}),/Complete authority history required/);
});
for(const file of [FILE,POLICY,'release/receipts/4.36.7.json']){
 for(const operation of ['edit','delete','mode'])test(`rejects ${operation} and restoration of ${file} in history`,t=>{
  const f=fixture(t),s=selection(),prior='{"fixture":true}\n';
  s.source.previousReceiptSha256=createHash('sha256').update(prior).digest('hex');
  f.pair(s);f.write('release/receipts/4.36.7.json',prior);const base=f.commit();
  const original=fs.readFileSync(path.join(f.cwd,file),'utf8');
  if(operation==='delete')fs.unlinkSync(path.join(f.cwd,file));
  else if(operation==='mode')fs.chmodSync(path.join(f.cwd,file),0o755);
  else f.write(file,original+' ');
  f.commit();f.write(file,original);fs.chmodSync(path.join(f.cwd,file),0o644);
  const head=f.commit();
  assert.throws(()=>readQualifiedMirror({cwd:f.cwd,ref:head,version:VERSION}),/authority|introducing/i);
  if(file!== 'release/receipts/4.36.7.json')
   assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base,head}),/authority|introducing/i);
 });
}
for(const operation of ['edit','delete'])test(`rejects merge-only ${operation} and restoration of existing authority`,t=>{
 const f=fixture(t);f.pair();const base=f.commit(),main=f.git('branch','--show-current');
 const original=fs.readFileSync(path.join(f.cwd,FILE),'utf8');
 f.git('checkout','-qb','topic');f.write('topic','topic');f.commit();
 f.git('checkout','-q',main);f.write('main','main');f.commit();
 f.git('merge','--no-ff','--no-commit','topic');
 if(operation==='delete')fs.unlinkSync(path.join(f.cwd,FILE));else f.write(FILE,original+' ');
 f.commit();f.write(FILE,original);const head=f.commit();
 assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base,head}),/authority|introducing/i);
});
test('rejects authority introduced and removed entirely in a PR',t=>{
 const f=fixture(t);f.pair();f.commit();
 fs.unlinkSync(path.join(f.cwd,FILE));fs.unlinkSync(path.join(f.cwd,POLICY));
 assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base:f.base,head:f.commit()}),/authority/i);
});
test('rejects merge-only and independent authority introductions',t=>{
 for(const independent of [false,true]){
  const f=fixture(t),main=f.git('branch','--show-current');
  f.git('checkout','-qb','topic');if(independent)f.pair();f.write('topic','topic');f.commit();
  f.git('checkout','-q',main);if(independent)f.pair();f.write('main','main');f.commit();
  f.git('merge','--no-ff','--no-commit','topic');
  if(!independent)f.pair();
  const head=f.commit();
  assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base:f.base,head}),/authority|introducing/i);
 }
});
test('rejects a conflicting merge resolved to the original authority',t=>{
 const f=fixture(t);f.pair();const base=f.commit(),main=f.git('branch','--show-current');
 const original=fs.readFileSync(path.join(f.cwd,FILE),'utf8');
 f.git('checkout','-qb','topic');f.write(FILE,original+' ');f.commit();
 f.git('checkout','-q',main);f.write(FILE,original+'\n');f.commit();
 const merge=spawnSync('git',['merge','--no-ff','--no-commit','topic'],{cwd:f.cwd,encoding:'utf8'});
 assert.notEqual(merge.status,0);
 f.write(FILE,original);const head=f.commit();
 assert.throws(()=>validateSelectionDelta({cwd:f.cwd,base,head}),/authority|introducing/i);
});
test('standard dispatch selection binds only public package bytes and predecessor receipt',t=>{
 const f=fixture(t),s=standardSelection(),prior='{"fixture":true}\n';
 s.previousReceiptSha256=createHash('sha256').update(prior).digest('hex');
 f.write(FILE,s);f.write('package.json',{version:VERSION});
 f.write('release/receipts/4.36.7.json',prior);
 const head=f.commit();
 assert.equal(f.run(head).status,0);
 assert.deepEqual(readQualifiedMirror({cwd:f.cwd,ref:head,version:VERSION}),
  {version:VERSION,candidateSha256:s.candidateSha256});
 for(const mutate of [
  x=>x.workflowRunId=123,
  x=>x.issueNumber=456,
  x=>x.sourceCommit=sha,
  x=>x.previousReceiptSha256='0'.repeat(64)
 ]){
  const invalid=standardSelection();mutate(invalid);f.write(FILE,invalid);
  assert.notEqual(f.run(f.commit()).status,0);
 }
});
test('historical verification request resolves v2 policy but issue publication is refused',t=>{
 const f=fixture(t);f.pair();f.write('package.json',{version:VERSION});const head=f.commit();
 const scratch=fs.mkdtempSync(path.join(tmpdir(),'pf-request-'));t.after(()=>fs.rmSync(scratch,{recursive:true,force:true}));
 const requestCli=fileURLToPath(new URL('../scripts/native-successor-publication.mjs',import.meta.url));
 const bytes=fs.readFileSync(path.join(f.cwd,FILE));
 const body={version:VERSION,platformCommit:head,selectionSha256:createHash('sha256').update(bytes).digest('hex'),
  publicationRunId:456,publicationRunAttempt:1,provenanceUrl:'https://search.sigstore.dev/?logIndex=789'};
 const owner={id:12054121,login:'owner'};
 const event={action:'opened',repository:{id:1420848802,owner},sender:owner,issue:{id:100,number:101,
  state:'open',user:owner,title:'[project-forge-native-successor-publish-verify] '+VERSION,body:JSON.stringify(body)}};
 const eventPath=path.join(scratch,'event.json'),output=path.join(scratch,'output');
 const env={...process.env,RUNNER_TEMP:scratch,GITHUB_EVENT_PATH:eventPath,GITHUB_OUTPUT:output,
  GITHUB_SHA:head,GITHUB_RUN_ID:'123',GITHUB_RUN_ATTEMPT:'1',REPOSITORY_OWNER:'owner'};
 const invoke=e=>{fs.writeFileSync(eventPath,JSON.stringify(e));return spawnSync(process.execPath,[requestCli,'request'],
  {cwd:f.cwd,env,encoding:'utf8'});};
 const resolved=invoke(event);
 assert.equal(resolved.status,0,resolved.stderr);
 assert.equal(spawnSync(process.execPath,[cli,'publication'],{cwd:f.cwd,env,encoding:'utf8'}).status,0);
 const r=JSON.parse(fs.readFileSync(path.join(scratch,'pf-successor-publish-request.json'),'utf8'));
 assert.deepEqual(r.referencePolicy,{schemaVersion:2,selection:selection()});
 assert.equal(r.mode,'verify');
 fs.unlinkSync(path.join(scratch,'pf-successor-publish-request.json'));
 const publish=structuredClone(event);
 publish.issue.title='[project-forge-native-successor-publish] '+VERSION;
 publish.issue.body=JSON.stringify({version:VERSION,platformCommit:head,
  selectionSha256:createHash('sha256').update(bytes).digest('hex')});
 assert.notEqual(invoke(publish).status,0);
 const spoof=structuredClone(event);spoof.sender.id=99;assert.notEqual(invoke(spoof).status,0);
 const wrong=structuredClone(event);wrong.issue.body=JSON.stringify({...body,selectionSha256:'0'.repeat(64)});
 assert.notEqual(invoke(wrong).status,0);
 fs.unlinkSync(path.join(f.cwd,POLICY));assert.notEqual(invoke(event).status,0);
});
test('actual workflows enforce authority before consumption and preflight',()=>{
 const workflow=fs.readFileSync(new URL('../.github/workflows/npm-publish.yml',import.meta.url),'utf8');
 const pre=workflow.slice(workflow.indexOf('\n  native-successor-preflight:'),workflow.indexOf('\n  native-successor-verify:'));
 const publish=workflow.slice(workflow.indexOf('\n  native-dispatch-publish:'),workflow.indexOf('\n  native-dispatch-verify:'));
 assert.doesNotMatch(workflow,/native-successor-claim:|native-successor-publish:/);
 assert.match(pre,/publish-verify/);
 assert.doesNotMatch(pre,/native-successor-publish\] |mode == 'publish'/);
 assert.match(publish,/id-token: write/);
 assert.match(workflow,/native-dispatch-preflight[\s\S]*github\.actor == github\.repository_owner[\s\S]*refs\/heads\/main/);
 assert.match(workflow,/native-dispatch-preflight[\s\S]*check-qualified-native-mirror\.mjs/);
});
test('exact admitted historical selection remains verification-only',t=>{
 const f=fixture(t),version='4.36.7',file='release/native-selections/'+version+'.json';
 const bytes=fs.readFileSync(new URL('../'+file,import.meta.url));
 f.write(file,bytes.toString('utf8'));const head=f.commit();
 const request={mode:'verify',version,platformCommit:head,selection:JSON.parse(bytes),selectionSha256:createHash('sha256').update(bytes).digest('hex')};
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request}),true);
 assert.throws(()=>verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request:{...request,mode:'publish'}}));
 assert.notEqual(f.run(head).status,0);
});
