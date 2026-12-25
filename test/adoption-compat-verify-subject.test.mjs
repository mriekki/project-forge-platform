import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createHash} from 'node:crypto';
import {pinnedNativeReceipt,fetchExactPriorSubject} from '../scripts/adoption-compat-verify-subject.mjs';
const receipt=fs.readFileSync(new URL('../release/receipts/4.36.6.json',import.meta.url));
const pin=createHash('sha256').update(receipt).digest('hex');
test('strict exact independently pinned native receipt',()=>{
 assert.equal(pinnedNativeReceipt(receipt,pin,'4.36.6').package.version,'4.36.6');
 assert.throws(()=>pinnedNativeReceipt(receipt,'f'.repeat(64),'4.36.6'));
 assert.throws(()=>pinnedNativeReceipt(receipt,pin,'4.36.5'));
 assert.throws(()=>pinnedNativeReceipt(receipt,pin,'latest'));
});
test('canonical fetch refuses redirect, nonexact metadata and wrong tarball before downloading payload',async()=>{
 const cases=[
  {status:302,url:'https://registry.npmjs.org/@mriekki%2fproject-forge',redirected:true},
  new Response(JSON.stringify({name:'other'})),
  new Response(JSON.stringify({name:'@mriekki/project-forge',versions:{'4.36.6':{
   name:'@mriekki/project-forge',version:'4.36.6',dist:{tarball:'https://example.invalid/evil.tgz'}}}}))
 ];
 for(const item of cases){
  let calls=0;
  await assert.rejects(fetchExactPriorSubject({receiptBytes:receipt,receiptSha256:pin,version:'4.36.6',
   fetchImpl:async(url,options)=>{calls++;assert.equal(options.credentials,'omit');assert.equal(options.redirect,'error');
    assert.equal(url,'https://registry.npmjs.org/@mriekki%2fproject-forge');
    if(item instanceof Response)return {status:item.status,url,redirected:false,body:item.body,headers:item.headers};
    return item;
   }}));
  assert.equal(calls,1);
 }
});
