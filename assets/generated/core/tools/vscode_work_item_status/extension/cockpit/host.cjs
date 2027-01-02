'use strict';

// Local-only webview bridge. The webview never controls a path, executable,
// SQL, GitHub command, or consent state. Every report rechecks native scope.
const fs = require('node:fs');
const path = require('node:path');
const {randomBytes,createHash} = require('node:crypto');
const {execFile} = require('node:child_process');
const {promisify} = require('node:util');
const {validateRequest, parseReport, validateRoutingRequest, parseRoutingAdvice} = require('./contract.cjs');
const {selection,issueUrl}=require('./metadata.cjs');
const {nativeSdkAnalyst}=require('./analyst-sdk.cjs');
const {cohort,analystContext,analystPrompt,analystScopes,directAnalystPrompt,budgetEligible,budgetTarget,budgetSummary,buildExport}=require('./analytics.js');
const exec = promisify(execFile);
const TOKEN = /^[a-f0-9]{32}$/;
const sameScope = (a,b) => Boolean(a && b &&
  ['key','root','target','repo','helperHash'].every(k => a[k] === b[k]));
const exactKeys = (obj, keys) => obj && typeof obj === 'object' &&
  !Array.isArray(obj) && Object.keys(obj).length === keys.length &&
  keys.every(k => Object.hasOwn(obj,k));

async function runReport(scope, request, signal) {
  const running = exec('/usr/bin/python3',
    ['-B',scope.target,'usage','--cockpit-report',JSON.stringify(request),'--json'],
    {cwd:scope.root, encoding:'utf8', timeout:60_000, maxBuffer:16*1024*1024,
     signal, windowsHide:true, env:{...process.env,GIT_TERMINAL_PROMPT:'0',GH_PROMPT_DISABLED:'1'}});
  // Cancellation can reject execFile before the child has closed. Wait for
  // custody of the actual local helper to end before another request starts.
  const closed=new Promise(resolve=>running.child.once('close',resolve));
  try {return (await running).stdout;}
  finally {await closed;}
}

// Separate fixed local command; no report query, provider discovery or launch.
async function runRoutingAdvice(scope, request, signal) {
  const running=exec('/usr/bin/python3',
    ['-B',scope.target,'routing-advice','--request',JSON.stringify(request),'--json'],
    {cwd:scope.root,encoding:'utf8',timeout:10_000,maxBuffer:16_384,signal,windowsHide:true,
     env:{...process.env,GIT_TERMINAL_PROMPT:'0',GH_PROMPT_DISABLED:'1'}});
  const closed=new Promise(resolve=>running.child.once('close',resolve));
  try{return (await running).stdout;}
  finally{await closed;}
}

