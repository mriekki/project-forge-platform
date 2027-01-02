'use strict';

// Read-only UI observation. This module never evaluates delivery/release gates or
// receives permission to execute commands from the webview.
const {execFile} = require('node:child_process');
const {promisify} = require('node:util');
const execAsync = promisify(execFile);
const REPO = /^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+$/;
const HEAD = /^[a-f0-9]{40}$/;
const WORKFLOW = /^\.github\/workflows\/[A-Za-z0-9_.-]+\.ya?ml$/;
const EVENTS = new Set(['pull_request', 'push', 'workflow_dispatch']);
const MAX_RUNS = 20, MAX_PAGES = 3, MAX_REQUESTS = 24, POLL_MS = 15000;
const MAX_DISPLAY_JOBS = 20, MAX_DISPLAY_STEPS = 25, MAX_SCAN_STEPS = 300, MAX_CURRENT_STEPS = 3;
const JOB_STATUSES = new Set(['queued','in_progress','completed','waiting','requested','pending']);
const CONCLUSIONS = new Set(['success','failure','cancelled','skipped','timed_out','action_required','neutral','stale','startup_failure']);
const positive = n => Number.isSafeInteger(n) && n > 0;
const timestamp = v => typeof v === 'string' && Number.isFinite(Date.parse(v)) ? new Date(v).toISOString() : null;
const label = (v, fallback = '') => typeof v === 'string' && v.trim() ? v.replace(/[\x00-\x1f\x7f]/g, ' ').trim().slice(0, 160) : fallback;

function normalizeContexts(input, allowedRepos) {
  if (!Array.isArray(input) || !Array.isArray(allowedRepos)) return [];
  const allowed = new Set(allowedRepos.filter(r => typeof r === 'string' && REPO.test(r)).map(r => r.toLowerCase()));
  const result = new Map();
  for (const c of input.slice(0, MAX_RUNS)) {
    if (!c || typeof c.repo !== 'string' || !REPO.test(c.repo) || !allowed.has(c.repo.toLowerCase()) || !HEAD.test(c.head || '') || !EVENTS.has(c.event)) continue;
    if (c.event === 'pull_request' && !positive(c.pr)) continue;
    if (c.workflow != null && !WORKFLOW.test(c.workflow)) continue;
    if (c.event !== 'pull_request' && !c.workflow) continue;
    const ids = Array.isArray(c.runIds) ? [...new Set(c.runIds.filter(positive))].slice(0, MAX_RUNS) : [];
    const discover = c.discover === true;
    if (!ids.length && !discover) continue;
    // A manual run is only as trusted as the exact run ID the caller already accepted.
    const allowDispatch = c.allowDispatch === true && c.event === 'push' && !discover;
    const ctx = {repo:c.repo, head:c.head, event:c.event, pr:c.event === 'pull_request' ? c.pr : null,
      workflow:c.workflow || null, phase:label(c.phase, 'GitHub workflow'), runIds:ids, discover, allowDispatch};
    const key = JSON.stringify([ctx.repo.toLowerCase(),ctx.head,ctx.event,ctx.pr,ctx.workflow,ctx.phase,allowDispatch]);
    const before = result.get(key);
    if (before) { before.runIds = [...new Set([...before.runIds,...ids])].slice(0,MAX_RUNS); before.discover ||= discover; }
    else result.set(key, ctx);
  }
  return [...result.values()];
}

// prRef is the PR branch verified for this exact head, for runs where GitHub omits the association.
function runMatches(run, ctx, prRef = null) {
  if (!run || !positive(run.id) || !positive(run.run_attempt) || run.head_sha !== ctx.head) return false;
  if (run.event !== ctx.event && !(ctx.allowDispatch && run.event === 'workflow_dispatch')) return false;
  if (String(run.head_repository?.full_name || '').toLowerCase() !== ctx.repo.toLowerCase()) return false;
  if (run.repository?.full_name && String(run.repository.full_name).toLowerCase() !== ctx.repo.toLowerCase()) return false;
  if (ctx.workflow && String(run.path || '').split('@')[0] !== ctx.workflow) return false;
  if (!ctx.discover && !ctx.runIds.includes(run.id)) return false;
  if (ctx.event !== 'pull_request') return true;
  if (!Array.isArray(run.pull_requests)) return false;
  if (!run.pull_requests.length) return typeof prRef === 'string' && run.head_branch === prRef;
  return run.pull_requests.some(p => p?.number === ctx.pr && p?.head?.sha === ctx.head);
}

function runState(run) {
  if (run.status === 'completed') {
    const c = run.conclusion;
    return CONCLUSIONS.has(c) ? c : 'unknown';
  }
  if (run.status === 'in_progress') return 'running';
  if (['queued','requested','waiting','pending'].includes(run.status)) return 'queued';
  return 'unknown';
}

