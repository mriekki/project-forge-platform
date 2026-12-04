/** Runnable successor v2 protocol with v3 binding. No activation, credentials or I/O.
 * All policy arguments originate from independently reviewed protected inputs,
 * not event bodies, candidate proof, or caller-selected schema fallback.
 * Binding validation checks evidence structure and equality, not GitHub authenticity.
 */
import {createHash} from 'node:crypto';
import {execFileSync} from 'node:child_process';
import {isDeepStrictEqual as equal} from 'node:util';
import {strictJson} from './strict-json.mjs';

const SHA=/^[0-9a-f]{40}$/, DIGEST=/^[0-9a-f]{64}$/, VERSION=/^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/;
const DOMAIN='project-forge-runnable-reference-v2';
const PROFILES=['greenfield-project','greenfield-household-project','greenfield-household-feedback-project'];
const REVIEW_EVIDENCE_FIELDS=['schemaVersion','kind','repositoryId','issueId','issueNumber','commentId',
  'authorId','commentBodySha256','disposition','reviewedHead','reviewedTree','priorReviewId',
  'priorReviewState','priorReviewHead'];
const need=(ok,msg)=>{if(!ok)throw Error(msg);};
const exact=(x,p)=>typeof x==='string'&&p.test(x);
const positive=x=>Number.isSafeInteger(x)&&x>0;
export function fields(x,keys) {
  need(x&&typeof x==='object'&&!Array.isArray(x)&&equal(Object.keys(x).sort(),[...keys].sort()),'Unexpected contract fields');
}
function canonical(x) {
  if(typeof x==='string') {
    need(/^[\x20-\x7e]*$/.test(x),'Noncanonical string');
    return JSON.stringify(x);
  }
  if(typeof x==='boolean')return JSON.stringify(x);
  if(Number.isSafeInteger(x)&&x>=0)return String(x);
  if(Array.isArray(x))return '['+x.map(canonical).join(',')+']';
  need(x&&typeof x==='object'&&Object.getPrototypeOf(x)===Object.prototype,'Noncanonical object');
  return '{'+Object.keys(x).sort().map(k=>canonical(k)+':'+canonical(x[k])).join(',')+'}';
}
export function referenceDigest(domain,x){
  need(['binding','inventory','request','review','preview'].includes(domain),'Unknown digest domain');
  return createHash('sha256').update(DOMAIN+':'+domain+'\n'+canonical(x),'ascii').digest('hex');
}
export function bindingDigest(b){
  fields(b,['bindingSchemaVersion','originalRepositoryId','originalOwnerId','originalCommit','originalTree',
    'reviewedHead','reviewedTree','reviewId','acceptanceEvidenceSha256','inventorySha256',
    'envelopeSha256','projectionCommit','projectionPath','reviewEvidence']);
  need(b.bindingSchemaVersion===3,'Runnable binding schema v3 required');
  need([b.originalRepositoryId,b.originalOwnerId,b.reviewId].every(positive)&&
    [b.originalCommit,b.originalTree,b.reviewedHead,b.reviewedTree,b.projectionCommit].every(x=>exact(x,SHA))&&
    b.originalTree===b.reviewedTree&&
    [b.acceptanceEvidenceSha256,b.inventorySha256,b.envelopeSha256].every(x=>exact(x,DIGEST))&&
    b.projectionPath==='qualification-inputs/runnable-bootstrap/tree','Invalid independently reviewed binding');
  const e=b.reviewEvidence;
  fields(e,REVIEW_EVIDENCE_FIELDS);
  need(e.schemaVersion===1&&e.kind==='github-issue-comment-owner-attestation'&&
    e.priorReviewState==='COMMENTED'&&e.disposition==='READY'&&
    [e.repositoryId,e.issueId,e.issueNumber,e.commentId,e.authorId,e.priorReviewId].every(positive)&&
    e.priorReviewId===b.reviewId&&e.commentId!==b.reviewId&&
    [e.reviewedHead,e.reviewedTree,e.priorReviewHead].every(x=>exact(x,SHA))&&
    e.reviewedHead===b.reviewedHead&&e.reviewedTree===b.reviewedTree&&
    e.priorReviewHead!==e.reviewedHead&&exact(e.commentBodySha256,DIGEST),
    'Typed owner-comment review evidence required');
  return referenceDigest('binding',b);
}
const SOURCE_FIELDS=['sourceCommit','workflowRunId','runAttempt','previousVersion','previousReceiptSha256','version','manifestSha256','candidateSha256'];
const versionTuple=x=>x.split('.').map(Number);
function advances(a,b){
  if(!exact(a,VERSION)||!exact(b,VERSION))return false;
  const x=versionTuple(a),y=versionTuple(b);
  for(let i=0;i<3;i++)if(x[i]!==y[i])return x[i]>y[i];
  return false;
}
export function deriveObservedGrantRequest({issueBody,observed,binding,repositoryId,ownerId,
  sourceCommit,sourceTree,now}){
  // The caller must independently authenticate the issue, inventory and live ref.
  need(typeof issueBody==='string'&&Buffer.byteLength(issueBody,'utf8')<=8192,
    'Bounded owner grant body required');
  const plan=strictJson(issueBody,8192);
  fields(plan,['schemaVersion','version','sourceCommit','sourceTree','platformBase','previousVersion',
    'previousPlatformCommit','previousReceiptSha256','manifestSha256','candidateSha256','scope','expiresAt']);
  const identityFields=['repositoryId','ownerId','issueId','nodeId','issueNumber','createdAt','title','bodySha256'];
  fields(observed,[...identityFields,'grantSha256','scope','expiresAt']);
  const utc=value=>{
    if(typeof value!=='string'||value.startsWith('0000-')||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(value))return NaN;
    const time=Date.parse(value);
    return Number.isFinite(time)&&new Date(time).toISOString().replace('.000Z','Z')===value?time:NaN;
  };
  const created=utc(observed.createdAt),expires=utc(plan.expiresAt),current=utc(now);
  need(plan.schemaVersion===1&&advances(plan.version,plan.previousVersion)&&
    (plan.previousVersion==='4.36.0'||advances(plan.previousVersion,'4.36.0'))&&
    [plan.sourceCommit,plan.sourceTree,plan.platformBase,plan.previousPlatformCommit].every(x=>exact(x,SHA))&&
    [plan.previousReceiptSha256,plan.manifestSha256,plan.candidateSha256].every(x=>exact(x,DIGEST))&&
    ['npm-only','npm-and-stable'].includes(plan.scope)&&
    [repositoryId,ownerId,observed.issueId,observed.issueNumber].every(positive)&&
    observed.repositoryId===repositoryId&&observed.ownerId===ownerId&&
    typeof observed.nodeId==='string'&&observed.nodeId.length>0&&
    observed.title==='[project-forge-platform-release] '+plan.version&&
    observed.scope===plan.scope&&observed.expiresAt===plan.expiresAt&&
    plan.sourceCommit===sourceCommit&&plan.sourceTree===sourceTree&&
    Number.isFinite(created)&&Number.isFinite(expires)&&Number.isFinite(current)&&
    created<=current&&current<expires&&expires<=created+48*60*60*1000,
    'Observed owner grant or live source differs');
  const hash=x=>createHash('sha256').update(x).digest('hex');
  const identity=Object.fromEntries(identityFields.map(key=>[key,observed[key]]));
  need(observed.bodySha256===hash(Buffer.from(issueBody,'utf8'))&&
    observed.grantSha256===hash(Buffer.from('project-forge-owner-release-grant-v1\n'+canonical(identity),'ascii'))&&
    binding.originalOwnerId===ownerId&&binding.reviewEvidence?.repositoryId===repositoryId&&
    binding.reviewEvidence.authorId===ownerId,'Observed grant identity or Bootstrap owner differs');
  const request={schemaVersion:2,exactSourceSha:plan.sourceCommit,previousVersion:plan.previousVersion,
    previousReceiptSha256:plan.previousReceiptSha256,previousPlatformCommit:plan.previousPlatformCommit,
    targetVersion:plan.version,bindingSha256:bindingDigest(binding)};
  return {request,grantSha256:observed.grantSha256,sourceTree:plan.sourceTree,
    manifestSha256:plan.manifestSha256,candidateSha256:plan.candidateSha256,scope:plan.scope,
    sourceEvidenceAuthenticatedHere:false,releaseAuthorized:false};
}
export function verifyGrantQualificationBinding({envelope,grantSha256,request,binding,sourceTree,
  runId,runAttempt,manifestSha256,candidateSha256,predecessorRevision}){
  // Inputs other than the envelope must come from independently authenticated observations.
  fields(request,['schemaVersion','exactSourceSha','previousVersion','previousReceiptSha256',
    'previousPlatformCommit','targetVersion','bindingSha256']);
  need(request.schemaVersion===2&&exact(request.exactSourceSha,SHA)&&exact(request.previousPlatformCommit,SHA)&&
    exact(request.previousReceiptSha256,DIGEST)&&advances(request.targetVersion,request.previousVersion)&&
    (request.previousVersion==='4.36.0'||advances(request.previousVersion,'4.36.0'))&&
    request.bindingSha256===bindingDigest(binding)&&exact(grantSha256,DIGEST)&&exact(sourceTree,SHA)&&
    [runId,runAttempt].every(positive)&&[manifestSha256,candidateSha256].every(x=>exact(x,DIGEST))&&
    exact(predecessorRevision,SHA),'Invalid independently observed qualification facts');
  fields(envelope,['proof','bound','boundSha256']);
  const proof=envelope.proof;
  fields(proof,['schemaVersion','kind','sourceCommit','previousVersion','previousReceiptSha256',
    'version','manifestSha256','candidateSha256','changedComponents','components','reproducibleArchive',
    'disposableAllComponents','disposableGeneratedConsumers','previousAcceptanceAuthenticatedHere',
    'releaseAuthorized','published','productionAuthorized','sourceOwnershipTransferred',
    'installedLocalHttpsVolumeProof','runnableReference']);
  need(proof.schemaVersion===1&&proof.kind==='project-forge-offline-native-successor-proof'&&
    proof.sourceCommit===request.exactSourceSha&&proof.previousVersion===request.previousVersion&&
    proof.previousReceiptSha256===request.previousReceiptSha256&&proof.version===request.targetVersion&&
    proof.manifestSha256===manifestSha256&&proof.candidateSha256===candidateSha256&&
    Array.isArray(proof.changedComponents)&&proof.components&&typeof proof.components==='object'&&
    !Array.isArray(proof.components)&&
    ['reproducibleArchive','disposableAllComponents','disposableGeneratedConsumers'].every(k=>proof[k]===true)&&
    ['previousAcceptanceAuthenticatedHere','releaseAuthorized','published','productionAuthorized',
      'sourceOwnershipTransferred'].every(k=>proof[k]===false)&&
    proof.installedLocalHttpsVolumeProof===(proof.changedComponents.includes('deployment')?'passed':'not-required')&&
    equal(proof.runnableReference,{predecessorBootstrapRevision:predecessorRevision,
      successorBootstrapRevision:binding.originalCommit,successorBootstrapTree:binding.originalTree,
      profiles:PROFILES,managedUpdateRoundTrip:true,referenceAccepted:false,
      nativeWorkstationAccepted:false,realGoogleAccepted:false}),
    'Qualified proof differs from authenticated observations');
  const proofSha256=createHash('sha256').update(canonical(proof),'ascii').digest('hex');
  const bound={schemaVersion:3,grantSha256,requestSha256:referenceDigest('request',request),
    bindingSha256:request.bindingSha256,sourceTree,workflowRunId:runId,runAttempt,
    manifestSha256,candidateSha256,proofSha256,predecessorBootstrapRevision:predecessorRevision};
  const boundSha256=createHash('sha256').update('project-forge-grant-qualification-v3\n'+canonical(bound),'ascii').digest('hex');
  need(equal(envelope.bound,bound)&&envelope.boundSha256===boundSha256,'Grant qualification binding differs');
  return Object.freeze({boundSha256,sourceEvidenceAuthenticatedHere:false,releaseAuthorized:false});
}
export function verifyObservedGrantQualification({envelope,runId,runAttempt,predecessorRevision,...observation}){
  const facts=deriveObservedGrantRequest(observation);
  return verifyGrantQualificationBinding({envelope,runId,runAttempt,predecessorRevision,
    grantSha256:facts.grantSha256,request:facts.request,binding:observation.binding,
    sourceTree:facts.sourceTree,manifestSha256:facts.manifestSha256,candidateSha256:facts.candidateSha256});
}
export function verifyGrantClaimBoundary({observation,envelope,runId,runAttempt,predecessorRevision,
  preflight,platformCommit,registry,publishAttempt}){
  // The serialized claim job must fetch these facts afresh from trusted sources.
  const facts=deriveObservedGrantRequest(observation);
  const qualification=verifyGrantQualificationBinding({envelope,runId,runAttempt,predecessorRevision,
    grantSha256:facts.grantSha256,request:facts.request,binding:observation.binding,
    sourceTree:facts.sourceTree,manifestSha256:facts.manifestSha256,candidateSha256:facts.candidateSha256});
  fields(preflight,['schemaVersion','grantSha256','qualificationBindingSha256','platformCommit',
    'candidateSha256','manifestSha256','previousVersion','previousReceiptSha256','version','scope']);
  fields(registry,['targetStatus','latestVersion']);
  need(preflight.schemaVersion===3&&publishAttempt===1&&exact(platformCommit,SHA)&&
    preflight.platformCommit===platformCommit&&preflight.grantSha256===facts.grantSha256&&
    preflight.qualificationBindingSha256===qualification.boundSha256&&
    preflight.candidateSha256===facts.candidateSha256&&preflight.manifestSha256===facts.manifestSha256&&
    preflight.previousVersion===facts.request.previousVersion&&
    preflight.previousReceiptSha256===facts.request.previousReceiptSha256&&
    preflight.version===facts.request.targetVersion&&preflight.scope===facts.scope&&
    registry.targetStatus===404&&registry.latestVersion===facts.request.previousVersion,
    'Grant claim boundary differs from verified preflight or registry');
  return Object.freeze({boundaryMatched:true,releaseAuthorized:false,claimConsumed:false});
}
export function validatePublicReferenceSelection(s){
  fields(s,[...SOURCE_FIELDS,'schemaVersion','runnableEvidenceSha256']);
  need(s.schemaVersion===2&&exact(s.sourceCommit,SHA)&&positive(s.workflowRunId)&&positive(s.runAttempt)&&
    [s.previousReceiptSha256,s.manifestSha256,s.candidateSha256,s.runnableEvidenceSha256].every(x=>exact(x,DIGEST))&&
    advances(s.version,s.previousVersion)&&(s.previousVersion==='4.36.0'||advances(s.previousVersion,'4.36.0')),
    'Exact runnable successor selection required');
  return s;
}
export function reviewProjection(review){
  // Private protected review only. Never serialize this review publicly.
  fields(review,['schemaVersion','binding','request','sourceRepositoryId','sourceOwnerId',
    'issueId','issueNumber','sourceTree','workflowRunId','runAttempt','manifestSha256','candidateSha256',
    'predecessorBootstrapRevision']);
  need(review.schemaVersion===2&&[review.sourceRepositoryId,review.sourceOwnerId,review.issueId,
    review.issueNumber,review.workflowRunId,review.runAttempt].every(positive)&&
    [review.sourceTree,review.predecessorBootstrapRevision].every(x=>exact(x,SHA))&&
    [review.manifestSha256,review.candidateSha256].every(x=>exact(x,DIGEST)),'Invalid protected review identity');
  const r=review.request;
  fields(r,['schemaVersion','exactSourceSha','previousVersion','previousReceiptSha256',
    'previousPlatformCommit','targetVersion','bindingSha256']);
  need(r.schemaVersion===2&&exact(r.exactSourceSha,SHA)&&exact(r.previousPlatformCommit,SHA)&&
    exact(r.previousReceiptSha256,DIGEST)&&r.bindingSha256===bindingDigest(review.binding)&&
    review.binding.originalOwnerId===review.sourceOwnerId&&
    review.binding.reviewEvidence.repositoryId===review.sourceRepositoryId&&
    review.binding.reviewEvidence.authorId===review.sourceOwnerId&&
    advances(r.targetVersion,r.previousVersion),'Exact protected request differs');
  const bound={schemaVersion:2,bindingSha256:r.bindingSha256,requestSha256:referenceDigest('request',r),
    sourceRepositoryId:review.sourceRepositoryId,sourceOwnerId:review.sourceOwnerId,
    issueId:review.issueId,issueNumber:review.issueNumber,sourceTree:review.sourceTree,
    workflowRunId:review.workflowRunId,runAttempt:review.runAttempt,
    manifestSha256:review.manifestSha256,candidateSha256:review.candidateSha256,
    predecessorBootstrapRevision:review.predecessorBootstrapRevision};
  const selection={schemaVersion:2,sourceCommit:r.exactSourceSha,workflowRunId:review.workflowRunId,
    runAttempt:review.runAttempt,previousVersion:r.previousVersion,previousReceiptSha256:r.previousReceiptSha256,
    version:r.targetVersion,manifestSha256:review.manifestSha256,candidateSha256:review.candidateSha256,
    runnableEvidenceSha256:referenceDigest('review',bound)};
  validatePublicReferenceSelection(selection);
  const proof={predecessorBootstrapRevision:review.predecessorBootstrapRevision,
    successorBootstrapRevision:review.binding.originalCommit,successorBootstrapTree:review.binding.originalTree,
    profiles:[...PROFILES],managedUpdateRoundTrip:true,referenceAccepted:false,
    nativeWorkstationAccepted:false,realGoogleAccepted:false};
  return {selection,proof,bound};
}
export function expectedReferenceProof(selection,review){
  // Whole exact selected identity must match independent private review.
  // No field of the candidate proof drives this projection.
  const expected=reviewProjection(review);
  validatePublicReferenceSelection(selection);
  need(equal(selection,expected.selection),'Independently reviewed selection differs');
  return {runnableReference:expected.proof};
}
export function resolveRunnablePreview(event,policy,review){
  fields(policy,['schemaVersion','platformRepositoryId','platformOwnerId','selection']);
  need(policy.schemaVersion===2&&positive(policy.platformRepositoryId)&&positive(policy.platformOwnerId),
    'Independent runnable admission policy required');
  expectedReferenceProof(policy.selection,review);
  const issue=event?.issue;
  need(event?.action==='opened'&&event.repository?.id===policy.platformRepositoryId&&
    event.repository?.owner?.id===policy.platformOwnerId&&event.sender?.id===policy.platformOwnerId&&
    issue?.user?.id===policy.platformOwnerId&&positive(issue.id)&&positive(issue.number)&&
    issue.title==='[project-forge-native-successor-preview]'&&issue.state==='open','Exact owner preview required');
  const selected=strictJson(issue.body,4096);
  need(equal(validatePublicReferenceSelection(selected),policy.selection),'Preview selection differs');
  return selected;
}
export function validateReviewedPublicationSelection(selection,policy){
  // The independently reviewed immutable policy names the exact selection.
  // Neither outer nor inner schema from an issue can select a route.
  fields(policy,['schemaVersion','selection']);
  need(policy.schemaVersion===2,'Runnable publication policy required');
  fields(selection,['schemaVersion','kind','source','preview','authorization']);
  need(selection.schemaVersion===2&&selection.kind==='project-forge-reviewed-native-successor-selection','Runnable selection schema required');
  validatePublicReferenceSelection(selection.source);
  fields(selection.preview,['platformCommit','workflowId','runId','runAttempt','previewEvidenceSha256']);
  need(exact(selection.preview.previewEvidenceSha256,DIGEST)&&exact(selection.preview.platformCommit,SHA)&&[selection.preview.workflowId,selection.preview.runId,selection.preview.runAttempt].every(positive),'Exact preview identity required');
  fields(selection.authorization,['issueNumber','issueId']);
  need([selection.authorization.issueNumber,selection.authorization.issueId].every(positive)&&
    equal(selection,policy.selection),'Exact independently reviewed selection differs');
  return selection;
}
export function runnableAuthorizationProjection(selection,policy){
  validateReviewedPublicationSelection(selection,policy);
  const s=selection.source,p=selection.preview;
  return {schemaVersion:2,version:s.version,sourceCommit:s.sourceCommit,candidateSha256:s.candidateSha256,
    manifestSha256:s.manifestSha256,previewRunId:p.runId,previewRunAttempt:p.runAttempt,
    previewPlatformCommit:p.platformCommit,previewWorkflowId:p.workflowId,previewEvidenceSha256:p.previewEvidenceSha256,
    runnableEvidenceSha256:s.runnableEvidenceSha256};
}

