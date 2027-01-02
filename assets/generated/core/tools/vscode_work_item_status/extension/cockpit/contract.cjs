'use strict';
// Versioned host-side input and projection boundary; caller must verify native scope.
const MAX_EVENTS=1_000_000, MAX_PAGE=100, MAX_REPORT_BYTES=16*1024*1024;
// Matches the reader's refresh tolerance for comparisons of a window ending now.
const REFRESH_TOLERANCE_MS=60*60*1000;
const DIMENSIONS=new Set(['repository','issue','model','phase','session']);
const PERIODS=new Set(['today','7d','30d','90d','180d','12m','24m','custom']);
const METRICS=['input','output','cache_read','cache_write','nano_aiu'];
const repoPattern=/^[a-z0-9_.-]{1,100}\/[a-z0-9_.-]{1,100}$/;
const modelPattern=/^(?:unknown|gpt-[0-9]+(?:\.[0-9]+)?-(?:sol|luna|terra|astra|nano|codex)|claude-(?:sonnet|opus|haiku|fable)-[0-9]+(?:\.[0-9]+)?|gemini-[0-9]+(?:\.[0-9]+)?-(?:carbon|pro|flash))$/;
const phases=new Set(['analyze','plan','implement','review','unblock','deliver','work','mixed','unknown']);
const datePattern=/^\d{4}-\d{2}-\d{2}$/;
const sessionPattern=/^session-[0-9a-f]{16}$/;
const record=x=>x!==null&&typeof x==='object'&&!Array.isArray(x);
const sameKeys=(obj,keys)=>record(obj)&&Object.keys(obj).every(k=>keys.includes(k));
const int=(x,max=MAX_EVENTS)=>Number.isSafeInteger(x)&&x>=0&&x<=max;
const positive=(x,max=MAX_EVENTS)=>int(x,max)&&x>0;
const metric=x=>x===null||(typeof x==='number'&&Number.isFinite(x)&&x>=0);
const iso=x=>typeof x==='string'&&/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/.test(x)&&Number.isFinite(Date.parse(x));
const isRepo=x=>typeof x==='string'&&repoPattern.test(x);
const isModel=x=>typeof x==='string'&&modelPattern.test(x);
const isPhase=x=>x===null||phases.has(x);
const date=x=>typeof x==='string'&&datePattern.test(x)&&Number.isFinite(Date.parse(x+'T00:00:00Z'))&&new Date(x+'T00:00:00Z').toISOString().slice(0,10)===x;
const requireValue=(conditions)=>{if(!conditions)throw Error('Unsupported or unavailable cockpit data');};
function validateRequest(raw,admittedRepository,portfolioRepositories=new Set()){
  requireValue(isRepo(admittedRepository)&&sameKeys(raw,['version','action','scope','repository','period','start','end','model','phase','issue','session','group','page','pageSize','trendByModel']));
  const r={version:1,action:'query',scope:'repository',period:'30d',group:'issue',page:1,pageSize:50,trendByModel:true,...raw};
  requireValue(raw.version===1&&r.version===1&&['query','refresh'].includes(r.action)&&['repository','portfolio'].includes(r.scope)&&PERIODS.has(r.period)&&DIMENSIONS.has(r.group)&&positive(r.page)&&positive(r.pageSize,MAX_PAGE)&&(r.page-1)*r.pageSize<MAX_EVENTS&&typeof r.trendByModel==='boolean');
  if('repository' in r)requireValue(r.scope==='portfolio'&&isRepo(r.repository)&&portfolioRepositories.has(r.repository));
  if('issue' in r)requireValue(positive(r.issue,2147483647)&&(r.scope==='repository'||'repository' in r));
  if('model' in r)requireValue(isModel(r.model));
  if('phase' in r)requireValue(isPhase(r.phase));
  if('session' in r)requireValue(typeof r.session==='string'&&sessionPattern.test(r.session));
  if(r.period==='custom')requireValue(date(r.start)&&date(r.end)&&r.start<=r.end);
  else requireValue(!('start' in r)&&!('end' in r));
  return r;
}
function totals(obj){
  requireValue(record(obj)&&int(obj.calls)&&int(obj.sessions)&&obj.sessions<=obj.calls&&metric(obj.tokens)&&metric(obj.usdEquivalent)&&typeof obj.tokensComplete==='boolean'&&metric(obj.cacheHitPercent));
  const safe={calls:obj.calls,sessions:obj.sessions,tokens:obj.tokens,usdEquivalent:obj.usdEquivalent,tokensComplete:obj.tokensComplete,cacheHitPercent:obj.cacheHitPercent!==null&&obj.cacheHitPercent<=100?obj.cacheHitPercent:null};
  for(const k of METRICS){
    const v=obj[k];requireValue(record(v)&&int(v.known)&&int(v.missing)&&v.known+v.missing===obj.calls&&(v.value===null||int(v.value,Number.MAX_SAFE_INTEGER))&&(v.known===0)===(v.value===null));
    safe[k]={value:v.value,known:v.known,missing:v.missing};
  }
  requireValue(obj.tokensComplete===Boolean(obj.calls&&safe.input.known===obj.calls&&safe.output.known===obj.calls)&&(obj.usdEquivalent===null)===(safe.nano_aiu.value===null));
  const tokenSum=safe.input.known||safe.output.known?(safe.input.value??0)+(safe.output.value??0):null;
  requireValue(safe.tokens===tokenSum&&Boolean(safe.calls)===Boolean(safe.sessions));
  if(safe.nano_aiu.value!==null)requireValue(Math.abs(safe.usdEquivalent-safe.nano_aiu.value/100_000_000_000)<=1e-10);
  requireValue(safe.calls>0?iso(obj.firstObserved)&&iso(obj.lastObserved)&&Date.parse(obj.firstObserved)<=Date.parse(obj.lastObserved):obj.firstObserved===null&&obj.lastObserved===null);
  return {...safe,firstObserved:obj.firstObserved,lastObserved:obj.lastObserved};
}
function windowValue(w){
  requireValue(record(w)&&['start','endExclusive','effectiveStart','startLocal','endLocalExclusive'].every(k=>iso(w[k]))&&['retentionLimited','currentEnrollmentLimited'].every(k=>typeof w[k]==='boolean')&&Date.parse(w.start)<=Date.parse(w.effectiveStart)&&Date.parse(w.effectiveStart)<=Date.parse(w.endExclusive));
  requireValue(Date.parse(w.startLocal)===Date.parse(w.start)&&Date.parse(w.endLocalExclusive)===Date.parse(w.endExclusive));
  return {start:w.start,endExclusive:w.endExclusive,effectiveStart:w.effectiveStart,startLocal:w.startLocal,endLocalExclusive:w.endLocalExclusive,retentionLimited:w.retentionLimited,currentEnrollmentLimited:w.currentEnrollmentLimited};
}
function retentionPolicy(r){
  if(r.schemaVersion===1){
    requireValue(r.retentionDays===180&&!('retentionPolicy' in r));
    return {retentionDays:180};
  }
  const p=r.retentionPolicy;
  const utc=x=>iso(x)&&x.endsWith('+00:00');
  requireValue(r.schemaVersion===2&&!('retentionDays' in r)&&sameKeys(p,['unit','months','cutoff','historyStart','transitionFloor'])&&p.unit==='calendar-months'&&p.months===24&&[p.cutoff,p.historyStart,p.transitionFloor].every(utc)&&p.historyStart===(p.cutoff>p.transitionFloor?p.cutoff:p.transitionFloor));
  return {retentionPolicy:{unit:p.unit,months:p.months,cutoff:p.cutoff,historyStart:p.historyStart,transitionFloor:p.transitionFloor}};
}
function parseReport(raw,request,admittedRepository){
  requireValue(typeof raw==='string'&&Buffer.byteLength(raw,'utf8')<=MAX_REPORT_BYTES&&isRepo(admittedRepository));
  const r=JSON.parse(raw);
  requireValue(record(r)&&[1,2].includes(r.schemaVersion)&&['ok','partial','disabled','unavailable'].includes(r.status));
  if(['disabled','unavailable'].includes(r.status))return {schemaVersion:r.schemaVersion,status:r.status};
  const selected=request.scope==='repository'?admittedRepository:request.repository??null;
  requireValue(r.scope===request.scope&&r.repository===selected&&r.group===request.group&&r.page===request.page&&r.pageSize===request.pageSize&&r.eventCapacity===MAX_EVENTS&&r.costSemantics==='observed Copilot only; not billed charges or complete usage'&&typeof r.hasMore==='boolean'&&typeof r.priorComparable==='boolean'&&typeof r.remainingModelSeries==='boolean'&&['day','week','month'].includes(r.bucketGrain));
  const retention=retentionPolicy(r);
  const observed=totals(r.totals), prior=totals(r.priorTotals), c=r.coverage;
  requireValue(record(c)&&int(c.observedCalls)&&c.observedCalls===observed.calls&&int(c.attributedCalls)&&int(c.unattributedCalls)&&c.attributedCalls+c.unattributedCalls===c.observedCalls&&int(c.conflictingCalls)&&c.conflictingCalls<=c.unattributedCalls&&c.completeProviderCoverage===false);
  requireValue(Array.isArray(r.workspaceCoverage)&&r.workspaceCoverage.length<=1000);
  const repositories=new Set();
  const workspaces=r.workspaceCoverage.map(w=>{
    requireValue(record(w)&&isRepo(w.repository)&&(!selected||selected===w.repository)&&!repositories.has(w.repository)&&positive(w.enrolledWorkspaces)&&int(w.refreshedWorkspaces)&&w.refreshedWorkspaces<=w.enrolledWorkspaces&&int(w.pendingWorkspaces)&&w.pendingWorkspaces<=w.enrolledWorkspaces&&(w.oldestRefresh===null||iso(w.oldestRefresh))&&iso(w.earliestCurrentEnrollment)&&iso(w.latestCurrentEnrollment));
    repositories.add(w.repository);
    return {repository:w.repository,enrolledWorkspaces:w.enrolledWorkspaces,refreshedWorkspaces:w.refreshedWorkspaces,pendingWorkspaces:w.pendingWorkspaces,oldestRefresh:w.oldestRefresh,earliestCurrentEnrollment:w.earliestCurrentEnrollment,latestCurrentEnrollment:w.latestCurrentEnrollment};
  });
  if(selected)requireValue(repositories.has(selected));
  requireValue(Array.isArray(r.rows)&&r.rows.length<=request.pageSize&&(!r.hasMore||r.rows.length===request.pageSize)&&Array.isArray(r.trends)&&r.trends.length<=366&&Array.isArray(r.modelTrends)&&r.modelTrends.length<=366*14);
  const rows=r.rows.map(row=>{
    let label;
    if(r.group==='repository'||r.group==='issue'){requireValue(repositories.has(row.repo));label={repo:row.repo};if(r.group==='issue'){requireValue((row.issue===null||positive(row.issue,2147483647))&&(!('issue' in request)||row.issue===request.issue));label.issue=row.issue;}}
    else if(r.group==='model'){requireValue(isModel(row.model)&&(!('model' in request)||row.model===request.model));label={model:row.model};}
    else if(r.group==='phase'){requireValue(isPhase(row.phase)&&(!('phase' in request)||row.phase===request.phase));label={phase:row.phase};}
    else {requireValue(typeof row.session==='string'&&sessionPattern.test(row.session)&&(!('session' in request)||row.session===request.session));label={session:row.session};}
    return {...label,...totals(row)};
  });
  const trends=r.trends.map(t=>{requireValue(date(t.bucket));return {bucket:t.bucket,...totals(t)};});
  const modelTrends=r.modelTrends.map(t=>{requireValue(date(t.bucket)&&typeof t.remainingModels==='boolean'&&(t.remainingModels?t.model===null:isModel(t.model)&&(!('model' in request)||t.model===request.model)));return {bucket:t.bucket,model:t.model,remainingModels:t.remainingModels,...totals(t)};});
  requireValue(rows.reduce((n,t)=>n+t.calls,0)<=observed.calls&&rows.every(t=>t.calls>0));
  requireValue(new Set(rows.map(t=>JSON.stringify([t.repo,t.issue,t.model,t.phase,t.session]))).size===rows.length);
  requireValue(new Set(trends.map(t=>t.bucket)).size===trends.length&&new Set(modelTrends.map(t=>JSON.stringify([t.bucket,t.model]))).size===modelTrends.length);
  const reconciles=parts=>parts.reduce((n,t)=>n+t.calls,0)===observed.calls&&METRICS.every(k=>parts.reduce((n,t)=>n+t[k].known,0)===observed[k].known&&parts.reduce((n,t)=>n+(t[k].value??0),0)===(observed[k].value??0));
  requireValue(reconciles(trends));
  if(request.trendByModel)requireValue(reconciles(modelTrends));
  else requireValue(modelTrends.length===0);
  const win=windowValue(r.window),prev=windowValue(r.priorWindow);
  if(r.schemaVersion===2)for(const w of [win,prev]){
    const effective=Math.max(Date.parse(w.start),Date.parse(retention.retentionPolicy.historyStart));
    requireValue(w.retentionLimited===(effective>Date.parse(w.start))&&Date.parse(w.effectiveStart)===Math.min(effective,Date.parse(w.endExclusive)));
  }
  if(request.period==='custom')requireValue(win.startLocal.slice(0,10)===request.start&&(win.endLocalExclusive.slice(0,10)===request.end||Date.parse(win.endLocalExclusive.slice(0,10)+'T00:00:00Z')===Date.parse(request.end+'T00:00:00Z')+86400000));
  // A closed window ends at local midnight and gets no refresh tolerance.
  const tolerance=/T00:00:00(?:\.0+)?(?:[+-]|Z|$)/.test(win.endLocalExclusive)?0:REFRESH_TOLERANCE_MS;
  if(r.priorComparable)requireValue(r.status==='ok'&&workspaces.every(w=>!w.pendingWorkspaces&&w.refreshedWorkspaces===w.enrolledWorkspaces&&Date.parse(w.oldestRefresh)>=Date.parse(win.endExclusive)-tolerance)&&!win.retentionLimited&&!win.currentEnrollmentLimited&&!prev.retentionLimited&&!prev.currentEnrollmentLimited&&observed.calls>0&&prior.calls>0&&observed.nano_aiu.missing===0&&prior.nano_aiu.missing===0);
  requireValue(record(r.refresh)&&['not-requested','ok','partial','disabled','native-unavailable','retry','capacity','unavailable-or-busy','hook-ready','hook-conflict','hook-missing','hook-unavailable','hook-disabled'].includes(r.refresh.status)&&((request.action==='query')===(r.refresh.status==='not-requested')));
  const attributed=c.attributedSubtotal===null?null:totals(c.attributedSubtotal),unattributed=c.unattributedSubtotal===null?null:totals(c.unattributedSubtotal);
  requireValue((attributed?.calls??0)===c.attributedCalls&&(unattributed?.calls??0)===c.unattributedCalls&&reconciles([attributed,unattributed].filter(Boolean)));
  const cumulative=r.cumulativeIssueTotals===null?null:totals(r.cumulativeIssueTotals);
  requireValue(('issue' in request)===Boolean(cumulative));
  return {schemaVersion:r.schemaVersion,status:r.status,cumulativeIssueTotals:cumulative,scope:r.scope,repository:r.repository,group:r.group,page:r.page,pageSize:r.pageSize,hasMore:r.hasMore,costSemantics:r.costSemantics,...retention,eventCapacity:r.eventCapacity,window:win,priorWindow:prev,totals:observed,priorTotals:prior,priorComparable:r.priorComparable,coverage:{observedCalls:c.observedCalls,attributedCalls:c.attributedCalls,unattributedCalls:c.unattributedCalls,conflictingCalls:c.conflictingCalls,completeProviderCoverage:false,attributedSubtotal:attributed,unattributedSubtotal:unattributed},workspaceCoverage:workspaces,rows,trends,modelTrends,bucketGrain:r.bucketGrain,remainingModelSeries:r.remainingModelSeries,refreshStatus:r.refresh.status};
}
// Fixed advisor request/reply contract. No paths, free-form questions, provider
// objects or telemetry enter the deterministic policy request.
const routingFields=Object.freeze({
  phase:['analyze','plan','implement','review','unblock','deliver','work','unknown'],
  workKind:['deterministic','mechanical','substantive','unknown'],
  complexity:['low','medium','high','unknown'],
  risk:['LIGHT','STANDARD','ELEVATED','unknown'],
  host:['native','github-first','unknown']
});
const routingReasons=new Set(['native-required','independent-review','deterministic-first',
  'simple-triage','analysis-planning','mechanical','implementation','bounded-recovery',
  'insufficient-context','route-unverified','session-continuity']);
