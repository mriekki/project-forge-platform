'use strict';

const fs=require('node:fs');
const path=require('node:path');
const os=require('node:os');
const {createHash}=require('node:crypto');
const SDK_VERSION='2.0.16';
// Linux x64 glibc tree from the registry-signature-verified, script-free install.
const SDK_TREE='cdcdafa58d2cb594f31f02c569cf56da897d43ab1b8afd39984f1cff02b6e21ba65a9fdcbe09f069a0e401caedf26e42a38d4676f98a73f71440f35349c05fbd';
const unavailable=()=>Object.assign(Error('SDK unavailable'),{code:'Unavailable'});
const denied=()=>Object.assign(Error('SDK requested a prohibited action'),{code:'Denied'});
const modelId=v=>typeof v==='string'&&v.length<=160&&/^[A-Za-z0-9._:/+-]+$/.test(v);
const label=v=>typeof v==='string'&&v.length<=160&&/^[A-Za-z0-9 ._()+:/-]+$/.test(v);
const efforts=['minimal','low','medium','high','xhigh','max'];
const whole=v=>Number.isSafeInteger(v)&&v>=0?v:null;

// A bounded virtual filesystem, not a facade over the user's filesystem.
// Only the two fixed virtual roots exist; no symlinks or traversal.
function memoryFs(){
  const entries=new Map([['/workspace',null],['/session-state',null]]);
  const clean=p=>{
    if(typeof p!=='string'||p.length>1024||p.includes('\\')||p.includes('\0')||
      !/^\/(workspace|session-state)(\/|$)/.test(p)||p.split('/').some(x=>x==='..'||x==='.'))throw Error('Virtual path denied');
    return p.replace(/\/+$/,'');
  };
  const fail=code=>Object.assign(Error('Virtual filesystem operation failed'),{code});
  const get=p=>{p=clean(p);if(!entries.has(p))throw fail('ENOENT');return entries.get(p);};
  const parent=p=>{if(get(path.posix.dirname(p))!==null)throw fail('ENOTDIR');};
  const bytes=()=>[...entries.values()].reduce((n,v)=>n+(v===null?0:Buffer.byteLength(v)),0);
  function put(p,v){
    p=clean(p);parent(p);
    if(entries.get(p)===null||typeof v!=='string'||entries.size>=512&&!entries.has(p)||
      bytes()-Buffer.byteLength(entries.get(p)??'')+Buffer.byteLength(v)>4*1024*1024)throw fail('ENOSPC');
    entries.set(p,v);
  }
  function children(p){
    p=clean(p);if(get(p)!==null)throw fail('ENOTDIR');
    return [...entries.keys()].filter(k=>k.startsWith(p+'/')&&path.posix.dirname(k)===p).map(k=>path.posix.basename(k));
  }
  return {
    async readFile(p){const v=get(p);if(v===null)throw fail('EISDIR');return v;},
    async writeFile(p,v){put(p,v);},
    async appendFile(p,v){p=clean(p);put(p,(entries.has(p)?get(p):'')+v);},
    async exists(p){return entries.has(clean(p));},
    async stat(p){const v=get(p);return {isFile:v!==null,isDirectory:v===null,size:v===null?0:Buffer.byteLength(v),
      mtime:'1970-01-01T00:00:00Z',birthtime:'1970-01-01T00:00:00Z'};},
    async mkdir(p,recursive){p=clean(p);if(entries.has(p)){if(entries.get(p)!==null)throw fail('ENOTDIR');return;}
      const missing=[];let q=p;while(!entries.has(q)){missing.unshift(q);q=path.posix.dirname(q);}
      if(!recursive&&missing.length>1||entries.get(q)!==null||entries.size+missing.length>512)throw fail('ENOENT');
      for(const d of missing)entries.set(d,null);},
    async readdir(p){return children(p);},
    async readdirWithTypes(p){p=clean(p);return children(p).map(name=>({name,type:entries.get(p+'/'+name)===null?'directory':'file'}));},
    async rm(p,recursive,force){p=clean(p);if(!entries.has(p)){if(force)return;throw fail('ENOENT');}
      if(p==='/workspace'||p==='/session-state')throw fail('EPERM');
      const below=[...entries.keys()].filter(k=>k.startsWith(p+'/'));
      if(below.length&&!recursive)throw fail('ENOTEMPTY');for(const k of [p,...below])entries.delete(k);},
    async rename(src,dest){src=clean(src);dest=clean(dest);if(src===dest)return;
      const v=get(src);if(v===null||entries.get(dest)===null)throw fail('EPERM');put(dest,v);entries.delete(src);},
    clear(){entries.clear();}
  };
}
function sessionOptions(model,effort,storage,onEvent,onUnexpected=()=>{}){
  return {model,workingDirectory:'/workspace',enableConfigDiscovery:false,
    inference:effort?{reasoningEffort:effort}:undefined,
    tools:{availableTools:[],definitions:[],manageScheduleEnabled:false},
    agents:{includedBuiltinAgents:[],definitions:[],directories:[],localDiscoveryOnly:true},
    skills:{includedBuiltinSkills:[],directories:[]},plugins:{directories:[]},
    instructions:{skipCustomInstructions:true,directories:[],onDemandDiscovery:false,includeAdditionalDirectories:false},
    hooks:{directories:[],enableHostHooks:false,enableRepositoryHooks:false},
    filesystem:{trackFileChanges:false,additionalDirectories:[]},git:{enableHostGitOperations:false,coauthorEnabled:false},
    mcp:{servers:{},enableApps:false,oauthTokenStorage:'in-memory'},
    permissions:{onRequest:()=>{onUnexpected();return {kind:'denied-by-rules',rules:[]};}},
    state:{infiniteSessions:{enabled:false},memory:{enabled:false},enableCrossSessionStore:false,
      skipEmbeddingRetrieval:true,embeddingCacheStorage:'in-memory',createSessionFsProvider:()=>storage},
    events:{streaming:true,includeSubAgentStreamingEvents:false,onEvent}};
}
function publicModels(values){
  if(!Array.isArray(values))return [];
  return values.filter(m=>modelId(m?.id)&&label(m.name)&&m.policy?.state!=='disabled'&&!/^auto$/i.test(m.id))
    .slice(0,40).map(m=>({identity:m.id,label:m.name,efforts:m.capabilities?.supports?.reasoningEffort===true&&Array.isArray(m.supportedReasoningEfforts)?
      [...new Set(m.supportedReasoningEfforts.filter(e=>efforts.includes(e)))]:[]}));
}
function usageCollector(){
  const seen=new Set(),records=[];let overflow=false,observedTokens=0;
  const observedModels=()=>[...new Set(records.map(x=>x.model).filter(Boolean))];
  return {
    accept(e){
      if(e?.type!=='assistant.usage'||typeof e.id!=='string')return false;
      const d=e.data??{},a=d.accounting;
      const key=typeof a?.usageId==='string'&&typeof a?.sourceSessionId==='string'?JSON.stringify([a.sourceSessionId,a.usageId]):e.id;
      if(seen.has(key))return false;
      if(records.length>=100){overflow=true;return 'overflow';}
      seen.add(key);
      observedTokens+=(whole(d.inputTokens)??0)+(whole(d.outputTokens)??0);
      records.push({model:modelId(d.model)?d.model:null,input:whole(d.inputTokens),output:whole(d.outputTokens),
        cacheRead:whole(d.cacheReadTokens),cacheWrite:whole(d.cacheWriteTokens),nano:d.aiCreditsStatus&&d.aiCreditsStatus!=='complete'?null:whole(d.copilotUsage?.totalNanoAiu)});
      return true;
    },
    observedTokens:()=>observedTokens,
    observedModels,
    result(durationMs){
      const sum=k=>!overflow&&records.length&&records.every(x=>x[k]!==null)&&Number.isSafeInteger(records.reduce((s,x)=>s+x[k],0))?records.reduce((s,x)=>s+x[k],0):null;
      const actualModels=!overflow&&records.length&&records.every(x=>x.model!==null)?observedModels():null;
      const nano=sum('nano');return {calls:overflow?null:records.length,actualModels,
        input:sum('input'),output:sum('output'),cacheRead:sum('cacheRead'),cacheWrite:sum('cacheWrite'),
        credits:nano===null?null:nano/1e9,usdEquivalent:null,durationMs};
    }
  };
}
function clientOptions(runtimeRoot){
  // The real runtime receives an empty non-repository cwd and separate base.
  // Auth remains SDK-managed via the signed-in user, never an exported token.
  const env={};for(const k of ['HOME','USERPROFILE','PATH','LANG','LC_ALL','SYSTEMROOT'])
    if(typeof process.env[k]==='string')env[k]=process.env[k];
  for(const k of ['XDG_CACHE_HOME','XDG_STATE_HOME','XDG_DATA_HOME','TMPDIR','TEMP','TMP'])env[k]=runtimeRoot;
  return {mode:'empty',runtime:{kind:'spawned-stdio',workingDirectory:runtimeRoot,baseDirectory:runtimeRoot,env},
    observability:{logLevel:'none'},github:{useLoggedInUser:true},plugins:{builtinDirectories:[]},
    sessionFs:{initialCwd:'/workspace',sessionStatePath:'/session-state',conventions:'posix'}};
}
// Injected client factory allows exact, offline boundary tests. Native activation
// requires proof using the pinned runtime, including its own disk/log behavior.
function createSdkAnalyst({createClient}){
  async function withClient(action){
    const client=await createClient();
    try{return await action(client);}finally{await client.stop();}
  }
  return {
    discover:()=>withClient(async client=>publicModels(await client.listModels())),
    async send(identity,effort,prompt,signal,onDelta){
      if(signal.aborted||!modelId(identity)||typeof prompt!=='string'||prompt.length>24000)throw unavailable();
      const start=Date.now(),usage=usageCollector(),storage=memoryFs();
      let session,unexpected=false,stream='';
      try{return await withClient(async client=>{
        const chosen=publicModels(await client.listModels()).find(m=>m.identity===identity);
        if(!chosen||effort&&!chosen.efforts.includes(effort)||signal.aborted)throw unavailable();
        const stop=()=>{if(session)void Promise.resolve().then(()=>session.abort()).catch(()=>{});};
        const prohibit=()=>{unexpected=true;stop();};
        const event=e=>{
          if(signal.aborted||unexpected)return;
          if(/^(assistant\.tool_call_delta$|tool\.execution_start$|permission\.requested$|subagent\.)/.test(e?.type??'')){
            prohibit();return;
          }
          usage.accept(e);
          if(e?.type==='assistant.message_delta'&&typeof e.data?.deltaContent==='string'){
            stream=(stream+e.data.deltaContent).slice(0,8000);onDelta(stream);
          }
        };
        signal.addEventListener('abort',stop,{once:true});
        try{
          session=await client.createSession(sessionOptions(identity,effort,storage,event,prohibit));
          if(unexpected)throw denied();
          if(signal.aborted)throw unavailable();
          const result=await session.sendAndWait(prompt,55_000);
          if(unexpected)throw denied();
          if(signal.aborted||result?.type!=='assistant.message'||typeof result.data?.content!=='string')throw unavailable();
          return {answer:result.data.content,usage:usage.result(Date.now()-start)};
        }catch(error){
          if(unexpected)throw denied();
          throw error;
        }finally{
          signal.removeEventListener('abort',stop);
          if(session){try{await session.abort();}finally{await session.disconnect();}}
        }
      });}finally{storage.clear();}
    }
  };
}
function sdkStatus(storageDir){
  if(typeof storageDir!=='string'||!path.isAbsolute(storageDir))return 'not-installed';
  const [major,minor]=process.versions.node.split('.').map(Number);
  if(process.platform!=='linux'||process.arch!=='x64'||!process.report.getReport().header.glibcVersionRuntime||
    !(major===20&&minor>=19||major===22&&minor>=12||major>22))return 'runtime-incompatible';
  const dir=path.join(storageDir,'analyst-sdk',SDK_VERSION,'node_modules','@microsoft','copilot-sdk');
  try{
    const manifest=JSON.parse(fs.readFileSync(path.join(dir,'package.json'),'utf8'));
    if(manifest.name!=='@microsoft/copilot-sdk'||manifest.version!==SDK_VERSION)return 'version-mismatch';
    return 'installation-detected';
  }catch{return 'not-installed';}
}
async function sdkTreeDigest(root){
  const entries=[];
  let totalBytes=0;
  async function visit(dir=''){
    const names=(await fs.promises.readdir(path.join(root,dir))).sort();
    for(const name of names){
      if(!dir&&name==='.package-lock.json')continue;
      const rel=path.join(dir,name),file=path.join(root,rel),stat=await fs.promises.lstat(file);
      if(entries.length>=1384)throw unavailable();
      if(stat.isDirectory()){entries.push([rel,'dir']);await visit(rel);continue;}
      totalBytes+=stat.size;
      if(!stat.isFile()||totalBytes>300*1024*1024)throw unavailable();
      const hash=createHash('sha512');
      for await(const chunk of fs.createReadStream(file))hash.update(chunk);
      entries.push([rel,Boolean(stat.mode&0o111),hash.digest('hex')]);
    }
  }
  if(!await fs.promises.lstat(root).then(stat=>stat.isDirectory()))throw unavailable();
  await visit();
  return createHash('sha512').update(JSON.stringify(entries)).digest('hex');
}
function nativeSdkAnalyst(storageDir){
  return {...createSdkAnalyst({createClient:()=>openPinnedClient(storageDir)}),status:()=>sdkStatus(storageDir)};
}
async function openPinnedClient(storageDir,runtimeRoot){
  if(sdkStatus(storageDir)!=='installation-detected')throw unavailable();
  const modules=path.join(storageDir,'analyst-sdk',SDK_VERSION,'node_modules');
  try{
    if(await sdkTreeDigest(modules)!==SDK_TREE)throw unavailable();
  }catch(error){throw Object.assign(Error('SDK installation integrity check failed',{cause:error}),{code:'Unavailable'});}
  const packageRoot=path.join(modules,'@microsoft','copilot-sdk');
  const sdk=require(path.join(packageRoot,'dist','cjs','index.js'));
  if(typeof sdk.CopilotClient!=='function')throw unavailable();
  const root=runtimeRoot??fs.mkdtempSync(path.join(os.tmpdir(),'pf-analyst-sdk-'));
  const cleanup=()=>{if(!runtimeRoot)fs.rmSync(root,{recursive:true,force:true});};
  try{
    const client=new sdk.CopilotClient(clientOptions(root));
    const wrapped={listModels:()=>client.listModels(),createSession:opts=>client.createSession(opts),async stop(){
      try{const errors=await client.stop();if(Array.isArray(errors)&&errors.length)throw unavailable();}
      finally{cleanup();}
    }};
    try{
      if((await client.getAuthStatus()).isAuthenticated!==true){
        if(runtimeRoot)throw Object.assign(Error('SDK identity unavailable'),{code:'AuthUnavailable'});
        throw denied();
      }
      return wrapped;
    }catch(error){try{await wrapped.stop();}finally{throw error;}}
  }catch(e){cleanup();throw e;}
}
module.exports={SDK_VERSION,memoryFs,sessionOptions,publicModels,usageCollector,createSdkAnalyst,nativeSdkAnalyst,sdkStatus,clientOptions,openPinnedClient,modelId};
