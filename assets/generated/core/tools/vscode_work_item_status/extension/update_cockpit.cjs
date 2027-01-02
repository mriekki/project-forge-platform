'use strict';

// Local package update presentation only. The native update-workflow owns every write.
const {spawn, execFile} = require('child_process');
const {promisify} = require('util');
const {randomBytes} = require('crypto');
const {StringDecoder} = require('string_decoder');
const execAsync = promisify(execFile);
const MAX_OUTPUT = 8 * 1024 * 1024;
const STAGES = Object.freeze({
  observe: 'Verify package and reconstruct preview',
  prepare_branch: 'Prepare dedicated update branch',
  apply_package: 'Apply verified package',
  migrate_consumer: 'Apply consumer migrations',
  apply_readiness: 'Check workstation readiness',
  verify_update: 'Verify candidate and declared tests',
  commit_and_receipt: 'Create verified commit and receipt',
});
const WRITE_STAGES = Object.keys(STAGES).slice(1);
const VERSION = /^\d+\.\d+\.\d+$/;
const SHA = /^[a-f0-9]{40}$/;
const DIGEST = /^[a-f0-9]{64}$/;
const INTEGRITY = /^sha512-[A-Za-z0-9+/]{86}==$/;
const REPO = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const LABEL = /^[a-z0-9-]{1,100}$/;

function safePath(value) {
  return typeof value === 'string' && value.length > 0 && value.length <= 1024 &&
    !/[\\\x00-\x1f\x7f]/.test(value) && !value.startsWith('/') &&
    value.split('/').every(part => part && part !== '.' && part !== '..');
}

function failureText(raw, stage) {
  const error = typeof raw?.error === 'string' ? raw.error : '';
  if (/preview changed|checkout changed|file state changed|integrity differs/i.test(error))
    return 'Reviewed update evidence changed. Refresh and confirm again.';
  if (/another package update|coordinate update|coordination/i.test(error))
    return 'An update may already be active. Wait for it to finish, then refresh.';
  if (/unrelated|dirty|worktree|git operation/i.test(error))
    return 'Workspace changes or another worktree prevent the update. Inspect the workspace before retrying.';
  if (/local main|origin\/main|live origin/i.test(error))
    return 'Local and live main are not aligned. Reconcile before retrying.';
  if (/baseline|profile/i.test(error)) return 'Managed baseline or profile verification failed.';
  if (/package|registry|published|provenance/i.test(error)) return 'Verified package or publication evidence is unavailable.';
  return 'Could not complete ' + (STAGES[stage] || 'update observation') + '. Inspect the existing CLI status and retry the pinned target.';
}