function workflowKey(row) { return `${row.repo.toLowerCase()}:${row.runId}:${row.attempt}`; }
const isTerminal = state => !['queued','running','unknown'].includes(state);

function ghReader(root, execute = execAsync) {
  return async endpoint => {
    // No caller-supplied flags, shell, arbitrary host or arbitrary API path.
    if (typeof endpoint !== 'string' || !/^repos\/[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+\/(?:actions\/runs(?:\?head_sha=[a-f0-9]{40}&event=(?:pull_request|push|workflow_dispatch)&per_page=100|\/[1-9]\d*(?:\/attempts\/[1-9]\d*\/jobs\?per_page=100&page=[1-3])?)|commits\/[a-f0-9]{40}\/pulls\?per_page=100)$/.test(endpoint)) throw Error('Unverified workflow observation endpoint');
    const result = await execute('gh', ['api','--hostname','github.com','--method','GET',endpoint], {
      cwd:root, encoding:'utf8', timeout:5000, maxBuffer:4*1024*1024, windowsHide:true,
      env:{...process.env,GH_PROMPT_DISABLED:'1',GIT_TERMINAL_PROMPT:'0',GH_NO_UPDATE_NOTIFIER:'1'},
    });
    return JSON.parse(result.stdout);
  };
}

// Project only the next native GitHub Actions level; step metadata is optional
// observation, never authority for a job/run outcome or delivery decision.
function observedTiming(record, observedAt) {
  const start = timestamp(record.started_at), end = timestamp(record.completed_at);
  const at = Date.parse(observedAt), from = Date.parse(start || ''), to = Date.parse(end || '');
  if (!Number.isFinite(from) || from > at) return {startedAt:null,endedAt:null};
  if (record.status === 'completed') {
    return Number.isFinite(to) && to >= from && to <= at
      ? {startedAt:start,endedAt:end} : {startedAt:null,endedAt:null};
  }
  return record.status === 'in_progress' && !record.completed_at
    ? {startedAt:start,endedAt:null} : {startedAt:null,endedAt:null};
}
function outcome(record) {
  return record.status === 'completed' && CONCLUSIONS.has(record.conclusion) ? record.conclusion : null;
}
function projectSteps(raw, observedAt) {
  if (!Array.isArray(raw) || !raw.length || raw.length > MAX_SCAN_STEPS) return null;
  const byNumber = new Map();
  for (const step of raw) {
    if (!positive(step?.number) || byNumber.has(step.number) || !JOB_STATUSES.has(step.status)) return null;
    byNumber.set(step.number, {
      number:step.number,name:label(step.name,`Step ${step.number}`),status:step.status,
      conclusion:outcome(step),...observedTiming(step,observedAt),
    });
  }
  const ordered = [...byNumber.values()].sort((a,b)=>a.number-b.number);
  const running = ordered.filter(step=>step.status==='in_progress');
  return {
    counts:{completed:ordered.filter(step=>step.status==='completed').length,total:ordered.length},
    rows:ordered.slice(0,MAX_DISPLAY_STEPS),omitted:Math.max(0,ordered.length-MAX_DISPLAY_STEPS),
    current:running.slice(0,MAX_CURRENT_STEPS),running:running.length,
  };
}
function projectJob(job, observedAt) {
  return {id:job.id,name:label(job.name,`Job ${job.id}`),status:job.status,
    conclusion:outcome(job),...observedTiming(job,observedAt),steps:projectSteps(job.steps,observedAt)};
}
function emptyJobObservation() {
  return {counts:null,jobs:[],stepCounts:null,jobDetailsOmitted:0,jobInventoryComplete:false};
}

async function observeWorkflowSnapshot(contexts, read, {now = Date.now, cancelled = () => false} = {}) {
  let budget = MAX_REQUESTS, partial = false;
  const rows = new Map(), requests = new Map();
  async function get(endpoint) {
    if (cancelled()) throw Error('Observation superseded');
    if (requests.has(endpoint)) return requests.get(endpoint);
    if (budget-- <= 0) throw Error('Workflow observation budget exhausted');
    const json = await read(endpoint);
    requests.set(endpoint,json);
    return json;
  }
  async function observeJobs(ctx, run, observedAt) {
    if (runState(run) === 'queued') return emptyJobObservation();
    let total = null; const jobs = new Map();
    function result(complete) {
      const all = [...jobs.values()];
      const counts = complete && all.length
        ? {completed:all.filter(j=>j.status==='completed').length,total:all.length} : null;
      const stepCounts = counts && all.every(j=>j.steps) ? all.reduce((sum,j)=>({
        completed:sum.completed+j.steps.counts.completed,total:sum.total+j.steps.counts.total,
      }),{completed:0,total:0}) : null;
      return {counts,jobs:all.slice(0,MAX_DISPLAY_JOBS),stepCounts,
        jobDetailsOmitted:Math.max(0,all.length-MAX_DISPLAY_JOBS),jobInventoryComplete:complete};
    }
    for (let p=1;p<=MAX_PAGES;p++) {
      let data;
      try {
        data = await get(`repos/${ctx.repo}/actions/runs/${run.id}/attempts/${run.run_attempt}/jobs?per_page=100&page=${p}`);
      } catch { partial = true; return result(false); }
      if (!data || !Number.isSafeInteger(data.total_count) || data.total_count < 0 ||
          !Array.isArray(data.jobs) || data.jobs.length > 100) return result(false);
      if (total === null) total = data.total_count;
      else if (total !== data.total_count) return result(false);
      for (const job of data.jobs) {
        // An identity/status contradiction invalidates this job inventory, not
        // just its optional details. Never retain a mismatched row.
        if (!positive(job?.id) || jobs.has(job.id) || !JOB_STATUSES.has(job.status) ||
            (job.run_id !== undefined && job.run_id !== run.id) ||
            (job.run_attempt !== undefined && job.run_attempt !== run.run_attempt) ||
            (job.head_sha !== undefined && job.head_sha !== ctx.head)) return emptyJobObservation();
        jobs.set(job.id, projectJob(job,observedAt));
      }
      if (jobs.size === total) return result(true);
      if (jobs.size > total) return emptyJobObservation();
      if (data.jobs.length < 100) return result(false);
    }
    return result(false);
  }
  async function matches(ctx, run) {
    if (ctx.event !== 'pull_request' || !Array.isArray(run?.pull_requests) || run.pull_requests.length) return runMatches(run, ctx);
    const pulls = await get(`repos/${ctx.repo}/commits/${ctx.head}/pulls?per_page=100`);
    const exact = Array.isArray(pulls) && pulls.length < 100 ? pulls.filter(p => p?.head?.sha === ctx.head) : [];
    // Several PRs sharing one head are ambiguous, so none of them is assumed.
    const prHead = exact.length === 1 && exact[0].number === ctx.pr ? exact[0].head : null;
    const ref = String(prHead?.repo?.full_name || '').toLowerCase() === ctx.repo.toLowerCase() ? prHead.ref : null;
    if (typeof ref !== 'string') partial = true;
    return runMatches(run, ctx, ref);
  }
  for (const ctx of contexts) {
    try {
      const runs = new Map();
      if (ctx.discover) {
        const data = await get(`repos/${ctx.repo}/actions/runs?head_sha=${ctx.head}&event=${ctx.event}&per_page=100`);
        if (!data || !Array.isArray(data.workflow_runs) || !Number.isSafeInteger(data.total_count) || data.total_count !== data.workflow_runs.length) partial = true;
        if (Array.isArray(data?.workflow_runs)) for (const run of data.workflow_runs) if (await matches(ctx,run)) runs.set(run.id,run);
      }
      for (const id of ctx.runIds) {
        try {
          const run = runs.get(id) || await get(`repos/${ctx.repo}/actions/runs/${id}`);
          if (await matches(ctx,run) && run.id === id) runs.set(id,run); else partial = true;
        } catch { partial = true; }
      }
      for (const run of runs.values()) {
        if (rows.size >= MAX_RUNS) {partial = true; break;}
        const state = runState(run);
        const row = {repo:ctx.repo,runId:run.id,attempt:run.run_attempt,phase:ctx.phase,pr:ctx.pr,
          name:label(run.name,'GitHub workflow'),state,startedAt:timestamp(run.run_started_at),observedAt:new Date(now()).toISOString(),endedAt:isTerminal(state)?timestamp(run.updated_at):null,...emptyJobObservation()};
        const key = workflowKey(row);
        if (rows.has(key)) continue;
        try { Object.assign(row,await observeJobs(ctx,run,row.observedAt)); if((state!=='queued'&&!row.jobInventoryComplete)||(state==='running'&&!row.counts)) partial=true; } catch { partial = true; }
        rows.set(key,row);
      }
    } catch { partial = true; }
  }
  return {rows:[...rows.values()],partial,observedAt:new Date(now()).toISOString()};
}

function createWorkflowObserver({read,allowedRepos,post,now=Date.now,setTimer=setTimeout,clearTimer=clearTimeout}) {
  let scope='', contexts=[], fingerprint='', visible=true, disposed=false, generation=0, timer=null, busy=false, failures=0, lastStart=-Infinity;
  let snapshot={rows:[],history:[],partial:false,observedAt:null}, links=new Map(), lastSuccess=null;
  function clearScheduled(){ if(timer!==null){clearTimer(timer);timer=null;} }
  function publish(){ if(!disposed) post({type:'workflowSnapshot',snapshot}); }
  function reset(){ snapshot={rows:[],history:[],partial:false,observedAt:null};links=new Map();lastSuccess=null;failures=0;publish(); }
  function next(delay){ clearScheduled();if(!disposed&&visible&&contexts.length){ timer=setTimer(()=>{timer=null;void tick();},Math.max(delay,lastStart+POLL_MS-now(),0));timer?.unref?.();} }
  async function tick(){
    if(disposed||!visible||!contexts.length||busy)return;
    busy=true;lastStart=now();const g=generation;
    try{
      const result=await observeWorkflowSnapshot(contexts,read,{now,cancelled:()=>disposed||!visible||generation!==g});
      if(disposed||!visible||generation!==g)return;
      if(result.partial) failures++; else {failures=0;lastSuccess=result.observedAt;}
      const active=[], finished=new Map(snapshot.history.map(r=>[workflowKey(r),r]));
      const currentIds=new Map(result.rows.map(r=>[`${r.repo.toLowerCase()}:${r.runId}`,r.attempt]));
      for(const r of result.rows){
        if(isTerminal(r.state))finished.set(workflowKey(r),r); else active.push(r);
      }
      for(const [key,r] of finished) if(currentIds.has(`${r.repo.toLowerCase()}:${r.runId}`)&&currentIds.get(`${r.repo.toLowerCase()}:${r.runId}`)!==r.attempt) finished.delete(key);
      const history=[...finished.values()].slice(-MAX_RUNS);
      // Do not present previous running rows as current when the observation is incomplete.
      const seen=new Set(result.rows.map(workflowKey));
      if(result.partial)for(const r of snapshot.rows)if(!seen.has(workflowKey(r))&&!currentIds.has(`${r.repo.toLowerCase()}:${r.runId}`))active.push({...r,state:'unknown',...emptyJobObservation(),stale:true});
      links=new Map();
      const attach=r=>{const key=workflowKey(r); links.set(key,`https://github.com/${r.repo}/actions/runs/${r.runId}/attempts/${r.attempt}`);return {...r,key};};
      snapshot={rows:active.slice(0,MAX_RUNS).map(attach),history:history.map(attach),partial:result.partial,observedAt:result.observedAt,lastSuccess};publish();
    }catch{
      if(disposed||generation!==g||!visible)return;
      failures++;snapshot={...snapshot,partial:true,rows:snapshot.rows.map(r=>({...r,state:'unknown',...emptyJobObservation(),stale:true})),lastSuccess};publish();
    }finally{
      busy=false;
      if(!disposed&&visible&&contexts.length)next(generation===g?Math.min(120000,POLL_MS*2**Math.min(failures,3)):0);
    }
  }
  return {
    setContexts(nextScope,input){
      const accepted=normalizeContexts(input,allowedRepos);
      const fp=JSON.stringify(accepted);
      if(nextScope===scope&&fingerprint===fp)return;
      generation++;clearScheduled();
      if(nextScope!==scope){scope=nextScope;reset();}
      else {snapshot={...snapshot,rows:[],partial:false};links=new Map(snapshot.history.map(r=>[workflowKey(r),`https://github.com/${r.repo}/actions/runs/${r.runId}/attempts/${r.attempt}`]));publish();}
      contexts=accepted;fingerprint=fp;
      if(visible&&contexts.length&&!busy)next(0);
    },
    setVisible(value){const v=value===true;if(v===visible)return;visible=v;generation++;clearScheduled();if(visible&&!busy&&contexts.length)next(0);},
    clear(){generation++;clearScheduled();contexts=[];fingerprint='';scope='';reset();},
    link(key){return links.get(key)||null;},
    dispose(){disposed=true;generation++;clearScheduled();links.clear();contexts=[];},
  };
}

function createRecoveryController({post, inspect, settings, createAdapter}) {
  let report = null, sequence = 0, active = null, pending = false, attempts = 0, adapter;
  function publish(view = {}) {
    const triage = report?.triage;
    post({type:'recovery', view:triage ? {
      id:sequence, classification:triage.classification, level:triage.level, actor:triage.actor,
      safeAction:triage.safeAction, canDiagnose:triage.classification==='unknown' && Boolean(triage.request)
        && settings()?.enabled===true && !active && !pending, busy:Boolean(active), attempts, ...view,
    } : null});
  }
  function cancel() {
    if(!active)return;
    const token=active;
    active=null;
    token.controller.abort();
    adapter?.disable();
    publish({status:'cancelled'});
  }
  return {
    update(next) {
      cancel();
      if(next?.subject!==report?.subject) {
        attempts=0;
      }
      report=next;
      sequence++;
      publish();
    },
    cancel,
    async diagnose(id) {
      const config=settings(), initial=report, triage=initial?.triage;
      if(id!==sequence || active || pending || config?.enabled!==true || triage?.classification!=='unknown' ||
         !triage.request || !/^[0-9a-f]{64}$/.test(initial.subject))return;
      const controller=new AbortController();
      const generation=++sequence;
      attempts++;
      const current=()=>generation===sequence && active?.controller===controller && !controller.signal.aborted;
      const samePreference=()=>{
        const next=settings();
        return next?.enabled===true && next.model===config.model && next.effort===config.effort;
      };
      const activity=[];
      const display=view=>{if(current())publish({preference:config, activity:[...activity], ...view});};
      let used=false;
      const observation=async subject=>{
        if(!current()||!samePreference())return null;
        const fresh=await inspect(initial,controller.signal);
        if(!current()||!samePreference()||fresh?.subject!==initial.subject ||
           fresh.triage?.classification!=='unknown' ||
           JSON.stringify(fresh.triage.request)!==JSON.stringify(triage.request))return null;
        return {route:'recovery', subject, permittedIds:fresh.triage.request.permittedIds};
      };
      active={
        controller, inspect:observation,
        claimAttempt:()=>!used && current() && samePreference() && (used=true),
        event:event=>{
          activity.push(event.status);
          if(activity.length>12)activity.shift();
          display({status:event.status, actor:'advisor'});
        },
      };
      pending=true;
      try {
        adapter??=createAdapter({
          inspect:subject=>active?.inspect(subject),
          claimAttempt:()=>active?.claimAttempt()===true,
          event:event=>active?.event(event),
        });
        adapter.enable();
        if(!adapter.configure({model:config.model,effort:config.effort})){
          active=null;
          pending=false;
          publish({status:'Configure a supported Recovery model and effort in Settings.'});
          return;
        }
        display({status:'verifying current blocker', actor:'engine'});
        const result=await adapter.diagnose(triage.request,controller.signal);
        if(current()){
          active=null;
          pending=false;
          publish({preference:config,activity,status:result.termination,outcome:result,
            evidence:result.advice ? triage.request.evidence.filter(e=>result.advice.evidenceRefs.includes(e.id)) : []});
        }
      }catch{
        if(current()){
          active=null;
          pending=false;
          publish({status:'recovery unavailable'});
        }
      }finally{
        if(!active)adapter?.disable();
        if(pending){
          pending=false;
          if(generation===sequence)publish({status:'cancelled'});
          else publish();
        }
      }
    },
  };
}

function observeRecovery(execute, root, executable, argv, signal) {
  return new Promise((resolve,reject)=>{
    execute(executable,argv,{cwd:root,signal,timeout:15_000,maxBuffer:512*1024,windowsHide:true},(err,stdout)=>{
      if(err && err.code!==2){reject(Error('Unable to verify fresh recovery status'));return;}
      try {
        const events=stdout.trim().split('\n').map(line=>JSON.parse(line));
        const final=events.at(-1);
        if(final?.event!=='result'||!final.report)throw Error();
        resolve(final.report);
      }catch{reject(Error('Fresh recovery status is not available'));}
    });
  });
}

const styles=`
  .op-workflows{border:1px solid var(--vscode-widget-border,#555);border-radius:6px;padding:14px;margin-bottom:14px;background:var(--vscode-editorWidget-background);}
  .op-workflows h2{font-size:14px;margin:0 0 8px}.op-wf-row{padding:10px 0;border-top:1px solid var(--vscode-widget-border,#555)}
  .op-wf-top,.op-wf-bottom{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}.op-wf-name{font-weight:600;overflow-wrap:anywhere;min-width:0}.op-wf-meta{color:var(--vscode-descriptionForeground);font-size:11px;overflow-wrap:anywhere}
  .op-wf-progress{height:7px;border-radius:5px;margin:8px 0;background:var(--vscode-input-background);border:1px solid var(--vscode-widget-border,#555);overflow:hidden}.op-wf-fill{height:100%;background:var(--vscode-progressBar-background,#007fd4)}
  .op-wf-fill.indeterminate{width:35%;animation:op-slide 1.7s ease-in-out infinite}@keyframes op-slide{0%{transform:translateX(-100%)}100%{transform:translateX(300%)}}
  @media(prefers-reduced-motion:reduce){.op-wf-fill.indeterminate{animation:none}}@media(max-width:500px){.stepper,.meta-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.op-wf-top,.op-wf-bottom{align-items:flex-start}}

  .op-wf-steps{font-size:12px;margin-top:8px;overflow-wrap:anywhere}.op-wf-current{font-size:11px;color:var(--vscode-descriptionForeground);overflow-wrap:anywhere}
  .op-job{border-top:1px solid var(--vscode-widget-border,#555);padding:8px 0;margin-top:6px;min-width:0}.op-job .op-wf-progress{height:5px;margin:5px 0}.op-job-details{margin:4px 0 0;padding:0;border:0;background:transparent;color:var(--vscode-descriptionForeground)}
  .op-job-details summary{cursor:pointer;padding:4px 2px;overflow-wrap:anywhere}.op-job-details summary:focus-visible{outline:1px solid var(--vscode-focusBorder)}
  .op-step{display:flex;align-items:baseline;justify-content:space-between;gap:6px;flex-wrap:wrap;padding:3px 0 3px 8px;font-size:11px}.op-step-name{flex:1 1 10em;min-width:0;overflow-wrap:anywhere}.op-step-state{overflow-wrap:anywhere}
  .op-wf-success{color:var(--vscode-terminal-ansiGreen,#3fb950)}.op-wf-failure{color:var(--vscode-errorForeground,#f85149)}.op-wf-link{color:var(--vscode-textLink-foreground);background:transparent;border:0;padding:3px;cursor:pointer}.op-wf-link:focus-visible{outline:1px solid var(--vscode-focusBorder)}
  .op-recovery[hidden],.op-recovery button[hidden]{display:none}.op-recovery p{overflow-wrap:anywhere}.op-recovery button:focus-visible{outline:1px solid var(--vscode-focusBorder)}
`;
const markup=`<section class="op-workflows" aria-labelledby="op-wf-title"><h2 id="op-wf-title">Active GitHub workflows</h2><div id="op-wf-status" class="op-wf-meta" role="status" aria-live="polite">Waiting for verified workflow observations…</div><div id="op-wf-active"></div><details id="op-wf-history" hidden><summary>Completed workflows</summary><div id="op-wf-completed"></div></details></section>
<section id="op-recovery" class="op-workflows op-recovery" aria-labelledby="op-rec-title" hidden><h2 id="op-rec-title">Recovery</h2><p id="op-rec-class"></p><p id="op-rec-status" role="status"></p><p id="op-rec-result"></p><button type="button" id="op-rec-start" hidden>Diagnose with AI</button> <button type="button" id="op-rec-cancel" hidden>Cancel local diagnosis</button></section>`;

function createOperationalClient(vscode) {
  const $=id=>document.getElementById(id);let lastActivity='',lastActivityRow=null;const seenFailures=new Set();
  let detailsByKey=new Map(),focusByKey=new Map();
  let recoveryId=null;
  $('op-rec-start')?.addEventListener('click',()=>vscode.postMessage({type:'diagnoseRecovery',id:recoveryId}));
  $('op-rec-cancel')?.addEventListener('click',()=>vscode.postMessage({type:'cancelRecovery'}));
  function renderRecovery(view) {
    const panel=$('op-recovery');
    if(!panel)return;
    panel.hidden=!view;
    if(!view)return;
    const start=$('op-rec-start'),cancel=$('op-rec-cancel'),focused=document.activeElement;
    recoveryId=view.id;
    start.hidden=!view.canDiagnose;
    cancel.hidden=!view.busy;
    if(focused===start&&start.hidden&&!cancel.hidden)cancel.focus();
    if(focused===cancel&&cancel.hidden&&!start.hidden)start.focus();
    $('op-rec-class').textContent=[view.classification,view.level,view.actor,view.safeAction && `Next: ${view.safeAction}`].filter(Boolean).join(' · ');
    $('op-rec-status').textContent=view.status||'';
    const {outcome,preference}=view, unknown='unknown';
    const advice=outcome?.advice;
    $('op-rec-result').textContent=[
      view.attempts>0 && `Attempts: ${view.attempts}`,
      preference?.model && `Requested: ${preference.model} / ${preference.effort??'default'}`,
      outcome && `Observed: ${outcome.usage?.actualModels?.join(', ')||unknown} / effort ${unknown}; input ${outcome.usage?.input??unknown}, output ${outcome.usage?.output??unknown}; ${outcome.elapsedMs} ms`,
      advice && `Diagnosis: ${advice.diagnosis}. Uncertainty: ${advice.uncertainty}. ${advice.action?`Suggested next action: ${advice.action}.`:'No action suggested.'}`,
      ...((view.evidence||[]).map(fact=>`${fact.id}: expected ${fact.expected}, observed ${fact.observed}`)),
      view.activity?.length>0 && `Activity: ${view.activity.join(', ')}`,
    ].filter(Boolean).join(' · ');
  }
  const terminalLabels={success:'Completed successfully',failure:'Failed',cancelled:'Cancelled',skipped:'Skipped',timed_out:'Timed out',action_required:'Action required',neutral:'Completed (neutral)',stale:'Stale',startup_failure:'Startup failed'};
  function time(r, observedAt=r.observedAt, running=false){
    const start=Date.parse(r.startedAt||''),end=Date.parse(r.endedAt||(running?observedAt:'')||'');
    if(!Number.isFinite(start)||!Number.isFinite(end)||end<start)return '';
    const sec=Math.floor((end-start)/1000);return `${Math.floor(sec/60)}m ${sec%60}s observed`;
  }
  function stateText(record){
    return record.status==='completed' ? (terminalLabels[record.conclusion]||'Completed (outcome unknown)')
      : record.status==='in_progress' ? 'Running' : ['queued','waiting','requested','pending'].includes(record.status)?'Pending':'Unknown';
  }
  function stateClass(conclusion){return conclusion==='success'?'op-wf-success':['failure','timed_out','startup_failure'].includes(conclusion)?'op-wf-failure':'op-wf-meta';}
  function element(tag,cls,value){
    const node=document.createElement(tag);if(cls)node.className=cls;if(value!==undefined)node.textContent=value;return node;
  }
  function validCounts(c){return !!c&&Number.isSafeInteger(c.total)&&c.total>0&&Number.isSafeInteger(c.completed)&&c.completed>=0&&c.completed<=c.total;}
  function countText(c,unit){return validCounts(c)?`${c.completed} of ${c.total} observed ${unit} completed${unit==='steps'?` · ${Math.round(100*c.completed/c.total)}%`:''}`:'';}
  function bar(c,description){
    const p=element('div','op-wf-progress');p.setAttribute('role','progressbar');p.setAttribute('aria-label',description);
    const fill=element('div','op-wf-fill');
    if(validCounts(c)){p.setAttribute('aria-valuemin','0');p.setAttribute('aria-valuemax',String(c.total));p.setAttribute('aria-valuenow',String(c.completed));fill.style.width=`${100*c.completed/c.total}%`;}
    else {fill.classList.add('indeterminate');p.setAttribute('aria-valuetext','Progress unavailable');}
    p.append(fill);return p;
  }
  function currentText(job,observedAt){
    const running=job.steps?.current||[];
    if(job.status!=='in_progress'||!running.length)return '';
    const names=running.map(s=>[s.name,time(s,observedAt,true)].filter(Boolean).join(' · '));
    const extra=job.steps.running-running.length;
    return 'Running: '+names.join('; ')+(extra>0?` · +${extra} more running`:'');
  }
  function jobRow(r,job,openKeys,showProgress){
    const el=element('div','op-job'), top=element('div','op-wf-top');
    top.append(element('span','op-wf-name',job.name),element('span',stateClass(job.conclusion),stateText(job)));el.append(top);
    if(showProgress){
      const c=job.steps?.counts, current=currentText(job,r.observedAt);
      el.append(element('div','op-wf-steps',countText(c,'steps')||'Step progress unavailable'));
      if(job.status==='in_progress'||validCounts(c))el.append(bar(c,`${job.name} observed step completion`));
      if(current)el.append(element('div','op-wf-current',current));
    }
    if(job.steps?.rows?.length){
      const key=`${r.key}:job:${job.id}`, detail=element('details','op-job-details');
      const summary=element('summary','',`Action steps (${job.steps.rows.length} shown)`);
      summary.setAttribute('aria-label',`${job.name}: action steps`);detail.append(summary);detail.open=openKeys.has(key);
      detailsByKey.set(key,detail);focusByKey.set(key,summary);
      for(const step of job.steps.rows){
        const line=element('div','op-step'), name=element('span','op-step-name',step.name);
        const timing=time(step,r.observedAt,step.status==='in_progress');
        const status=element('span',`op-step-state ${stateClass(step.conclusion)}`,[stateText(step),timing].filter(Boolean).join(' · '));
        line.append(name,status);detail.append(line);
      }
      if(job.steps.omitted>0)detail.append(element('div','op-wf-meta',`${job.steps.omitted} additional observed steps not shown; view in GitHub for details.`));
      el.append(detail);
    }
    return el;
  }
  function row(r,openKeys){
    const el=element('div','op-wf-row'),top=element('div','op-wf-top');
    top.append(element('span','op-wf-name',r.name),element('span',stateClass(r.state),terminalLabels[r.state]||(r.state==='running'?'Running':r.state==='queued'?'Queued':'Unknown')));el.append(top);
    el.append(element('div','op-wf-meta',[r.repo,r.phase,r.pr?`PR #${r.pr}`:'',`Attempt ${r.attempt}`,time(r,r.observedAt,['running','queued'].includes(r.state))].filter(Boolean).join(' · ')));
    const jobs=Array.isArray(r.jobs)?r.jobs:[], oneJob=r.counts?.total===1&&jobs.length===1;
    const steps=r.stepCounts, current=oneJob?currentText(jobs[0],r.observedAt):'';
    const showSteps=r.state==='running'||validCounts(steps)||jobs.length>0;
    if(showSteps){
      el.append(element('div','op-wf-steps',countText(steps,'steps')||'Overall step progress unavailable'));
      if(r.state==='running'||validCounts(steps)){
        // Legacy snapshots without the new projection keep their job bar.
        const legacy=r.stepCounts===undefined&&validCounts(r.counts);
        el.append(bar(legacy?r.counts:steps,`${r.name} ${legacy?'job':'observed step'} completion`));
      }
      if(current)el.append(element('div','op-wf-current',current));
    }
    for(const job of jobs)el.append(jobRow(r,job,openKeys,!oneJob));
    if(jobs.length&&r.jobInventoryComplete===false)el.append(element('div','op-wf-meta','Job inventory incomplete; showing verified observed jobs only.'));
    if(r.jobDetailsOmitted>0)el.append(element('div','op-wf-meta',`${r.jobDetailsOmitted} additional observed jobs not shown; view in GitHub for details.`));
    const bottom=element('div','op-wf-bottom'),note=element('span','op-wf-meta',countText(r.counts,'jobs')||(r.state==='running'?'Job total not observed':r.state==='queued'?'Waiting for GitHub':r.state==='unknown'?'Observation unavailable':''));
    const link=element('button','op-wf-link','View in GitHub ↗');focusByKey.set(`${r.key}:link`,link);
    link.addEventListener('click',()=>vscode.postMessage({type:'openWorkflowLink',key:r.key}));bottom.append(note,link);el.append(bottom);return el;
  }
  return {
    renderRecovery,
    render(s){
      if(!$('op-wf-active'))return;
      const openKeys=new Set([...detailsByKey].filter(([,node])=>node.open).map(([key])=>key));
      const focused=[...focusByKey].find(([,node])=>node===document.activeElement)?.[0];
      detailsByKey=new Map();focusByKey=new Map();
      const active=s.rows||[],history=s.history||[];
      const status=s.partial?`Observation incomplete${s.lastSuccess?' · Last complete '+new Date(s.lastSuccess).toLocaleTimeString():''}`:active.length?`${active.filter(r=>r.state==='running').length} running · ${active.filter(r=>r.state==='queued').length} queued`:s.observedAt?'No active workflows observed':'Waiting for verified workflow observations…';
      $('op-wf-status').textContent=status;$('op-wf-active').replaceChildren(...active.map(r=>row(r,openKeys)));$('op-wf-history').hidden=!history.length;$('op-wf-completed').replaceChildren(...history.map(r=>row(r,openKeys)));
      if(focused)focusByKey.get(focused)?.focus?.({preventScroll:true});
      // Open once per new failure so its link is visible without overriding a later collapse.
      // Prune identities no longer present in the bounded history.
      const historyKeys=new Set(history.map(r=>r.key));
      for(const key of seenFailures)if(!historyKeys.has(key))seenFailures.delete(key);
      for(const r of history)if((r.state==='failure'||r.state==='timed_out'||r.state==='startup_failure')&&!seenFailures.has(r.key)){seenFailures.add(r.key);$('op-wf-history').open=true;}
    },
    activity(text,kind){const box=$('log');if(!box)return;const msg=String(text||'');const signature=kind==='heartbeat'?msg.replace(/\s*\(\d+s elapsed\)$/,''):msg;const key=String(kind||'')+':'+signature;const line=`[${new Date().toLocaleTimeString()}] ${msg}`;if(lastActivity===key&&lastActivityRow?.parentNode===box){lastActivityRow.textContent=line;return;}const item=document.createElement('div');item.className='log-row '+(kind||'');item.textContent=line;box.appendChild(item);while(box.children.length>200)box.firstElementChild.remove();box.scrollTop=box.scrollHeight;lastActivity=key;lastActivityRow=item;},
  };
}

module.exports={normalizeContexts,runMatches,runState,ghReader,observeWorkflowSnapshot,createWorkflowObserver,
  createRecoveryController,observeRecovery,styles,markup,createOperationalClient};
