/** Protected read-only successor preview integration; not a publisher. */
import fs from 'node:fs';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {isDeepStrictEqual as equal} from 'node:util';
import {pathToFileURL} from 'node:url';
import {verifySuccessorRunEvidence,extractSuccessorProof,verifyReviewedHarness,REQUIRED_CODE_PATHS,RUNNABLE_CODE_PATHS} from './native-successor-run-evidence.mjs';
import {verifyPriorRegistryArchive,readReleaseArchiveProjection} from './prior-registry-archive.mjs';
import {compareSuccessorEvidence,volumeProofProjection} from './verify-native-successor-evidence.mjs';
import {validateNativeReceipt} from './native-source-receipt.mjs';
import {verifyAssets} from './verify-assets.mjs';
import {loadPackageData} from '../src/package-data.mjs';
import {strictJson} from './strict-json.mjs';
import {referenceProofFields,resolveRunnablePreview,reviewProjection,reviewedHarnessFields,verifyPrivateProjection,previewEvidenceDigest,fields as exactFields} from './runnable-reference-trust.mjs';

const pins=Object.freeze({
  ".github/workflows/native-successor-main-qualification.yml": "59c55d448bbc55e9d56530add32a1d9f5a5141a7",
  "tools/release/resolve_successor_request.py": "de3ed44e85b848ffd463102843fd5847e34791ce",
  "tools/release/verify_main_identity.py": "a7919cce83e31c11b506594481837dad5c86c10e",
  "tools/shared/verify_current_main_snapshot.py": "48158c418c4dacdd39206a5d8a068995d76f954b",
  "tools/shared/verify_bootstrap_relocation.py": "14b9734ff7ed181225cd1d7ceb5afcb1d61fbf66",
  "evidence/migration/bootstrap-accepted-40999197.json": "31f8c3175e2353d6db770d7703d7daec95c21e29",
  "tests/migration/test_bootstrap_relocation.py": "6f397973ec6996f1dc423ade56a2b3b4d34055c9",
  "tools/npm/qualify_native_successor.py": "548e2eb18de91cfc1974edef2925ec4062f997c1",
  "tools/npm/select_native_stable.py": "0bf0aeac8b2ca6e828cfd77a75df4b0aabca3b78",
  "tools/npm/assemble_selected_stable.py": "f60247c196271d01f1e33d9437e58a1fa7da4380",
  "tools/npm/build_manifest_preview.py": "d9fccb28a4a6e15a4322579927f26e2021464317",
  "tools/npm/preview_selected_manifest.py": "c34134ce0b22bcc518dfbc6e44fc7fcc66be9a79",
  "tools/npm/build_candidate.py": "e37c13c6f1166c8d9d9b58d468132c3218be5e9e",
  "tools/npm/build_versioned_preview.py": "be0e792bf9aa6bce49e6031cf7cd5740e876c997",
  "tools/release/native_revision_plan.py": "afa230b1a4961768be0d5e22a2ee14c953c290b7",
  "tools/release/plan_component_revisions.py": "3e93f443d4165b201a30c6aa717a9fa6f266ffae",
  "tests/release/generated_consumer_selected_proof.py": "4a1228cea6300f7372b5fc4a6e2a571989857e66",
  "packages/deployment/tests/test_local_https_named_volume.py": "cb75071c9afd3db2f048642e032e82db4e67769c",
  "packages/deployment/tests/fixtures/sqlite-image-conformance/Dockerfile": "76c9b7dbeaa8b1f3156f0e8323cb4c7eaa44a711",
  "packages/deployment/tests/fixtures/sqlite-image-conformance/maintenance.py": "3bdf6393484e2a78c3fa2a91f89f66ba988266ac",
  "packages/deployment/src/project_forge_deployment/box_platform_assets.py": "badb6aa2067eeafe13d21a0f3d94b60ec0044711",
  "packages/deployment/src/project_forge_deployment/__init__.py": "d8f6a541094c084f6dd1fc12c9fdd3772032db46",
  "packages/deployment/src/project_forge_deployment/local_https_auth.py": "91ee22c889f693b937cb967ebaef8f114b8b371f",
  "packages/deployment/src/project_forge_deployment/errors.py": "c8bdf7174b4c1ed4bcd6d1051cd9bf6e1b06398b",
  "packages/deployment/src/project_forge_deployment/local_extensions.py": "d3ace5e8c9ac5ab4f908ad89a0e9e01f84cb0542",
  "packages/deployment/src/project_forge_deployment/local_runtime.py": "78287e25c12dce1e9157dcafa247e36906d7c6a1",
  "packages/deployment/src/project_forge_deployment/local_spec.py": "9b7ac49f5d831de9ff308debde7b9eed1ddb60fa",
  "packages/deployment/src/project_forge_deployment/profiles.py": "862667685d02b93b130e140d6769e543b4615177",
  "packages/deployment/src/project_forge_deployment/app_runtime.py": "bdc8a763079476475251f750c9229f1fecca5be0",
  "packages/deployment/src/project_forge_deployment/app_runtime_remote.py": "15484f776042ebea4e3637f47b72ed392a9d0cbc",
  "packages/deployment/src/project_forge_deployment/box_platform.py": "d4b57e21fba0de4d9ee149c2c044fc284e19dfcc",
  "packages/deployment/src/project_forge_deployment/box_platform_remote.py": "11cc01413f67d45f82a84b738aaec187125a8fd9",
  "packages/deployment/src/project_forge_deployment/ssh.py": "b329d10f8b4b3784bdfe69d219b64a8772a7d3b0",
  "packages/deployment/src/project_forge_deployment/keys.py": "ec6bdac4f01bafae794c5d69a6ffc2bf7527c1a8",
  "packages/deployment/src/project_forge_deployment/security.py": "88032808024fa87d948a129ee8bcf2aa811ee6ac"
});
const title='[project-forge-native-successor-preview]';
const sha=/^[0-9a-f]{40}$/;
const digest=/^[0-9a-f]{64}$/;
const version=/^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/;
const need=(ok,msg)=>{if(!ok)throw new Error(msg);};
const exact=(x,p)=>typeof x==='string'&&p.test(x);
const positive=x=>Number.isSafeInteger(x)&&x>0;
const hash=b=>createHash('sha256').update(b).digest('hex');
const scratch=()=>process.env.RUNNER_TEMP;
const at=n=>path.join(scratch(),n);
const read=n=>fs.readFileSync(at(n));
const json=n=>JSON.parse(read(n));
const save=(n,x)=>fs.writeFileSync(at(n),JSON.stringify(x)+'\n',{flag:'wx',mode:0o600});

