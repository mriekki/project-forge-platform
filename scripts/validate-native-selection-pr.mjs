/** Immutable native selection/policy gate, shared by PR CI and publication.
 * Only reads exact Git objects. Never claims authorization or publishes.
 */
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {pathToFileURL} from 'node:url';
import {isDeepStrictEqual as equal} from 'node:util';
import fs from 'node:fs';
import {strictJson} from './strict-json.mjs';
import {validateSelection,reviewedPublicationRoute} from './native-successor-publication.mjs';
import {validateNativeReleaseSelection} from './native-dispatch-publication.mjs';

const SHA=/^[0-9a-f]{40}$/;
const VERSION=/^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/;
const SELECTION='release/native-selections/', POLICY='release/native-policies/';
const need=(ok,msg)=>{if(!ok)throw Error(msg);};
const hash=bytes=>createHash('sha256').update(bytes).digest('hex');
const parse=bytes=>{
 need(Buffer.isBuffer(bytes)&&bytes.length>0&&bytes.length<=65536,'Invalid bounded release authority payload');
 return strictJson(new TextDecoder('utf-8',{fatal:true}).decode(bytes),65536);
};
function git(args,cwd=process.cwd()){
 return execFileSync('git',args,{cwd,timeout:30000,maxBuffer:4*1024*1024,stdio:['ignore','pipe','pipe']});
}
function readObject(cwd,ref,file){
 const entry=commit=>git(['ls-tree','-z',commit,'--',file],cwd).toString('utf8');
 const row=entry(ref);
 if(!row)return undefined;
 const match=/^100644 blob ([0-9a-f]{40})\t([^\0]+)\0$/.exec(row);
 need(match&&match[2]===file,'Expected exact regular nonexecutable authority file: '+file);
 need(git(['rev-parse','--is-shallow-repository'],cwd).toString().trim()==='false','Complete authority history required');
 const bytes=git(['cat-file','blob',match[1]],cwd);
 const history=git(['rev-list','--full-history',ref,'--',file],cwd).toString().trim().split('\n').filter(Boolean);
 const introductions=[];
 for(const commit of history){
  need(SHA.test(commit)&&entry(commit)===row,'Immutable authority history changed: '+file);
  const lineage=git(['rev-list','--parents','-n','1',commit],cwd).toString().trim().split(' ');
  need(lineage[0]===commit&&lineage.every(sha=>SHA.test(sha)),'Invalid authority history: '+file);
  const parents=lineage.slice(1).map(entry);
  need(parents.every(parent=>!parent||parent===row),'Immutable authority history changed: '+file);
  if(parents.length>1)need(parents.includes(row),'Ambiguous authority merge introduction: '+file);
  else if(!parents.length||!parents[0])introductions.push(commit);
 }
 need(introductions.length===1,'Authority file must have exactly one introducing commit: '+file);
 return {bytes,introducer:introductions[0],oid:match[1]};
}
function readPair(cwd,ref,version,{historical=false}={}){
 need(SHA.test(ref)&&VERSION.test(version),'Exact commit and version required');
 const selection=readObject(cwd,ref,SELECTION+version+'.json');
 need(selection,'Missing immutable release selection');
 const policy=readObject(cwd,ref,POLICY+version+'.json');
 let referencePolicy;
 if(policy){
  const rawSelection=parse(selection.bytes);
  need(rawSelection.kind==='project-forge-reviewed-native-successor-selection',
   'A publication policy is not valid for a standard dispatch selection');
  referencePolicy=parse(policy.bytes);
  const selected=validateSelection(rawSelection,referencePolicy);
  need(selected.source.version===version,'Native selection/policy path/version mismatch');
 }else if(!historical){
  const selected=parse(selection.bytes);
  need(selected.kind==='project-forge-native-release-selection',
   'New selection requires exact standard dispatch metadata or matching v2 policy');
  const packageFile=git(['show',ref+':package.json'],cwd);
  const packageVersion=strictJson(packageFile.toString('utf8')).version;
  const prior=readObject(cwd,ref,`release/receipts/${selected.previousVersion}.json`);
  need(prior,'Missing selected predecessor receipt');
  validateNativeReleaseSelection(selected,{version,packageVersion,previousReceiptBytes:prior.bytes});
 }else{
  reviewedPublicationRoute({event:{issue:{title:'[project-forge-native-successor-publish-verify] '+version}},
   version,selectionBytes:selection.bytes});
 }
 return {selection,policy,referencePolicy};
}
export function readQualifiedMirror({cwd=process.cwd(),ref,version}){
 const pair=readPair(cwd,ref,version);
 const record=parse(pair.selection.bytes);
 const selected=record.kind==='project-forge-native-release-selection' ? record : record.source;
 const prior=readObject(cwd,ref,`release/receipts/${selected.previousVersion}.json`);
 need(prior&&hash(prior.bytes)===selected.previousReceiptSha256,'Mirror predecessor receipt differs from the selection');
 return {version,candidateSha256:selected.candidateSha256};
}
function versionOf(file){
 const match=/^release\/native-(?:selections|policies)\/([^/]+)\.json$/.exec(file);
 need(match&&VERSION.test(match[1]),'Unexpected native authority path: '+file);
 return match[1];
}
export function validateSelectionDelta({cwd=process.cwd(),base,head}){
 need(SHA.test(base)&&SHA.test(head)&&base!==head,'Exact PR base/head required');
 const raw=git(['diff','--name-status','-z','--no-renames',base,head,'--',SELECTION,POLICY],cwd).toString('utf8').split('\0');
 need(raw.pop()===''&&raw.length%2===0,'Malformed exact authority delta');
 const changed=new Map();
 for(let i=0;i<raw.length;i+=2){
  const [status,file]=[raw[i],raw[i+1]];
  need(status==='A','Immutable release authority edited, deleted or replaced: '+file);
  versionOf(file);need(!changed.has(file),'Duplicate authority delta');changed.set(file,status);
 }
 // Catch net-zero edits/deletes/reintroductions that a tree diff would miss.
 const touched=git(['log','--full-history','--diff-merges=separate','--format=','--name-only','-z','--no-renames',base+'..'+head,'--',SELECTION,POLICY],cwd)
  .toString('utf8').split('\0').map(x=>x.replace(/^\n+/, '')).filter(Boolean);
 for(const file of new Set(touched)){
  if(!changed.has(file))need(readObject(cwd,head,file),'Immutable authority history changed: '+file);
 }
 const reports=[];
 for(const version of new Set([...changed.keys()].map(versionOf))){
  need(changed.has(SELECTION+version+'.json'),'Exact new selection addition required');
  const pair=readPair(cwd,head,version);
  if(pair.policy){
   need(changed.has(POLICY+version+'.json'),'A v2 selection requires its paired policy');
   reports.push({version,sha256:hash(pair.selection.bytes),policySha256:hash(pair.policy.bytes)});
  }else{
   need(!changed.has(POLICY+version+'.json'),'Standard dispatch selection must not add a policy');
   reports.push({version,sha256:hash(pair.selection.bytes)});
  }
 }
 return reports;
}
export function verifyPublicationAuthority({cwd=process.cwd(),head,approved,request}){
 need(SHA.test(head)&&SHA.test(approved)&&git(['rev-parse','HEAD'],cwd).toString().trim()===head,'Exact current checkout required');
 need(request?.platformCommit===approved&&VERSION.test(request.version)&&request.mode==='verify',
  'Only exact verification-only recovery is accepted here');
 git(['merge-base','--is-ancestor',approved,head],cwd);
 const historical=request.mode==='verify'&&request.referencePolicy===undefined;
 const original=readPair(cwd,approved,request.version,{historical});
 const current=readPair(cwd,head,request.version,{historical});
 need(original.selection.oid===current.selection.oid&&original.selection.introducer===current.selection.introducer&&
  original.policy?.oid===current.policy?.oid&&original.policy?.introducer===current.policy?.introducer,'Approved authority changed');
 need(hash(current.selection.bytes)===request.selectionSha256&&equal(parse(current.selection.bytes),request.selection)&&
  equal(current.referencePolicy,request.referencePolicy),'Exact request selection/policy differs');
 return true;
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
 try{
  if(process.argv[2]==='publication'){
   const r=strictJson(fs.readFileSync(process.env.RUNNER_TEMP+'/pf-successor-publish-request.json','utf8'),65536);
   verifyPublicationAuthority({head:process.env.GITHUB_SHA,approved:r.platformCommit,request:r});
   console.log('PASS exact immutable publication selection and policy (NO CLAIM)');
  }else{
   need(process.argv.length===2,'Unknown authority gate operation');
   for(const r of validateSelectionDelta({base:process.env.PR_BASE_SHA,head:process.env.PR_HEAD_SHA}))
    console.log('PASS new immutable paired native selection '+r.version+' sha256 '+r.sha256+' policy '+r.policySha256);
   console.log('PASS newly introduced immutable native release selections qualified (NO PUBLISH)');
  }
 }catch(e){console.error('Native selection authority refused: '+e.message);process.exitCode=2;}
}
