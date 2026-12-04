import test from 'node:test';
import fs from 'node:fs';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {verifySuccessorRunEvidence,extractSuccessorProof,verifyReviewedHarness,RUNNABLE_CODE_PATHS,RUNNABLE_REQUIRED_STEPS} from '../scripts/native-successor-run-evidence.mjs';
import {reviewedPublicationRoute,resolveSuccessorPublication,verifyAdmissionWitness,RUNNABLE_PREVIEW_CODE_PATHS,RUNNABLE_PREVIEW_STEPS} from '../scripts/native-successor-publication.mjs';
import {claimAuthorization,validateUnusedAuthorization} from '../scripts/native-successor-authorization.mjs';
import assert from 'node:assert/strict';
import {referenceDigest,bindingDigest,reviewProjection,expectedReferenceProof,resolveRunnablePreview,
  validateReviewedPublicationSelection,runnableAuthorizationProjection,referenceProofFields,reviewedHarnessFields,verifyPrivateProjection,previewEvidenceDigest,
  verifyGrantQualificationBinding,deriveObservedGrantRequest,verifyObservedGrantQualification,
  verifyGrantClaimBoundary} from '../scripts/runnable-reference-trust.mjs';

const sha='a'.repeat(40),tree='b'.repeat(40),digest='c'.repeat(64);
const canonical=x=>Array.isArray(x)?'['+x.map(canonical).join(',')+']':
 x&&typeof x==='object'?'{'+Object.keys(x).sort().map(k=>JSON.stringify(k)+':'+canonical(x[k])).join(',')+'}':
 JSON.stringify(x);
