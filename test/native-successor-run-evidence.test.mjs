import test from 'node:test';
import assert from 'node:assert/strict';
import {verifySuccessorRunEvidence,verifyReviewedCodeTree,verifyGrantCodeTree,extractSuccessorProof,verifyReviewedHarness,REQUIRED_CODE_PATHS,REQUIRED_STEPS,GRANT_CODE_PATHS}
  from '../scripts/native-successor-run-evidence.mjs';

const sha='a'.repeat(40), name='Native Exact-Main Successor Qualification (NO PUBLISH)';
function fixture(){
  const policy={repository:'example/source',repositoryId:1,workflowId:2,
    codePins:Object.fromEntries(REQUIRED_CODE_PATHS.map(p=>[p,'b'.repeat(40)]))};
  const selected={sourceCommit:sha,workflowRunId:3,runAttempt:2};
  const repo={full_name:policy.repository,id:1,private:true,archived:false,
    default_branch:'main',owner:{id:4}};
  const run={id:3,run_attempt:2,workflow_id:2,path:REQUIRED_CODE_PATHS[0],name,
    head_sha:sha,head_branch:'main',event:'issues',status:'completed',conclusion:'success',
    repository:{id:1},head_repository:{id:1},actor:{id:4},triggering_actor:{id:4},pull_requests:[]};
  const job={id:5,name:'source-successor-qualification',workflow_name:name,run_id:3,
    run_attempt:2,head_sha:sha,head_branch:'main',status:'completed',conclusion:'success',
    steps:['Set up job',...REQUIRED_STEPS,'Complete job'].map((name,i)=>({
      name,number:i+1,status:'completed',conclusion:'success'}))};
  return {policy,selected,repo,run,jobs:{total_count:1,jobs:[job]},
    mainRef:{ref:'refs/heads/main',object:{type:'commit',sha}},
    code:Object.fromEntries(REQUIRED_CODE_PATHS.map(path=>[path,{path,type:'file',sha:policy.codePins[path]}]))};
}
test('exact independently retrieved successor run/attempt, code pins and ordered steps match without authority',()=>{
  const x=fixture(),result=verifySuccessorRunEvidence(x);
  assert.deepEqual(result.nativeSourceMain,{result:'success',workflowRunId:3,runAttempt:2});
  assert.equal(result.sourceJobId,5);
  for(const k of ['sourceEvidenceAuthenticatedHere','releaseAuthorized','publicationAuthorized','productionAuthorized'])
    assert.equal(result[k],false);
});
test('reviewed code closure requires exact blobs and modes in a complete authenticated tree',()=>{
  const requiredPaths=['workflow.yml','verifier.py'];
  const codePins={'workflow.yml':{sha:'b'.repeat(40),mode:'100644'},
    'verifier.py':{sha:'c'.repeat(40),mode:'100755'}};
  const input={requiredPaths,codePins,expectedTree:sha,
    tree:{sha,truncated:false,tree:requiredPaths.map(path=>({path,type:'blob',...codePins[path]}))}};
  assert.equal(verifyReviewedCodeTree(input),true);
  const next=structuredClone(input);
  next.expectedTree=next.tree.sha='f'.repeat(40);
  next.tree.tree.push({path:'candidate-data.json',type:'blob',sha:'e'.repeat(40),mode:'100644'});
  assert.equal(verifyReviewedCodeTree(next),true);
  for(const mutate of [
    x=>x.tree.truncated=true,x=>x.tree.sha='d'.repeat(40),
    x=>x.tree.tree[0].sha='d'.repeat(40),x=>x.tree.tree[1].mode='100644',
    x=>x.tree.tree[0].type='tree',x=>x.tree.tree.pop(),
    x=>x.tree.tree.push({...x.tree.tree[0]}),x=>delete x.codePins['verifier.py'],
    x=>x.codePins['extra']={sha:'e'.repeat(40),mode:'100644'},
    x=>x.requiredPaths.push('workflow.yml')
  ]) {
    const changed=structuredClone(input);mutate(changed);
    assert.throws(()=>verifyReviewedCodeTree(changed));
  }
});
test('grant route refuses incomplete or changed observer code in its fixed closure',()=>{
  const codePins=Object.fromEntries(GRANT_CODE_PATHS.map(path=>[path,{sha:'b'.repeat(40),mode:'100644'}]));
  const input={codePins,expectedTree:sha,
    tree:{sha,truncated:false,tree:GRANT_CODE_PATHS.map(path=>({path,type:'blob',...codePins[path]}))}};
  assert.equal(verifyGrantCodeTree(input),true);
  for(const path of ['tools/release/check_platform_release_grant.py','tools/release/observe_platform_release_grant.py']){
    const absent=structuredClone(input);
    delete absent.codePins[path];
    assert.throws(()=>verifyGrantCodeTree(absent));
    const changed=structuredClone(input);
    changed.tree.tree.find(entry=>entry.path===path).mode='100755';
    assert.throws(()=>verifyGrantCodeTree(changed));
  }
});
test('reject stale main, wrong owner, wrong run, wrong job, unreviewed code and incomplete step evidence',()=>{
  for(const mutate of [
    x=>x.repo.id=99,x=>x.repo.private=false,x=>x.repo.archived=true,
    x=>x.mainRef.object.sha='0'.repeat(40),x=>x.run.actor.id=99,
    x=>x.run.triggering_actor.id=99,x=>x.run.head_repository.id=99,
    x=>x.run.run_attempt=1,x=>x.run.workflow_id=99,x=>x.run.event='pull_request',
    x=>x.run.pull_requests=[{}],x=>x.run.conclusion='failure',x=>x.run.path='.github/workflows/other.yml',
    x=>x.jobs.total_count=2,x=>x.jobs.jobs[0].run_attempt=1,
    x=>x.jobs.jobs[0].head_sha='0'.repeat(40),
    x=>x.jobs.jobs[0].steps[3].conclusion='skipped',
    x=>x.jobs.jobs[0].steps.splice(3,1),
    x=>{const s=x.jobs.jobs[0].steps;[s[3].name,s[4].name]=[s[4].name,s[3].name];},
    x=>x.jobs.jobs[0].steps[3].name=x.jobs.jobs[0].steps[2].name,
    x=>x.code[REQUIRED_CODE_PATHS[1]].sha='0'.repeat(40),
    x=>delete x.policy.codePins[REQUIRED_CODE_PATHS[1]],
    x=>delete x.code[REQUIRED_CODE_PATHS[2]]
  ]) {const x=fixture();mutate(x);assert.throws(()=>verifySuccessorRunEvidence(x));}
});
test('installed-volume qualification dependencies are pinned and required',()=>{
  for(const path of [
    'packages/deployment/tests/test_local_https_named_volume.py',
    'packages/deployment/tests/fixtures/sqlite-image-conformance/Dockerfile',
    'packages/deployment/tests/fixtures/sqlite-image-conformance/maintenance.py',
    'packages/deployment/src/project_forge_deployment/box_platform_assets.py',
    ...['__init__','local_https_auth','errors','local_extensions','local_runtime','local_spec',
      'profiles','app_runtime','app_runtime_remote','box_platform','box_platform_remote',
      'ssh','keys','security'].map(name=>`packages/deployment/src/project_forge_deployment/${name}.py`)
  ]) {
    assert.ok(REQUIRED_CODE_PATHS.includes(path));
    const x=fixture();
    delete x.code[path];
    assert.throws(()=>verifySuccessorRunEvidence(x));
    const changed=fixture();
    changed.code[path].sha='0'.repeat(40);
    assert.throws(()=>verifySuccessorRunEvidence(changed));
  }
});
test('extract one exact final proof block without treating command echoes as proof',()=>{
  const p={schemaVersion:1,kind:'project-forge-offline-native-successor-proof',
    releaseAuthorized:false,published:false,productionAuthorized:false};
  const begin='PROJECT_FORGE_NATIVE_SUCCESSOR_PROOF_BEGIN',end='PROJECT_FORGE_NATIVE_SUCCESSOR_PROOF_END';
  const stamp='2026-01-01T00:00:00.1234567Z ';
  const log=['echo '+begin,'echo '+end,begin,JSON.stringify(p),end].map(l=>stamp+l).join('\n');
  assert.deepEqual(extractSuccessorProof(log),p);
  for(const altered of [log+'\n'+begin,log+'\n'+end,log.replace(JSON.stringify(p),'not-json'),
    log.replace(JSON.stringify(p),JSON.stringify({...p,published:true})),
    log.replace(stamp+end,stamp+'extra\n'+stamp+end),'echo '+begin+'\n'+JSON.stringify(p)+'\n'+end
  ])assert.throws(()=>extractSuccessorProof(altered));
});

