import test from 'node:test';
import fs from 'node:fs';
import {reviewedPublicationRoute,resolveSuccessorPublication,verifyAdmissionWitness,RUNNABLE_PREVIEW_CODE_PATHS,RUNNABLE_PREVIEW_STEPS} from '../scripts/native-successor-publication.mjs';
import {validateUnusedAuthorization} from '../scripts/native-successor-authorization.mjs';
import assert from 'node:assert/strict';
import {referenceDigest,bindingDigest,reviewProjection,expectedReferenceProof,resolveRunnablePreview,
  validateReviewedPublicationSelection,runnableAuthorizationProjection,referenceProofFields,reviewedHarnessFields} from '../scripts/runnable-reference-trust.mjs';

const sha='a'.repeat(40),tree='b'.repeat(40),digest='c'.repeat(64);
function fixture(){
 const binding={originalRepositoryId:11,originalOwnerId:12,reviewId:13,originalCommit:sha,originalTree:tree,
   reviewedHead:sha,reviewedTree:tree,acceptanceEvidenceSha256:digest,inventorySha256:digest,
   envelopeSha256:digest,projectionCommit:sha,projectionPath:'qualification-inputs/runnable-bootstrap/tree'};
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
