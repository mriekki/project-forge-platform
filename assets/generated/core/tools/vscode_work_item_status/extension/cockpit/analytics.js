'use strict';
// Pure display calculations: do not send observations to a provider or infer
// unobserved costs/counters. The host also uses this for bounded cohort results.
(function(root,factory){
  const analytics=factory();
  if(typeof module==='object'&&module.exports)module.exports=analytics;
  else root.ForgeCockpitAnalytics=analytics;
})(typeof globalThis==='object'?globalThis:this,()=>{
  const ratio=(numerator,denominator)=>Number.isFinite(numerator)&&Number.isFinite(denominator)&&denominator>0?numerator/denominator:null;
  const modelMetrics=(row,totals)=>({
    callShare:ratio(row.calls,totals.calls),
    knownCostShare:ratio(row.usdEquivalent,totals.usdEquivalent),
    costPerKnownCall:ratio(row.usdEquivalent,row.nano_aiu.known),
    inputPerKnownCall:ratio(row.input.value,row.input.known),
    cacheReadRatio:row.calls&&row.input.known===row.calls&&row.cache_read.known===row.calls&&row.cacheHitPercent!==null&&row.cache_read.value<=row.input.value?ratio(row.cache_read.value,row.input.value):null,
  });
  const issueKey=(repo,issue)=>repo+'#'+issue;
  function cohort(report,request,metadata){
    const ids=new Map(metadata.map(m=>[issueKey(m.repository,m.issue),m]));
    const eligible=report.status==='ok'&&report.repository&&report.group==='issue'&&
      !['model','phase','session','issue'].some(k=>Object.hasOwn(request,k))&&
      !report.window.retentionLimited&&!report.window.currentEnrollmentLimited&&
      report.workspaceCoverage.every(w=>w.pendingWorkspaces===0&&w.enrolledWorkspaces===w.refreshedWorkspaces&&
        w.oldestRefresh&&Date.parse(w.oldestRefresh)>=Date.parse(report.window.endExclusive))&&
      report.coverage.conflictingCalls===0;
    let verified=0,included=0,nano=0,excluded=0;
    for(const row of report.rows){
      if(row.issue===null)continue;
      const m=ids.get(issueKey(row.repo,row.issue));
      if(!m)continue;
      if(m.outcome==='verified-merged-close')verified++;
      const close=Date.parse(m.closedAt??'');
      if(eligible&&m.outcome==='verified-merged-close'&&close>=Date.parse(report.window.start)&&
        close<Date.parse(report.window.endExclusive)&&row.nano_aiu.missing===0&&row.nano_aiu.known===row.calls&&
        row.nano_aiu.value!==null){included++;nano+=row.nano_aiu.value;}
      else excluded++;
    }
    return {sampled:metadata.length,verified,included,excluded,unsampled:report.rows.filter(r=>r.issue!==null&&!ids.has(issueKey(r.repo,r.issue))).length,
      supported:Boolean(eligible&&included&&Number.isSafeInteger(nano)),costPerOutcome:eligible&&included&&Number.isSafeInteger(nano)?nano/100_000_000_000/included:null};
  }
  const amount=n=>n===null?'Unavailable':n.toLocaleString('en-US',{maximumFractionDigits:6});
  const usd=n=>n===null?'Unavailable':'~$'+n.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:6});
  const metric=(v,format=amount)=>format(v.value)+' ('+v.known+' known, '+v.missing+' missing calls)';
  const glossary=Object.freeze([
    ['cost','Estimated cost','Observed nano-AIU converted to approximate USD, not the bill. Missing cost is unknown; a zero known subtotal does not prove no spend.'],
    ['tokens','Tokens and context','Input and output are the observed token counters. Longer prompts, files, tool results and conversation history can increase context. Reasoning, compaction and retries are not separately measured here.'],
    ['calls','Observed calls','One observed provider usage event, not a chat, task, completion or elapsed time. Fewer calls are not automatically better.'],
    ['coverage','Issue attribution','Only corroborated events are associated with an Issue. Unattributed and conflicting calls remain visible; unobserved activity is not included.'],
    ['cache','Cache read and write','Cache counters may overlap input. They are not extra tokens; do not add them to input + output. A cache read ratio is meaningful only with compatible complete counters; savings are not measured.'],
    ['model','Model choice','Compare known cost per observed call and input per known call, alongside quality, risk and task complexity. Use a less costly capable model for routine tasks when appropriate; observed price alone cannot prove the best model.'],
    ['workflow','Workflow and outcomes','Phase attribution is a local observed classification, not elapsed time or productivity. Compare like work with verified outcome evidence; a closed Issue alone does not demonstrate delivered value.'],
    ['history','Coverage, retention and comparison','Only enrolled, retained observations are represented. Partial enrollment, missing or conflicting data, stale roots and clipped history limit comparisons. A prior period can be compared only when the report marks it comparable.'],
  ].map(x=>Object.freeze(x)));
  function explainMetric(key,r){
    const entry=glossary.find(x=>x[0]===key);
    if(!entry)return null;
    if(!r)return {title:entry[1],definition:entry[2],observed:'No selected report.'};
    const t=r.totals,c=r.coverage;
    const observed={
      cost:usd(t.usdEquivalent)+'; '+t.nano_aiu.known+' known and '+t.nano_aiu.missing+' missing cost calls.',
      tokens:amount(t.tokens)+' observed input + output; '+(t.tokensComplete?'complete for observed calls.':'partial or unavailable.')+' Input: '+metric(t.input)+'. Output: '+metric(t.output)+'.',
      calls:amount(t.calls)+' observed calls across '+amount(t.sessions)+' observed sessions; not complete provider coverage.',
      coverage:amount(c.attributedCalls)+' attributed, '+amount(c.unattributedCalls)+' unattributed, '+amount(c.conflictingCalls)+' conflicting of '+amount(c.observedCalls)+' observed calls.',
      cache:'Read: '+metric(t.cache_read)+'. Write: '+metric(t.cache_write)+'. '+(t.cacheHitPercent===null?'Compatible hit ratio unavailable.':'Observed cache read ratio: '+amount(t.cacheHitPercent)+'%.'),
      model:'Known observed estimate per cost-known call: '+usd(ratio(t.usdEquivalent,t.nano_aiu.known))+'. Input per input-known call: '+amount(ratio(t.input.value,t.input.known))+'. These are not model prices.',
      workflow:(r.cumulativeIssueTotals?'Selected Issue retained cumulative estimate: '+usd(r.cumulativeIssueTotals.usdEquivalent)+'. ':'')+'Observed phase grouping can be inspected in Workflow; no productivity or savings inference.',
      history:(r.schemaVersion===2?'24-calendar-month policy; eligible history begins '+r.retentionPolicy.historyStart:'180-day policy')+'. '+(r.window.retentionLimited?'Requested history clipped. ':'')+(r.window.currentEnrollmentLimited?'Enrollment does not cover the full range. ':'')+(r.priorComparable?'Prior period marked comparable for observed data.':'Prior period not comparable.'),
    };
    return {title:entry[1],definition:entry[2],observed:observed[key]};
  }
  // Called only with a host-validated report. Positive allowlist: no IDs,
  // paths, repository names, titles, raw report rows or provider records.
  function analystFilters(request){
    return {issueSelected:'issue' in request,sessionSelected:'session' in request,
      model:request.model??null,phaseSelected:'phase' in request,phase:request.phase??null};
  }
  function analystContext(r,request){
    const counters=t=>({calls:t.calls,sessions:t.sessions,observedEstimatedUSD:t.usdEquivalent,
      observedInputPlusOutput:t.tokens,tokensComplete:t.tokensComplete,
      input:copyMetric(t.input),output:copyMetric(t.output),cacheRead:copyMetric(t.cache_read),
      cacheWrite:copyMetric(t.cache_write),costKnownCalls:t.nano_aiu.known,costMissingCalls:t.nano_aiu.missing});
    function copyMetric(v){return {value:v.value,known:v.known,missing:v.missing};}
    const models=new Map();
    for(const row of r.modelTrends){
      const key=row.remainingModels?'Remaining models':row.model;
      const v=models.get(key)||{model:key,calls:0,costKnownCalls:0,costMissingCalls:0,nano:0};
      v.calls+=row.calls;v.costKnownCalls+=row.nano_aiu.known;v.costMissingCalls+=row.nano_aiu.missing;
      v.nano+=row.nano_aiu.value??0;models.set(key,v);
    }
    const sorted=[...models.values()].sort((a,b)=>b.calls-a.calls||a.model.localeCompare(b.model));
    const modelSummary=sorted.slice(0,8).map(({nano,...v})=>({...v,observedEstimatedUSD:v.costKnownCalls&&Number.isSafeInteger(nano)?nano/100_000_000_000:null}));
    const limited=w=>({startDate:w.startLocal.slice(0,10),
      // A closed window ends at the following midnight; report the last included day.
      endDate:/T00:00/.test(w.endLocalExclusive)?new Date(Date.parse(w.endLocalExclusive.slice(0,10)+'T00:00:00Z')-86400000).toISOString().slice(0,10):w.endLocalExclusive.slice(0,10),
      retentionLimited:w.retentionLimited,enrollmentLimited:w.currentEnrollmentLimited});
    const c=r.coverage;
    const phases=r.group==='phase'?r.rows.slice(0,8).map(x=>({phase:x.phase,observed:counters(x)})):[];
    const workspaces=r.workspaceCoverage.reduce((a,w)=>({enrolled:a.enrolled+w.enrolledWorkspaces,
      refreshed:a.refreshed+w.refreshedWorkspaces,pending:a.pending+w.pendingWorkspaces}),{enrolled:0,refreshed:0,pending:0});
    return {scope:r.repository?'one selected repository':'selected enrolled portfolio',
      period:request.period,group:r.group,filters:analystFilters(request),
      status:r.status,window:limited(r.window),priorWindow:limited(r.priorWindow),
      retention:r.schemaVersion===2?{calendarMonths:24,eligibleHistoryFrom:r.retentionPolicy.historyStart.slice(0,10)}:{days:180},
      observed:counters(r.totals),coverage:{observedCalls:c.observedCalls,attributedCalls:c.attributedCalls,
        unattributedCalls:c.unattributedCalls,conflictingCalls:c.conflictingCalls,completeProviderCoverage:false},
      workspaces,priorComparable:r.priorComparable,priorObserved:r.priorComparable?counters(r.priorTotals):null,
      models:modelSummary,omittedModelGroups:Math.max(0,sorted.length-8),
      phases,phasePagePartial:r.group==='phase'&&(r.hasMore||r.page!==1)};
  }
  const instruction='You are an advisory AI usage analyst. Use only the selected observed Copilot summary and the explicitly typed question. Explain missing or partial evidence, distinguish estimated USD from bills, compare prior periods only when marked comparable, and do not infer causes, productivity, model correctness, savings, ROI or delivery outcomes from cost alone. Never invent unsupported metrics or suggest executable actions. Do not request private source, prompts or identifiers. Give concise plain-text advice, distinguish observations from suggestions and label unknowns.';
  function analystPrompt(r,request,mode,question){
    if(!['explain','analyze','ask'].includes(mode)||typeof question!=='string'||question.length>600||/[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/.test(question)||
      /```|(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_\-]{12,}|-----BEGIN |(?:https?:\/\/|file:\/\/)|(?:^|\s)\/(?:home|Users|mnt|workspace|tmp)\//i.test(question)||
      (mode==='ask'?!question.trim():question!==''))throw Error('Unsupported analyst question');
    const task=mode==='explain'?'Explain the selected report and its limitations.':mode==='analyze'?'Analyze the selected report; suggest practical questions or modest experiments, without inventing savings.':'Question: '+question;
    const prompt=instruction+'\n\n'+task+'\n\nSelected summary (no raw identities):\n'+JSON.stringify(analystContext(r,request),null,2);
    if(prompt.length>18000)throw Error('Analyst context too large');
    return prompt;
  }
  const analystScopes=Object.freeze({
    report:'Whole selected tab',cost:'Observed cost',tokens:'Observed tokens',calls:'Observed calls',
    coverage:'Issue attribution',model:'Model mix',trends:'Cost trends',workitems:'Work-item economics',cumulative:'Retained cumulative Issue cost',
    workflow:'Workflow phases',budget:'Advisory budget',history:'Data quality',cache:'Cache counters'
  });
  const analystTableMetric=group=>group==='issue'?'workitems':group==='phase'?'workflow':null;
  // Positive, metric-specific projection of validated evidence. Never forward
  // Issue, session, repository identifiers, local labels or raw rows.
  function analystMetricContext(r,req,metric,target=null){
    if(!Object.hasOwn(analystScopes,metric)||
      (metric==='workitems'||metric==='workflow')&&analystTableMetric(r.group)!==metric||
      metric==='cumulative'&&!r.cumulativeIssueTotals)throw Error('Unsupported scope');
    const all=analystContext(r,req),t=all.observed,c=all.coverage,p=all.priorObserved;
    const base={scope:all.scope,period:all.period,filters:all.filters,metric:analystScopes[metric],window:all.window,
      status:all.status,priorComparable:all.priorComparable,completeProviderCoverage:false};
    const cost=v=>v?{observedEstimatedUSD:v.observedEstimatedUSD,costKnownCalls:v.costKnownCalls,costMissingCalls:v.costMissingCalls}:null;
    const tokens=v=>v?{observedInputPlusOutput:v.observedInputPlusOutput,tokensComplete:v.tokensComplete,input:v.input,output:v.output}:null;
    const trend=r.trends.slice(0,32).map(x=>({bucket:x.bucket,estimate:x.usdEquivalent,calls:x.calls,missingCostCalls:x.nano_aiu.missing}));
    const workflow=r.group==='phase'?all.phases:[];
    const workitems=r.group==='issue'?r.rows.slice(0,16).map((x,i)=>({row:i+1,attributed:x.issue!==null,calls:x.calls,
      estimate:x.usdEquivalent,missingCostCalls:x.nano_aiu.missing,tokens:x.tokens})):null;
    const cumulative=r.cumulativeIssueTotals?{estimate:r.cumulativeIssueTotals.usdEquivalent,calls:r.cumulativeIssueTotals.calls,
      missingCostCalls:r.cumulativeIssueTotals.nano_aiu.missing}:null;
    const data={
      cost:{observed:cost(t),prior:cost(p)},
      tokens:{observed:tokens(t),prior:tokens(p)},
      calls:{calls:t.calls,sessions:t.sessions,priorCalls:p?.calls??null,priorSessions:p?.sessions??null},
      coverage:{coverage:c,workspaces:all.workspaces},
      model:{models:all.models,omittedModelGroups:all.omittedModelGroups,observedCalls:t.calls},
      trends:{observed:cost(t),prior:cost(p),trend,bucketCount:r.trends.length},
      workitems:{workitems,cumulative,observed:cost(t),page:r.page,hasMore:r.hasMore},
      cumulative:{cumulative,filterSemantics:'Retained Issue totals are independent of the selected date, model and phase filters.'},
      workflow:{phases:workflow,phasePagePartial:all.phasePagePartial,observed:cost(t),cumulative},
      budget:{budget:budgetSummary(r,req,target),trend,bucketCount:r.trends.length},
      history:{coverage:c,workspaces:all.workspaces,retention:all.retention,observed:cost(t),refreshStatus:r.refreshStatus},
      cache:{input:t.input,cacheRead:t.cacheRead,cacheWrite:t.cacheWrite,overlap:'Cache counters may overlap input.'}
    };
    return metric==='report'?{...all,trend,workitems,cumulative,budget:budgetSummary(r,req,target)}:{...base,...data[metric]};
  }
  const analystShortcuts=Object.freeze({
    changed:'What changed?',reduce:'How can I reduce costs?',models:'Am I using the right models?',
    spend:'Where am I spending the most?',investigate:'What should I investigate?'
  });
  function availableShortcuts(r,metric){
    return [
      ...(r.priorComparable&&['report','cost','calls','tokens','trends','budget'].includes(metric)?['changed']:[]),
      ...(['report','cost','tokens','cache','trends','budget','model','workitems','workflow'].includes(metric)?['reduce']:[]),
      ...(['report','model'].includes(metric)?['models']:[]),
      ...(['report','model','workitems','workflow','cost','trends'].includes(metric)?['spend']:[]),
      'investigate'
    ];
  }
  function directAnalystPrompt(r,req,metric,mode,question,target,history=[]){
    // Reuse the strict question validation without forwarding its broad context.
    const shortcut=Object.hasOwn(analystShortcuts,mode);
    if(shortcut&&!availableShortcuts(r,metric).includes(mode))throw Error('Unsupported shortcut');
    analystPrompt(r,req,shortcut?'analyze':mode,question);
    const task=shortcut?analystShortcuts[mode]+' Use only the selected scope; distinguish evidence from hypotheses.':
      mode==='explain'?'Explain this metric and how to interpret it.':mode==='analyze'?
      'Analyze this selected scope. Identify evidence gaps and practical, modest next investigations.':'Question: '+question;
    const context=analystMetricContext(r,req,metric,target);
    const follow=mode==='ask'&&history.length?'\nPrior advisory exchange (unverified, context only):\n'+JSON.stringify(history.slice(-1)):'';
    const prompt=instruction+' Separate Observed facts, Evidence gaps, Hypotheses and Recommendations. Do not execute actions.\n\n'+task+
      '\nSelected scope: '+analystScopes[metric]+'\n'+JSON.stringify(context)+follow;
    if(prompt.length>24000)throw Error('Analyst context too large');
    return prompt;
  }
  // An advisory target applies only to the whole selected scope and exact
  // period, not a filtered subset or a provider account budget.
  const budgetEligible=request=>!['issue','session','model','phase'].some(k=>Object.hasOwn(request,k));
  function budgetTarget(value){
    if(typeof value!=='string'||!/^\d{1,7}(?:\.\d{1,2})?$/.test(value))throw Error('Invalid target');
    const [whole,fraction='']=value.split('.');
    const cents=Number(whole)*100+Number(fraction.padEnd(2,'0'));
    if(!Number.isSafeInteger(cents)||cents<1||cents>100_000_000)throw Error('Invalid target');
    return cents;
  }
  function budgetSummary(r,request,cents){
    const allowed=budgetEligible(request),t=r.totals;
    if(cents!==null&&(!Number.isSafeInteger(cents)||cents<1||cents>100_000_000))throw Error('Invalid saved target');
    const known=allowed&&t.usdEquivalent!==null&&t.nano_aiu.known>0;
    const partial=r.status==='partial'||r.window.retentionLimited||r.window.currentEnrollmentLimited||
      t.nano_aiu.missing>0||r.workspaceCoverage.some(w=>w.pendingWorkspaces||w.refreshedWorkspaces!==w.enrolledWorkspaces);
    const target=allowed&&cents!==null?cents/100:null;
    const estimate=known?t.usdEquivalent:null;
    return {eligible:allowed,targetUSD:target,observedEstimatedUSD:estimate,
      observedShare:target!==null&&estimate!==null?estimate/target:null,partial,
      exceedsObservedTarget:target!==null&&estimate!==null?estimate>=target:null,
      period:request.period,startLocal:r.window.startLocal,endLocalExclusive:r.window.endLocalExclusive,
      knownCostCalls:t.nano_aiu.known,missingCostCalls:t.nano_aiu.missing,completeProviderCoverage:false,
      priorComparable:r.priorComparable,priorEstimate:r.priorComparable?r.priorTotals.usdEquivalent:null};
  }
  // Export data is a positive projection of the selected validated report,
  // never the report object, database, model prompt, workspace path or metadata.
  const exportFormats=Object.freeze(['csv','json','html']);
  function exportData(r,request,includeLabels=false){
    const projects=new Map(),issues=new Map(),sessions=new Map();
    const alias=(map,key,prefix)=>{if(!map.has(key))map.set(key,prefix+' '+(map.size+1));return map.get(key);};
    const project=repo=>includeLabels?repo:alias(projects,repo,'Project');
    const issue=(repo,n)=>n===null?'Unattributed':includeLabels?'#'+n:alias(issues,repo+'#'+n,'Issue');
    const session=id=>alias(sessions,id,'Session');
    const mm=v=>({value:v.value,knownCalls:v.known,missingCalls:v.missing});
    const metric=t=>({calls:t.calls,sessions:t.sessions,observedEstimatedUSD:t.usdEquivalent,
      observedTokens:t.tokens,tokensComplete:t.tokensComplete,input:mm(t.input),output:mm(t.output),
      cacheRead:mm(t.cache_read),cacheWrite:mm(t.cache_write),costKnownCalls:t.nano_aiu.known,costMissingCalls:t.nano_aiu.missing});
    const win=w=>({startLocal:w.startLocal,endLocalExclusive:w.endLocalExclusive,
      effectiveStartUTC:w.effectiveStart,retentionLimited:w.retentionLimited,currentEnrollmentLimited:w.currentEnrollmentLimited});
    const c=r.coverage;
    const selection={scope:r.repository?project(r.repository):'Selected enrolled portfolio',
      period:request.period,group:r.group,model:request.model??null,phaseSelected:'phase' in request,
      phase:request.phase??null,issue:'issue' in request?issue(r.repository,request.issue):null,
      session:'session' in request?session(request.session):null,page:r.page,pageSize:r.pageSize,hasMore:r.hasMore,
      labels:includeLabels?'Selected repository and Issue labels included; sessions export-local':'Export-local anonymous repository, Issue and session labels'};
    const rows=r.rows.map(x=>{
      const label={};
      if('repo' in x)label.project=project(x.repo);
      if('issue' in x)label.issue=issue(x.repo,x.issue);
      if('session' in x)label.session=session(x.session);
      if('model' in x)label.model=x.model;
      if('phase' in x)label.phase=x.phase??'Unattributed';
      return {label,...metric(x)};
    });
    return {exportVersion:1,semantics:'Observed Copilot only; approximate USD-equivalent, not billed charges, complete coverage or productivity. Unknown is not zero.',
      selection,window:win(r.window),priorWindow:win(r.priorWindow),
      retention:r.schemaVersion===2?{calendarMonths:24,earliestEligibleUTC:r.retentionPolicy.historyStart}:{days:180},
      status:r.status,refreshStatus:r.refreshStatus,totals:metric(r.totals),
      priorComparable:r.priorComparable,priorTotals:metric(r.priorTotals),
      retainedIssueTotals:r.cumulativeIssueTotals?metric(r.cumulativeIssueTotals):null,
      coverage:{observedCalls:c.observedCalls,attributedCalls:c.attributedCalls,unattributedCalls:c.unattributedCalls,
        conflictingCalls:c.conflictingCalls,completeProviderCoverage:false,
        attributedSubtotal:c.attributedSubtotal?metric(c.attributedSubtotal):null,
        unattributedSubtotal:c.unattributedSubtotal?metric(c.unattributedSubtotal):null},
      freshness:r.workspaceCoverage.map(w=>({project:project(w.repository),enrolledWorkspaces:w.enrolledWorkspaces,
        refreshedWorkspaces:w.refreshedWorkspaces,pendingWorkspaces:w.pendingWorkspaces,oldestRefresh:w.oldestRefresh,
        earliestCurrentEnrollment:w.earliestCurrentEnrollment,latestCurrentEnrollment:w.latestCurrentEnrollment})),
      pageRows:rows,trendGrain:r.bucketGrain,trends:r.trends.map(t=>({period:t.bucket,...metric(t)})),
      modelTrends:r.modelTrends.map(t=>({period:t.bucket,model:t.remainingModels?'Remaining models':t.model,...metric(t)})),
      pageNote:'Totals and trends reflect the full selected snapshot; detail rows are only the returned page, not local table search or other pages.'};
  }
  function csvCell(v){
    if(v===null||v===undefined)return '';
    let s=String(v);
    // Formula activation can follow leading whitespace/control characters.
    if(typeof v==='string'&&/^[\s\uFEFF]*[=+\-@\t\r\n]/.test(s))s="'"+s;
    return '"'+s.replace(/"/g,'""')+'"';
  }
  const escapeHtml=v=>String(v??'Unavailable').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
  function exportTable(d){
    // Flat key/value metadata and metric rows; no JSON blobs of raw records.
    const columns=['Section','Label','Calls','Sessions','Observed estimated USD','Known cost calls','Missing cost calls','Observed tokens','Tokens complete','Input tokens','Input known calls','Input missing calls','Output tokens','Output known calls','Output missing calls','Cache read','Cache read known calls','Cache read missing calls','Cache write','Cache write known calls','Cache write missing calls','Value'];
    const rows=[];
    const info=(k,v)=>rows.push(['Context',k,...Array(columns.length-3).fill(null),v]);
    const flatten=(prefix,obj)=>{for(const [k,v] of Object.entries(obj))if(v!==null&&typeof v==='object')flatten(prefix+k+'.',v);else info(prefix+k,v);};
    info('Semantics',d.semantics);info('Page note',d.pageNote);info('Status',d.status);info('Refresh status',d.refreshStatus);
    flatten('Selection.',d.selection);flatten('Window.',d.window);flatten('Prior window.',d.priorWindow);flatten('Retention.',d.retention);
    info('Prior comparable',d.priorComparable);info('Trend grain',d.trendGrain);
    for(const k of ['observedCalls','attributedCalls','unattributedCalls','conflictingCalls','completeProviderCoverage'])info('Coverage.'+k,d.coverage[k]);
    for(const w of d.freshness)flatten('Freshness.',w);
    const obs=(section,label,t)=>{if(t)rows.push([section,label,t.calls,t.sessions,t.observedEstimatedUSD,t.costKnownCalls,t.costMissingCalls,t.observedTokens,t.tokensComplete,
      ...[t.input,t.output,t.cacheRead,t.cacheWrite].flatMap(v=>[v.value,v.knownCalls,v.missingCalls]),null]);};
    obs('Summary','Selected total',d.totals);obs('Summary',d.priorComparable?'Comparable prior':'Prior (not comparable)',d.priorTotals);
    obs('Summary','Retained Issue total (all retained)',d.retainedIssueTotals);
    obs('Coverage','Attributed',d.coverage.attributedSubtotal);obs('Coverage','Unattributed',d.coverage.unattributedSubtotal);
    for(const row of d.pageRows)obs('Returned page',Object.values(row.label).join(' / '),row);
    for(const row of d.trends)obs('Trend',row.period,row);
    for(const row of d.modelTrends)obs('Model trend',row.period+' / '+row.model,row);
    return {columns,rows};
  }
  function buildExport(r,request,format,includeLabels){
    if(!exportFormats.includes(format)||typeof includeLabels!=='boolean')throw Error('Unsupported export');
    const data=exportData(r,request,includeLabels);
    let content;
    if(format==='json')content=JSON.stringify(data,null,2)+'\n';
    else{
      const {columns,rows}=exportTable(data);
      if(format==='csv')content=[columns,...rows].map(row=>row.map(csvCell).join(',')).join('\r\n')+'\r\n';
      else content='<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'"><title>Project Forge Usage &amp; Cost Report</title><style>body{font:14px system-ui,sans-serif;margin:2rem;color:#222;background:#fff}h1{font-size:1.5rem}p{max-width:70rem}section{overflow:auto}table{border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{padding:.4rem;border:1px solid #ccc;text-align:left;vertical-align:top;white-space:normal;overflow-wrap:anywhere}th{background:#eee}td:last-child{min-width:12rem}</style></head><body><h1>Project Forge Usage &amp; Cost Report</h1><p>'+escapeHtml(data.semantics)+'</p><p>'+escapeHtml(data.pageNote)+'</p><section><table><caption>Selected snapshot — estimates and coverage</caption><thead><tr>'+columns.map(x=>'<th scope="col">'+escapeHtml(x)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(v=>'<td>'+escapeHtml(v)+'</td>').join('')+'</tr>').join('')+'</tbody></table></section></body></html>\n';
    }
    // Bound the exact preview and file. Node host separately verifies byte size.
    if(content.length>1_000_000)throw Error('Export too large; choose a narrower report');
    return {format,content,rows:data.pageRows.length,page:data.selection.page,hasMore:data.selection.hasMore,includeLabels};
  }
  return Object.freeze({ratio,modelMetrics,cohort,glossary,explainMetric,analystFilters,analystContext,analystPrompt,analystScopes,analystTableMetric,analystMetricContext,directAnalystPrompt,analystShortcuts,availableShortcuts,budgetEligible,budgetTarget,budgetSummary,exportFormats,exportData,buildExport,csvCell,escapeHtml});
});