test('reviewed harness binds exact selected tree, run, predecessor and trace',()=>{
 const h={sourceCommit:sha,tree:'b'.repeat(40),workflowRunId:3,runAttempt:2,qualificationIssue:4,previousPlatformCommit:'c'.repeat(40),manifestSha256:'d'.repeat(64),candidateSha256:'e'.repeat(64)};
 const log=['PROJECT_FORGE_NATIVE_SUCCESSOR_HARNESS_BEGIN',JSON.stringify(h),'PROJECT_FORGE_NATIVE_SUCCESSOR_HARNESS_END','PROJECT_FORGE_NATIVE_SUCCESSOR_PROOF_BEGIN'].join('\n');
 assert.equal(verifyReviewedHarness(log,h),true);
 assert.throws(()=>verifyReviewedHarness(log,{...h,tree:'f'.repeat(40)}));
 assert.throws(()=>verifyReviewedHarness(log+'\nPROJECT_FORGE_NATIVE_SUCCESSOR_HARNESS_BEGIN',h));
 assert.throws(()=>verifyReviewedHarness(log.replace('PROOF_BEGIN','UNREVIEWED'),h));
});

test('relocated Bootstrap requires current and historical proof plus exact new harness dependencies',()=>{
  const relocation = [
    'tools/shared/verify_bootstrap_relocation.py',
    'evidence/migration/bootstrap-accepted-40999197.json',
    'tests/migration/test_bootstrap_relocation.py',
  ];
  for (const path of relocation) {
    assert.ok(REQUIRED_CODE_PATHS.includes(path));
    const absent=fixture();
    delete absent.code[path];
    assert.throws(()=>verifySuccessorRunEvidence(absent));
    const wrong=fixture();
    wrong.code[path].sha='0'.repeat(40);
    assert.throws(()=>verifySuccessorRunEvidence(wrong));
    const unreviewed=fixture();
    delete unreviewed.policy.codePins[path];
    assert.throws(()=>verifySuccessorRunEvidence(unreviewed));
  }
  const old=fixture(), path=REQUIRED_CODE_PATHS[0];
  old.policy.codePins[path]='59c55d448bbc55e9d56530add32a1d9f5a5141a7';
  old.code[path].sha='feee1cdf8bd289e07b1cb0878588dedfcf10c154';
  assert.throws(()=>verifySuccessorRunEvidence(old));
  old.code[path].sha=old.policy.codePins[path];
  assert.equal(verifySuccessorRunEvidence(old).releaseAuthorized,false);
  const step='Verify accepted Bootstrap relocation and pinned historical imports';
  assert.ok(REQUIRED_STEPS.includes(step));
  for(const mutate of [
    x=>{x.jobs.jobs[0].steps=x.jobs.jobs[0].steps.filter(s=>s.name!==step);},
    x=>{x.jobs.jobs[0].steps.find(s=>s.name===step).conclusion='skipped';}
  ]) {
    const x=fixture();mutate(x);
    assert.throws(()=>verifySuccessorRunEvidence(x));
  }
});