function sanitizeReport(raw, capable) {
  const failedStep = Object.hasOwn(STAGES, raw?.failedStep) ? raw.failedStep : null;
  if (raw?.status === 'FAILED') return {
    status: 'FAILED', failedStep, diagnostic: failureText(raw, failedStep),
    completedSteps: Array.isArray(raw.completedSteps) ? WRITE_STAGES.filter(s => raw.completedSteps.includes(s)) : [],
    version: VERSION.test(raw.version || '') ? raw.version : null,
    integrity: INTEGRITY.test(raw.integrity || '') ? raw.integrity : null,
    canApply: false, canDeliver: false,
  };
  if (!raw || !['PREVIEW', 'NOOP', 'READY'].includes(raw.status) || !VERSION.test(raw.version || '') ||
      !INTEGRITY.test(raw.integrity || '') || raw.subject !== 'pf-update-' + raw.version ||
      raw.branch !== 'work/project-forge-update-' + raw.version || !SHA.test(raw.publicCommit || '') ||
      !SHA.test(raw.base || '') || !SHA.test(raw.head || '') || !REPO.test(raw.repo || '') ||
      !Array.isArray(raw.operations) || raw.operations.length > 10000)
    throw Error('Invalid update status response');
  const seen = new Set();
  const operations = raw.operations.map(row => {
    if (!safePath(row?.path) || seen.has(row.path) || !['add', 'modify', 'delete'].includes(row.operation))
      throw Error('Invalid update path projection');
    seen.add(row.path);
    const component = raw.operationComponents?.[row.path];
    return {path: row.path, operation: row.operation,
      component: LABEL.test(component || '') ? component : 'unclassified'};
  });
  const counts = Object.fromEntries(['add', 'modify', 'delete'].map(op => [op, operations.filter(r => r.operation === op).length]));
  const components = Array.isArray(raw.componentRevisions) ? raw.componentRevisions.slice(0, 100).filter(row =>
    LABEL.test(row?.component || '') && SHA.test(row?.after || '')).map(row => ({
      component: row.component, before: SHA.test(row.before || '') ? row.before : null, after: row.after,
    })) : [];
  const fileState = value => value === null ? null :
    DIGEST.test(value?.sha256 || '') && ['100644', '100755'].includes(value?.mode)
      ? {sha256: value.sha256, mode: value.mode} : undefined;
  const baselineDeltas = Array.isArray(raw.baselineDeltas) ? raw.baselineDeltas.slice(0, 20).flatMap(row => {
    const before = fileState(row?.before), after = fileState(row?.after);
    return safePath(row?.path) && before !== undefined && after !== undefined ? [{path: row.path, before, after}] : [];
  }) : [];
  const bound = capable === true && raw.previewSchemaVersion === 1 && DIGEST.test(raw.previewDigest || '') &&
    DIGEST.test(raw.workspaceId || '') && SHA.test(raw.checkoutHead || '') &&
    ['main', raw.branch].includes(raw.checkoutBranch) && VERSION.test(raw.installedVersion || '') &&
    LABEL.test(raw.profile || '') && raw.operationCounts?.add === counts.add &&
    raw.operationCounts?.modify === counts.modify && raw.operationCounts?.delete === counts.delete;
  const receipt = raw.verifiedReceipt;
  const canDeliver = bound && raw.status === 'READY' && receipt?.kind === 'package-update' &&
    ['subject', 'repo', 'branch', 'base', 'head', 'integrity'].every(k => receipt[k] === raw[k]);
  return {
    status: raw.status, version: raw.version, integrity: raw.integrity, subject: raw.subject, repo: raw.repo,
    base: raw.base, head: raw.head, publicCommit: raw.publicCommit, branch: raw.branch, resumable: raw.resumable === true,
    stableVersion: VERSION.test(raw.stableVersion || '') ? raw.stableVersion : null,
    installedVersion: VERSION.test(raw.installedVersion || '') ? raw.installedVersion : null,
    profile: LABEL.test(raw.profile || '') ? raw.profile : null,
    checkoutBranch: ['main', raw.branch].includes(raw.checkoutBranch) ? raw.checkoutBranch : null,
    checkoutHead: SHA.test(raw.checkoutHead || '') ? raw.checkoutHead : null,
    previewDigest: bound ? raw.previewDigest : null, workspaceId: bound ? raw.workspaceId : null,
    counts, operations, components, baselineDeltas,
    completedSteps: Array.isArray(raw.completedSteps) ? WRITE_STAGES.filter(s => raw.completedSteps.includes(s)) : [],
    canApply: bound && raw.status === 'PREVIEW' && raw.writes === false, canDeliver,
    legacy: !bound, reload: canDeliver && (raw.readiness?.reloadRequired === true || raw.readiness?.reloadSuggested === true),
  };
}

function sameApplySubject(before, after) {
  return !!before && !!after && ['version', 'integrity', 'subject', 'repo', 'branch', 'base',
    'workspaceId', 'previewDigest', 'publicCommit'].every(key => before[key] === after[key]);
}

function createStreamParser(onStage) {
  const decoder = new StringDecoder('utf8');
  let pending = '', total = 0, terminal = null;
  const line = raw => {
    if (!raw.trim()) return;
    const event = JSON.parse(raw);
    if (terminal || event?.schemaVersion !== 1) throw Error('Invalid update stream framing');
    if (event.event === 'result' && event.report && typeof event.report === 'object') terminal = event.report;
    else if (event.event === 'stage' && Object.hasOwn(STAGES,event.stage) &&
        ['started','completed'].includes(event.state)) onStage(event.stage,event.state);
    else throw Error('Invalid update stage event');
  };
  return {
    push(buffer) {
      total += Buffer.byteLength(buffer);
      if (total > MAX_OUTPUT) throw Error('Update stream exceeded output bound');
      const rows = (pending + decoder.write(Buffer.from(buffer))).split('\n');
      pending = rows.pop();
      for (const row of rows) line(row);
    },
    finish(code) {
      pending += decoder.end();
      if (pending.trim() || !terminal || ![0,2].includes(code) ||
          (code === 2) !== (terminal.status === 'FAILED')) throw Error('Update process ended without verified result');
      return terminal;
    },
  };
}

