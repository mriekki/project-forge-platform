import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import fs from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {strictJson} from './strict-json.mjs';
import {readQualifiedMirror} from './validate-native-selection-pr.mjs';

const pkgName='@mriekki/project-forge';
const need=(ok,message)=>{if(!ok)throw new Error(message);};
const read=file=>strictJson(fs.readFileSync(file,'utf8'),8*1024*1024);
const npm=(...args)=>execFileSync('npm',args,{encoding:'utf8',timeout:60000,stdio:['ignore','pipe','pipe']});

try{
 const pkg=read('package.json'),version=pkg.version;
 need(pkg.name===pkgName,'Unexpected mirror package name');
 need(npm('--version').trim()==='10.9.9','Mirror verification requires npm 10.9.9');
 const lock=read('package-lock.json');
 for(const doc of [lock,lock.packages?.[''],read('assets/components.json'),read('assets/generated/ASSEMBLY.json')])
  need(doc?.version===version,'Mirror metadata versions differ');
 const ref=process.env.MIRROR_SELECTION_SHA;
 const {candidateSha256}=readQualifiedMirror({ref,version});
 const scratch=fs.mkdtempSync(path.join(tmpdir(),'pf-qualified-mirror-'));
 try{
  const user=path.join(scratch,'user.npmrc'),global=path.join(scratch,'global.npmrc');
  for(const file of [user,global])fs.writeFileSync(file,'',{mode:0o600,flag:'wx'});
  const packed=strictJson(npm('pack','--ignore-scripts','--offline','--userconfig',user,'--globalconfig',global,
   '--json','--pack-destination',scratch),1024*1024);
  const filename=`mriekki-project-forge-${version}.tgz`;
  need(Array.isArray(packed)&&packed.length===1&&packed[0].name===pkgName&&packed[0].version===version&&
   packed[0].filename===filename,'Unexpected packed mirror identity');
  const archive=fs.readFileSync(path.join(scratch,filename));
  need(createHash('sha256').update(archive).digest('hex')===candidateSha256,'Packed mirror differs from the qualified archive');
 }finally{
  fs.rmSync(scratch,{recursive:true});
 }
 console.log(`PASS public ${version} mirror matches independently qualified archive SHA-256 ${candidateSha256} (NO PUBLISH)`);
}catch(error){
 console.error(`Native mirror refused: ${error.message}`);
 process.exitCode=2;
}