const hash=x=>createHash('sha256').update(x).digest('hex');
function fixture(){
 const binding={bindingSchemaVersion:3,originalRepositoryId:11,originalOwnerId:12,reviewId:13,originalCommit:sha,originalTree:tree,
   reviewedHead:sha,reviewedTree:tree,acceptanceEvidenceSha256:digest,inventorySha256:digest,
   envelopeSha256:digest,projectionCommit:sha,projectionPath:'qualification-inputs/runnable-bootstrap/tree',
   reviewEvidence:{schemaVersion:1,kind:'github-issue-comment-owner-attestation',repositoryId:21,
    issueId:22,issueNumber:23,commentId:24,authorId:12,commentBodySha256:digest,disposition:'READY',
    reviewedHead:sha,reviewedTree:tree,priorReviewId:13,priorReviewState:'COMMENTED',priorReviewHead:'0'.repeat(40)}};
 const review={schemaVersion:2,binding,request:{schemaVersion:2,exactSourceSha:sha,previousVersion:'4.36.7',
   previousReceiptSha256:digest,previousPlatformCommit:sha,targetVersion:'4.36.8',bindingSha256:bindingDigest(binding)},
   sourceRepositoryId:21,sourceOwnerId:12,issueId:22,issueNumber:23,sourceTree:tree,workflowRunId:24,runAttempt:1,
   manifestSha256:digest,candidateSha256:digest,predecessorBootstrapRevision:sha};
 const {selection,proof}=reviewProjection(review);
 return {review,selection,proof};
}
test('restricted canonical digest matches fixed cross-language vector',()=>{
 assert.equal(referenceDigest('request',{z:'a',a:[1,true]}),
   'eeadebc456d5c032aced529dfb6d706dcdb10f23a8ee770bca15c15d1746b8d1');
});
test('grant qualification binding requires independently observed facts and complete proof bytes',()=>{
 const {review,proof:reference}=fixture();
 const proof={schemaVersion:1,kind:'project-forge-offline-native-successor-proof',sourceCommit:sha,
  previousVersion:'4.36.7',previousReceiptSha256:digest,version:'4.36.8',manifestSha256:digest,
  candidateSha256:digest,changedComponents:[],components:{},reproducibleArchive:true,
  disposableAllComponents:true,disposableGeneratedConsumers:true,previousAcceptanceAuthenticatedHere:false,
  releaseAuthorized:false,published:false,productionAuthorized:false,sourceOwnershipTransferred:false,
  installedLocalHttpsVolumeProof:'not-required',runnableReference:reference};
 const bound={schemaVersion:3,grantSha256:digest,requestSha256:referenceDigest('request',review.request),
  bindingSha256:review.request.bindingSha256,sourceTree:tree,workflowRunId:24,runAttempt:1,
  manifestSha256:digest,candidateSha256:digest,proofSha256:hash(canonical(proof)),
  predecessorBootstrapRevision:sha};
 const envelope={proof,bound,boundSha256:hash('project-forge-grant-qualification-v3\n'+canonical(bound))};
 assert.equal(envelope.boundSha256,'9db0b9782e2c52167922225cdb3e8e4df1dfcdf4c2462f0590dc2a43d3dac40d');
 const input={envelope,grantSha256:digest,request:review.request,binding:review.binding,sourceTree:tree,
  runId:24,runAttempt:1,manifestSha256:digest,candidateSha256:digest,predecessorRevision:sha};
 assert.equal(verifyGrantQualificationBinding(input).releaseAuthorized,false);
 for(const mutate of [
  x=>x.grantSha256='f'.repeat(64),x=>x.sourceTree='f'.repeat(40),x=>x.runAttempt=2,
  x=>x.envelope.proof.components.changed=true,x=>x.envelope.proof.published=true,
  x=>x.envelope.proof.schemaVersion=true,x=>x.envelope.proof.changedComponents={},
  x=>x.envelope.bound.proofSha256='f'.repeat(64),x=>x.envelope.boundSha256='f'.repeat(64),
  x=>x.request.bindingSha256='f'.repeat(64),x=>x.envelope.extra=true
 ]){const changed=structuredClone(input);mutate(changed);assert.throws(()=>verifyGrantQualificationBinding(changed));}
});
test('authenticated grant facts derive the exact request and reject stale or altered authority',()=>{
 const {review,proof:reference}=fixture();
 const plan={schemaVersion:1,version:'4.36.8',sourceCommit:sha,sourceTree:tree,platformBase:sha,
  previousVersion:'4.36.7',previousPlatformCommit:sha,previousReceiptSha256:digest,
  manifestSha256:digest,candidateSha256:digest,scope:'npm-only',expiresAt:'2026-01-03T00:00:00Z'};
 const issueBody=JSON.stringify(plan);
 const identity={repositoryId:21,ownerId:12,issueId:22,nodeId:'fixture',issueNumber:23,
  createdAt:'2026-01-01T12:00:00Z',title:'[project-forge-platform-release] 4.36.8',bodySha256:hash(issueBody)};
 const observed={...identity,grantSha256:hash('project-forge-owner-release-grant-v1\n'+canonical(identity)),
  scope:plan.scope,expiresAt:plan.expiresAt};
 const input={issueBody,observed,binding:review.binding,repositoryId:21,ownerId:12,
  sourceCommit:sha,sourceTree:tree,now:'2026-01-02T00:00:00Z'};
 const result=deriveObservedGrantRequest(input);
 assert.deepEqual(result.request,review.request);
 assert.equal(result.sourceEvidenceAuthenticatedHere,false);
 const proof={schemaVersion:1,kind:'project-forge-offline-native-successor-proof',sourceCommit:sha,
  previousVersion:plan.previousVersion,previousReceiptSha256:digest,version:plan.version,manifestSha256:digest,
  candidateSha256:digest,changedComponents:[],components:{},reproducibleArchive:true,
  disposableAllComponents:true,disposableGeneratedConsumers:true,previousAcceptanceAuthenticatedHere:false,
  releaseAuthorized:false,published:false,productionAuthorized:false,sourceOwnershipTransferred:false,
  installedLocalHttpsVolumeProof:'not-required',runnableReference:reference};
 const bound={schemaVersion:3,grantSha256:result.grantSha256,requestSha256:referenceDigest('request',result.request),
  bindingSha256:result.request.bindingSha256,sourceTree:tree,workflowRunId:24,runAttempt:1,
  manifestSha256:digest,candidateSha256:digest,proofSha256:hash(canonical(proof)),
  predecessorBootstrapRevision:sha};
 const envelope={proof,bound,boundSha256:hash('project-forge-grant-qualification-v3\n'+canonical(bound))};
 const qualification={...input,envelope,runId:24,runAttempt:1,predecessorRevision:sha};
 assert.equal(verifyObservedGrantQualification(qualification).releaseAuthorized,false);
 assert.throws(()=>verifyObservedGrantQualification({...qualification,runAttempt:2}));
 const preflight={schemaVersion:3,grantSha256:result.grantSha256,qualificationBindingSha256:envelope.boundSha256,
  platformCommit:sha,candidateSha256:digest,manifestSha256:digest,previousVersion:plan.previousVersion,
  previousReceiptSha256:digest,version:plan.version,scope:plan.scope};
 const boundary={observation:input,envelope,runId:24,runAttempt:1,predecessorRevision:sha,
  preflight,platformCommit:sha,registry:{targetStatus:404,latestVersion:plan.previousVersion},publishAttempt:1};
 assert.equal(verifyGrantClaimBoundary(boundary).claimConsumed,false);
 for(const mutate of [
  x=>x.publishAttempt=2,x=>x.platformCommit='f'.repeat(40),x=>x.registry.targetStatus=200,
  x=>x.registry.targetStatus=0,x=>x.registry.latestVersion='4.36.6',x=>x.preflight.scope='npm-and-stable',
  x=>x.preflight.qualificationBindingSha256='f'.repeat(64),x=>x.observation.now='2026-01-03T00:00:00Z'
 ]){const changed=structuredClone(boundary);mutate(changed);assert.throws(()=>verifyGrantClaimBoundary(changed));}
 for(const mutate of [
  x=>x.issueBody+=' ',x=>x.observed.bodySha256='f'.repeat(64),
  x=>x.observed.grantSha256='f'.repeat(64),x=>x.observed.ownerId=99,
  x=>x.observed.title+='changed',x=>x.repositoryId=99,x=>x.sourceTree='f'.repeat(40),
  x=>x.now='2026-01-03T00:00:00Z',x=>x.binding.reviewEvidence.authorId=99,
  x=>x.issueBody=x.issueBody.replace('"scope":"npm-only"','"scope":"npm-and-stable"')
 ]){const changed=structuredClone(input);mutate(changed);assert.throws(()=>deriveObservedGrantRequest(changed));}
});
test('v3 typed owner-comment binding shares its digest and rejects legacy or malformed evidence',()=>{
 const binding={bindingSchemaVersion:3,originalRepositoryId:11,originalOwnerId:12,reviewId:13,
  originalCommit:'a'.repeat(40),originalTree:'b'.repeat(40),reviewedHead:'c'.repeat(40),reviewedTree:'b'.repeat(40),
  acceptanceEvidenceSha256:'d'.repeat(64),inventorySha256:'e'.repeat(64),envelopeSha256:'f'.repeat(64),
  projectionCommit:'1'.repeat(40),projectionPath:'qualification-inputs/runnable-bootstrap/tree',
  reviewEvidence:{schemaVersion:1,kind:'github-issue-comment-owner-attestation',repositoryId:21,
   issueId:22,issueNumber:23,commentId:24,authorId:12,commentBodySha256:'9'.repeat(64),disposition:'READY',
   reviewedHead:'c'.repeat(40),reviewedTree:'b'.repeat(40),priorReviewId:13,priorReviewState:'COMMENTED',
   priorReviewHead:'0'.repeat(40)}};
 assert.equal(bindingDigest(binding),'2fa9b19c6565f25681b41967e7b0ceac868036ee5255fef7378404e15a0bea93');
 for(const mutate of [
  x=>delete x.bindingSchemaVersion,
  x=>x.bindingSchemaVersion=2,
  x=>delete x.reviewEvidence,
  x=>x.reviewEvidence.kind='github-pull-request-review',
  x=>x.reviewEvidence.schemaVersion=true,
  x=>x.reviewEvidence.commentId=true,
  x=>x.reviewEvidence.commentId=13,
  x=>x.reviewEvidence.commentBodySha256='bad',
  x=>x.reviewEvidence.disposition='CHANGES_REQUIRED',
  x=>x.reviewEvidence.reviewedHead='0'.repeat(40),
  x=>x.reviewEvidence.reviewedTree='0'.repeat(40),
  x=>x.reviewEvidence.priorReviewId=99,
  x=>x.reviewEvidence.priorReviewState='APPROVED',
  x=>x.reviewEvidence.priorReviewHead='c'.repeat(40),
  x=>x.reviewEvidence.extra=true
 ]){const changed=structuredClone(binding);mutate(changed);assert.throws(()=>bindingDigest(changed));}
});
test('exact private review yields digest-only public projection and expected nonauthorizing proof',()=>{
 const {review,selection,proof}=fixture();
 assert.deepEqual(expectedReferenceProof(selection,review),{runnableReference:proof});
 assert.equal(proof.referenceAccepted,false);
 assert.equal(proof.nativeWorkstationAccepted,false);
 assert.equal(proof.realGoogleAccepted,false);
 assert.equal(proof.profiles.length,3);
 assert.doesNotMatch(JSON.stringify(selection),/originalRepositoryId|projectionPath|originalCommit|inventorySha256|acceptanceEvidenceSha256/);
 for(const patch of [{schemaVersion:1},{runAttempt:2},{workflowRunId:25},{runnableEvidenceSha256:'e'.repeat(64)},{originalRepositoryId:11}]){
  assert.throws(()=>expectedReferenceProof({...selection,...patch},review));
 }
 const changed=structuredClone(review);changed.binding.originalTree='d'.repeat(40);
 assert.throws(()=>expectedReferenceProof(selection,changed));
 for(const field of ['repositoryId','authorId']){
  const changedReview=structuredClone(review);
  changedReview.binding.reviewEvidence[field]=99;
  assert.throws(()=>reviewProjection(changedReview));
 }
});
test('owner preview and publication routing are selected by protected policy, not request',()=>{
 const {review,selection}=fixture();
 const policy={schemaVersion:2,platformRepositoryId:31,platformOwnerId:12,selection};
 const event={action:'opened',repository:{id:31,owner:{id:12}},sender:{id:12},
 issue:{id:33,number:34,user:{id:12},state:'open',title:'[project-forge-native-successor-preview]',body:JSON.stringify(selection)}};
 assert.deepEqual(resolveRunnablePreview(event,policy,review),selection);
 const old=structuredClone(event);old.issue.body=JSON.stringify({...selection,schemaVersion:1});
 assert.throws(()=>resolveRunnablePreview(old,policy,review));
 const duplicate=structuredClone(event);duplicate.issue.body='{"schemaVersion":2,'+event.issue.body.slice(1);
 assert.throws(()=>resolveRunnablePreview(duplicate,policy,review));
 const spoof=structuredClone(event);spoof.sender.id=99;
 assert.throws(()=>resolveRunnablePreview(spoof,policy,review));
 const publication={schemaVersion:2,kind:'project-forge-reviewed-native-successor-selection',source:selection,
 preview:{platformCommit:sha,workflowId:40,runId:41,runAttempt:1,previewEvidenceSha256:digest},authorization:{issueNumber:42,issueId:43}};
 const frozen={schemaVersion:2,selection:publication};
 assert.deepEqual(validateReviewedPublicationSelection(publication,frozen),publication);
 assert.equal(runnableAuthorizationProjection(publication,frozen).runnableEvidenceSha256,selection.runnableEvidenceSha256);
 assert.equal(runnableAuthorizationProjection(publication,frozen).previewPlatformCommit,sha);
 assert.throws(()=>validateReviewedPublicationSelection({...publication,schemaVersion:1},frozen));
 const changed=structuredClone(publication);changed.preview.runAttempt=2;
 assert.throws(()=>runnableAuthorizationProjection(changed,frozen));
});