// Expose no provider model object or raw provider error to the webview.
const safeLabel=(x,max=100)=>typeof x==='string'&&x.length<=max&&/^[a-zA-Z0-9 ._()+:/-]+$/.test(x)?x:null;
const economical=label=>/\b(?:mini|haiku|luna|nano|flash)\b/i.test(label);
// A provider call may never settle; stop waiting on abort so the queue stays usable.
function abortable(promise,signal){
  return new Promise((resolve,reject)=>{
    const stop=()=>reject(Object.assign(Error(),{code:'Cancelled'}));
    if(signal.aborted)stop();else signal.addEventListener('abort',stop,{once:true});
    Promise.resolve(promise).then(resolve,reject);
  });
}
function analystError(error){
  const code=error?.code;
  if(['NoPermissions','PermissionDenied','Denied'].includes(code))return 'denied';
  if(['QuotaExceeded','RateLimited','RateLimitExceeded'].includes(code))return 'quota';
  if(['NotFound','Unavailable','ModelNotFound'].includes(code))return 'unavailable';
  if(['Cancelled','Canceled','CancellationError'].includes(code))return 'cancelled';
  return 'failed';
}
function safeAnswer(value){
  if(typeof value!=='string')throw Error('Invalid analyst response');
  const answer=value.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]/g,'').slice(0,8000).trim();
  if(!answer)throw Error('Empty analyst response');
  return answer;
}
function nativeAnalyst(vscode){
  const available=()=>typeof vscode.lm?.selectChatModels==='function'&&
    typeof vscode.LanguageModelChatMessage?.User==='function'&&typeof vscode.CancellationTokenSource==='function';
  return {
    async discover(){
      if(!available())return [];
      const selected=await vscode.lm.selectChatModels({vendor:'copilot'});
      if(!Array.isArray(selected))return [];
      return selected.filter(m=>m?.vendor==='copilot'&&typeof m.sendRequest==='function'&&
        typeof m.id==='string'&&safeLabel(m.name)&&safeLabel(m.family)).slice(0,40).map(m=>{
        const identity=JSON.stringify([m.vendor,m.id,m.family,m.version,m.name]);
        return {identity,label:m.name+' ('+m.family+(safeLabel(m.version,40)?' / '+m.version:'')+')',async send(prompt,signal,onDelta=()=>{}){
          // The selected object is the sole dispatch target. No fallback to a different model.
          if(!available()||identity!==JSON.stringify([m.vendor,m.id,m.family,m.version,m.name]))throw Object.assign(Error(),{code:'NotFound'});
          const cancellation=new vscode.CancellationTokenSource();
          const stop=()=>cancellation.cancel();
          signal.addEventListener('abort',stop,{once:true});
          if(signal.aborted)stop();
          try{
            if(signal.aborted)throw Object.assign(Error(),{code:'Cancelled'});
            const response=await m.sendRequest([vscode.LanguageModelChatMessage.User(prompt)],{},cancellation.token);
            let answer='';
            for await(const fragment of response.text){
              if(signal.aborted)throw Object.assign(Error(),{code:'Cancelled'});
              if(typeof fragment!=='string')throw Error();
              answer+=fragment.slice(0,8000-answer.length);onDelta(answer);
              if(answer.length>=8000){cancellation.cancel();break;}
            }
            return answer;
          }finally{signal.removeEventListener('abort',stop);cancellation.dispose();}
        }};
      });
    }
  };
}
// Target state contains only owner-entered integer cents, keyed by a hash
// of the admitted scope and period. No historical observations or sync keys.
const budgetPrefix='projectForge.cockpit.advisoryTarget.v1.';
const validBudgetKey=key=>typeof key==='string'&&key.startsWith(budgetPrefix)&&/^[0-9a-f]{64}$/.test(key.slice(budgetPrefix.length));
function budgetKey(r,req){
  if(!budgetEligible(req))return null;
  return budgetPrefix+createHash('sha256').update(JSON.stringify([
    r.repository===null?'portfolio':'repository',r.repository,req.period,
    req.period==='custom'?req.start:null,req.period==='custom'?req.end:null
  ])).digest('hex');
}
function nativeBudgetStore(state){
  return {
    async read(key){
      if(!state||!validBudgetKey(key))throw Error();
      const value=state.get(key);
      if(value===undefined)return null;
      if(!Number.isSafeInteger(value)||value<1||value>100_000_000)throw Error();
      return value;
    },
    async write(key,cents){
      if(!state||!validBudgetKey(key))throw Error();
      if(cents!==null&&(!Number.isSafeInteger(cents)||cents<1||cents>100_000_000))throw Error();
      if(cents!==null&&state.get(key)===undefined&&state.keys().filter(k=>k.startsWith(budgetPrefix)).length>=100)throw Error('Target limit');
      await state.update(key,cents===null?undefined:cents);
    }
  };
}
async function saveExportFile(filename,format,content){
  // Native picker is the sole path authority; no overwrite, no shell or URL.
  if(typeof filename!=='string'||!path.isAbsolute(filename)||path.extname(filename).toLowerCase()!=='.'+format||
    !['csv','json','html'].includes(format)||typeof content!=='string'||Buffer.byteLength(content,'utf8')>1_000_000)throw Error();
  const temp=path.join(path.dirname(filename),'.project-forge-export-'+randomBytes(16).toString('hex')+'.tmp');
  let handle,created=false;
  try{
    handle=await fs.promises.open(temp,'wx',0o600);created=true;
    await handle.writeFile(content,{encoding:'utf8'});await handle.sync();await handle.close();handle=null;
    // Linking the complete temporary file is an atomic no-overwrite publish.
    await fs.promises.link(temp,filename);
  }finally{
    if(handle)await handle.close().catch(()=>{});
    if(created)await fs.promises.unlink(temp).catch(()=>{});
  }
}
// Serial queue: cancel superseded requests and wait for their completion
// before issuing another helper invocation. Epoch rejects prior-document
// messages and stale responses, including after a panel is reused.
const directProviders=['sdk','vscode','copy'];
const effortChoices=['minimal','low','medium','high','xhigh','max'];
function safePreference(value){
  if(!value||!directProviders.includes(value.provider)||typeof value.identity!=='string'||value.identity.length>1000||
     !safeLabel(value.label,220)||!(value.effort===null||effortChoices.includes(value.effort)))return null;
  if(value.provider==='copy'&&(value.identity!=='copy'||value.effort!==null))return null;
  if(value.provider==='vscode'&&value.effort!==null)return null;
  return {provider:value.provider,identity:value.identity,label:value.label,effort:value.effort};
}
const describePreference=p=>p?{provider:p.provider,label:p.label,effort:p.effort}:null;
const copyPreference={provider:'copy',identity:'copy',label:'Copy to chat (no AI call)',effort:null};
const directModelList=found=>{
  if(!Array.isArray(found))return [];
  const values=found.slice(0,40).filter(m=>m&&typeof m.identity==='string'&&m.identity.length<=1000&&safeLabel(m.label,220))
    .map(m=>({...m,efforts:Array.isArray(m.efforts)?[...new Set(m.efforts.filter(e=>effortChoices.includes(e)))]:[]}));
  return values.filter(m=>values.filter(x=>x.identity===m.identity).length===1&&values.filter(x=>x.label===m.label).length===1);
};
const metricDrilldowns=Object.freeze({cost:['trends','model'],tokens:['model','quality'],calls:['model','session'],
  coverage:['quality','issue'],model:['trends','model'],trends:['model','quality'],workitems:['issue','phase'],
  workflow:['phase','issue'],cumulative:['issue','quality'],budget:['trends','quality'],history:['quality'],cache:['quality'],report:['trends','quality']});
