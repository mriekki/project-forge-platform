/** Runnable successor v2 trust contract. No activation, credentials or I/O.
 * All policy arguments originate from independently reviewed protected inputs,
 * not event bodies, candidate proof, or caller-selected schema fallback.
 */
import {createHash} from 'node:crypto';
import {isDeepStrictEqual as equal} from 'node:util';
import {strictJson} from './strict-json.mjs';

const SHA=/^[0-9a-f]{40}$/, DIGEST=/^[0-9a-f]{64}$/, VERSION=/^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/;
const DOMAIN='project-forge-runnable-reference-v2';
const PROFILES=['greenfield-project','greenfield-household-project','greenfield-household-feedback-project'];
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
  need(['binding','inventory','request','review'].includes(domain),'Unknown digest domain');
  return createHash('sha256').update(DOMAIN+':'+domain+'\n'+canonical(x),'ascii').digest('hex');
}
export function bindingDigest(b){
  fields(b,['originalRepositoryId','originalOwnerId','originalCommit','originalTree','reviewedHead','reviewedTree','reviewId',
    'acceptanceEvidenceSha256','inventorySha256','envelopeSha256','projectionCommit','projectionPath']);
  need([b.originalRepositoryId,b.originalOwnerId,b.reviewId].every(positive)&&
    [b.originalCommit,b.originalTree,b.reviewedHead,b.reviewedTree,b.projectionCommit].every(x=>exact(x,SHA))&&
    b.originalTree===b.reviewedTree&&
    [b.acceptanceEvidenceSha256,b.inventorySha256,b.envelopeSha256].every(x=>exact(x,DIGEST))&&
    b.projectionPath==='qualification-inputs/runnable-bootstrap/tree','Invalid independently reviewed binding');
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
  fields(selection.preview,['platformCommit','workflowId','runId','runAttempt']);
  need(exact(selection.preview.platformCommit,SHA)&&[selection.preview.workflowId,selection.preview.runId,selection.preview.runAttempt].every(positive),'Exact preview identity required');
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
    previewPlatformCommit:p.platformCommit,previewWorkflowId:p.workflowId,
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
