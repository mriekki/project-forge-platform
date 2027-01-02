'use strict';

// UI presentation only. Native project publisher / Deployment Kit owns all effects.
const {spawn,execFile}=require('node:child_process');
const {promisify}=require('node:util');
const {randomBytes}=require('node:crypto');
const {StringDecoder}=require('node:string_decoder');
const execAsync=promisify(execFile);
const REPO=/^[A-Za-z0-9][A-Za-z0-9_.-]*\/[A-Za-z0-9][A-Za-z0-9_.-]*$/;
const SHA=/^[a-f0-9]{40}$/,HASH=/^[a-f0-9]{64}$/;
const IMAGE=/^ghcr\.io\/[a-z0-9][a-z0-9_.-]*\/[a-z0-9][a-z0-9_.-]*@sha256:[a-f0-9]{64}$/;
const REGISTRY=/^ghcr\.io\/[a-z0-9][a-z0-9_.-]*\/[a-z0-9][a-z0-9_.-]*$/;
const ENV=new Set(['local','staging','production']);
const SLUG=/^[a-z0-9][a-z0-9-]{0,62}$/;
const POS=n=>Number.isSafeInteger(n)&&n>0;
const STAGES={'observe':'Observe exact subject','verify-preview':'Revalidate confirmed preview',
  dispatch:'Dispatch existing project publisher','pull-image':'Pull and verify immutable image',
  'replace-app':'Update image setting and replace app only','verify-runtime':'Verify running digest and health'};
const MAX=4*1024*1024;
const statusText=new Set(['PREVIEW','OBSERVED','NOOP','READY','FAILED','DISPATCHED']);