function createController({scope, verify, run=runReport, runAdvice=runRoutingAdvice, copyAdvice=async()=>{throw Error();}, send, confirmPortfolio, fallback, confirmMetadata=async()=>false, fetchMetadata=async()=>{throw Error();}, openIssue=async()=>false,discoverModels=async()=>[],confirmAnalyst=async()=>false,copyAnalyst=async()=>{throw Error();},analystDeadlineMs=60_000,sdk=nativeSdkAnalyst(null),readPreference=async()=>null,writePreference=async()=>{throw Error();},readBudget=async()=>null,writeBudget=async()=>{throw Error();},chooseExport=async()=>null,confirmExport=async()=>false,writeExport=async()=>{throw Error();}}) {
  let epoch='', last=0, generation=0, disposed=false, active=null, pending=Promise.resolve();
  let granted=false, repositories=new Set(), issue=null;
  let lastReport=null,lastRequest=null,lastAdvice=null,sessionScope='',sessionGrants=new Set();
  let analystModels=[],preview=null,exportPreview=null;
  let directModels=[],directProvider=null,directBusy=false,providerInFlight=false,directHistory=null;
  const loadPreference=async()=>safePreference(await readPreference());
  const directDiscover=async provider=>directModelList(provider==='sdk'?await sdk.discover():provider==='vscode'?await discoverModels():[]);

  const clearAnalyst=()=>{analystModels=[];preview=null;directModels=[];directProvider=null;directHistory=null;};
  const clearSelection=()=>{lastReport=null;lastRequest=null;lastAdvice=null;sessionScope='';sessionGrants.clear();clearAnalyst();exportPreview=null;};
  const clearAll=()=>{clearSelection();granted=false;repositories.clear();};
  const analystLimit=()=>Number.isSafeInteger(analystDeadlineMs)&&analystDeadlineMs>0?Math.min(analystDeadlineMs,60_000):60_000;
  const valid = async () => sameScope(scope,await verify());
  function invalidate() {
    generation++;
    if(active) active.abort();
  }
  function post(message) {
    if(!disposed) send(message);
  }
  async function init(selectedIssue=null) {
    invalidate(); epoch=randomBytes(16).toString('hex'); last=0;
    clearAll(); issue=selectedIssue;
    const token=epoch;
    try {
      if(!await valid() || epoch!==token || disposed) throw Error();
      const preference=describePreference(await loadPreference().catch(()=>null));
      if(epoch===token&&!disposed)post({type:'init',epoch:token,repository:scope.repo,issue,preference});
    } catch { if(epoch===token)post({type:'invalidated'}); }
  }
  function receive(message) {
    if(disposed || !message || message.epoch!==epoch || !TOKEN.test(epoch)) return;
    if(exactKeys(message,['type','epoch']) && message.type==='fallback') {
      // The finished report stays on screen, so keep its selection; a loading one is cancelled first.
      const stamp=generation;
      pending=pending.catch(()=>{}).then(async()=>{
        if(disposed||stamp!==generation)return;
        try { if(await valid()&&stamp===generation)await fallback(); }
        catch { post({type:'invalidated'}); }
      });
      return pending;
    }
    if(!Number.isSafeInteger(message.id)||message.id<=last)return;
    if(exactKeys(message,['type','epoch','id']) && message.type==='cancel') {
      last=message.id; invalidate();clearSelection();
      post({type:'state',epoch,id:last,status:'cancelled'}); return;
    }
    if(message.type==='routingCancel'&&exactKeys(message,['type','epoch','id'])){
      last=message.id;invalidate();lastAdvice=null;
      post({type:'routing',epoch,id:last,status:'cancelled'});return;
    }
    const routing=message.type==='routingAdvice'&&exactKeys(message,['type','epoch','id','request']);
    const routingCopy=message.type==='routingCopy'&&exactKeys(message,['type','epoch','id']);
    if(routing||routingCopy){
      last=message.id;invalidate();
      const selected=lastAdvice,stamp=generation,token=epoch,id=last;
      if(routing)lastAdvice=null;
      const current=()=>!disposed&&epoch===token&&stamp===generation;
      const emit=(status,extra={})=>{if(current())post({type:'routing',epoch:token,id,status,...extra});};
      const invalid=()=>{if(current()){clearAll();post({type:'state',epoch:token,id,status:'invalidated'});}};
      pending=pending.catch(()=>{}).then(async()=>{
        if(!current())return;
        const abort=new AbortController();active=abort;
        try{
          if(!await valid()||!current()){invalid();return;}
          if(routingCopy){
            if(!selected){emit('unavailable');return;}
            // Copy only the exact validated last advice, no report or repository data.
            if(!await valid()||!current()){invalid();return;}
            await copyAdvice(JSON.stringify(selected,null,2));emit('copied');return;
          }
          const request=validateRoutingRequest(message.request);
          const advice=parseRoutingAdvice(await runAdvice(scope,request,abort.signal),request);
          if(!current()||abort.signal.aborted)return;
          if(!await valid()||!current()){invalid();return;}
          lastAdvice=advice;emit('ok',{advice});
        }catch{if(current()&&!abort.signal.aborted){lastAdvice=null;emit('unavailable');}}
        finally{if(active===abort)active=null;}
      });
      return pending;
    }
    const budgetLoad=message.type==='budgetLoad'&&exactKeys(message,['type','epoch','id']);
    const budgetSave=message.type==='budgetSave'&&exactKeys(message,['type','epoch','id','target']);
    const exportPrepare=message.type==='exportPreview'&&exactKeys(message,['type','epoch','id','format','includeLabels']);
    const exportSave=message.type==='exportSave'&&exactKeys(message,['type','epoch','id','preview']);
    const exportCancel=message.type==='exportCancel'&&exactKeys(message,['type','epoch','id']);
    if(exportCancel){
      last=message.id;invalidate();exportPreview=null;
      post({type:'export',epoch,id:last,status:'cancelled'});return;
    }
    if(budgetLoad||budgetSave||exportPrepare||exportSave){
      last=message.id;invalidate();clearAnalyst();
      const stored=lastReport,req=lastRequest,stamp=generation,token=epoch,id=last;
      const current=()=>!disposed&&epoch===token&&stamp===generation;
      const isBudget=budgetLoad||budgetSave;
      const chosen=exportSave?exportPreview:null;
      exportPreview=null;
      const emit=(status,extra={})=>{if(current())post({type:isBudget?'budget':'export',epoch:token,id,status,...extra});};
      pending=pending.catch(()=>{}).then(async()=>{
        if(!current())return;
        if(!stored||!req){emit('unavailable');return;}
        const abort=new AbortController();active=abort;
        const stale=()=>{if(current()){clearAll();post({type:'state',epoch:token,id,status:'invalidated'});}};
        // Exact selected evidence, ignoring only the moving current-day endpoint.
        // No extra refresh, AI, GitHub or access to other scopes.
        const signature=r=>JSON.stringify([r.repository,analystContext(r,req),r.rows,r.workspaceCoverage,r.trends,r.modelTrends,
          r.page,r.pageSize,r.hasMore,r.bucketGrain,r.totals,r.priorTotals,r.cumulativeIssueTotals,r.coverage,
          r.window.start,r.window.startLocal,r.window.effectiveStart,r.window.endLocalExclusive.slice(-6),
          r.priorWindow.start,r.priorWindow.startLocal,r.priorWindow.effectiveStart,r.priorWindow.endLocalExclusive.slice(-6),
          r.retentionPolicy??r.retentionDays]);
        const recheck=async()=>{
          if(!current()||!await valid()||!current())return false;
          const query={...req,action:'query'};
          let result;
          try{result=parseReport(await run(scope,query,abort.signal),query,scope.repo);}catch{return false;}
          return current()&&await valid()&&current()&&['ok','partial'].includes(result.status)&&signature(result)===signature(stored);
        };
        try{
          // A target read is a local preference read for the already-validated
          // report; never repeat a potentially expensive analytics query on view.
          if(budgetLoad){
            if(!await valid()||!current()){stale();return;}
          }else if(!await recheck()){stale();return;}
          if(isBudget){
            const key=budgetKey(stored,req);
            if(!key){emit('filtered',{summary:budgetSummary(stored,req,null)});return;}
            let cents;
            if(budgetSave){
              try{cents=message.target===null?null:budgetTarget(message.target);}catch{emit('invalid-target');return;}
              if(!current())return;
              await writeBudget(key,cents);
              if(!current())return;
              emit('saved',{summary:budgetSummary(stored,req,cents)});return;
            }
            cents=await readBudget(key);
            if(current())emit('ok',{summary:budgetSummary(stored,req,cents)});
            return;
          }
          if(exportPrepare){
            let artifact;
            try{
              artifact=buildExport(stored,req,message.format,message.includeLabels);
              if(Buffer.byteLength(artifact.content,'utf8')>1_000_000)throw Error();
            }catch{emit('unsupported');return;}
            exportPreview={token:randomBytes(16).toString('hex'),stored,req,artifact};
            emit('preview',{preview:exportPreview.token,format:artifact.format,content:artifact.content,
              bytes:Buffer.byteLength(artifact.content,'utf8'),rows:artifact.rows,page:artifact.page,hasMore:artifact.hasMore,includeLabels:artifact.includeLabels});return;
          }
          if(!chosen||chosen.token!==message.preview||chosen.stored!==stored||chosen.req!==req){emit('stale-preview');return;}
          const target=await chooseExport(chosen.artifact.format);
          if(!current())return;
          if(!target){emit('cancelled');return;}
          if(!await valid()||!current()){stale();return;}
          const confirmed=await confirmExport({target,format:chosen.artifact.format,bytes:Buffer.byteLength(chosen.artifact.content,'utf8'),
            rows:chosen.artifact.rows,includeLabels:chosen.artifact.includeLabels});
          if(!current())return;
          if(confirmed!==true){emit('cancelled');return;}
          if(!await recheck()){stale();return;}
          if(!current())return;
          await writeExport(target,chosen.artifact.format,chosen.artifact.content);
          if(current())emit('saved');
        }catch{if(current()&&!abort.signal.aborted)emit('unavailable');}
        finally{if(active===abort)active=null;}
      });
      return pending;
    }
    // Stop ends only the in-flight request; analystCancel (panel closed) also forgets the conversation.
    if(exactKeys(message,['type','epoch','id'])&&['analystStop','analystCancel'].includes(message.type)){
      last=message.id;invalidate();preview=null;exportPreview=null;
      if(message.type==='analystCancel')clearAnalyst();
      post({type:'analyst',epoch,id:last,status:'cancelled'});return;
    }
    const directOptions=message.type==='analystOptions'&&exactKeys(message,['type','epoch','id']);
    const directDiscovery=message.type==='analystDiscoverDirect'&&exactKeys(message,['type','epoch','id','provider']);
    const directSave=message.type==='analystSelect'&&exactKeys(message,['type','epoch','id','provider','choice','effort']);
    const directRun=message.type==='analystRun'&&exactKeys(message,['type','epoch','id','metric','mode','question']);
    const directPreview=message.type==='analystContextPreview'&&exactKeys(message,['type','epoch','id','metric','mode','question']);
    if(directOptions||directDiscovery||directSave||directRun||directPreview){
      // A fresh analysis forgets the exchange at click time, even if it is then stopped.
      if(directRun&&message.mode!=='ask')directHistory=null;
      // Ignore duplicate run clicks while an earlier dispatch still owns the
      // provider, even if its UI deadline expired before cleanup finished.
      if(directBusy||providerInFlight){
        if(!directBusy||active?.signal.aborted){last=message.id;post({type:'analyst',epoch,id:last,status:'cleanup-pending'});}
        return;
      }
      last=message.id;invalidate();preview=null;exportPreview=null;directBusy=true;
      const stored=lastReport,req=lastRequest,stamp=generation,token=epoch,id=last;
      const current=()=>!disposed&&epoch===token&&stamp===generation;
      const emit=(status,extra={})=>{if(current())post({type:'analyst',epoch:token,id,status,...extra});};
      pending=pending.catch(()=>{}).then(async()=>{
        if(!current()){directBusy=false;return;}
        if(!stored||!req){emit('unavailable');directBusy=false;return;}
        const abort=new AbortController();active=abort;let expired=false;
        const timer=setTimeout(()=>{expired=true;abort.abort();emit('timeout');},analystLimit());
        const signature=r=>JSON.stringify([r.repository,analystContext(r,req),r.rows,r.workspaceCoverage,r.trends,r.modelTrends,r.cumulativeIssueTotals]);
        const recheck=async()=>{
          if(!current()||abort.signal.aborted||!await valid()||!current())return false;
          const query={...req,action:'query'};
          try{const next=parseReport(await run(scope,query,abort.signal),query,scope.repo);
            return current()&&!abort.signal.aborted&&await valid()&&current()&&['ok','partial'].includes(next.status)&&signature(next)===signature(stored);
          }catch{return false;}
        };
        const invalid=()=>{if(current()&&!expired){clearAll();post({type:'state',epoch:token,id,status:'invalidated'});}};
        try{
          if(!await recheck()){invalid();return;}
          let pref=await loadPreference();
          if(!current()||abort.signal.aborted)return;
          if(directOptions){emit('options',{preference:describePreference(pref),sdkStatus:sdk.status?.()??'native-verification-required'});return;}
          if(directDiscovery){
            if(!directProviders.includes(message.provider)){emit('unavailable');return;}
            directModels=[];directProvider=null;
            if(message.provider==='copy'){directProvider='copy';emit('direct-models',{provider:'copy',models:[],preference:describePreference(pref)});return;}
            const discovered=await abortable(directDiscover(message.provider),abort.signal);
            if(!await recheck()){invalid();return;}
            directProvider=message.provider;directModels=discovered;
            emit('direct-models',{provider:directProvider,models:discovered.map((m,i)=>({choice:String(i),label:m.label,efforts:m.efforts})),
              preference:describePreference(pref),sdkStatus:sdk.status?.()??'native-verification-required'});return;
          }
          if(directSave){
            const previous=pref;
            if(message.provider==='copy'&&message.choice==='copy'&&message.effort===null)pref=copyPreference;
            else{
              const model=message.provider===directProvider&&typeof message.choice==='string'&&/^(0|[1-9][0-9]?)$/.test(message.choice)?directModels[Number(message.choice)]:null;
              if(!model||!(message.effort===null||model.efforts.includes(message.effort))){emit('unavailable');return;}
              pref=safePreference({provider:directProvider,identity:model.identity,label:model.label,effort:message.effort});
            }
            if(!pref||!await recheck()){invalid();return;}
            const changed=pref.provider!==previous?.provider||pref.identity!==previous.identity||pref.effort!==previous.effort;
            await writePreference(pref);
            if(changed)directHistory=null;
            emit('saved',{preference:describePreference(pref),changed});return;
          }
          if(typeof message.metric!=='string'||!Object.hasOwn(analystScopes,message.metric)){emit('invalid-question');return;}
          if(!pref){emit('choose-model',{sdkStatus:sdk.status?.()??'native-verification-required'});return;}
          let target=null;
          if(budgetEligible(req))target=await readBudget(budgetKey(stored,req));
          const historyKey=JSON.stringify([message.metric,pref.provider,pref.identity,pref.effort,signature(stored)]);
          const prior=directHistory?.key===historyKey&&message.mode==='ask'?directHistory.items:[];
          let prompt;
          try{prompt=directAnalystPrompt(stored,req,message.metric,message.mode,message.question,target,prior);}catch{emit('invalid-question');return;}
          if(!await recheck()){invalid();return;}
          if(directPreview){emit('context-preview',{prompt,label:pref.label,effort:pref.effort});return;}
          if(directHistory?.key!==historyKey)directHistory=null;
          if(pref.provider==='copy'){
            await copyAnalyst(prompt);directHistory=null;emit('copied',{prompt,label:pref.label});return;
          }
          const models=await abortable(directDiscover(pref.provider),abort.signal);
          const model=models.find(m=>m.identity===pref.identity&&m.label===pref.label);
          if(!model||pref.effort&&!model.efforts.includes(pref.effort)||pref.provider==='vscode'&&typeof model.send!=='function'){
            emit('unavailable',{preference:describePreference(pref)});return;
          }
          if(!await recheck()){invalid();return;}
          emit('running',{prompt,label:pref.label,effort:pref.effort,metric:analystScopes[message.metric]});
          const onDelta=value=>{
            if(current()&&!abort.signal.aborted){try{emit('stream',{answer:safeAnswer(value),label:pref.label});}catch{}}
          };
          const started=Date.now();
          providerInFlight=true;
          const operation=Promise.resolve().then(()=>pref.provider==='sdk'?sdk.send(model.identity,pref.effort,prompt,abort.signal,onDelta):model.send(prompt,abort.signal,onDelta));
          operation.then(()=>{providerInFlight=false;},()=>{providerInFlight=false;});
          const result=await abortable(operation,abort.signal);
          if(!await recheck()){invalid();return;}
          const answer=safeAnswer(pref.provider==='sdk'?result.answer:result);
          const usage=pref.provider==='sdk'?result.usage:{durationMs:Date.now()-started,actualModels:[],input:null,output:null,cacheRead:null,cacheWrite:null,credits:null,usdEquivalent:null};
          // Keep only one bounded prior exchange in memory; never retain a prompt
          // or an unvalidated provider result across a scope/model change.
          directHistory={key:historyKey,items:[{question:message.mode==='ask'?message.question:message.mode,
            answer:answer.slice(0,2000)}]};
          emit('answer',{answer,label:pref.label,usage,drilldowns:metricDrilldowns[message.metric]});
        }catch(error){if(current()&&!abort.signal.aborted)emit(analystError(error),{sdkStatus:sdk.status?.()??'native-verification-required'});}
        finally{clearTimeout(timer);directBusy=false;if(active===abort)active=null;}
      });
      return pending;
    }
    const discovery=message.type==='analystDiscover'&&exactKeys(message,['type','epoch','id']);
    const preparation=message.type==='analystPreview'&&exactKeys(message,['type','epoch','id','mode','question','choice']);
    const invocation=message.type==='analystInvoke'&&exactKeys(message,['type','epoch','id','preview']);
    if(discovery||preparation||invocation){
      last=message.id;invalidate();exportPreview=null;
      const stored=lastReport,req=lastRequest,stamp=generation,token=epoch,id=last;
      const current=()=>!disposed&&epoch===token&&stamp===generation;
      const emit=(status,extra={})=>{if(current())post({type:'analyst',epoch:token,id,status,...extra});};
      // Consume invocation preview exactly once, even for a denied or failed request.
      const chosen=invocation?preview:null;
      preview=null;
      if(discovery)analystModels=[];
      pending=pending.catch(()=>{}).then(async()=>{
        if(!current())return;
        if(!stored||!req){emit('unavailable');return;}
        const abort=new AbortController();active=abort;
        const invalidateReport=()=>{if(current()){clearAll();post({type:'state',epoch:token,id,status:'invalidated'});}};
        // Re-query locally, without refreshing or disclosing any data. Compare
        // exact selected evidence, not the moving current-day end timestamp.
        const signature=(r)=>JSON.stringify([r.repository,analystContext(r,req),r.rows,r.workspaceCoverage,r.trends,r.modelTrends]);
        const recheck=async()=>{
          if(!current()||!await valid()||!current())return false;
          const query={...req,action:'query'};
          let next;
          try{next=parseReport(await run(scope,query,abort.signal),query,scope.repo);}catch{return false;}
          return current()&&await valid()&&current()&&['ok','partial'].includes(next.status)&&
            signature(next)===signature(stored);
        };
        try{
          if(!await recheck()){invalidateReport();return;}
          if(discovery){
            let found=[],late=false;
            const limit=setTimeout(()=>{late=true;abort.abort();emit('timeout');},analystLimit());
            try{found=await abortable(discoverModels(),abort.signal);}catch(error){if(!late&&current())emit(analystError(error),{models:[],copyAvailable:true});return;}
            finally{clearTimeout(limit);}
            if(late||!current())return;
            if(!await recheck()){invalidateReport();return;}
            if(Array.isArray(found)){
              const identities=new Set();
              for(const m of found.slice(0,40)){
                if(!m||typeof m.identity!=='string'||m.identity.length>1000||identities.has(m.identity)||!safeLabel(m.label,220)||typeof m.send!=='function')continue;
                identities.add(m.identity);analystModels.push(m);
              }
            }
            analystModels=analystModels.filter((m,_,all)=>all.filter(x=>x.label===m.label).length===1);
            emit(analystModels.length?'models':'unavailable',{models:analystModels.map((m,i)=>({choice:String(i),label:m.label,economical:economical(m.label)})),copyAvailable:true});return;
          }
          if(preparation){
            const copy=message.choice==='copy';
            const model=!copy&&typeof message.choice==='string'&&/^(0|[1-9][0-9]?)$/.test(message.choice)?analystModels[Number(message.choice)]:null;
            if(!copy&&!model){emit('unavailable');return;}
            let prompt;
            try{prompt=analystPrompt(stored,req,message.mode,message.question);}catch{emit('invalid-question');return;}
            const label=copy?'Copy to chat (no model call)':model.label;
            preview={token:randomBytes(16).toString('hex'),prompt,label,model,copy,identity:model?.identity,stored,req};
            emit('preview',{preview:preview.token,prompt,label,copy});return;
          }
          if(!chosen||chosen.token!==message.preview||chosen.stored!==stored||chosen.req!==req||
             (!chosen.copy&&(!analystModels.includes(chosen.model)||chosen.model.identity!==chosen.identity||chosen.model.label!==chosen.label))){
            emit('stale-preview');return;
          }
          const consent=await confirmAnalyst({label:chosen.label,prompt:chosen.prompt,copy:chosen.copy});
          if(!current())return;
          if(consent!==true){emit('denied');return;}
          if(!await recheck()){invalidateReport();return;}
          if(!current())return;
          if(chosen.copy){
            await copyAnalyst(chosen.prompt);
            if(current())emit('copied');
            return;
          }
          if(chosen.model.identity!==chosen.identity||chosen.model.label!==chosen.label){emit('stale-preview');return;}
          emit('running');let expired=false;
          const timer=setTimeout(()=>{expired=true;abort.abort();emit('timeout');},analystLimit());
          try{
            const result=await abortable(chosen.model.send(chosen.prompt,abort.signal),abort.signal);
            if(expired||abort.signal.aborted||!current())return;
            if(!await recheck()){invalidateReport();return;}
            if(current()&&!expired&&!abort.signal.aborted)emit('answer',{answer:safeAnswer(result),label:chosen.label});
          }catch(error){if(!expired&&current()&&!abort.signal.aborted)emit(analystError(error));}
          finally{clearTimeout(timer);}
        }catch(error){if(current()&&!abort.signal.aborted)emit(analystError(error));}
        finally{if(active===abort)active=null;}
      });
      return pending;
    }
    // This action never accepts provider endpoints, titles or a repository
    // from the webview. The most recent validated single-repo page is authority.
    const isMetadata=message.type==='metadata'&&exactKeys(message,['type','epoch','id','issues']);
    const isLink=message.type==='openIssue'&&exactKeys(message,['type','epoch','id','issue']);
    if(isMetadata||isLink){
      last=message.id;invalidate();clearAnalyst();exportPreview=null;
      const stored=lastReport,req=lastRequest;
      // A link needs only report membership; a metadata read is limited to displayed rows.
      const selected=selection(stored,isLink?[message.issue]:message.issues);
      const stamp=generation,token=epoch,id=last;
      const current=()=>!disposed&&epoch===token&&stamp===generation;
      const emit=(status,extra={})=>{if(current())post({type:isMetadata?'metadata':'link',epoch:token,id,status,...extra});};
      const invalid=()=>{if(current()){clearAll();post({type:'state',epoch:token,id,status:'invalidated'});}};
      pending=pending.catch(()=>{}).then(async()=>{
        if(!current())return;
        if(!stored||!req||!selected||isLink&&!stored.rows.some(r=>r.repo===selected.repo&&r.issue===message.issue&&Number.isSafeInteger(r.issue))){emit('unavailable');return;}
        const abort=new AbortController();active=abort;
        const recheck=async()=>{
          if(!current()||!await valid()||!current())return false;
          // Revalidate enrollment/selection with the local helper (query only,
          // never refresh); do not send stale or unenrolled identities.
          const query={...req,action:'query'};
          let result;
          try{result=parseReport(await run(scope,query,abort.signal),query,scope.repo);}catch{return false;}
          return current()&&await valid()&&current()&&
            ['ok','partial'].includes(result.status)&&result.repository===stored.repository&&
            JSON.stringify(result.rows)===JSON.stringify(stored.rows)&&
            JSON.stringify(result.workspaceCoverage)===JSON.stringify(stored.workspaceCoverage);
        };
        try {
          if(!await valid()||!current()){invalid();return;}
          if(isMetadata){
            if(!await confirmMetadata(selected)){emit('cancelled');return;}
            if(!current())return;
          }
          if(!await recheck()){invalid();return;}
          if(!current())return;
          if(isLink){
            const opened=await openIssue(issueUrl(selected.repo,message.issue));emit(opened?'ok':'unavailable');return;
          }
          const values=await fetchMetadata(selected);
          if(!current())return;
          if(!await recheck()){invalid();return;}
          emit('ok',{items:values,cohort:cohort(stored,req,values)});
        } catch {if(current()){try{if(!await recheck()){invalid();return;}}catch{invalid();return;}emit('unavailable');}}
        finally{if(active===abort)active=null;}
      });
      return pending;
    }
    if(!exactKeys(message,['type','epoch','id','request'])||message.type!=='report')return;
    last=message.id; invalidate();
    lastReport=null;lastRequest=null;lastAdvice=null;clearAnalyst();exportPreview=null;
    const token=epoch, id=last, stamp=generation;
    const current=()=>!disposed&&epoch===token&&stamp===generation;
    pending=pending.catch(()=>{}).then(async()=>{
      if(!current())return;
      const emit=(status)=>{if(current())post({type:'state',epoch:token,id,status});};
      try {
        const request=validateRequest(message.request,scope.repo,repositories);
        const selectedScope=request.scope==='repository'?scope.repo:request.repository??'*';
        if(selectedScope!==sessionScope){sessionScope=selectedScope;sessionGrants.clear();}
        if('session' in request&&!sessionGrants.has(request.session))throw Error();
        if(!await valid()) {clearAll();emit('invalidated');return;}
        if(!current())return;
        if(request.scope==='portfolio'&&!granted) {
          if('repository' in request)throw Error();
          const accepted=await confirmPortfolio();
          if(!current())return;
          if(!accepted){emit('cancelled');return;}
          if(!await valid()){emit('invalidated');return;}
          if(!current())return;
          granted=true;
        }
        const abort = new AbortController(); active=abort;
        emit('loading');
        let raw;
        try {raw=await run(scope,request,abort.signal);}
        finally {if(active===abort)active=null;}
        if(!current())return;
        const report=parseReport(raw,request,scope.repo);
        if(!await valid()) {clearAll();emit('invalidated');return;}
        if(!current())return;
        if(report.status==='disabled'||report.status==='unavailable'){
          clearAll(); emit(report.status);return;
        }
        if(request.scope==='portfolio'&&!request.repository)
          repositories=new Set(report.workspaceCoverage.map(w=>w.repository));
        sessionGrants=new Set(request.session?[request.session]:[]);
        if(request.group==='session')for(const row of report.rows)sessionGrants.add(row.session);
        lastReport=report;lastRequest=request;
        post({type:'report',epoch:token,id,report});
      } catch {if(current()){clearAll();emit('unavailable');}}
    });
    return pending;
  }
  return {init,receive,invalidate,suspend(){invalidate();epoch='';clearAll();},dispose(){disposed=true;invalidate();epoch='';clearAll();},
    whenIdle:()=>pending};
}

