/** Non-activating credential-free subject verifier candidate.
 * Reuses the current exact native signature policy. The historical operator
 * run/log proof remains mandatory in the existing release lane, untouched.
 * Caller MUST independently verify the immutable verifier/runtime closure and
 * receipt pin before loading this module. No bridge selection, extraction,
 * package execution, installation, pointer or publication authority.
 */
import {createHash} from 'node:crypto';
import {createRequire} from 'node:module';
import path from 'node:path';
import {expectedProvenance} from './verify-native-publication-provenance.mjs';
import {validateNativeReceipt} from './native-source-receipt.mjs';
import {strictJson} from './strict-json.mjs';
const ORIGIN='https://registry.npmjs.org';
const PACKAGE='@mriekki/project-forge';
const REGISTRY=ORIGIN+'/@mriekki%2fproject-forge';
const SHA256=/^[0-9a-f]{64}$/;
const VERSION=/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const need=(condition,message)=>{if(!condition)throw Error(message);};
const hash=(bytes,algorithm='sha256',encoding='hex')=>createHash(algorithm).update(bytes).digest(encoding);
const json=(bytes,max)=>strictJson(new TextDecoder('utf-8',{fatal:true}).decode(bytes),max);

export function pinnedNativeReceipt(bytes,pin,version){
 need(Buffer.isBuffer(bytes)&&bytes.length>0&&bytes.length<=1024*1024&&
  typeof pin==='string'&&SHA256.test(pin)&&hash(bytes)===pin&&
  typeof version==='string'&&VERSION.test(version),'Exact independently pinned receipt required');
 return validateNativeReceipt(json(bytes,1024*1024),version);
}

async function exactFetch(url,max,fetchImpl){
 const expected=new URL(url);
 need(expected.origin===ORIGIN&&!expected.username&&!expected.password&&!expected.search&&!expected.hash,
  'Noncanonical registry URL');
 const controller=new AbortController();
 let timer;
 const deadline=new Promise((_,reject)=>{timer=setTimeout(()=>{controller.abort();reject(Error('Registry deadline exceeded'));},45000);});
 try{
  return await Promise.race([deadline,(async()=>{
   const res=await fetchImpl(expected.href,{redirect:'error',credentials:'omit',cache:'no-store',
    signal:controller.signal,headers:{'cache-control':'no-cache','user-agent':'project-forge-adoption-compat-proof'}});
   need(res.status===200&&res.url===expected.href&&!res.redirected&&res.body,'Exact registry response refused');
   const declared=res.headers.get('content-length');
   need(declared===null||(/^\d+$/.test(declared)&&Number(declared)<=max),'Registry response too large');
   const chunks=[];let size=0;
   for await(const chunk of res.body){size+=chunk.length;need(size<=max,'Registry response too large');chunks.push(Buffer.from(chunk));}
   return Buffer.concat(chunks,size);
  })()]);
 }finally{clearTimeout(timer);controller.abort();}
}

export async function fetchExactPriorSubject({receiptBytes,receiptSha256,version,fetchImpl=fetch}){
 const receipt=pinnedNativeReceipt(receiptBytes,receiptSha256,version);
 const metadata=json(await exactFetch(REGISTRY,16*1024*1024,fetchImpl),16*1024*1024);
 const registry=metadata.versions?.[version];
 need(metadata.name===PACKAGE&&registry?.name===PACKAGE&&registry.version===version,
  'Exact registry package version unavailable');
 const tarball=ORIGIN+'/'+PACKAGE+'/-/project-forge-'+version+'.tgz';
 need(registry.dist?.tarball===tarball,'Unexpected registry tarball identity');
 const attestUrl=new URL(registry.dist.attestations?.url);
 need(attestUrl.origin===ORIGIN&&!attestUrl.username&&!attestUrl.password&&!attestUrl.search&&!attestUrl.hash&&
  decodeURIComponent(attestUrl.pathname)==='/-/npm/v1/attestations/'+PACKAGE+'@'+version,
  'Unexpected registry attestation identity');
 const archive=await exactFetch(tarball,32*1024*1024,fetchImpl);
 const attestations=json(await exactFetch(attestUrl.href,2*1024*1024,fetchImpl),2*1024*1024);
 const identity=expectedProvenance({receipt,registry,archive,attestations,times:metadata.time});
 return {identity,archive,receipt};
}

/** npmRoot is an independently acquired and verified official runtime closure,
 * not a path obtained from the Project or candidate archive. This function
 * does not certify closure custody; the caller's separate verified launcher
 * must enforce it. The returned proof is deliberately NOT an execution gate.
 */
export async function verifyPriorSignedSubject({receiptBytes,receiptSha256,version,npmRoot}){
 const {identity,archive}=await fetchExactPriorSubject({receiptBytes,receiptSha256,version});
 const require=createRequire(path.resolve(npmRoot,'package.json'));
 const npm=require('./package.json');
 need(npm.name==='npm'&&npm.version==='11.21.0','Exact independently verified npm runtime required');
 const sigstore=require('sigstore');
 const signer=await sigstore.verify(identity.bundle,identity.options);
 need(signer?.identity?.subjectAlternativeName==='https://github.com/mriekki/project-forge-platform/.github/workflows/npm-publish.yml@refs/heads/main'&&
  signer.identity.extensions?.issuer==='https://token.actions.githubusercontent.com','Verified signer identity differs');
 for(const [oid,expected] of Object.entries(identity.options.certificateOIDs)){
  const matching=signer.identity.oids?.filter(x=>x.oid?.id?.join('.')===oid)??[];
  need(matching.length===1&&Buffer.isBuffer(matching[0].value)&&matching[0].value.equals(Buffer.from(expected)),
   'Verified signer extension differs');
 }
 return {version:identity.version,archiveSha256:hash(archive),receiptSha256,runId:identity.runId,
  runAttempt:identity.attempt,logIndex:identity.logIndex,archiveVerified:true,certificateVerified:true,
  publicationRunVerified:false,bridgeReceiptVerified:false,executionAuthorized:false};
}