export function referenceProofFields(selection,review){
  if(review===undefined){
    need(!Object.hasOwn(selection,'schemaVersion')&&!Object.hasOwn(selection,'runnableEvidenceSha256'),
      'Runnable route requires independently reviewed binding');
    return {schemaVersion:1};
  }
  return {schemaVersion:2,...expectedReferenceProof(selection,review),
    runnableEvidenceSha256:selection.runnableEvidenceSha256};
}
export function intentReferenceSelection(selection){
  return {schemaVersion:selection.schemaVersion,sourceCommit:selection.sourceCommit,
    workflowRunId:selection.nativeSourceMain.workflowRunId,runAttempt:selection.nativeSourceMain.runAttempt,
    previousVersion:selection.previousVersion,previousReceiptSha256:selection.previousReceiptSha256,
    version:selection.version,manifestSha256:selection.manifestSha256,
    candidateSha256:selection.candidateSha256,runnableEvidenceSha256:selection.runnableEvidenceSha256};
}
export function reviewedHarnessFields(review){
  const x=reviewProjection(review);
  return {...x.bound,runnableEvidenceSha256:x.selection.runnableEvidenceSha256};
}

export function previewEvidenceDigest(event,policy){
  const issue=event.issue;
  return referenceDigest('preview',{schemaVersion:2,selection:policy.selection,platformRepositoryId:policy.platformRepositoryId,
    platformOwnerId:policy.platformOwnerId,issueId:issue.id,issueNumber:issue.number});
}
export function verifyPrivateProjection(root,binding,sourceSha){
  // Read raw Git object bytes with no hooks, filters, replacement refs or
  // credentials. This public runner never checks out or executes the generator.
  bindingDigest(binding);
  const env=Object.fromEntries(['PATH','LANG','LC_ALL'].filter(k=>process.env[k]).map(k=>[k,process.env[k]]));
  Object.assign(env,{GIT_CONFIG_NOSYSTEM:'1',GIT_CONFIG_GLOBAL:'/dev/null',GIT_NO_REPLACE_OBJECTS:'1',GIT_TERMINAL_PROMPT:'0',GIT_OPTIONAL_LOCKS:'0'});
  const git=(...args)=>execFileSync('git',['-C',root,'-c','core.hooksPath=/dev/null','-c','protocol.file.allow=never',...args],{
    env,timeout:60000,maxBuffer:64*1024*1024,stdio:['ignore','pipe','pipe']});
  need(exact(sourceSha,SHA)&&git('rev-parse','HEAD').toString().trim()===sourceSha&&
    git('status','--porcelain=v1','--untracked-files=all').length===0,'Exact clean Source checkout required');
  git('merge-base','--is-ancestor',binding.projectionCommit,sourceSha);
  const envelopePath=binding.projectionPath.replace(/\/tree$/,'/commit-envelope');
  const objectHash=(kind,b)=>createHash('sha1').update(kind+' '+b.length+'\0').update(b).digest('hex');
  const hash=b=>createHash('sha256').update(b).digest('hex');
  for(const ref of [binding.projectionCommit,sourceSha]){
    need(git('rev-parse',ref+':'+binding.projectionPath).toString().trim()===binding.originalTree,'Projected tree differs');
    const meta=git('ls-tree','-z',ref,'--',envelopePath).toString('ascii');
    need(/^100644 blob [0-9a-f]{40}\t/.test(meta)&&meta.endsWith('\t'+envelopePath+'\0'),'Exact commit envelope required');
    const raw=git('cat-file','blob',ref+':'+envelopePath);
    need(raw.length<=65536&&hash(raw)===binding.envelopeSha256&&objectHash('commit',raw)===binding.originalCommit&&
      raw.subarray(0,46).toString('ascii')==='tree '+binding.originalTree+'\n','Projected envelope differs');
  }
  const rows=git('ls-tree','-r','-t','-z',binding.originalTree).toString('latin1').split('\0');
  need(rows.pop()===''&&rows.length>0&&rows.length<=10000,'Incomplete projection inventory');
  const seen=new Set(),entries=[];
  let total=0;
  for(const row of rows){
    const tab=row.indexOf('\t'),[mode,type,oid]=row.slice(0,tab).split(' '),name=row.slice(tab+1);
    need(name.split('/').every(x=>/^[A-Za-z0-9_.-]+$/.test(x)&&x!=='.'&&x!=='..'&&!x.endsWith('.')&&
      !['.git','.gitattributes','.gitmodules','.lfsconfig'].includes(x.toLowerCase())&&
      !/^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/i.test(x.split('.')[0])),'Unsupported projection path');
    need(!seen.has(name.toLowerCase())&&exact(oid,SHA)&&
      ((type==='tree'&&mode==='040000')||(type==='blob'&&['100644','100755'].includes(mode))),'Unsupported or ambiguous object');
    seen.add(name.toLowerCase());
    const raw=git('cat-file',type,oid);
    total+=raw.length;
    need(total<=64*1024*1024&&objectHash(type,raw)===oid,'Projected Git object differs');
    entries.push({path:name,type,mode,oid,sha256:hash(raw)});
  }
  entries.sort((a,b)=>a.path<b.path?-1:a.path>b.path?1:0);
  need(referenceDigest('inventory',entries)===binding.inventorySha256,'Independent projection inventory differs');
  return true;
}