function processOptions(root) {
  return {cwd:root, windowsHide:true, env:{...process.env, GH_PROMPT_DISABLED:'1',
    GIT_TERMINAL_PROMPT:'0', GH_NO_UPDATE_NOTIFIER:'1'}};
}
function createUpdateTransport(root, helper, deps={}) {
  const python=process.platform==='win32'?'python':'python3';
  const argv=['-B',helper,'update-workflow'];
  const execute=deps.updateExec || execAsync;
  const stream=deps.spawnUpdate || spawn;
  async function buffered(args, timeout) {
    try {
      return (await execute(python,[...argv,...args],{...processOptions(root),encoding:'utf8',timeout,maxBuffer:MAX_OUTPUT})).stdout;
    } catch(error) {
      // Legacy status can return a structured failure. Never use its stderr as UI copy.
      if(typeof error.stdout==='string' && error.stdout.length<=MAX_OUTPUT) return error.stdout;
      throw Error('Update status unavailable');
    }
  }
  return {
    async supportsPreview() {
      const help=await buffered(['--help'],15000);
      return /(?:^|\s)--stream(?:\s|,|\]|$)/m.test(help) &&
             /(?:^|\s)--expected-preview(?:\s|,|\]|$)/m.test(help);
    },
    async legacyStatus(version) {
      return JSON.parse(await buffered(['--status','--json',...(version?['--version',version]:[])],1800000));
    },
    stream(args,onStage,onLost) {
      return new Promise((resolve,reject)=>{
        let invalid=false;
        const parser=createStreamParser(onStage);
        const child=stream(python,[...argv,...args,'--stream'],{...processOptions(root),stdio:['ignore','pipe','pipe']});
        child.stdout.on('data',chunk=>{
          if(invalid)return;
          try{parser.push(chunk);}catch{invalid=true;onLost();}
        });
        child.stderr.on('data',()=>{}); // Drain, don't surface raw diagnostics.
        child.on('error',()=>reject(Error('Update process could not be observed')));
        child.on('close',code=>{
          try{if(invalid)throw Error('Update result unavailable; refresh before retrying');resolve(parser.finish(code));}
          catch(error){reject(error);}
        });
        // Do not kill a write operation on view disposal, malformed events, or timeout.
      });
    },
  };
}