export function resolveSuccessorPreview(event,owner,referencePolicy,referenceReview){
  if(referencePolicy!==undefined||referenceReview!==undefined)
    return resolveRunnablePreview(event,referencePolicy,referenceReview);
  need(typeof owner==='string'&&owner.length>0&&event?.action==='opened'&&
    event.issue?.title===title&&event.issue?.state==='open'&&
    event.issue.user?.login===owner&&event.sender?.login===owner,'Owner-opened preview required');
  const raw=event.issue.body;
  need(typeof raw==='string'&&raw.length<=4096,'Bounded preview request required');
  const r=strictJson(raw,4096);
  need(r&&typeof r==='object'&&!Array.isArray(r)&&equal(Object.keys(r).sort(),
    ['sourceCommit','workflowRunId','runAttempt','previousVersion','previousReceiptSha256',
     'version','manifestSha256','candidateSha256'].sort()),'Unexpected preview request fields');
  need(exact(r.sourceCommit,sha)&&positive(r.workflowRunId)&&positive(r.runAttempt)&&
    [r.previousReceiptSha256,r.manifestSha256,r.candidateSha256].every(x=>exact(x,digest))&&
    exact(r.previousVersion,version)&&exact(r.version,version),'Exact reviewed successor selection required');
  const a=r.version.split('.').map(Number),b=r.previousVersion.split('.').map(Number);
  const after=(x,y)=>x.some((v,i)=>v!==y[i]&&x.slice(0,i).every((v,j)=>v===y[j])&&v>y[i]);
  need(after(a,b)&&(equal(b,[4,36,0])||after(b,[4,36,0])),'Expected an advancing native release');
  return r;
}
function gh(endpoint,args=[]){
  // No raw private API error, response, token or locator is emitted publicly.
  return execFileSync('gh',['api',endpoint,...args],{encoding:'utf8',
    timeout:120000,maxBuffer:16*1024*1024,stdio:['ignore','pipe','pipe']});
}
function collect(){
  const r=json('pf-successor-request.json'), protectedReview=json('pf-successor-runnable-review.json');
  const repository=process.env.SOURCE_REPOSITORY,repositoryId=Number(process.env.SOURCE_ID),
    workflowId=Number(process.env.SOURCE_WORKFLOW_ID);
  need(exact(repository,/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/)&&
    positive(repositoryId)&&positive(workflowId)&&process.env.GH_TOKEN,'Protected reviewed read policy missing');
  // Mask only the protected locator/id; do not expose raw results.
  console.log('::add-mask::'+repository);console.log('::add-mask::'+repositoryId);
  const prefix='/repos/'+repository, query=e=>JSON.parse(gh(prefix+e));
  // This protected review is bound to the exact private commit/tree, test
  // harness run/attempt, and reviewed source issue/predecessor selection.
  // It cannot be derived from the issue, candidate logs or source tree.
  const {review,codePins,codeModes}=protectedReview;
  const expected=reviewProjection(review);
  need(equal(expected.selection,r)&&review.sourceRepositoryId===repositoryId,
    'Independent runnable review differs');
  exactFields(codePins,RUNNABLE_CODE_PATHS);
  exactFields(codeModes,RUNNABLE_CODE_PATHS);
  need(Object.values(codePins).every(x=>exact(x,sha))&&
    Object.values(codeModes).every(x=>x==='100644'||x==='100755'),'Exact reviewed code pin/mode inventory required');
  const selectedCommit=query('/git/commits/'+r.sourceCommit);
  need(selectedCommit.sha===r.sourceCommit&&selectedCommit.tree?.sha===review.sourceTree,'Reviewed exact source tree differs');
  save('pf-successor-reviewed-harness.json',review);
  const repo=query(''),mainRef=query('/git/ref/heads/main'),
    run=query('/actions/runs/'+r.workflowRunId),
    jobs=query('/actions/runs/'+r.workflowRunId+'/attempts/'+r.runAttempt+'/jobs?per_page=100');
  const code=Object.fromEntries(RUNNABLE_CODE_PATHS.map(file=>[file,
    JSON.parse(gh(prefix+'/contents/'+file,['--method','GET','-f','ref='+r.sourceCommit,'--jq','{path,type,sha}']))]));
  const result=verifySuccessorRunEvidence({policy:{repository,repositoryId,workflowId,codePins},
    selected:{sourceCommit:r.sourceCommit,workflowRunId:r.workflowRunId,runAttempt:r.runAttempt},
    repo,mainRef,run,jobs,code,referenceReview:review});
  const log=gh(prefix+'/actions/jobs/'+result.sourceJobId+'/logs',['--allow-escape-sequences']);
  verifyReviewedHarness(log,reviewedHarnessFields(review),review);
  const proof=extractSuccessorProof(log,review);
  need(proof.runnableEvidenceSha256===r.runnableEvidenceSha256,'Private run binding differs');
  save('pf-successor-source-proof.json',proof);
  // Bind the job log to the exact independently observed run and selected source.
  need(proof.sourceCommit===r.sourceCommit&&proof.manifestSha256===r.manifestSha256&&
    proof.candidateSha256===r.candidateSha256&&proof.version===r.version&&
    proof.previousVersion===r.previousVersion&&proof.previousReceiptSha256===r.previousReceiptSha256,
    'Source proof does not match reviewed request');
  // Protected locator stays in the secret, not in step outputs.
  console.log('Exact source run, reviewed code and final proof compared (read-only).');
}
function fetchPrivateSource(){
  const r=json('pf-successor-request.json'),review=json('pf-successor-reviewed-harness.json');
  const repository=process.env.SOURCE_REPOSITORY,repositoryId=Number(process.env.SOURCE_ID),token=process.env.GH_TOKEN;
  need(exact(repository,/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/)&&positive(repositoryId)&&
    typeof token==='string'&&/^[A-Za-z0-9_-]{16,512}$/.test(token),'Protected read policy missing');
  const repo=JSON.parse(gh('/repos/'+repository));
  need(repo.id===repositoryId&&repo.full_name===repository&&repo.private===true&&repo.archived===false&&
    Number.isSafeInteger(repo.size)&&repo.size>0&&repo.size<=512*1024,'Protected repo identity/size refused');
  const root=at('pf-successor-private-source');
  fs.mkdirSync(root,{mode:0o700});
  const env=Object.fromEntries(['PATH','HOME','LANG','LC_ALL','SSL_CERT_FILE'].filter(k=>process.env[k]).map(k=>[k,process.env[k]]));
  Object.assign(env,{GIT_CONFIG_NOSYSTEM:'1',GIT_CONFIG_GLOBAL:'/dev/null',GIT_TERMINAL_PROMPT:'0',GIT_LFS_SKIP_SMUDGE:'1'});
  const git=(args,e=env)=>execFileSync('git',['-C',root,'-c','core.hooksPath=/dev/null','-c','protocol.file.allow=never',
    '-c','credential.helper=','-c','http.followRedirects=false',...args],{env:e,timeout:300000,
    maxBuffer:1024*1024,stdio:['ignore','pipe','pipe'],encoding:'utf8'}).trim();
  git(['init','-q']);
  const auth={...env,GIT_CONFIG_COUNT:'1',GIT_CONFIG_KEY_0:'http.https://github.com/.extraheader',
    GIT_CONFIG_VALUE_0:'AUTHORIZATION: basic '+Buffer.from('x-access-token:'+token).toString('base64')};
  // Full ancestry of main is necessary to independently compare historical
  // and predecessor Git objects. No other branch, tag, submodule or redirect.
  git(['fetch','--quiet','--no-tags','--no-recurse-submodules','https://github.com/'+repository+'.git','refs/heads/main'],auth);
  need(git(['rev-parse','FETCH_HEAD'])===r.sourceCommit,'Fetched main differs');
  git(['checkout','--quiet','--detach','--no-recurse-submodules',r.sourceCommit]);
  need(git(['rev-parse','HEAD^{tree}'])===review.sourceTree,'Fetched reviewed tree differs');
  const after=JSON.parse(gh('/repos/'+repository));
  need(after.id===repositoryId&&after.full_name===repository&&after.private===true&&!after.archived,'Source identity changed');
  console.log('Exact reviewed source tree fetched with private output suppressed.');
}
function localPins(root,head){
  const {codePins,codeModes}=json('pf-successor-runnable-review.json');
  exactFields(codePins,RUNNABLE_CODE_PATHS);exactFields(codeModes,RUNNABLE_CODE_PATHS);
  const git=(...args)=>execFileSync('git',['-C',root,...args],
    {encoding:'utf8',timeout:30000,stdio:['ignore','pipe','pipe']}).trim();
  need(git('rev-parse','HEAD')===head&&!git('status','--porcelain','--untracked-files=all'),
    'Exact clean source checkout required');
  const codeRoot=at('pf-successor-reviewed-code');
  fs.mkdirSync(codeRoot,{mode:0o700});
  for(const [file,oid] of Object.entries(codePins)){
    need(git('rev-parse','HEAD:'+file)===oid,'Local reviewed source code differs');
    // Import only exact reviewed Python blobs, never adjacent unreviewed
    // modules, checkout-local sitecustomize or candidate shell code.
    need(git('ls-tree','HEAD','--',file)===codeModes[file]+' blob '+oid+'\t'+file,
      'Reviewed code must be regular Git data');
    const bytes=execFileSync('git',['-C',root,'cat-file','blob',oid],
      {timeout:30000,maxBuffer:2*1024*1024,stdio:['ignore','pipe','pipe']});
    const blob=createHash('sha1').update('blob '+bytes.length+'\0').update(bytes).digest('hex');
    need(blob===oid,'Reviewed code blob bytes differ');
    if(!file.endsWith('.py'))continue;
    const destination=path.join(codeRoot,file);
    fs.mkdirSync(path.dirname(destination),{recursive:true,mode:0o700});
    fs.writeFileSync(destination,bytes,{flag:'wx',mode:0o600});
  }
}
function verifyStagedAssets(root){
  // Use the independently reviewed PUBLIC verifier, not npm run from the
  // candidate's package shell. Lifecycle scripts are also disabled at pack.
  need(!fs.existsSync(path.join(root,'.npmrc')),'Candidate npm configuration refused');
  verifyAssets(loadPackageData(root));
}
export function verifyPreview({selection,prior,observed,manifestBytes,evidence,sourceProof,archiveBytes,referenceReview}){
  const reference=referenceProofFields(selection,referenceReview);
  const previous=verifyPriorRegistryArchive({...prior,expectedVersion:selection.previousVersion,
    expectedSha256:selection.previousReceiptSha256}).previous;
  const receipt=validateNativeReceipt(JSON.parse(prior.receiptBytes),selection.previousVersion);
  need(receipt.source.commit===observed.previousSourceCommit&&
    observed.sourceCommit===selection.sourceCommit,'Exact source continuity differs');
  need(Buffer.isBuffer(archiveBytes)&&hash(archiveBytes)===selection.candidateSha256,
    'Separately rebuilt archive differs from reviewed candidate digest');
  const projection=readReleaseArchiveProjection({archiveBytes,expectedVersion:selection.version,
    requirePublishableForm:true});
  const match=compareSuccessorEvidence({manifestBytes,prior:previous,evidence,projection,
    observed:{...observed,targetVersion:selection.version,manifestSha256:selection.manifestSha256}});
  need(equal(sourceProof,{...reference,kind:'project-forge-offline-native-successor-proof',
    sourceCommit:selection.sourceCommit,previousVersion:selection.previousVersion,
    previousReceiptSha256:selection.previousReceiptSha256,version:selection.version,
    manifestSha256:selection.manifestSha256,candidateSha256:selection.candidateSha256,
    changedComponents:match.changedComponents,components:evidence.components,reproducibleArchive:true,
    disposableAllComponents:true,disposableGeneratedConsumers:true,previousAcceptanceAuthenticatedHere:false,
    releaseAuthorized:false,published:false,productionAuthorized:false,sourceOwnershipTransferred:false,
    ...volumeProofProjection(selection.version,match.changedComponents,sourceProof)}),
    'Exact private qualification proof differs from independent rebuild');
  return {result:'NATIVE_SUCCESSOR_PREVIEW_MATCH',version:selection.version,
    sourceCommit:selection.sourceCommit,manifestSha256:selection.manifestSha256,
    candidateSha256:selection.candidateSha256,changedComponents:match.changedComponents,
    publicMirrorVerified:false,releaseAuthorized:false,publicationAuthorized:false,
    productionAuthorized:false};
}
function compare(){
  const selection=json('pf-successor-request.json');
  const prior={receiptBytes:read('pf-successor-prior-receipt.json'),
    archiveBytes:read('pf-successor-prior.tgz'),registry:json('pf-successor-prior-registry.json'),
    ...json('pf-successor-prior-observations.json')};
  const preview=verifyPreview({selection,prior,observed:json('pf-successor-observations.json'),
    manifestBytes:read('pf-successor-manifest.json'),evidence:json('pf-successor-assembly.json'),
    sourceProof:json('pf-successor-source-proof.json'),archiveBytes:read('pf-successor-candidate.tgz'),
    referenceReview:json('pf-successor-runnable-review.json').review});
  // The final public witness is emitted only after the workflow's separately
  // authenticated source and public-main rechecks. It contains no locators,
  // private code, credentials, raw logs, or purported authority.
  save('pf-successor-preview-witness.json',{
    schemaVersion:2,kind:'project-forge-successor-admission-witness',
    previewEvidenceSha256:json('pf-successor-preview-event-binding.json').previewEvidenceSha256,
    selection,platformCommit:process.env.GITHUB_SHA,
    previewRunId:Number(process.env.GITHUB_RUN_ID),previewRunAttempt:Number(process.env.GITHUB_RUN_ATTEMPT),
    priorComponentDigests:prior.componentDigests,
    componentDigests:json('pf-successor-observations.json').componentDigests,
    previousSourceCommit:json('pf-successor-observations.json').previousSourceCommit,
    changedComponents:preview.changedComponents,
    releaseAuthorized:false,published:false,productionAuthorized:false
  });
  console.log(JSON.stringify(preview));
}
function finalizeWitness(){
  const witness=json('pf-successor-preview-witness.json');
  need(exact(witness.platformCommit,sha)&&positive(witness.previewRunId)&&positive(witness.previewRunAttempt),
    'Exact preview run context missing');
  need(witness.platformCommit===process.env.GITHUB_SHA&&witness.previewRunId===Number(process.env.GITHUB_RUN_ID)&&
    witness.previewRunAttempt===Number(process.env.GITHUB_RUN_ATTEMPT),'Preview context differs');
  console.log('PROJECT_FORGE_SUCCESSOR_ADMISSION_WITNESS_BEGIN');
  // JSON delimiters can be masked by GitHub's log redactor. Emit a canonical
  // ASCII transport encoding; the protected publisher still authenticates
  // the exact run/job/commit and strictly validates decoded witness fields.
  console.log(Buffer.from(JSON.stringify(witness),'utf8').toString('base64url'));
  console.log('PROJECT_FORGE_SUCCESSOR_ADMISSION_WITNESS_END');
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
  try{
    switch(process.argv[2]){
      case 'request':{
        const protectedReview=strictJson(process.env.PF_REVIEWED_HARNESS??'',65536);
        exactFields(protectedReview,['policy','review','codePins','codeModes']);
        const event=strictJson(fs.readFileSync(process.env.GITHUB_EVENT_PATH,'utf8'));
        const r=resolveSuccessorPreview(event,process.env.REPOSITORY_OWNER,protectedReview.policy,protectedReview.review);
        save('pf-successor-runnable-review.json',protectedReview);
        save('pf-successor-preview-event-binding.json',{previewEvidenceSha256:previewEvidenceDigest(event,protectedReview.policy)});
        save('pf-successor-request.json',r);
        fs.appendFileSync(process.env.GITHUB_OUTPUT,Object.entries(r).map(([k,v])=>k+'='+v+'\n').join(''));
        break;
      }
      case 'collect':collect();break;
      case 'fetch-source':fetchPrivateSource();break;
      case 'verify-checkout':localPins(process.argv[3],json('pf-successor-request.json').sourceCommit);break;
      case 'verify-transport':{
        const r=json('pf-successor-request.json'),review=json('pf-successor-runnable-review.json').review;
        need(equal(reviewProjection(review).selection,r),'Reviewed projection selection differs');
        verifyPrivateProjection(at('pf-successor-private-source'),review.binding,r.sourceCommit);
        console.log('Exact independently reviewed runnable transport binding matched (private details withheld)');
        break;
      }
      case 'verify-assets':verifyStagedAssets(process.argv[3]);break;
      case 'compare':compare();break;
      case 'witness':finalizeWitness();break;
      default:throw new Error('Unknown read-only preview operation');
    }
  }catch{console.error('Native successor preview refused');process.exitCode=2;}
}