test('runnable proof projection cannot silently fall back and harness binds run',()=>{
 const {review,selection,proof}=fixture();
 assert.deepEqual(referenceProofFields(selection,review),{schemaVersion:2,runnableReference:proof,
   runnableEvidenceSha256:selection.runnableEvidenceSha256});
 assert.throws(()=>referenceProofFields(selection,undefined));
 assert.deepEqual(referenceProofFields({version:'4.36.7'},undefined),{schemaVersion:1});
 assert.throws(()=>referenceProofFields({version:'4.36.8'},review));
 const bound=reviewedHarnessFields(review);
 assert.equal(bound.issueId,review.issueId);
 assert.equal(bound.workflowRunId,review.workflowRunId);
 assert.equal(bound.runnableEvidenceSha256,selection.runnableEvidenceSha256);
 assert.notEqual(reviewedHarnessFields({...review,runAttempt:2}).runnableEvidenceSha256,bound.runnableEvidenceSha256);
});

test('live fresh publication route requires exact reviewed v2 policy; legacy only immutable recovery',()=>{
 const {selection:source}=fixture();
 const selection={schemaVersion:2,kind:'project-forge-reviewed-native-successor-selection',source,
  preview:{platformCommit:sha,workflowId:40,runId:41,runAttempt:1,previewEvidenceSha256:digest},
  authorization:{issueNumber:42,issueId:43}};
 const frozen={schemaVersion:2,selection},selectionBytes=Buffer.from(JSON.stringify(selection));
 const event={issue:{title:'[project-forge-native-successor-publish] '+source.version}};
 assert.throws(()=>reviewedPublicationRoute({event,version:source.version,selectionBytes}));
 assert.deepEqual(reviewedPublicationRoute({event,version:source.version,selectionBytes,policyBytes:Buffer.from(JSON.stringify(frozen))}),frozen);
 const historic=fs.readFileSync(new URL('../release/native-selections/4.36.7.json',import.meta.url));
 assert.throws(()=>reviewedPublicationRoute({event:{issue:{title:'[project-forge-native-successor-publish] 4.36.7'}},version:'4.36.7',selectionBytes:historic}));
 assert.equal(reviewedPublicationRoute({event:{issue:{title:'[project-forge-native-successor-publish-verify] 4.36.7'}},
  version:'4.36.7',selectionBytes:historic}),undefined);
 assert.throws(()=>reviewedPublicationRoute({event:{issue:{title:'[project-forge-native-successor-publish-verify] 4.36.7'}},
  version:'4.36.7',selectionBytes:Buffer.concat([historic,Buffer.from(' ')])}));
 const issue={number:42,id:43,user:{id:12054121},state:'open',title:'[project-forge-native-successor-authorize] '+source.version,
  body:JSON.stringify(runnableAuthorizationProjection(selection,frozen)),comments:0};
 const auth={selection,issue,comments:[],requestIssue:44,runAttempt:1,referencePolicy:frozen};
 assert.equal(validateUnusedAuthorization(auth),true);
 assert.throws(()=>validateUnusedAuthorization({...auth,referencePolicy:undefined}));
 assert.throws(()=>validateUnusedAuthorization({...auth,issue:{...issue,body:JSON.stringify({...JSON.parse(issue.body),runnableEvidenceSha256:'e'.repeat(64)})}}));
 assert.ok(RUNNABLE_PREVIEW_CODE_PATHS.includes('scripts/runnable-reference-trust.mjs'));
 assert.ok(RUNNABLE_PREVIEW_STEPS.includes('Verify independent runnable reference transport binding'));
});