function streamParser(onStage) {
  let pending='',total=0,terminal=null;
  const decoder=new StringDecoder('utf8');
  function line(s){
    if(!s.trim())return;
    const e=JSON.parse(s);
    if(terminal||e?.schemaVersion!==1)throw Error('Invalid native framing');
    if(e.event==='stage'&&Object.hasOwn(STAGES,e.stage)&&['started','completed'].includes(e.state))
      onStage(e.stage,e.state);
    else if(e.event==='result'&&e.report&&typeof e.report==='object'&&statusText.has(e.report.status))
      terminal=e.report;
    else throw Error('Unsupported native event');
  }
  return {push(chunk){
    total+=Buffer.byteLength(chunk);if(total>MAX)throw Error('Native output exceeded bound');
    const lines=(pending+decoder.write(Buffer.from(chunk))).split('\n');pending=lines.pop();
    for(const s of lines)line(s);
  },finish(code){
    pending+=decoder.end();
    if(pending.trim()||!terminal||![0,2].includes(code)||(code===2)!==(terminal.status==='FAILED'))
      throw Error('Native outcome not observed');
    return terminal;
  }};
}
function createTransport(root,helper,deps={}){
  const python=process.platform==='win32'?'python':'python3';
  const argv=['-B',helper,'publish'];
  const options={cwd:root,windowsHide:true,env:{...process.env,GH_PROMPT_DISABLED:'1',
    GIT_TERMINAL_PROMPT:'0',GH_NO_UPDATE_NOTIFIER:'1'}};
  return {
    async supported(){
      try{
        const r=await (deps.publishExec||execAsync)(python,[...argv,'--help'],{...options,timeout:15000,maxBuffer:65536,encoding:'utf8'});
        return r.stdout.includes('--expected-preview')&&r.stdout.includes('--stream')&&r.stdout.includes('deploy-preview');
      }catch{return false;}
    },
    run(action,args,phrase,onStage,onLost){
      return new Promise((resolve,reject)=>{
        const parser=streamParser(onStage), child=(deps.spawnPublish||spawn)(python,
          [...argv,action,...args,'--stream',...(phrase===null?[]:['--confirmation-stdin'])],
          {...options,stdio:[phrase===null?'ignore':'pipe','pipe','pipe']});
        let invalid=false;
        child.stdout.on('data',chunk=>{if(invalid)return;try{parser.push(chunk);}catch{invalid=true;onLost();}});
        child.stderr.on('data',()=>{}); // never surface secret-bearing tool diagnostics.
        child.on('error',()=>reject(Error('Native operation unavailable')));
        child.on('close',code=>{
          try{if(invalid)throw Error('Native outcome uncertain');resolve(parser.finish(code));}
          catch(e){reject(e);}
        });
        if(phrase!==null){child.stdin.on('error',()=>{invalid=true;onLost();});child.stdin.end(phrase+'\n');}
        // Closing the panel never kills a process or grants another apply.
      });
    },
  };
}
function receiptView(r,repo){
  if(!r||r.projectRepository!==repo||r.publisherRecord!=='matched'||!POS(r.publicationRunId)||
      !POS(r.publicationAttempt)||!POS(r.projectCiRunId)||!SHA.test(r.sourceCommit||'')||!IMAGE.test(r.registryImage||'')||
      r.platform!=='linux/amd64')throw Error('Invalid publication receipt projection');
  return {run:r.publicationRunId,attempt:r.publicationAttempt,ci:r.projectCiRunId,commit:r.sourceCommit,
    image:r.registryImage,version:/^[A-Za-z0-9._+-]{1,128}$/.test(r.releaseVersion||'')?r.releaseVersion:null,
    provenance:'GitHub receipt records matched; registry availability and compatibility are separate'};
}
const safeTime=v=>typeof v==='string'&&Number.isFinite(Date.parse(v))?new Date(v).toISOString():null;
function projectReport(raw,repo,selection){
  if(!raw||raw.schemaVersion!==1||!statusText.has(raw.status))throw Error('Malformed native report');
  if(raw.status==='FAILED'){
    const step=Object.hasOwn(STAGES,raw.failedStep)?STAGES[raw.failedStep]:'Observation';
    const safe=typeof raw.nextAction==='string'&&raw.nextAction.length<=200&&
      /^[A-Za-z0-9 .,:;()_/-]+$/.test(raw.nextAction)?raw.nextAction:null;
    const untouched=raw.kind==='deploy'&&raw.desiredChangePossible===false;
    return {status:'FAILED',diagnostic:(step==='Observation'?'':step+' failed. ')+
        (untouched?'The running app and configured image were not changed. ':'')+
        (safe||'Native evidence unavailable; reconcile before another write.'),
      step,desiredChangePossible:raw.desiredChangePossible===true,
      priorImage:IMAGE.test(raw.priorImage||'')?raw.priorImage:null,
      proposedImage:IMAGE.test(raw.proposedImage||'')?raw.proposedImage:null};
  }
  if(raw.kind==='status'){
    if(raw.repository!==repo||raw.writes!==false||!Array.isArray(raw.environments)||raw.environments.length>3)
      throw Error('Invalid workspace status');
    const envs=raw.environments.map(r=>{
      if(!ENV.has(r.name)||r.name!==r.role||!SLUG.test(r.target||'')||
          !['compose-local-v1','compose-ssh-v1'].includes(r.adapter))throw Error('Invalid target');
      return {name:r.name,target:r.target,adapter:r.adapter};
    });
    if(new Set(envs.map(x=>x.name)).size!==envs.length)throw Error('Duplicate env');
    return {status:'OBSERVED',kind:'status',environments:envs,pending:raw.pendingIntent===true,
      pendingCommit:raw.pending?.repository===repo&&SHA.test(raw.pending.sourceCommit||'')?raw.pending.sourceCommit:null};
  }
  if(raw.kind==='publish'){
    if(raw.repository!==repo||!SHA.test(raw.sourceCommit||'')||!POS(raw.ciRunId)||
        !POS(raw.ciAttempt)||!REGISTRY.test(raw.destination||'')||raw.platform!=='linux/amd64'||
        typeof raw.actor!=='string'||raw.actor!==repo.split('/')[0])throw Error('Invalid publisher subject');
    const confirm=/^PUBLISH PRIVATE [A-Z0-9][A-Z0-9 -]{0,79} IMAGE$/.test(raw.confirmation||'')?raw.confirmation:null;
    return {kind:'publish',status:raw.status,commit:raw.sourceCommit,ci:raw.ciRunId,ciAttempt:raw.ciAttempt,
      destination:raw.destination,platform:raw.platform,actor:raw.actor,pending:raw.pendingIntent===true,
      digest:HASH.test(raw.previewDigest||'')?raw.previewDigest:null,confirmation:confirm,
      canApply:raw.status==='PREVIEW'&&raw.writes===false&&raw.canApply===true&&!!confirm&&HASH.test(raw.previewDigest||'')};
  }
  if(raw.kind==='receipt'){
    const receipt=receiptView(raw.receipt,repo);
    if(receipt.run!==selection.run)throw Error('Wrong receipt run');
    const confirm='RECONCILE PUBLICATION '+receipt.run;
    return {kind:'receipt',status:'OBSERVED',receipt,digest:HASH.test(raw.previewDigest||'')?raw.previewDigest:null,
      canReconcile:raw.canReconcile===true&&raw.writes===false&&raw.confirmation===confirm&&HASH.test(raw.previewDigest||''),
      confirmation:confirm};
  }
  if(raw.kind==='deploy'||raw.status==='OBSERVED'&&raw.scope){
    const scope=raw.scope;
    if(!scope||scope.ownerRepo!==repo||scope.environment!==selection.env||!SLUG.test(scope.target||'')||
      !IMAGE.test(scope.currentImage||'')||!HASH.test(scope.configHash||'')||!HASH.test(scope.mountIdentity||''))
      throw Error('Wrong deployment subject');
    const details={kind:'deploy',status:raw.status,env:scope.environment,target:scope.target,
      currentImage:scope.currentImage,desiredImage:IMAGE.test(scope.desiredImage||'')?scope.desiredImage:null,
      containerRunning:scope.containerRunning===true,healthy:scope.healthy===true,
      configHash:scope.configHash,mountIdentity:scope.mountIdentity,
      runtimeDigest:HASH.test(raw.runtimeDigest||'')?raw.runtimeDigest:null};
    if(raw.status==='OBSERVED')return details;
    if(raw.publicationRunId!==selection.run||!IMAGE.test(raw.proposedImage||''))
      throw Error('Wrong deployment receipt');
    const expected='DEPLOY '+scope.environment.toUpperCase()+' '+raw.proposedImage;
    const accepted=raw.confirmation===expected;
    const evidence=raw.evidence||{};
    const replaced=raw.status==='READY'&&IMAGE.test(raw.observed?.currentImage||'');
    return {...details,
      // After a verified replacement, show what is running now and what it replaced.
      ...(replaced?{currentImage:raw.observed.currentImage,desiredImage:raw.observed.currentImage,previousImage:details.currentImage}:{}),
      proposedImage:raw.proposedImage,run:raw.publicationRunId,
      backupCreatedAt:safeTime(evidence.backupCreatedAt),rollbackImage:IMAGE.test(evidence.rollbackImage||'')?evidence.rollbackImage:null,
      recoveryNote:raw.recovery===true&&!replaced?'Restores the known-good image after a failed or unhealthy update':null,
      rollbackAvailability:raw.rollbackRun===undefined||replaced?null:POS(raw.rollbackRun)?'Publisher run '+raw.rollbackRun:
        'Manual only: no verified receipt for the running image',
      schemaFingerprint:HASH.test(evidence.schemaFingerprint||'')?evidence.schemaFingerprint:null,
      digest:HASH.test(raw.previewDigest||'')?raw.previewDigest:null,confirmation:accepted?expected:null,
      canApply:raw.status==='PREVIEW'&&raw.writes===false&&raw.canApply===true&&accepted&&HASH.test(raw.previewDigest||''),
      acceptance:raw.status==='READY'?'Pending human checks (sign-in, sync, backup and route)':null,
      observedImage:raw.status==='READY'&&IMAGE.test(raw.observed?.currentImage||'')?raw.observed.currentImage:null};
  }
  throw Error('Unsupported native report');
}
function client(sharedFactory){
  const vscode=acquireVsCodeApi(),$=id=>document.getElementById(id),shared=sharedFactory(vscode);
  let state=null;
  const post=(type,extra={})=>vscode.postMessage({type,...extra});
  const set=(id,value)=>$(id).textContent=value??'';
  function detail(label,value){if(value===undefined||value===null)return;
    const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;dd.textContent=String(value);$('evidence').append(dt,dd);}
  function render(model){
    state=model;const v=model.view||{};
    set('workspace',model.repo);
    set('headline',model.busy?'Native operation in progress':({PREVIEW:'Review the exact preview',OBSERVED:'Read-only observation',
      NOOP:'Image already selected',READY:'App replaced — human acceptance pending',FAILED:'Needs attention',
      DISPATCHED:'Publication dispatched — observe exact run'}[v.status]||'Discovering workspace'));
    set('notice',model.notice||(v.desiredChangePossible?'Desired image configuration may have changed. Observe the native target before any retry. ': '')+(v.kind==='status'&&v.pending?'A publication is pending. Verify its receipt, or if its run failed use the publish failed-run command. ':'')+(v.kind==='publish'&&v.status==='PREVIEW'&&!v.canApply?(v.pending?'A publication is already pending. Verify its receipt first. ':'This commit already has a publication run. Nothing new can be dispatched. '):'')+(v.diagnostic||v.acceptance||'Publication and deployment are separate actions.'));
    set('step',model.phase||v.step||'No write stage observed');
    $('evidence').replaceChildren();
    for(const [label,key] of [['Source commit','commit'],['CI run','ci'],['CI attempt','ciAttempt'],['Publisher','actor'],
        ['Registry destination','destination'],['Platform','platform'],['Target','target'],['Current image','currentImage'],
        ['Configured desired image','desiredImage'],['Replaced image','previousImage'],['Previously configured image','priorImage'],['Container running','containerRunning'],['Proposed image','proposedImage'],['Observed image','observedImage'],['Known-good prior digest','rollbackImage'],['Cockpit rollback','rollbackAvailability'],['Recovery','recoveryNote'],
        ['Backup evidence date','backupCreatedAt'],['Schema fingerprint','schemaFingerprint'],['Config identity','configHash'],
        ['Mount identity','mountIdentity'],['Runtime evidence binding','runtimeDigest'],['Reviewed preview digest','digest']]) detail(label,v[key]);
    if(v.receipt)for(const [label,key] of [['Publisher run','run'],['Attempt','attempt'],['CI run','ci'],['Source commit','commit'],
        ['Published digest','image'],['App version','version'],['Evidence','provenance']])detail(label,v.receipt[key]);
    const env=$('environment'), selected=env.value;
    env.replaceChildren();
    const blank=document.createElement('option');blank.value='';blank.textContent='Choose configured environment';env.append(blank);
    for(const item of model.environments||[]){const opt=document.createElement('option');opt.value=item.name;
      opt.textContent=item.name+' · '+item.target;env.append(opt);}
    env.value=model.env||selected||'';if(!Array.from(env.options).some(o=>o.value===env.value))env.value='';
    if(model.run)$('run').value=String(model.run);
    $('publishApply').hidden=!(v.kind==='publish'&&v.canApply);$('publishApply').disabled=model.busy;
    $('deployApply').hidden=!(v.kind==='deploy'&&v.canApply);$('deployApply').disabled=model.busy;
    $('reconcile').hidden=!v.canReconcile;$('reconcile').disabled=model.busy;
    for(const id of ['refresh','publishPreview','selectReceipt','environmentStatus','deployPreview','run','environment'])
      $(id).disabled=model.busy;
    $('deployPreview').disabled=model.busy||!model.receipt;
    $('environmentStatus').disabled=model.busy||!env.value;
    set('stages',(model.completed||[]).join(' · ')||'No completed stages observed');
    const progress=$('progress');
    if(model.busy)progress.removeAttribute('value');else progress.value=0;progress.hidden=!model.busy;
  }
  for(const id of ['refresh','publishPreview','publishApply','selectReceipt','environmentStatus','deployPreview','deployApply','reconcile']){
    $(id).addEventListener('click',()=>post(id,{run:$('run').value,env:$('environment').value}));
  }
  $('environment').addEventListener('change',()=>{post('selection',{env:$('environment').value,run:$('run').value});});
  $('run').addEventListener('change',()=>post('selection',{env:$('environment').value,run:$('run').value}));
  window.addEventListener('message',({data})=>{
    if(data.type==='model')render(data.model);
    if(data.type==='workflowSnapshot')shared.render(data.snapshot);
    if(data.type==='activity')shared.activity(data.message,data.kind);
    if(data.type==='history'){$('log').replaceChildren();for(const row of data.rows)shared.activity(row.message,row.kind);}
  });
  post('ready');
}
function renderHtml(operational){
  const nonce=randomBytes(18).toString('base64');
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"
  content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}';"><title>Publish Cockpit</title>
  <style nonce="${nonce}">${operational.styles}
  body{padding:16px;margin:0;font:var(--vscode-font-size,13px) var(--vscode-font-family,sans-serif);color:var(--vscode-foreground);background:var(--vscode-editor-background);line-height:1.5}
  h1{font-size:20px}h2{font-size:15px;margin:0 0 6px}section,details{border:1px solid var(--vscode-widget-border,#555);padding:12px;margin:12px 0;border-radius:6px;background:var(--vscode-editorWidget-background)}
  .actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}button{background:var(--vscode-button-background);color:var(--vscode-button-foreground);border:1px solid var(--vscode-button-border,transparent);padding:7px 12px;border-radius:3px;cursor:pointer}button:disabled{opacity:.55;cursor:default}button.secondary{background:var(--vscode-button-secondaryBackground);color:var(--vscode-button-secondaryForeground)}
  input,select{background:var(--vscode-input-background);color:var(--vscode-input-foreground);border:1px solid var(--vscode-input-border,#555);padding:6px;max-width:100%}button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid var(--vscode-focusBorder)}
  dt{font-weight:600}dd{margin:0 0 8px;overflow-wrap:anywhere}progress{width:100%}#log{max-height:260px;overflow:auto}.log-row{padding:3px 0;overflow-wrap:anywhere}#notice,#step{overflow-wrap:anywhere}small{color:var(--vscode-descriptionForeground)}@media(max-width:480px){body{padding:9px}.actions{align-items:stretch;flex-direction:column}}
  @media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
  </style></head><body><h1>Publish Cockpit</h1><small id="workspace"></small><h2 id="headline" role="status" aria-live="polite">Discovering workspace</h2><p id="notice" role="status"></p>
  <button id="refresh" class="secondary">Refresh status</button>
  <section><h2>Publish private image</h2><p>Verify the current default branch and its qualifying CI.</p><div class="actions">
  <button id="publishPreview">Preview publication</button><button id="publishApply" hidden>Publish image</button></div></section>
  ${operational.markup}
  <section><h2>Deploy verified image</h2><label for="run">Exact publisher run ID</label><div class="actions"><input id="run" inputmode="numeric" type="text" maxlength="16"><button id="selectReceipt" class="secondary">Verify receipt</button><button id="reconcile" hidden>Reconcile pending dispatch</button></div>
  <label for="environment">Environment</label><div class="actions"><select id="environment"><option value="">Choose configured environment</option></select><button id="environmentStatus" class="secondary">Observe target</button><button id="deployPreview">Preview deployment</button><button id="deployApply" hidden>Deploy image</button></div></section>
  <section><h2>Verified evidence</h2><dl id="evidence"></dl></section>
  <section><h2>Current stage</h2><p id="step" role="status" aria-live="polite"></p><progress id="progress" aria-label="Observed native progress" hidden></progress><small id="stages"></small></section>
  <details open><summary>Live Activity</summary><div id="log" role="log" aria-live="polite"></div></details>
  <script nonce="${nonce}">(${client.toString()})(${operational.createOperationalClient.toString()});</script></body></html>`;
}
function createController({vscode,transport,operational,verifyRoot,repo,read,entry}){
  const state=entry||{busy:false,environments:[],history:[],completed:[],view:null,run:null,env:null,receipt:null};
  let observer=null,panel=null,post=null;
  const publish=()=>state.post?.({type:'model',model:{repo,busy:state.busy,environments:state.environments,
    view:state.view,run:state.run,env:state.env,receipt:!!state.receipt,notice:state.notice,completed:state.completed,phase:state.phase}});
  function activity(message,kind='info'){state.history.push({message,kind});if(state.history.length>200)state.history.shift();
    state.post?.({type:'activity',message,kind});}
  function stage(name,status){state.phase=STAGES[name]+' — '+status;if(status==='completed'&&!state.completed.includes(STAGES[name]))state.completed.push(STAGES[name]);activity(state.phase,status==='completed'?'ok':'step');publish();}
  const lost=()=>{state.notice='Observation interrupted. Do not retry while the native operation may be running.';publish();};
  function monitor(commit,ci){
    if(!SHA.test(commit||''))return;
    const contexts=[{repo,head:commit,event:'workflow_dispatch',workflow:'.github/workflows/publish-image.yml',phase:'Publish image',discover:true}];
    if(POS(ci))contexts.push({repo,head:commit,event:'push',workflow:'.github/workflows/ci.yml',phase:'Project qualification',runIds:[ci]});
    state.monitor={commit,ci};observer?.setContexts(repo+'|'+commit,contexts);
  }
  function selection(msg){
    const env=ENV.has(msg.env)&&state.environments.some(x=>x.name===msg.env)?msg.env:null;
    const run=typeof msg.run==='string'&&/^[1-9]\d{0,15}$/.test(msg.run)&&POS(Number(msg.run))?Number(msg.run):null;
    if(run!==state.run)state.receipt=null;
    if(run!==state.run||env!==state.env){state.view=null;state.env=env;state.run=run;publish();}
  }
  async function operation(action,args=[],phrase=null){
    await verifyRoot();
    const raw=await transport.run(action,args,phrase,stage,lost);
    await verifyRoot();
    return projectReport(raw,repo,{env:state.env,run:state.run});
  }
  async function inspect(action,msg){
    if(state.busy)return;
    if(!['refresh','publishPreview'].includes(action))selection(msg);
    state.busy=true;state.completed=[];state.notice='';state.phase='';state.view=null;publish();
    try{
      if(action==='refresh'){
        if(!await transport.supported())throw Error('Unsupported helper');
        const v=await operation('status');state.view=v;
        if(v.kind==='status'){state.environments=v.environments;if(!state.environments.some(x=>x.name===state.env))state.env=null;
          if(v.pendingCommit)monitor(v.pendingCommit);state.receipt=null;}
      }else if(action==='publishPreview'){
        const v=await operation('publish-preview');state.view=v;if(v.kind==='publish')monitor(v.commit,v.ci);
      }else if(action==='selectReceipt'&&POS(state.run)){
        const v=await operation('receipt',['--run-id',String(state.run)]);state.view=v;
        state.receipt=v.kind==='receipt'?v.receipt:null;if(state.receipt)monitor(state.receipt.commit,state.receipt.ci);
      }else if(action==='environmentStatus'&&state.env){
        state.view=await operation('environment-status',['--environment',state.env]);
      }else if(action==='deployPreview'&&state.receipt?.run===state.run&&state.env){
        state.view=await operation('deploy-preview',['--run-id',String(state.run),'--environment',state.env]);
      }else throw Error('Select exact receipt and environment');
      activity('Observed native status: '+state.view.status,state.view.status==='FAILED'?'err':'ok');
    }catch{state.view={status:'FAILED',diagnostic:'Native helper, exact target or evidence unavailable. Refresh; older helpers require Project Forge update.'};}
    finally{state.busy=false;publish();}
  }
  async function apply(action){
    const before=state.view;
    if(state.busy||!before||!(action==='reconcile'?before.canReconcile:before.canApply))return;
    if(action==='publishApply'&&before.kind!=='publish'||action==='deployApply'&&before.kind!=='deploy'||action==='reconcile'&&before.kind!=='receipt')return;
    const confirmed=state.post;state.busy=true;state.completed=[];state.phase='';state.notice='';publish();
    let authorized=false;
    try{
      await verifyRoot();
      const detail=before.kind==='publish'?('Commit: '+before.commit+'\nCI run: '+before.ci+'\nDestination: '+before.destination):
        before.kind==='deploy'?('Environment: '+before.env+'\nTarget: '+before.target+'\nCurrent: '+before.currentImage+'\nProposed: '+before.proposedImage+'\nBackup: '+before.backupCreatedAt+'\nRollback: '+before.rollbackImage+(before.rollbackAvailability?'\nCockpit rollback: '+before.rollbackAvailability:'')+(before.recoveryNote?'\nRecovery: '+before.recoveryNote:'')):('Receipt run: '+before.receipt.run);
      const yes=await vscode.window.showInformationMessage('Review this exact '+(action==='reconcile'?'reconciliation':before.kind)+'?',{modal:true,
        detail:detail+'\nPreview digest: '+before.digest},'Continue to confirmation');
      if(yes!=='Continue to confirmation'||state.post!==confirmed)return;
      const phrase=await vscode.window.showInputBox({title:'Type exact owner confirmation',prompt:before.confirmation,ignoreFocusOut:true});
      if(phrase!==before.confirmation||state.post!==confirmed){
        if(phrase!==undefined&&state.post===confirmed)state.notice='Confirmation did not match. Nothing was sent.';
        return;
      }
      await verifyRoot();authorized=true;state.view={...before,canApply:false,canReconcile:false};publish();
      const args=['--expected-preview',before.digest];
      if(action!=='publishApply')args.push('--run-id',String(state.run));
      if(action==='deployApply')args.push('--environment',state.env);
      const result=await operation(({publishApply:'publish-apply',deployApply:'deploy-apply',reconcile:'reconcile'})[action],args,phrase);
      // Any failure/uncertainty requires fresh evidence before an action.
      state.view={...result,canApply:false,canReconcile:false};
      if(result.status==='FAILED')state.phase=result.step+' — failed';
      if(result.kind==='publish')monitor(result.commit,result.ci);
      if(result.kind==='receipt')state.receipt=result.receipt;
      activity('Native result: '+result.status,result.status==='FAILED'?'err':'ok');
    }catch{state.view={status:'FAILED',diagnostic:authorized?'Native write outcome unknown; reconcile exact subject before retrying.':'Confirmation or workspace unavailable; refresh.'};}
    finally{state.busy=false;publish();}
  }
  return {state,attach(next){
    panel=next;post=msg=>{try{void Promise.resolve(panel.webview.postMessage(msg)).catch(()=>{});}catch{}};
    const current=post;state.post=current;
    observer=operational.createWorkflowObserver({read,allowedRepos:[repo],post:current});
    panel.webview.html=renderHtml(operational);
    panel.webview.onDidReceiveMessage(async msg=>{
      if(state.post!==current)return;
      if(msg?.type==='ready'){current({type:'history',rows:state.history});publish();if(state.monitor)monitor(state.monitor.commit,state.monitor.ci);if(!state.busy)await inspect('refresh',msg);}
      else if(msg?.type==='openWorkflowLink'){const url=observer.link(msg.key);if(url){await verifyRoot();await vscode.env.openExternal(vscode.Uri.parse(url));}}
      else if(msg?.type==='selection'&&!state.busy)selection(msg);
      else if(['refresh','publishPreview','selectReceipt','environmentStatus','deployPreview'].includes(msg?.type))await inspect(msg.type,msg);
      else if(['publishApply','deployApply','reconcile'].includes(msg?.type))await apply(msg.type);
    });
    panel.onDidChangeViewState?.(event=>observer.setVisible(event.webviewPanel.visible));
    panel.onDidDispose(()=>{observer.dispose();if(state.post===current)state.post=null;});
  }};
}
module.exports={createTransport,streamParser,projectReport,renderHtml,createController};