function renderHtml(vscode, webview, dir) {
  const nonce=randomBytes(18).toString('hex');
  const csp=webview.cspSource;
  const files=['cockpit.css','cockpit.js','analytics.js','vendor/echarts.min.js','vendor/tabulator.min.js','vendor/tabulator.min.css'];
  const uri=name=>String(webview.asWebviewUri(vscode.Uri.joinPath(dir,...name.split('/'))));
  // All replacements are fixed packaged assets or the webview-provided source.
  const escaped=s=>String(s).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  let html=fs.readFileSync(path.join(dir.fsPath,'index.html'),'utf8')
    .replaceAll('{{NONCE}}',nonce).replaceAll('{{CSP_SOURCE}}',escaped(csp));
  for(const file of files)html=html.replaceAll('{{'+file+'}}',escaped(uri(file)));
  if(/\{\{[^}]+\}\}/.test(html))throw Error('Incomplete cockpit assets');
  return html;
}

function openCockpit({vscode,context,scope,verify,issue=null,fallback,onDispose,fetchMetadata}) {
  const dir=vscode.Uri.joinPath(context.extensionUri,'cockpit');
  const panel=vscode.window.createWebviewPanel('projectForge.usageCockpit','Usage & Cost Cockpit',
    vscode.ViewColumn.Active,{enableScripts:true,localResourceRoots:[dir],retainContextWhenHidden:false});
  const analyst=nativeAnalyst(vscode),budget=nativeBudgetStore(context.globalState);
  const sdk=nativeSdkAnalyst(context.globalStorageUri?.fsPath);
  const preferenceKey='projectForge.cockpit.analystPreference.v1';
  const ctl=createController({scope,verify,send:m=>{void Promise.resolve(panel.webview.postMessage(m)).catch(()=>{});},fallback,
    fetchMetadata,discoverModels:()=>analyst.discover(),sdk,
    copyAdvice:advice=>vscode.env.clipboard.writeText(advice),
    readPreference:async()=>context.workspaceState.get(preferenceKey,null),
    writePreference:value=>context.workspaceState.update(preferenceKey,value),
    readBudget:key=>budget.read(key),writeBudget:(key,value)=>budget.write(key,value),
    chooseExport:async format=>{
      const uri=await vscode.window.showSaveDialog({
        filters:{'Usage report':[format]},saveLabel:'Choose new local export file'});
      if(!uri)return null;
      if(uri.scheme!=='file'||typeof uri.fsPath!=='string'||!path.isAbsolute(uri.fsPath)||path.extname(uri.fsPath).toLowerCase()!=='.'+format)throw Error();
      return uri.fsPath;
    },
    confirmExport:async v=>await vscode.window.showWarningMessage(
      'Save the exact preview to a new local file?',{modal:true,detail:
        v.target+'\n'+v.format.toUpperCase()+' · '+v.bytes+' bytes · '+v.rows+' returned page rows. '+
        (v.includeLabels?'Includes selected repository and Issue labels. ':'Anonymized labels. ')+'No overwrite, network upload or AI call.'},
      'Save New File')==='Save New File',
    writeExport:saveExportFile,
    copyAnalyst:prompt=>vscode.env.clipboard.writeText(prompt),
    confirmMetadata:async selected=>await vscode.window.showWarningMessage(
      'Read GitHub Issue metadata?',{modal:true,detail:
        selected.repo+' '+selected.issues.map(n=>'#'+n).join(', ')+
        '\nRead only these Issue titles, statuses and closure evidence using existing GitHub access. No cost, raw events or comments are sent.'},
      'Read Metadata')==='Read Metadata',
    openIssue:async url=>await vscode.env.openExternal(vscode.Uri.parse(url)),
    confirmPortfolio:async()=>await vscode.window.showWarningMessage(
      'Show the enrolled workstation portfolio?',{modal:true,detail:
        'Display observed usage from all opted-in projects on this workstation. This does not enroll, upload or refresh other projects.'},
      'Show Portfolio')==='Show Portfolio'});
  let currentIssue=issue, ready=false, closed=false;
  const listeners=[
    panel.webview.onDidReceiveMessage(m=>{
      if(exactKeys(m,['type'])&&m.type==='ready') {ready=true;void ctl.init(currentIssue);}
      else if(panel.visible)void ctl.receive(m);
    }),
    panel.onDidChangeViewState(e=>{
      if(!e.webviewPanel.visible){ctl.suspend();ready=false;}
    }),
    vscode.workspace.onDidChangeWorkspaceFolders(()=>panel.dispose()),
    panel.onDidDispose(()=>{
      closed=true;ctl.dispose();
      for(const item of listeners)item.dispose();
      onDispose?.();
    })
  ];
  try {panel.webview.html=renderHtml(vscode,panel.webview,dir);}
  catch(error){panel.dispose();throw error;}
  return {scope,dispose:()=>panel.dispose(),reveal(selectedIssue=null){
    if(closed)return;
    currentIssue=selectedIssue;panel.reveal(vscode.ViewColumn.Active);
    if(ready)void ctl.init(currentIssue);
  }};
}
module.exports={sameScope,createController,renderHtml,openCockpit,runReport,runRoutingAdvice,nativeAnalyst,nativeBudgetStore,budgetKey,saveExportFile};
