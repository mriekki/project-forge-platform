import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {execFileSync,spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import {validateSelectionDelta,verifyPublicationAuthority} from '../scripts/validate-native-selection-pr.mjs';

const cli=fileURLToPath(new URL('../scripts/validate-native-selection-pr.mjs',import.meta.url));
const VERSION='4.36.8',FILE='release/native-selections/'+VERSION+'.json',POLICY='release/native-policies/'+VERSION+'.json';
const digest='c'.repeat(64),sha='a'.repeat(40);
const selection=()=>({schemaVersion:2,kind:'project-forge-reviewed-native-successor-selection',
 source:{schemaVersion:2,sourceCommit:sha,workflowRunId:10,runAttempt:1,previousVersion:'4.36.7',
 previousReceiptSha256:digest,version:VERSION,manifestSha256:digest,candidateSha256:digest,runnableEvidenceSha256:digest},
 preview:{platformCommit:sha,workflowId:40,runId:41,runAttempt:1,previewEvidenceSha256:digest},authorization:{issueNumber:42,issueId:43}});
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
test('actual exact Git premerge CLI and publication gate accept matching v2 pair',t=>{
 const f=fixture(t);f.pair();const head=f.commit();
 assert.equal(f.run(head).status,0);
 assert.equal(validateSelectionDelta({...f,head}).length,1);
 const bytes=fs.readFileSync(path.join(f.cwd,FILE));
 const request={mode:'publish',version:VERSION,platformCommit:head,selection:selection(),
 referencePolicy:{schemaVersion:2,selection:selection()},selectionSha256:createHash('sha256').update(bytes).digest('hex')};
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request}),true);
 const scratch=path.join(f.cwd,'scratch');fs.mkdirSync(scratch);
 fs.writeFileSync(path.join(scratch,'pf-successor-publish-request.json'),JSON.stringify(request));
 const run=()=>spawnSync(process.execPath,[cli,'publication'],{cwd:f.cwd,env:{...process.env,RUNNER_TEMP:scratch,GITHUB_SHA:head},encoding:'utf8'});
 assert.equal(run().status,0);
 fs.writeFileSync(path.join(scratch,'pf-successor-publish-request.json'),JSON.stringify({...request,referencePolicy:undefined}));
 assert.notEqual(run().status,0);
 fs.rmSync(scratch,{recursive:true});f.write('other.txt','advance');const newer=f.commit();
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head:newer,approved:head,request:{...request,mode:'verify'}}),true);
 assert.throws(()=>verifyPublicationAuthority({cwd:f.cwd,head:newer,approved:head,request}));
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
test('exact admitted historical selection remains verification-only',t=>{
 const f=fixture(t),version='4.36.7',file='release/native-selections/'+version+'.json';
 const bytes=fs.readFileSync(new URL('../'+file,import.meta.url));
 f.write(file,bytes.toString('utf8'));const head=f.commit();
 const request={mode:'verify',version,platformCommit:head,selection:JSON.parse(bytes),selectionSha256:createHash('sha256').update(bytes).digest('hex')};
 assert.equal(verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request}),true);
 assert.throws(()=>verifyPublicationAuthority({cwd:f.cwd,head,approved:head,request:{...request,mode:'publish'}}));
 assert.notEqual(f.run(head).status,0);
});