function validateRoutingRequest(raw){
  const keys=['version',...Object.keys(routingFields)];
  requireValue(sameKeys(raw,keys)&&Object.keys(raw).length===keys.length&&raw.version===1);
  const result={version:1};
  for(const [key,allowed] of Object.entries(routingFields)){
    requireValue(allowed.includes(raw[key]));result[key]=raw[key];
  }
  return result;
}
function parseRoutingAdvice(raw,request){
  requireValue(typeof raw==='string'&&Buffer.byteLength(raw,'utf8')<=16_384);
  const v=JSON.parse(raw),r=validateRoutingRequest(request);
  const keys=['version','request','status','model','suggestedEffort','alternatives','modelAvailability',
    'effortAvailability','policyDigest','reasonCodes','independentReviewRequiredByRoleOrRisk','nativeRequiredByRisk','adaptiveEvidence'];
  requireValue(sameKeys(v,keys)&&Object.keys(v).length===keys.length&&v.version===1);
  const echo=validateRoutingRequest(v.request);
  requireValue(Object.keys(r).every(k=>r[k]===echo[k])&&
    ['policy-preference','deterministic','no-recommendation'].includes(v.status)&&
    typeof v.policyDigest==='string'&&/^[a-f0-9]{64}$/.test(v.policyDigest)&&
    v.independentReviewRequiredByRoleOrRisk===(r.phase==='review'||r.risk==='ELEVATED'?true:r.risk==='unknown'?null:false)&&
    v.nativeRequiredByRisk===(r.risk==='unknown'?null:r.risk==='ELEVATED')&&v.adaptiveEvidence==='insufficient'&&
    Array.isArray(v.reasonCodes)&&v.reasonCodes.length>0&&v.reasonCodes.length<=8&&
    v.reasonCodes.every(x=>routingReasons.has(x))&&new Set(v.reasonCodes).size===v.reasonCodes.length&&
    v.reasonCodes.includes('session-continuity')&&(!v.independentReviewRequiredByRoleOrRisk||v.reasonCodes.includes('independent-review'))&&
    (!v.nativeRequiredByRisk||v.reasonCodes.includes('native-required')));
  const preference=v.status==='policy-preference';
  const safeModel=x=>isModel(x)&&x!=='unknown'&&x.length<=80;
  requireValue((preference?safeModel(v.model):v.model===null)&&
    (preference?[null,'medium','high'].includes(v.suggestedEffort):v.suggestedEffort===null)&&
    Array.isArray(v.alternatives)&&v.alternatives.length<=12&&v.alternatives.every(safeModel)&&
    new Set(v.alternatives).size===v.alternatives.length&&!v.alternatives.includes(v.model)&&
    (preference||v.alternatives.length===0)&&
    v.modelAvailability===(preference?'unknown':'not-applicable')&&
    v.effortAvailability===(preference?'unknown':'not-applicable')&&
    (r.phase!=='review'||v.status!=='deterministic'&&v.alternatives.length===0)&&
    (!(r.risk==='ELEVATED'&&r.host==='github-first')||v.status==='no-recommendation')&&
    (v.status!=='deterministic'||r.workKind==='deterministic'));
  return {version:1,request:r,status:v.status,model:v.model,suggestedEffort:v.suggestedEffort,
    alternatives:v.alternatives.slice(),modelAvailability:v.modelAvailability,
    effortAvailability:v.effortAvailability,policyDigest:v.policyDigest,
    reasonCodes:v.reasonCodes.slice(),independentReviewRequiredByRoleOrRisk:v.independentReviewRequiredByRoleOrRisk,
    nativeRequiredByRisk:v.nativeRequiredByRisk,adaptiveEvidence:'insufficient'};
}
module.exports={validateRequest,parseReport,totals,retentionPolicy,validateRoutingRequest,parseRoutingAdvice};