test('independent public reader checks raw private Git bytes and modes without executing them',()=>{
 const dir=fs.mkdtempSync(path.join(tmpdir(),'pf-ref-trust-'));
 try{
  const origin=path.join(dir,'origin'),source=path.join(dir,'source');
  const git=(root,...args)=>execFileSync('git',['-C',root,...args],{stdio:['ignore','pipe','pipe']});
  for(const root of [origin,source]){
   fs.mkdirSync(root);
   git(root,'init','-q');git(root,'config','user.name','Fixture');git(root,'config','user.email','fixture@example.invalid');
   git(root,'config','core.autocrlf','false');
  }
  fs.mkdirSync(path.join(origin,'dir'));
  fs.writeFileSync(path.join(origin,'dir/data.bin'),Buffer.from([0,255,13,10]));
  fs.writeFileSync(path.join(origin,'script.sh'),'#!/bin/sh\r\nexit 0\r\n',{mode:0o755});
  git(origin,'add','.');git(origin,'commit','-qm','fixture');
  const originalCommit=git(origin,'rev-parse','HEAD').toString().trim();
  const originalTree=git(origin,'rev-parse','HEAD^{tree}').toString().trim();
  const envelope=git(origin,'cat-file','commit',originalCommit);
  const projectionPath='qualification-inputs/runnable-bootstrap/tree';
  const project=path.join(source,projectionPath);
  fs.mkdirSync(path.join(project,'dir'),{recursive:true});
  fs.copyFileSync(path.join(origin,'dir/data.bin'),path.join(project,'dir/data.bin'));
  fs.copyFileSync(path.join(origin,'script.sh'),path.join(project,'script.sh'));
  fs.chmodSync(path.join(project,'script.sh'),0o755);
  fs.writeFileSync(path.join(source,'qualification-inputs/runnable-bootstrap/commit-envelope'),envelope);
  git(source,'add','.');git(source,'commit','-qm','projection');
  const sourceSha=git(source,'rev-parse','HEAD').toString().trim();
  const hash=x=>createHash('sha256').update(x).digest('hex');
  const inventory=['dir','dir/data.bin','script.sh'].map(name=>{
   const type=name==='dir'?'tree':'blob',mode=name==='dir'?'040000':name==='script.sh'?'100755':'100644';
   const oid=git(origin,'rev-parse','HEAD:'+name).toString().trim();
   return {path:name,type,mode,oid,sha256:hash(git(origin,'cat-file',type,oid))};
  });
  const binding={bindingSchemaVersion:3,originalRepositoryId:11,originalOwnerId:12,reviewId:13,originalCommit,originalTree,
    reviewedHead:originalCommit,reviewedTree:originalTree,acceptanceEvidenceSha256:digest,
    inventorySha256:referenceDigest('inventory',inventory),envelopeSha256:hash(envelope),
    projectionCommit:sourceSha,projectionPath,
    reviewEvidence:{schemaVersion:1,kind:'github-issue-comment-owner-attestation',repositoryId:21,
      issueId:22,issueNumber:23,commentId:24,authorId:12,commentBodySha256:digest,disposition:'READY',
      reviewedHead:originalCommit,reviewedTree:originalTree,priorReviewId:13,priorReviewState:'COMMENTED',
      priorReviewHead:'0'.repeat(40)}};
  assert.equal(verifyPrivateProjection(source,binding,sourceSha),true);
  for(const patch of [{inventorySha256:'e'.repeat(64)},{envelopeSha256:'e'.repeat(64)},
    {originalCommit:sha},{originalTree:sha,reviewedTree:sha}]){
    assert.throws(()=>verifyPrivateProjection(source,{...binding,...patch},sourceSha));
  }
  fs.writeFileSync(path.join(source,'untracked'),'refuse');
  assert.throws(()=>verifyPrivateProjection(source,binding,sourceSha));
 }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('v2 source run evidence requires new exact code inventory and transport step',()=>{
 const {review,selection}=fixture(),name='Native Exact-Main Successor Qualification (NO PUBLISH)';
 const policy={repository:'example/source',repositoryId:21,workflowId:2,
   codePins:Object.fromEntries(RUNNABLE_CODE_PATHS.map(p=>[p,tree]))};
 const selected={sourceCommit:sha,workflowRunId:24,runAttempt:1};
 const repo={full_name:policy.repository,id:21,private:true,archived:false,default_branch:'main',owner:{id:12}};
 const run={id:24,run_attempt:1,workflow_id:2,path:RUNNABLE_CODE_PATHS[0],name,head_sha:sha,
  head_branch:'main',event:'issues',status:'completed',conclusion:'success',repository:{id:21},
  head_repository:{id:21},actor:{id:12},triggering_actor:{id:12},pull_requests:[]};
 const job={id:5,name:'source-successor-qualification',workflow_name:name,run_id:24,run_attempt:1,
  head_sha:sha,head_branch:'main',status:'completed',conclusion:'success',
  steps:RUNNABLE_REQUIRED_STEPS.map((name,i)=>({name,number:i+1,status:'completed',conclusion:'success'}))};
 const x={policy,selected,repo,run,jobs:{total_count:1,jobs:[job]},
  mainRef:{ref:'refs/heads/main',object:{type:'commit',sha}},
  code:Object.fromEntries(RUNNABLE_CODE_PATHS.map(path=>[path,{path,type:'file',sha:tree}])),referenceReview:review};
 assert.equal(verifySuccessorRunEvidence(x).releaseAuthorized,false);
 for(const mutate of [y=>delete y.code['tools/release/runnable_reference_trust.py'],
  y=>delete y.policy.codePins['tools/npm/check_distribution_privacy.py'],
  y=>y.jobs.jobs[0].steps.find(s=>s.name==='Verify independent runnable reference transport binding').conclusion='skipped',
  y=>y.referenceReview.runAttempt=2,y=>delete y.referenceReview]){
  const y=structuredClone(x);mutate(y);assert.throws(()=>verifySuccessorRunEvidence(y));
 }
 const harness=reviewedHarnessFields(review);
 const proof={schemaVersion:2,kind:'project-forge-offline-native-successor-proof',...referenceProofFields(selection,review),
  releaseAuthorized:false,published:false,productionAuthorized:false};
 const log=['PROJECT_FORGE_NATIVE_SUCCESSOR_HARNESS_BEGIN',JSON.stringify(harness),'PROJECT_FORGE_NATIVE_SUCCESSOR_HARNESS_END',
  'PROJECT_FORGE_NATIVE_SUCCESSOR_PROOF_BEGIN',JSON.stringify(proof),'PROJECT_FORGE_NATIVE_SUCCESSOR_PROOF_END'].join('\n');
 assert.equal(verifyReviewedHarness(log,harness,review),true);
 assert.deepEqual(extractSuccessorProof(log,review),proof);
 assert.throws(()=>extractSuccessorProof(log));
 assert.throws(()=>verifyReviewedHarness(log,{...harness,issueId:99},review));
});

test('v2 admission witness and one-use authorization keep exact digest and successful ordered steps',()=>{
 const {selection:source}=fixture(),previewEvidenceSha256='e'.repeat(64);
 const selection={schemaVersion:2,kind:'project-forge-reviewed-native-successor-selection',source,
  preview:{platformCommit:sha,workflowId:40,runId:41,runAttempt:1,previewEvidenceSha256},
  authorization:{issueNumber:42,issueId:43}};
 const referencePolicy={schemaVersion:2,selection};
 const run={id:41,run_attempt:1,head_sha:sha,path:'.github/workflows/native-successor-admission-preview.yml',
  workflow_id:40,name:'Native Successor Admission Preview (NO RELEASE)',head_branch:'main',event:'issues',
  status:'completed',conclusion:'success',repository:{id:1420848802},head_repository:{id:1420848802},
  actor:{id:12054121},triggering_actor:{id:12054121},pull_requests:[]};
 const job={id:44,name:'successor-preview-only',run_id:41,run_attempt:1,head_sha:sha,head_branch:'main',
  status:'completed',conclusion:'success',steps:RUNNABLE_PREVIEW_STEPS.map((name,i)=>({name,number:i+1,status:'completed',conclusion:'success'}))};
 const componentDigests=Object.fromEntries(['authentication','core','deployment','feedback','release-notes'].map(k=>[k,digest]));
 const witness={schemaVersion:2,kind:'project-forge-successor-admission-witness',selection:source,platformCommit:sha,
  previewRunId:41,previewRunAttempt:1,previewEvidenceSha256,priorComponentDigests:componentDigests,
  componentDigests,previousSourceCommit:tree,changedComponents:[],releaseAuthorized:false,published:false,productionAuthorized:false};
 const log=w=>['PROJECT_FORGE_SUCCESSOR_ADMISSION_WITNESS_BEGIN',Buffer.from(JSON.stringify(w)).toString('base64url'),
  'PROJECT_FORGE_SUCCESSOR_ADMISSION_WITNESS_END','NATIVE_SUCCESSOR_PREVIEW_COMPLETE RELEASE_AUTHORIZED=false NPM_PUBLISHED=false PRODUCTION_CHANGED=false'].join('\n');
 const x={selection,run,jobs:{total_count:1,jobs:[job]},log:log(witness),unchangedReviewedCode:true,referencePolicy};
 assert.deepEqual(verifyAdmissionWitness(x),witness);
 for(const patch of [{schemaVersion:1},{previewEvidenceSha256:digest},{selection:{...source,runnableEvidenceSha256:'f'.repeat(64)}},{published:true}]){
  assert.throws(()=>verifyAdmissionWitness({...x,log:log({...witness,...patch})}));
 }
 assert.throws(()=>verifyAdmissionWitness({...x,unchangedReviewedCode:false}));
 const missing=structuredClone(x);missing.jobs.jobs[0].steps=missing.jobs.jobs[0].steps.filter(s=>s.name!=='Verify independent runnable reference transport binding');
 assert.throws(()=>verifyAdmissionWitness(missing));
 assert.throws(()=>verifyAdmissionWitness({...x,referencePolicy:undefined}));
 const issue={number:42,id:43,user:{id:12054121},state:'open',title:'[project-forge-native-successor-authorize] '+source.version,
  body:JSON.stringify(runnableAuthorizationProjection(selection,referencePolicy)),comments:0};
 const comments=[],calls=[];
 const request={mode:'publish',version:source.version,platformCommit:sha,selectionSha256:digest,publicationRunId:45};
 const api=(method,endpoint,body)=>{calls.push(method);
  if(method==='GET')return endpoint.includes('/comments')?structuredClone(comments):structuredClone(issue);
  if(method==='POST'){const c={id:46,user:{login:'github-actions[bot]'},body:body.body};comments.push(c);issue.comments++;return c;}
  if(method==='PATCH'){issue.state='closed';return structuredClone(issue);}
 };
 const claim={selection,request,requestIssue:47,runAttempt:1,api,referencePolicy};
 assert.equal(claimAuthorization(claim).consumed,true);
 assert.deepEqual(calls,['GET','GET','POST','PATCH','GET']);
 assert.throws(()=>claimAuthorization(claim));
});