function updateClient(operationalFactory) {
  const vscode=acquireVsCodeApi(), $=id=>document.getElementById(id);
  const operational=operationalFactory(vscode);
  let model=null, filter='', tick=null;
  const set=(id,text)=>{$(id).textContent=text||'';};
  const post=type=>vscode.postMessage({type});
  function renderFiles(){
    const box=$('files');box.replaceChildren();
    const rows=(model?.view?.operations||[]).filter(r=>(r.path+' '+r.component+' '+r.operation).toLowerCase().includes(filter));
    set('fileMatches',rows.length+' matching paths');
    for(const row of rows.slice(0,500)){
      const item=document.createElement('div');item.className='file-row';
      const tag=document.createElement('span');tag.className='file-tag '+row.operation;tag.textContent=row.operation;
      const path=document.createElement('span');path.textContent=row.path;
      const group=document.createElement('small');group.textContent=row.component;
      item.append(tag,path,group);box.appendChild(item);
    }
    if(rows.length>500){const note=document.createElement('p');note.textContent='Showing 500 paths. Refine the search to inspect remaining paths.';box.appendChild(note);}
  }
  function elapsed(){
    const sec=model?.startedAt?Math.max(0,Math.floor(((model.busy?Date.now():model.endedAt||Date.now())-model.startedAt)/1000)):0;
    set('elapsed',model?.startedAt?Math.floor(sec/60)+'m '+sec%60+'s':'');
  }
  function render(next){
    model=next;const v=next.view||{}, busy=next.busy, phase=next.phase, done=next.completed||[];
    set('workspace',next.workspace);set('headline',busy?(next.applying?'Applying verified update':'Checking update readiness'):
      ({PREVIEW:'Update available',NOOP:'No update is pending',READY:'Update prepared — delivery is separate',FAILED:'Update needs attention'}[v.status]||'Checking workspace'));
    set('detail',next.notice||v.diagnostic||(v.legacy?'Older update helper: verified read-only status only. Use the existing update CLI for apply.':
      v.status==='READY'?'Review the prepared receipt and open Delivery Cockpit. No PR or merge has been performed.':
      v.resumable?'Existing update state observed. Confirm a fresh exact preview to resume.':''));
    set('installed',v.installedVersion||'Unknown');set('stable',v.stableVersion||'Unknown');set('target',v.version||'Unknown');
    set('identity',[v.repo,v.profile,v.checkoutBranch].filter(Boolean).join(' · '));
    set('base',v.base||'Unknown');set('head',v.head||'Unknown');set('integrity',v.integrity||'Unknown');
    set('publicCommit',v.publicCommit||'Unknown');set('digest',v.previewDigest||'Unavailable');
    set('add',String(v.counts?.add??'—'));set('modify',String(v.counts?.modify??'—'));set('delete',String(v.counts?.delete??'—'));
    set('readiness',v.status==='PREVIEW'||v.status==='NOOP'||v.status==='READY'?'Package, published receipt and reconstructed candidate observed':'Not verified');
    $('readiness').className='note';
    $('componentRows').replaceChildren();
    for(const item of v.components||[]){const row=document.createElement('div');row.className='file-row';row.textContent=item.component+': '+(item.before||'Unknown')+' → '+item.after;$('componentRows').appendChild(row);}
    $('baselineRows').replaceChildren();
    for(const item of v.baselineDeltas||[]){const row=document.createElement('div');row.className='file-row';row.textContent=item.path+': '+(item.before?.sha256||'Absent')+' → '+(item.after?.sha256||'Absent');$('baselineRows').appendChild(row);}
    $('stages').replaceChildren();
    const stages=['observe','prepare_branch','apply_package','migrate_consumer','apply_readiness','verify_update','commit_and_receipt'];
    const labels=['Verify package and reconstruct preview','Prepare update branch','Apply verified package','Apply consumer migrations','Check workstation readiness','Verify candidate and declared tests','Create commit and receipt'];
    for(let i=0;i<stages.length;i++){const key=stages[i],row=document.createElement('div');row.className='stage-row';
      const state=done.includes(key)||(key==='observe'&&v.status&&v.status!=='FAILED')?'Completed':
        v.failedStep===key?'Failed':busy&&phase===key?'Running':v.status==='READY'||v.status==='NOOP'?'Not observed this session':'Waiting';
      const title=document.createElement('span');title.textContent=labels[i];const chip=document.createElement('strong');chip.textContent=state;chip.className=state.toLowerCase();
      row.append(title,chip);$('stages').appendChild(row);}
    const count=done.filter(s=>s!=='observe').length;set('progressLabel',count+' of 6 write stages observed complete');
    const progress=$('progress');progress.value=count;progress.max=6;
    if(busy&&(!next.applying||!count))progress.removeAttribute('value');
    $('apply').hidden=v.status==='READY'||v.status==='NOOP';
    $('apply').disabled=busy||!v.canApply;$('apply').textContent=(v.resumable?'Resume update ':'Apply update ')+(v.version||'');
    $('refresh').disabled=busy;$('latest').disabled=busy||next.hasPendingTarget;
    $('deliver').hidden=!v.canDeliver;$('deliver').disabled=busy||!v.canDeliver;
    $('reload').hidden=!v.reload;$('reload').disabled=busy||!next.deliveryOpened;
    $('legacy').hidden=!v.legacy;
    set('legacy',v.legacy?'Use /project-forge-update or the existing update-workflow CLI with the reviewed version and integrity. New Cockpit apply is unavailable until the supported helper is installed.':'');
    renderFiles();elapsed();clearInterval(tick);if(busy)tick=setInterval(elapsed,1000);
  }
  for(const id of ['apply','refresh','latest','deliver','reload','diagnostics'])$(id).addEventListener('click',()=>post(id));
  $('search').addEventListener('input',event=>{filter=event.target.value.trim().toLowerCase();renderFiles();});
  window.addEventListener('message',({data})=>{
    if(data.type==='model')render(data.model);
    if(data.type==='activity')operational.activity(data.message,data.kind);
    if(data.type==='history'){ $('log').replaceChildren(); for(const item of data.items)operational.activity(item.message,item.kind);}
  });
  post('ready');
}
function renderHtml(operational) {
  const nonce=randomBytes(18).toString('base64');
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}';"><title>Update Project Forge</title><style nonce="${nonce}">
  ${operational.styles}
  body{margin:0;padding:20px;color:var(--vscode-foreground);background:var(--vscode-editor-background);font:var(--vscode-font-size,13px) var(--vscode-font-family,sans-serif);line-height:1.5}h1{font-size:20px;margin:0}h2{font-size:14px;margin:0 0 10px}.note,small{color:var(--vscode-descriptionForeground)}section,details{border:1px solid var(--vscode-widget-border,#555);border-radius:6px;padding:14px;margin:12px 0;background:var(--vscode-editorWidget-background)}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}.metric strong{font-size:20px;display:block;overflow-wrap:anywhere}.stage-row,.file-row{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:7px 0;border-top:1px solid var(--vscode-widget-border,#555);overflow-wrap:anywhere}.file-row span:nth-child(2){flex:1}.completed,.add{color:var(--vscode-terminal-ansiGreen,#3fb950)}.failed,.delete{color:var(--vscode-errorForeground,#f85149)}.running{color:var(--vscode-textLink-foreground)}.actions{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}button{padding:7px 12px;border:1px solid var(--vscode-button-border,transparent);background:var(--vscode-button-background);color:var(--vscode-button-foreground);cursor:pointer;border-radius:3px}button.secondary{background:var(--vscode-button-secondaryBackground);color:var(--vscode-button-secondaryForeground)}button:disabled{opacity:.55;cursor:default}button:focus-visible,input:focus-visible,summary:focus-visible{outline:2px solid var(--vscode-focusBorder)}input{background:var(--vscode-input-background);color:var(--vscode-input-foreground);border:1px solid var(--vscode-input-border,#555);padding:6px;width:95%}progress{appearance:none;width:100%;height:8px;border:1px solid var(--vscode-widget-border,#555);border-radius:5px;overflow:hidden;background:var(--vscode-input-background)}progress::-webkit-progress-bar{background:var(--vscode-input-background)}progress::-webkit-progress-value{background:var(--vscode-progressBar-background,#007fd4)}progress:indeterminate::-webkit-progress-bar{background:linear-gradient(var(--vscode-progressBar-background,#007fd4),var(--vscode-progressBar-background,#007fd4)) no-repeat var(--vscode-input-background);background-size:35% 100%;animation:uc-slide 1.7s ease-in-out infinite alternate}@keyframes uc-slide{to{background-position:100% 0}}#files,#log{max-height:300px;overflow:auto}.log-row{padding:4px 0;overflow-wrap:anywhere;color:var(--vscode-descriptionForeground)}dl{overflow-wrap:anywhere}dt{font-weight:bold}dd{margin:0 0 8px}summary{cursor:pointer;font-weight:600}.file-tag{min-width:44px}#detail{overflow-wrap:anywhere}@media(max-width:480px){.grid{grid-template-columns:1fr}.stage-row,.file-row{align-items:flex-start;flex-wrap:wrap}body{padding:12px}}@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
  </style></head><body>
  <h1>Update Project Forge</h1><p id="workspace" class="note"></p><h2 id="headline" role="status" aria-live="polite">Discovering workspace…</h2><p id="detail" role="status"></p>
  <section><div class="grid"><div class="metric"><small>Installed on main</small><strong id="installed">Unknown</strong></div><div class="metric"><small>Available stable</small><strong id="stable">Unknown</strong></div><div class="metric"><small>Verified target</small><strong id="target">Unknown</strong></div></div><p id="identity" class="note"></p><p id="readiness"></p></section>
  <section><h2>Verified changes</h2><div class="grid"><div class="metric"><small>Added</small><strong id="add">—</strong></div><div class="metric"><small>Modified</small><strong id="modify">—</strong></div><div class="metric"><small>Removed</small><strong id="delete">—</strong></div></div>
  <details><summary>Exact file operations</summary><label for="search">Search paths, component or operation</label><input id="search" type="search"><p id="fileMatches" class="note"></p><div id="files"></div></details><details><summary>Component revisions and baseline changes</summary><div id="componentRows"></div><div id="baselineRows"></div></details><details><summary>Verified package and checkout evidence</summary><dl><dt>Base</dt><dd id="base"></dd><dt>Head</dt><dd id="head"></dd><dt>Package integrity</dt><dd id="integrity"></dd><dt>Public commit</dt><dd id="publicCommit"></dd><dt>Preview digest</dt><dd id="digest"></dd></dl></details></section>
  <div class="actions"><button id="apply" disabled>Apply update</button><button id="refresh" class="secondary">Refresh status</button><button id="latest" class="secondary">Check stable</button><button id="deliver" hidden>Open Delivery Cockpit</button><button id="reload" class="secondary" hidden>Reload VS Code</button><button id="diagnostics" class="secondary">Show diagnostics</button></div><p id="legacy" class="note" hidden></p>
  <section><h2>Update progress <small id="elapsed"></small></h2><label id="progressLabel" for="progress">No write stages observed</label><progress id="progress" value="0" max="6"></progress><div id="stages"></div></section><details open><summary>Live Activity</summary><div id="log" role="log" aria-live="polite"></div></details>
  <script nonce="${nonce}">(${updateClient.toString()})(${operational.createOperationalClient.toString()});</script></body></html>`;
}

function createUpdateCockpit({vscode, operational, transport, verifyRoot, deliver, workspace, requestedVersion, onStable, onDiagnostics, entry}) {
  const state=entry || {target: requestedVersion, view:null, history:[], completed:[], busy:false, applying:false, pending:false};
  const publish=()=>state.post?.({type:'model',model:{workspace,view:state.view,busy:state.busy,
    applying:state.applying,notice:state.notice,phase:state.phase,completed:state.completed,
    startedAt:state.startedAt,endedAt:state.endedAt,hasPendingTarget:state.pending||state.view?.resumable,
    deliveryOpened:!!state.view?.head&&state.openedHead===state.view.head}});
  const activity=(message,kind='info')=>{
    const item={message,kind};state.history.push(item);if(state.history.length>200)state.history.shift();
    state.post?.({type:'activity',...item});
  };
  const stage=(phase,status)=>{
    state.phase=phase;
    if(status==='completed'&&!state.completed.includes(phase))state.completed.push(phase);
    activity(STAGES[phase]+(status==='completed'?' — completed':' — started'),status==='completed'?'ok':'step');
    publish();
  };
  const lost=()=>{state.notice='Progress observation interrupted. The update process may still be running; no retry is available until it ends.';publish();};
  const begin=applying=>{state.busy=true;state.applying=applying;state.completed=[];state.notice='';state.phase='observe';
    state.startedAt=Date.now();state.endedAt=null;publish();};
  const finish=()=>{state.busy=false;state.applying=false;state.endedAt=Date.now();publish();};
  async function inspect(latest=false){
    if(state.busy)return;
    if(latest){state.target=undefined;state.pending=false;}
    const previous=state.view;
    begin(false);
    state.view=null;
    publish();
    try{
      await verifyRoot();
      const capable=await transport.supportsPreview();
      await verifyRoot();
      const v=state.target;
      const raw=capable?await transport.stream(['--status',...(v?['--version',v]:[])],stage,lost):
        await transport.legacyStatus(v);
      await verifyRoot();
      const view=sanitizeReport(raw,capable);
      if(v&&view.version&&view.version!==v)throw Error('Update target drift');
      // Status reads do not re-run readiness, so keep its reload advice for the same receipt.
      if(view.canDeliver&&previous?.reload&&['subject','repo','branch','base','head','integrity'].every(k=>previous[k]===view[k]))view.reload=true;
      state.view=view.status==='FAILED'&&previous?{...previous,...view,
        version:view.version||previous.version,integrity:view.integrity||previous.integrity,canApply:false,canDeliver:false}:view;
      if(view.version)state.target=view.version;
      if(['READY','NOOP'].includes(view.status))state.pending=false;
      if(view.stableVersion)onStable?.(view.stableVersion);
      state.completed=[...new Set([...state.completed,...(view.completedSteps||[])])];
      activity(view.status==='FAILED'?view.diagnostic:'Verified status: '+view.status,view.status==='FAILED'?'err':'ok');
    }catch{state.view={...previous,status:'FAILED',version:state.target||previous?.version,
      diagnostic:'Update status could not be verified. Refresh the pinned target.',canApply:false,canDeliver:false};}
    finally{finish();}
  }
  async function apply(){
    if(state.busy||!state.view?.canApply)return;
    const before=state.view, confirmedPanel=state.post;state.busy=true;publish();
    let authorized=false;
    try{
      await verifyRoot();
      const label='Apply Update '+before.version;
      const answer=await vscode.window.showInformationMessage('Apply Project Forge '+before.version+' to '+workspace+'?',
        {modal:true,detail:'Exact package integrity: '+before.integrity+'\nBase: '+before.base+'\nPreview: '+before.previewDigest+'\nReview the verified file operations before continuing.'},label,'Cancel');
      if(answer!==label||state.post!==confirmedPanel)return;
      await verifyRoot();
      authorized=true;state.pending=true;state.target=before.version;begin(true);
      const raw=await transport.stream(['--apply','--version',before.version,'--expected-integrity',before.integrity,
        '--expected-preview',before.previewDigest],stage,lost);
      await verifyRoot();
      const result=sanitizeReport(raw,true);
      if(result.status==='FAILED'){
        state.view={...before,...result,version:before.version,integrity:before.integrity,canApply:false,canDeliver:false};
        state.completed=[...new Set([...state.completed,...result.completedSteps])];
        activity(result.diagnostic,'err');return;
      }
      if(!sameApplySubject(before,result)||!['READY','NOOP'].includes(result.status)||
          (result.status==='READY'&&!result.canDeliver))throw Error('Update completion identity unavailable');
      state.view=result;state.pending=false;
      state.completed=[...new Set([...state.completed,...result.completedSteps])];
      activity(result.status==='READY'?'Verified package-update receipt prepared. Delivery is separate.':'No commit or delivery receipt is pending.','ok');
    }catch{
      state.view={...before,status:'FAILED',canApply:false,canDeliver:false,diagnostic:authorized?
        'Update result unavailable. Preserve the workspace; refresh the same version before any retry.':
        'Update workspace or confirmation changed; refresh before applying.'};
    }finally{finish();}
  }
  async function openDelivery(){
    if(state.busy||!state.view?.canDeliver)return;
    const before=state.view;state.busy=true;publish();
    try{
      await verifyRoot();
      // A reopened or changed subject must still have the exact receipt, not just an old green view.
      const raw=await transport.stream(['--status','--version',before.version],()=>{},lost);
      await verifyRoot();
      const fresh=sanitizeReport(raw,true);
      if(!fresh.canDeliver||!['version','integrity','subject','repo','branch','base','head','workspaceId'].every(k=>fresh[k]===before[k]))
        throw Error('Update receipt changed');
      await deliver(fresh.subject);state.openedHead=fresh.head;
      activity('Opened Delivery Cockpit for the verified update receipt.','ok');
    }catch{state.notice='Update receipt could not be reverified; refresh before opening Delivery.';state.view={...before,canDeliver:false};}
    finally{state.busy=false;publish();}
  }
  async function reload(){
    if(state.busy||!state.view?.reload||state.openedHead!==state.view.head)return;
    state.busy=true;publish();
    try{
      await verifyRoot();
      if(await vscode.window.showInformationMessage('Reload VS Code to verify extension activation?',{modal:true},'Reload Window')==='Reload Window'){
        await verifyRoot();await vscode.commands.executeCommand('workbench.action.reloadWindow');
      }
    }catch{state.notice='Reload was not completed; verify the selected workspace before retrying.';}
    finally{state.busy=false;publish();}
  }
  return {state, attach(panel){
    const poster=message=>{try{void panel.webview.postMessage(message);}catch{}};
    state.post=poster;
    panel.webview.html=renderHtml(operational);
    panel.webview.onDidReceiveMessage(async msg=>{
      if(state.post!==poster)return;
      if(msg?.type==='ready'){
        poster({type:'history',items:state.history});publish();
        if(!state.busy)await inspect();
      }else if(msg?.type==='refresh')await inspect();
      else if(msg?.type==='latest'&&!state.pending&&!state.view?.resumable)await inspect(true);
      else if(msg?.type==='apply')await apply();
      else if(msg?.type==='deliver')await openDelivery();
      else if(msg?.type==='reload')await reload();
      else if(msg?.type==='diagnostics')onDiagnostics?.({target:state.target,status:state.view?.status,
        integrity:state.view?.integrity,subject:state.view?.subject,base:state.view?.base,
        failedStep:state.view?.failedStep,completedSteps:state.completed,diagnostic:state.view?.diagnostic||state.notice});
    });
    panel.onDidDispose(()=>{if(state.post===poster)state.post=null;});
  }};
}

module.exports={STAGES,sanitizeReport,sameApplySubject,createStreamParser,createUpdateTransport,renderHtml,createUpdateCockpit};
