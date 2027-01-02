'use strict';
(() => {
  const vscode=acquireVsCodeApi();
  const analytics=ForgeCockpitAnalytics;
  const $=id=>document.getElementById(id);
  const num=n=>n===null?'Unavailable':new Intl.NumberFormat().format(n);
  const money=n=>n===null?'Unavailable':n>0&&n<.005?'~<$0.01':'~$'+n.toFixed(2);
  const pct=n=>Math.round(n*100)+'%';
  const text=(id,v)=>{$(id).textContent=String(v);};
  const option=(value,label)=>{const o=document.createElement('option');o.value=value;o.textContent=label;return o;};
  let epoch='', id=0, current='', issue=null, session=null, group='overview', page=1, grid=null, chart=null;
  let report=null, rows=[], columns=[], metadataPending=false, availableRepos=new Set(), availableModels=new Set(), loading=false, lastWindow=null;
  let routingBusy=false,routingResult=null;
  const routingFields=['routingPhase','routingKind','routingComplexity','routingRisk','routingHost'];
  const reasonText={
    'native-required':'ELEVATED work requires the native workflow; owning preflight confirms risk and route.',
    'independent-review':'Preserve independent review and its existing authority.',
    'deterministic-first':'Use the deterministic tool for this action, not a model session. All gates still apply.',
    'simple-triage':'Existing fast-execution preference for simple triage.',
    'analysis-planning':'Existing architect preference for analysis and planning.',
    'mechanical':'Existing fast-execution preference, within the implementation role choices.',
    'implementation':'Existing implementation preference and permitted alternatives.',
    'bounded-recovery':'Existing bounded recovery role. Stop after two failed targeted fixes or sooner without new evidence.',
    'insufficient-context':'No policy preference for this activity; clarify actual work before selecting a model.',
    'route-unverified':'Risk or intended host is unknown; this is not a route or preflight decision.',
    'session-continuity':'Retain a capable current session when policy permits; never switch models mid-session.'
  };
  function routingVisible(){return group==='model'||group==='phase';}
  function setRoutingBusy(busy){
    routingBusy=busy;
    for(const key of routingFields)$(key).disabled=busy;
    $('routingGet').disabled=busy||loading||!epoch||!routingVisible();
    $('routingCancel').disabled=!busy;
    $('routingCopy').disabled=busy||!routingResult||!epoch||loading;
  }
  function routingEvidence(){
    const guidance='Adaptive evidence: insufficient. Historical report data is not used to rank or select models.';
    if(!report){text('routingEvidence',guidance+' Selected report unavailable or disabled; policy advice remains independent.');return;}
    const c=report.coverage,flags=[];
    if(report.status==='partial')flags.push('partial');
    if(report.window.retentionLimited)flags.push('retention-limited');
    if(report.window.currentEnrollmentLimited)flags.push('enrollment-limited');
    if(report.workspaceCoverage.some(w=>w.pendingWorkspaces||w.refreshedWorkspaces!==w.enrolledWorkspaces||!w.oldestRefresh))flags.push('pending or unknown freshness');
    const oldest=report.workspaceCoverage.map(w=>w.oldestRefresh).filter(Boolean).sort()[0];
    // Report age describes this snapshot, not provider completeness.
    text('routingEvidence',guidance+' Selected report: '+(flags.join(', ')||'observed snapshot')+
      '; '+num(c.attributedCalls)+'/'+num(c.observedCalls)+' attributed observed calls; '+num(c.conflictingCalls)+' conflicts; '+
      num(report.totals.nano_aiu.missing)+' missing cost counters. Oldest recorded refresh: '+(oldest??'unknown')+'. Provider coverage is incomplete.');
  }
  function clearRouting(){
    routingResult=null;$('routingResult').hidden=true;$('routingReasons').replaceChildren();
    text('routingStatus','');setRoutingBusy(false);routingEvidence();
  }
  function routingSend(type,extra={}){
    if(!epoch||!routingVisible())return;
    vscode.postMessage({type,epoch,id:++id,...extra});
  }
  function renderRouting(m){
    if(!routingVisible())return;
    setRoutingBusy(false);
    if(m.status==='copied'){text('routingStatus','Validated policy advice copied locally.');return;}
    if(m.status!=='ok'||!m.advice){
      clearRouting();text('routingStatus',m.status==='cancelled'?'Advice cancelled.':'Policy advice unavailable. Use existing workflow guidance.');return;
    }
    const a=m.advice;routingResult=a;
    text('routingModel',a.status==='policy-preference'?a.model:a.status==='deterministic'?'Use deterministic tools (no AI)':'No policy recommendation');
    text('routingEffort',a.status==='policy-preference'?'Suggested effort: '+(a.suggestedEffort??'unknown'):'Suggested effort: not applicable');
    text('routingAvailability',a.status==='policy-preference'?'Policy preference only — actual model availability and supported effort are unverified.':'No model or effort selected.');
    text('routingAlternatives',a.alternatives.length?'Policy alternatives (availability unverified): '+a.alternatives.join(', '):'No additional policy alternatives offered.');
    text('routingPolicy','Role policy digest: '+a.policyDigest.slice(0,12)+' · advisory only');
    for(const reason of a.reasonCodes){const li=document.createElement('li');li.textContent=reasonText[reason]??'Use existing workflow policy.';$('routingReasons').append(li);}
    $('routingResult').hidden=false;text('routingStatus','Policy advice ready. No AI request or launch.');setRoutingBusy(false);
  }
  let analystBusy=false,analystMode=null,analystHistory=[],suppressAnalystClose=false;
  let analystMetric='report',analystChoices=[],workspacePreference=null;
  function showLearn(key=null){
    const root=$('learnEntries');root.replaceChildren();
    let target=null;
    for(const entry of analytics.glossary){
      const info=analytics.explainMetric(entry[0],report);
      const article=document.createElement('article'),heading=document.createElement('h3');
      heading.textContent=info.title;article.append(heading);
      for(const value of [info.definition,info.observed]){
        const p=document.createElement('p');p.textContent=value;article.append(p);
      }
      if(key===entry[0]){target=heading;heading.tabIndex=-1;}
      root.append(article);
    }
    if(!$('learnDialog').open)$('learnDialog').showModal();
    if(target)target.focus();
  }
  function clearPreview(){
    $('analystPreview').hidden=true;$('analystPreview').open=false;text('previewText','');text('previewDestination','');
  }
  function setAnalystBusy(busy){
    analystBusy=busy;
    for(const k of ['discoverModels','analystProvider','analystModel','analystEffort','saveAnalystModel','previewAnalystMode','previewAnalyst','explainAI','analyzeAI','askAI','analystQuestion'])$(k).disabled=busy;
    $('cancelAnalyst').disabled=!busy;
    for(const b of $('analystShortcuts').querySelectorAll('button'))b.disabled=busy;
  }
  function renderPreference(p){
    workspacePreference=p;
    text('analystSelection',p?'AI Analyst: '+p.label+(p.effort?' · '+p.effort:'')+' · '+p.provider:'AI Analyst: no workspace model selected');
    text('savedAnalystModel',p?'Workspace selection: '+p.label+(p.effort?' · '+p.effort:'')+' · '+p.provider:'No workspace model selected.');
    if(p)$('analystProvider').value=p.provider;
    else $('analystSettings').open=true;
  }
  function clearAnalystConversation(){
    clearPreview();analystHistory=[];analystMode=null;
    $('analystAnswers').hidden=true;$('answerList').replaceChildren();$('analystStream').hidden=true;text('analystStream','');
    $('analystQuestion').value='';$('analystDrilldowns').replaceChildren();text('analystUsage','');
  }
  function resetAnalyst(){
    clearAnalystConversation();analystChoices=[];
    $('analystModel').replaceChildren(option('','Choose a model'));
    $('analystEffort').replaceChildren(option('','Provider default'));$('analystProvider').value='sdk';
    $('analystSettings').open=false;
    text('savedAnalystModel','Loading workspace selection…');text('analystStatus','');setAnalystBusy(false);
  }
  function analystSend(type,extra={}){
    if(!report||!epoch||!$('analystDialog').open)return;
    vscode.postMessage({type,epoch,id:++id,...extra});
  }
  function openAnalyst(metric='report',action='options'){
    if(!report||!epoch)return;
    if(!Object.hasOwn(analytics.analystScopes,metric))return;
    resetAnalyst();analystMetric=metric;text('analystTitle','AI Analyst · '+analytics.analystScopes[metric]);
    const f=analytics.analystFilters(request('query'));
    text('analystScopeDetail',[
      report.repository?'Selected repository':'Enrolled portfolio',
      metric==='cumulative'?'All retained Issue observations':report.window.startLocal.slice(0,10)+' to '+lastDay(report.window),
      ...(f.model?['Model filter: '+f.model]:[]),...(f.phaseSelected?['Phase filter: '+(f.phase??'Unattributed')]:[]),
      ...(f.issueSelected?['Selected Issue']:[]),...(f.sessionSelected?['Selected session']:[])
    ].join(' · '));
    if(workspacePreference)renderPreference(workspacePreference);
    const shortcuts=analytics.availableShortcuts(report,metric);
    $('analystShortcuts').replaceChildren(...shortcuts.map(mode=>
      button(analytics.analystShortcuts[mode],()=>selectAnalysis(mode))));
    $('previewAnalystMode').replaceChildren(option('explain','Explain with AI'),option('analyze','Analyze selected scope'),
      option('ask','Ask AI or follow up'),...shortcuts.map(mode=>option(mode,analytics.analystShortcuts[mode])));
    $('analystDialog').showModal();
    if(action==='run')selectAnalysis('explain');
    else if(action==='preview')previewAnalysis('explain');
    else {setAnalystBusy(true);analystSend('analystOptions');}
  }
  function selectAnalysis(mode){
    if(analystBusy||!report)return;
    const question=mode==='ask'?$('analystQuestion').value:'';
    if(mode==='ask'&&!question.trim()){text('analystStatus','Enter a question.');$('analystQuestion').focus();return;}
    clearPreview();analystMode=mode;if(mode!=='ask'){analystHistory=[];$('answerList').replaceChildren();$('analystAnswers').hidden=true;}
    $('analystStream').hidden=true;text('analystStream','');text('analystUsage','');$('analystDrilldowns').replaceChildren();
    setAnalystBusy(true);text('analystStatus','Checking selected scope and saved model…');
    analystSend('analystRun',{metric:analystMetric,mode,question});
  }
  function selectEfforts(){
    const selected=analystChoices.find(x=>x.choice===$('analystModel').value);
    $('analystEffort').replaceChildren(option('','Provider default'),...(selected?.efforts??[]).map(e=>option(e,e)));
  }
  function renderAnalyst(m){
    if(!$('analystDialog').open)return;
    setAnalystBusy(['running','stream'].includes(m.status));
    if(m.sdkStatus)text('sdkSetup','SDK v2.0.16: '+m.sdkStatus+'. Optional setup and native verification: see extension README. No automatic download.');
    if(m.status==='options'||m.status==='saved'||m.status==='choose-model'){
      if(m.status==='saved'&&m.changed)clearAnalystConversation();
      renderPreference(m.preference??null);
    }
    if(m.status==='direct-models'){
      analystChoices=Array.isArray(m.models)?m.models:[];
      $('analystModel').replaceChildren(option('','Choose a model'),...analystChoices.map(x=>option(x.choice,x.label)));
      selectEfforts();if(m.provider==='copy')$('analystModel').replaceChildren(option('copy','Copy to chat (no AI call)'));
    }
    if(typeof m.prompt==='string'){
      $('analystPreview').hidden=false;text('previewDestination',m.label+(m.effort?' · '+m.effort:''));text('previewText',m.prompt);if(m.status==='context-preview')$('analystPreview').open=true;
    }
    if(m.status==='running'){text('savedAnalystModel',m.label+(m.effort?' · '+m.effort:'')+' · '+m.metric);
      text('analystStatus','AI request running. Cancel at any time.');return;}
    if(m.status==='stream'){
      $('analystStream').hidden=false;text('analystStream',m.answer);return;
    }
    $('analystStream').hidden=true;text('analystStream','');
    if(m.status==='answer'){
      analystHistory.push({question:analystMode==='ask'?$('analystQuestion').value:analystMode==='explain'?'Explain '+analytics.analystScopes[analystMetric]:analytics.analystShortcuts[analystMode]??('Analyze '+analytics.analystScopes[analystMetric]),answer:m.answer,label:m.label});
      if(analystHistory.length>4)analystHistory.shift();
      $('answerList').replaceChildren();
      for(const item of analystHistory){
        const article=document.createElement('article'),q=document.createElement('h4'),meta=document.createElement('p'),answer=document.createElement('div');
        q.textContent=item.question;meta.textContent=item.label+' · advisory';answer.className='analyst-answer';answer.textContent=item.answer;
        article.append(q,meta,answer);$('answerList').append(article);
      }
      $('analystAnswers').hidden=false;$('analystQuestion').value='';
      const u=m.usage??{};
      const fields=[['Actual model',u.actualModels?.join(', ')||null],['Input',u.input],['Output',u.output],['Cache read',u.cacheRead],['Cache write',u.cacheWrite],['Credits',u.credits],['USD equivalent',u.usdEquivalent],['Duration (ms)',u.durationMs]];
      text('analystUsage',fields.map(([k,v])=>k+': '+(v??'unavailable')).join(' · '));
      for(const view of m.drilldowns??[]){
        if(!['trends','model','quality','session','issue','phase'].includes(view))continue;
        const nav=document.querySelector('[data-view="'+view+'"]');if(!nav)continue;
        $('analystDrilldowns').append(button('Open '+nav.textContent,()=>{$('analystDialog').close();nav.click();}));
      }
    }
    const statuses={'context-preview':'Local preview only. No provider request sent.','cleanup-pending':'The previous provider request is still cleaning up. Wait, then try explicitly.',options:'Select a model once; the workspace remembers it.',saved:'Selection saved. Explain or Analyze will run immediately.',
      'choose-model':'Choose and save a model first. No AI request sent.',
      'direct-models':analystChoices.length?'Select the model and optional supported effort, then save.':'No models returned for this provider.',
      unavailable:'Selected provider or model unavailable. Change selection explicitly; no automatic substitution.',
      denied:'Provider denied access. No automatic retry.',cancelled:'Cancelled; a dispatched request may still count toward quota.',
      quota:'Provider reported quota or rate limit. No automatic retry.',timeout:'Request timed out; cancellation requested. No automatic retry.',
      failed:'AI request or model discovery unavailable; details withheld.', 'invalid-question':'Use a brief plain-text question without sensitive data, links or code.',
      copied:'Exact context copied locally. Paste into another chat only if you choose.',answer:'Advisory answer received. Ask a same-scope follow-up or start a fresh analysis.'};
    text('analystStatus',statuses[m.status]??'Analyst unavailable.');
  }
  let exportToken=null,exportBusy=false,suppressExportClose=false;
  const issueView=()=>group==='issue'||group==='overview';
  function budgetBusy(busy){
    $('budgetTarget').disabled=busy;$('budgetSave').disabled=busy;$('budgetClear').disabled=busy;
  }
  function resetBudget(){
    $('budgetTarget').value='';text('budgetSummary','');text('budgetStatus','Select Trends & budgets to view the advisory target.');budgetBusy(true);
    $('budgetBuckets').replaceChildren();
  }
  function advancedSend(type,extra={}){
    if(!report||!epoch)return;
    vscode.postMessage({type,epoch,id:++id,...extra});
  }
  function loadBudget(){
    if(group!=='trends'||!report)return;
    budgetBusy(true);text('budgetStatus','Reading the selected local target…');advancedSend('budgetLoad');
  }
  function saveBudget(target){
    if(group!=='trends'||!report)return;
    budgetBusy(true);text('budgetStatus','Saving the explicitly selected period target…');advancedSend('budgetSave',{target});
  }
  function renderBudget(m){
    if(group!=='trends'||!report)return;
    const v=m.summary;
    if(!v){
      budgetBusy(false);text('budgetStatus',m.status==='invalid-target'?'Enter $0.01 to $1,000,000, up to two decimal places.':'Target unavailable or local storage failed. Retry explicitly.');
      return;
    }
    budgetBusy(!v.eligible);
    $('budgetTarget').value=v.targetUSD===null?'':v.targetUSD.toFixed(2);
    const current=v.observedEstimatedUSD===null?'Unknown observed estimate':money(v.observedEstimatedUSD);
    text('budgetSummary',current+(v.targetUSD===null?' · no target saved':' / '+money(v.targetUSD)+' advisory target')+
      (v.observedShare===null?'':' · '+(100*v.observedShare).toFixed(1)+'% of target (observed only)')+
      (v.exceedsObservedTarget?' · observed estimate has reached the target':'')+
      (v.partial?' · incomplete or limited evidence':'')+
      '. '+v.knownCostCalls+' cost-known calls, '+v.missingCostCalls+' missing costs. Provider coverage is incomplete. No billing or account enforcement.');
    text('budgetStatus',v.eligible?(m.status==='saved'?'Explicit target change saved locally.':'Local target for '+v.period+' period.'):'Clear the Issue, session, model and phase filters before comparing or saving a whole-scope target.');
  }
  function clearExportPreview(){
    exportToken=null;$('exportPreview').hidden=true;text('exportContent','');text('exportDetails','');
  }
  function setExportBusy(busy){
    exportBusy=busy;
    for(const k of ['exportFormat','exportLabels','prepareExport','saveExport'])$(k).disabled=busy;
    $('cancelExport').disabled=!busy;
  }
  function resetExport(){
    clearExportPreview();setExportBusy(false);$('exportFormat').value='csv';$('exportLabels').checked=false;text('exportStatus','');
  }
  function renderExport(m){
    if(!$('exportDialog').open)return;
    setExportBusy(false);
    if(m.status==='preview'){
      exportToken=m.preview;$('exportPreview').hidden=false;
      text('exportDetails',m.format.toUpperCase()+' · '+num(m.bytes)+' bytes · page '+m.page+' · '+num(m.rows)+' detail rows'+(m.hasMore?' · additional pages not exported':'')+
        (m.includeLabels?' · selected repository and Issue labels included':' · anonymized labels'));
      text('exportContent',m.content);text('exportStatus','Review the exact file text before choosing a new local destination.');
      $('saveExport').focus();return;
    }
    clearExportPreview();
    text('exportStatus',({saved:'Saved the exact preview to the selected new local file.',
      cancelled:'Cancelled. If a file write had already started, check the chosen local destination.',
      'stale-preview':'Preview expired. Prepare another preview.',
      unsupported:'Export unsupported or too large. Select a narrower report and preview again.',
      unavailable:'Export unavailable, invalid local destination, existing file, or write failure. No overwrite attempted.'})[m.status]??'Export unavailable.');
  }
  function state(message,busy=false){
    text('state',message);loading=busy;$('cancel').disabled=!busy;
    $('refresh').disabled=!epoch||busy;
    $('content').setAttribute('aria-busy',String(busy));
    setRoutingBusy(routingBusy);
  }
  function clearReport(){
    report=null;rows=[];columns=[];metadataPending=false;clearRouting();$('content').hidden=true;$('analyst').disabled=true;$('exports').disabled=true;
    if($('exportDialog').open){suppressExportClose=true;$('exportDialog').close();}
    resetExport();resetBudget();
    if($('analystDialog').open){suppressAnalystClose=true;$('analystDialog').close();}
    resetAnalyst();
    $('metadataRows').replaceChildren();$('metadataCard').hidden=true;text('metadataStatus','');text('cohort','');
    if(grid){grid.destroy();grid=null;}
    if(chart)chart.clear();
    for(const selector of ['trendTable','accessibleRows','modelMix','freshness','counterRows','accessibleHead'])$(selector).replaceChildren();
  }
  function resetChoices(){
    availableRepos.clear();availableModels.clear();
    $('scope').replaceChildren(option('repository',current?'Current: '+current:'Current repository'),option('portfolio','Workstation portfolio'));
    $('model').replaceChildren(option('','All models'));
  }
  function syncNav(){
    $('routingCard').hidden=!routingVisible();setRoutingBusy(routingBusy);
    document.querySelectorAll('nav button[data-view]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.view===group)));
    $('issueFilter').hidden=issue===null;
    if(issue!==null)text('issueNumber','#'+issue);
    $('sessionFilter').hidden=session===null;
    if(session!==null)text('sessionName',session);
    const custom=$('period').value==='custom';
    $('startLabel').hidden=$('endLabel').hidden=!custom;
  }
  function cancel(){
    if(!epoch)return;
    ++id;vscode.postMessage({type:'cancel',epoch,id});clearReport();state('Request cancelled. No report displayed.');
  }
  // Closed windows end at the following midnight; show the last included day.
  function lastDay(window){
    const day=window.endLocalExclusive.slice(0,10);
    if(!/T00:00/.test(window.endLocalExclusive))return day;
    const date=new Date(day+'T00:00:00Z');date.setUTCDate(date.getUTCDate()-1);
    return date.toISOString().slice(0,10);
  }
  function validDates(start,end){
    const now=new Date(),oldest=new Date(now.getFullYear()-2,now.getMonth(),now.getDate()+1);
    return Boolean(start&&end)&&start<=end&&end<=now.toLocaleDateString('en-CA')&&start>=oldest.toLocaleDateString('en-CA');
  }
  function request(action){
    const scope=$('scope').value,r={version:1,action,scope:scope==='repository'?'repository':'portfolio',
      period:$('period').value,group:group==='quality'||group==='trends'?'repository':group==='overview'?'issue':group,page,pageSize:50,trendByModel:true};
    if(scope!=='repository'&&scope!=='portfolio'){
      if(!availableRepos.has(scope))return null;
      r.repository=scope;
    }
    if(issue!==null){
      if(scope==='portfolio')return null;
      r.issue=issue;
    }
    if(session!==null)r.session=session;
    if($('model').value)r.model=$('model').value;
    if($('phase').value)r.phase=$('phase').value==='null'?null:$('phase').value;
    if(r.period==='custom'){
      if(!validDates($('start').value,$('end').value))return null;
      r.start=$('start').value;r.end=$('end').value;
    }
    return r;
  }
  function load(action='query',resetPage=true){
    if(!epoch)return;
    if(resetPage)page=1;
    const req=request(action);
    // The extra id makes the host's cancel acknowledgement stale, keeping this message.
    if(!req){cancel();id++;state('Choose a start date on or before the end date, not in the future and within the last 24 months. An Issue filter also needs a single repository.');return;}
    clearReport();state(action==='refresh'?'Refreshing invoking workspace…':'Loading report…',true);
    vscode.postMessage({type:'report',epoch,id:++id,request:req});
  }
  function reset(initialIssue=null,action='query'){
    issue=initialIssue;session=null;group=initialIssue===null?'overview':'issue';page=1;resetChoices();
    $('period').value='30d';$('phase').value='';$('search').value='';for(const field of routingFields)$(field).value='unknown';
    $('start').value='';$('end').value='';syncNav();load(action);
  }
  function setModel(model){
    if(!model||model==='Remaining models')return;
    if(!availableModels.has(model)){availableModels.add(model);$('model').append(option(model,model));}
    $('model').value=model;load();
  }
  function setRepo(repo){
    if(repo===current)$('scope').value='repository';
    else if(availableRepos.has(repo))$('scope').value=repo;
    else return;
    issue=null;session=null;group='issue';syncNav();load();
  }
  function drill(row){
    if(group==='repository')setRepo(row.repo);
    else if(group==='model'){group='issue';syncNav();setModel(row.model);}
    else if(group==='phase'){
      $('phase').value=row.phase===null?'null':row.phase;group='issue';syncNav();load();
    }
    else if(group==='session'){session=row.session;group='model';syncNav();load();}
    else if(issueView()&&row.issue!==null){
      const previousScope=$('scope').value;
      if(row.repo===current)$('scope').value='repository';
      else if(availableRepos.has(row.repo))$('scope').value=row.repo;
      else return;
      if(previousScope!==$('scope').value)session=null;
      issue=row.issue;group='issue';syncNav();load();
    }
  }
  function button(label,fn){
    const b=document.createElement('button');b.type='button';b.textContent=label;b.addEventListener('click',fn);return b;
  }
  function appendRow(parent,values){
    const tr=document.createElement('tr');
    for(const v of values){const td=document.createElement('td');
      if(v instanceof HTMLElement)td.append(v);else td.textContent=String(v);
      tr.append(td);}
    parent.append(tr);
  }
  const rowLabel=r=>r.repo?(r.issue===undefined?r.repo:r.repo+' · '+(r.issue===null?'Unattributed':'#'+r.issue)):r.model??r.session??(r.phase===null?'Unattributed phase':r.phase??'Unknown');
  const rowDisplay=(r,repository)=>r.repo&&r.issue!==undefined&&repository===r.repo?(r.issue===null?'Unattributed':'#'+r.issue):rowLabel(r);
  function costLabel(row){return money(row.usdEquivalent)+(row.nano_aiu.missing&&row.usdEquivalent!==null?' (partial)':'');}
  function tokenLabel(row){return num(row.tokens)+(!row.tokensComplete&&row.tokens!==null?' (partial)':'');}
  function modelName(r){return r.remainingModels?'Remaining models':r.model;}
  function renderChart(r){
    const el=$('chart');
    if(!chart)chart=echarts.init(el,null,{renderer:'svg'});
    const buckets=[...new Set(r.modelTrends.map(x=>x.bucket))].sort();
    const models=[...new Set(r.modelTrends.map(modelName))];
    const byModel=new Map(r.modelTrends.map(x=>[JSON.stringify([modelName(x),x.bucket]),x.usdEquivalent]));
    const style=getComputedStyle(document.body),color=style.color,line=style.getPropertyValue('--line').trim()||color;
    chart.setOption({animation:false,aria:{enabled:true},color:['#5bb8aa','#6195ea','#dfa45e','#b197e3','#d87b8b','#9cbf64','#55a8d0','#e1c268','#a78b71','#bf8cd0','#7a93b4','#6cb98c','#abb8c2','#e69dba'],
      legend:{type:'scroll',textStyle:{color},top:0},tooltip:{trigger:'axis',renderMode:'richText',
        valueFormatter:v=>v===null||v==='-'?'Unavailable':money(v)},
      grid:{left:64,right:18,top:52,bottom:36},
      xAxis:{type:'category',data:buckets,axisLabel:{color}},
      yAxis:{type:'value',axisLabel:{color,formatter:v=>'$'+v},splitLine:{lineStyle:{color:line}}},
      series:models.map(model=>({name:model,type:'line',connectNulls:false,symbolSize:7,
        data:buckets.map(bucket=>byModel.get(JSON.stringify([model,bucket]))??null)}))},true);
    chart.off('click');chart.on('click',p=>{if(p.seriesName!=='Remaining models')setModel(p.seriesName);});
    requestAnimationFrame(()=>chart?.resize());
  }
  function renderMix(r){
    const mix=new Map();
    for(const entry of r.modelTrends){
      const label=modelName(entry),m=mix.get(label)||{calls:0,known:0,nano:0};
      m.calls+=entry.calls;m.known+=entry.nano_aiu.known;m.nano+=entry.nano_aiu.value??0;mix.set(label,m);
      if(!entry.remainingModels)availableModels.add(entry.model);
      appendRow($('trendTable'),[entry.bucket,entry.remainingModels?label:button(label,()=>setModel(label)),
        costLabel(entry),num(entry.calls),num(entry.nano_aiu.missing)]);
    }
    for(const [label,m] of [...mix.entries()].sort((a,b)=>b[1].calls-a[1].calls||a[0].localeCompare(b[0]))){
      appendRow($('modelMix'),[label==='Remaining models'?label:button(label,()=>setModel(label)),
        num(m.calls)+' · '+pct(m.calls/r.totals.calls),money(m.known?m.nano/100_000_000_000:null)+(m.known&&m.known<m.calls?' (partial)':''),
        num(m.known)+' / '+num(m.calls)]);
    }
    if(!mix.size)appendRow($('modelMix'),['No observations','—','Unavailable','—']);
    if(group==='model')for(const row of r.rows)availableModels.add(row.model);
    const selected=$('model').value;
    $('model').replaceChildren(option('','All models'),...[...availableModels].sort().map(m=>option(m,m)));
    $('model').value=selected;
  }
  const fmt=fn=>cell=>{const span=document.createElement('span');span.textContent=fn(cell.getData());return span;};
  const ratioLabel=v=>v===null?'Unavailable':(100*v).toFixed(1)+'%';
  const counterLabel=v=>num(v.value)+' ('+num(v.known)+' known / '+num(v.missing)+' missing)';
  function requestMetadata(){
    if(!report||metadataPending||loading||!grid)return;
    const issues=grid.getRows('active').map(row=>row.getData().issue).filter(n=>Number.isSafeInteger(n)&&n>0).slice(0,20);
    if(!issues.length){text('metadataStatus','No Issue is currently displayed.');return;}
    metadataPending=true;$('metadata').disabled=true;
    $('metadataRows').replaceChildren();text('cohort','');text('metadataStatus','Awaiting explicit authorization…');
    vscode.postMessage({type:'metadata',epoch,id:++id,issues});
  }
  function openIssue(row){
    if(!report||metadataPending||loading||row.repo!==report.repository||row.issue===null)return;
    metadataPending=true;$('metadata').disabled=true;text('metadataStatus','Checking Issue scope…');
    vscode.postMessage({type:'openIssue',epoch,id:++id,issue:row.issue});
  }
  function renderMetadata(m){
    metadataPending=false;$('metadata').disabled=false;
    if(m.type==='link'){text('metadataStatus',m.status==='ok'?'Issue link opened.':'Issue link unavailable.');return;}
    $('metadataRows').replaceChildren();text('cohort','');
    const status={ok:'Metadata read explicitly; not persisted.',cancelled:'Metadata read cancelled. Local report unchanged.',unavailable:'GitHub metadata unavailable. Local report unchanged.'};
    text('metadataStatus',status[m.status]??status.unavailable);
    if(m.status!=='ok')return;
    for(const item of m.items){
      const evidence=item.outcome==='verified-merged-close'?'Verified merged PR #'+item.pullRequest+' closed Issue':item.outcome==='closed-unverified'?'Closed, delivery unverified':item.outcome==='open'?'Open':'Unknown';
      appendRow($('metadataRows'),[button('#'+item.issue,()=>openIssue({repo:item.repository,issue:item.issue})),item.title??'Unavailable',item.state,evidence]);
    }
    const c=m.cohort;
    text('cohort',num(c.sampled)+' sampled · '+num(c.verified)+' verified merged-close · '+num(c.included)+' included · '+num(c.excluded)+' excluded · '+num(c.unsampled)+' other Issue rows on this page. '+(c.supported?'Selected-period attributed estimated cost per included outcome: '+money(c.costPerOutcome)+'.':'Cost per verified outcome unavailable: select a fully refreshed historical period within current enrollment, known costs, no conflicting observations and an unfiltered, single-repository cohort.')+' Not deployed, released or lifetime cost; not a productivity measure.');
  }
  function analyticalColumns(r){
    const base=[
      {title:'Group',field:'label',minWidth:155,widthGrow:3,fn:x=>x.display},
      {title:'Observed estimate',field:'usdEquivalent',sorter:'number',minWidth:115,fn:costLabel},
      {title:'Tokens',field:'tokens',sorter:'number',minWidth:95,fn:tokenLabel},
      {title:'Calls',field:'calls',sorter:'number',minWidth:70,fn:x=>num(x.calls)},
      {title:'Known costs',field:'nano_aiu.known',sorter:'number',minWidth:110,fn:x=>num(x.nano_aiu.known)+' / '+num(x.calls)}];
    if(group==='model'||group==='phase'){
      base.push({title:'Call share',field:'metrics.callShare',sorter:'number',minWidth:100,fn:x=>ratioLabel(x.metrics.callShare)},
        {title:'Known cost share',field:'metrics.knownCostShare',sorter:'number',minWidth:125,fn:x=>ratioLabel(x.metrics.knownCostShare)},
        {title:'Cost per known call',field:'metrics.costPerKnownCall',sorter:'number',minWidth:140,fn:x=>money(x.metrics.costPerKnownCall)});
    }
    if(group==='model'){
      for(const [field,title] of [['input','Input tokens'],['output','Output tokens'],['cache_read','Cache read'],['cache_write','Cache write']])base.push({title,field:field+'.value',sorter:'number',minWidth:190,fn:x=>counterLabel(x[field])});
      base.push({title:'Input / known call',field:'metrics.inputPerKnownCall',sorter:'number',minWidth:135,fn:x=>x.metrics.inputPerKnownCall===null?'Unavailable':num(Math.round(x.metrics.inputPerKnownCall))},
        {title:'Cache read / input',field:'metrics.cacheReadRatio',sorter:'number',minWidth:145,fn:x=>ratioLabel(x.metrics.cacheReadRatio)});
    }
    if(group==='session'||issueView())base.push(
      {title:'Sessions',field:'sessions',sorter:'number',minWidth:90,fn:x=>num(x.sessions)},
      {title:'First observed',field:'firstObserved',minWidth:200,fn:x=>x.firstObserved??'Unavailable'},
      {title:'Last observed',field:'lastObserved',minWidth:200,fn:x=>x.lastObserved??'Unavailable'});
    return base;
  }
  function renderRows(r){
    rows=r.rows.map(x=>({...x,label:rowLabel(x),display:rowDisplay(x,r.repository),metrics:analytics.modelMetrics(x,r.totals)}));
    columns=analyticalColumns(r);
    text('rowsTitle',({overview:'Most costly work items on this page',issue:'Work items by observed cost',repository:'Project comparison',model:'Detailed model analytics',session:'Ranked pseudonymous sessions',phase:'Workflow phase breakdown'})[group]??'Data quality');
    text('rowsNote','Backend pages ordered by known observed cost; search and sort apply to this returned page only. '+(group==='model'?'Known cost share uses only observed known costs; cache counters are subsets and may overlap input. Context per known input call is not context-window size.':group==='phase'?'Phase labels reflect observed attribution, not duration, outcomes or causal efficiency.':group==='session'?'Choose a session to view its models; switch to Workflow for its phases. Aliases are local pseudonyms.':'Choose a work item or project to drill down.'));
    text('pageInfo','Page '+r.page+' · '+num(rows.length)+' rows'+(r.hasMore?' · more available':' · last page'));
    $('prev').disabled=r.page<=1;$('next').disabled=!r.hasMore;
    $('search').value='';
    grid=new Tabulator('#grid',{data:rows,layout:'fitColumns',height:'auto',
      placeholder:'No observed rows for this selection',columns:columns.map(({fn,...c})=>({...c,formatter:fmt(fn)}))});
    grid.on('rowClick',(_,row)=>drill(row.getData()));
    const header=document.createElement('tr');
    for(const c of columns){const th=document.createElement('th');th.scope='col';th.textContent=c.title;header.append(th);}
    if(issueView()&&r.repository){const th=document.createElement('th');th.scope='col';th.textContent='Issue link';header.append(th);}
    $('accessibleHead').append(header);
    renderAccessible(rows);
    const top=rows.find(x=>x.usdEquivalent!==null);
    text('observation',top?'Highest known estimate on this returned page: '+top.label+' · '+costLabel(top)+'. Observed estimate, not ROI.':'No known cost estimates on this page.');
  }
  function renderAccessible(items){
    $('accessibleRows').replaceChildren();
    for(const row of items){
      const values=[issueView()&&row.issue===null?row.label:button(row.label,()=>drill(row)),...columns.slice(1).map(c=>c.fn(row))];
      if(issueView()&&report?.repository)values.push(row.issue===null?'—':button('Open #'+row.issue,()=>openIssue(row)));
      appendRow($('accessibleRows'),values);
    }
  }
  function render(r){
    report=r;lastWindow=r.window;$('content').hidden=false;$('analyst').disabled=false;$('exports').disabled=false;
    state((r.repository??'Enrolled workstation portfolio')+' · '+(r.status==='partial'?'Partial provider observations':'Observed report')+
      ' · '+r.window.startLocal.slice(0,10)+' to '+lastDay(r.window));
    const t=r.totals,c=r.coverage;
    text('cost',money(t.usdEquivalent));text('costQuality',num(t.nano_aiu.known)+' / '+num(t.calls)+' calls with known cost'+(t.nano_aiu.missing?' · partial':''));
    text('tokens',num(t.tokens));text('tokenQuality',t.tokensComplete?'Observed input + output':'Incomplete or unavailable counters');
    text('calls',t.calls?num(t.calls):'No observations');
    const prior=r.priorTotals.usdEquivalent;
    text('comparison',r.priorComparable&&prior>0?'Cost '+((t.usdEquivalent/prior-1)*100).toFixed(1)+'% vs prior comparable window':
      r.priorComparable?'Prior estimate '+money(prior)+'; percent unavailable':'Prior cost not comparable');
    text('coverage',c.observedCalls?pct(c.attributedCalls/c.observedCalls):'No observations');
    text('coverageText',num(c.attributedCalls)+' attributed · '+num(c.unattributedCalls)+' unattributed');
    $('cumulativeCard').hidden=r.cumulativeIssueTotals===null;
    if(r.cumulativeIssueTotals)text('cumulative',costLabel(r.cumulativeIssueTotals)+' · '+num(r.cumulativeIssueTotals.calls)+' observed calls');
    if(r.scope==='portfolio'&&r.repository===null){
      availableRepos=new Set(r.workspaceCoverage.map(w=>w.repository).filter(repo=>repo!==current));
      $('scope').replaceChildren(option('repository','Current: '+current),option('portfolio','Workstation portfolio'),
        ...[...availableRepos].sort().map(repo=>option(repo,repo)));
      $('scope').value='portfolio';
    }
    const qualityOnly=group==='quality',trendsOnly=group==='trends';
    $('trendCard').hidden=qualityOnly;$('mixCard').hidden=qualityOnly;$('rowsCard').hidden=qualityOnly||trendsOnly;
    $('tableAnalyst').hidden=!analytics.analystTableMetric(r.group);
    $('budgetCard').hidden=!trendsOnly;
    if(!qualityOnly){renderChart(r);renderMix(r);if(!trendsOnly)renderRows(r);}
    if(trendsOnly){
      text('budgetRange',r.window.startLocal+' to '+r.window.endLocalExclusive+' (exclusive); '+r.bucketGrain+' buckets. '+(r.priorComparable?'Prior window is comparable.':'Prior comparison unavailable.'));
      for(const bucket of r.trends)appendRow($('budgetBuckets'),[bucket.bucket,costLabel(bucket),tokenLabel(bucket),num(bucket.calls),num(bucket.nano_aiu.missing)]);
      loadBudget();
    }
    $('metadataCard').hidden=!(issueView()&&r.repository&&r.rows.some(row=>row.issue!==null));
    $('metadata').disabled=false;
    for(const [key,label] of [['input','Input tokens'],['output','Output tokens'],['cache_read','Cache read tokens'],['cache_write','Cache write tokens'],['nano_aiu','Cost (estimated USD)']]){
      const v=t[key];appendRow($('counterRows'),[label,key==='nano_aiu'?money(t.usdEquivalent):num(v.value),num(v.known),num(v.missing)]);
    }
    text('quality',num(t.nano_aiu.missing)+' calls with unknown costs · '+num(c.conflictingCalls)+' conflicting observations. '+
      (r.schemaVersion===2?'24-calendar-month retention; earliest eligible history '+r.retentionPolicy.historyStart+'. Earlier expired history cannot be recovered. ':'')+
      (r.window.retentionLimited?'Requested history clipped to '+(r.schemaVersion===2?'available retained history':r.retentionDays+'-day retention')+'. ':'')+
      (r.window.currentEnrollmentLimited?'Current enrollment does not cover the full requested period. ':'')+
      'Attributed estimate: '+(c.attributedSubtotal?costLabel(c.attributedSubtotal):'Unavailable')+'; unattributed estimate: '+(c.unattributedSubtotal?costLabel(c.unattributedSubtotal):'Unavailable')+'. Provider coverage is incomplete. Refresh status: '+r.refreshStatus+' (invoking workspace only).');
    text('window','Window: '+r.window.startLocal+' to '+r.window.endLocalExclusive+' (exclusive). Retained from '+r.window.effectiveStart+
      '. Prior: '+r.priorWindow.startLocal+' to '+r.priorWindow.endLocalExclusive+' (exclusive).');
    routingEvidence();
    for(const w of r.workspaceCoverage){const li=document.createElement('li');
      li.textContent=w.repository+' — '+w.refreshedWorkspaces+'/'+w.enrolledWorkspaces+' refreshed · '+w.pendingWorkspaces+' pending · oldest refresh '+(w.oldestRefresh??'unknown')+' · enrollment '+w.earliestCurrentEnrollment+' to '+w.latestCurrentEnrollment;
      $('freshness').append(li);}
  }
  window.addEventListener('message',({data:m})=>{
    if(!m||typeof m!=='object')return;
    if(m.type==='init'){
      epoch=m.epoch;id=0;current=m.repository;lastWindow=null;workspacePreference=m.preference??null;
      text('analystSelection',workspacePreference?'AI Analyst: '+workspacePreference.label+(workspacePreference.effort?' · '+workspacePreference.effort:'')+' · '+workspacePreference.provider:'AI Analyst: no workspace model selected');
      clearReport();reset(m.issue,m.issue===null?'refresh':'query');return;
    }
    if(m.type==='invalidated'){
      epoch='';clearReport();resetChoices();state('Trusted workspace changed. Reopen the Cockpit.');return;
    }
    if(m.epoch!==epoch||m.id!==id)return;
    if(m.type==='report'){render(m.report);return;}
    if(m.type==='routing'){renderRouting(m);return;}
    if(m.type==='metadata'||m.type==='link'){renderMetadata(m);return;}
    if(m.type==='analyst'){renderAnalyst(m);return;}
    if(m.type==='budget'){renderBudget(m);return;}
    if(m.type==='export'){renderExport(m);return;}
    if(m.type==='state'){
      if(m.status==='loading')return;
      clearReport();
      if(m.status==='invalidated'){epoch='';resetChoices();}
      if(['disabled','unavailable'].includes(m.status)){issue=null;session=null;resetChoices();syncNav();}
      state(({cancelled:'Request cancelled. No report displayed.',disabled:'Issue attribution is disabled. Enable only through the existing explicitly confirmed usage setup.',
        unavailable:'Report unavailable, busy, timed out or unsupported. Try a narrower selection or open the text report.',
        invalidated:'Workspace scope or report evidence changed. Reopen the Cockpit.'})[m.status]||'Report unavailable.');
    }
  });
  for(const field of routingFields)$(field).addEventListener('change',clearRouting);
  $('routingGet').addEventListener('click',()=>{
    if(loading||routingBusy||!epoch||!routingVisible())return;
    clearRouting();setRoutingBusy(true);text('routingStatus','Reading local role policy…');
    routingSend('routingAdvice',{request:{version:1,phase:$('routingPhase').value,workKind:$('routingKind').value,
      complexity:$('routingComplexity').value,risk:$('routingRisk').value,host:$('routingHost').value}});
  });
  $('routingCancel').addEventListener('click',()=>{if(routingBusy){routingSend('routingCancel');clearRouting();}});
  $('routingCopy').addEventListener('click',()=>{if(routingResult&&!routingBusy){setRoutingBusy(true);routingSend('routingCopy');}});
  $('learn').addEventListener('click',()=>showLearn());
  $('budgetSave').addEventListener('click',()=>saveBudget($('budgetTarget').value));
  $('budgetClear').addEventListener('click',()=>saveBudget(null));
  $('budgetReload').addEventListener('click',loadBudget);
  $('exports').addEventListener('click',()=>{if(report&&epoch){resetExport();$('exportDialog').showModal();}});
  $('closeExport').addEventListener('click',()=>$('exportDialog').close());
  $('exportDialog').addEventListener('close',()=>{
    if(suppressExportClose){suppressExportClose=false;return;}
    if(report&&epoch)advancedSend('exportCancel');
    resetExport();
  });
  for(const key of ['exportFormat','exportLabels'])$(key).addEventListener('change',clearExportPreview);
  $('prepareExport').addEventListener('click',()=>{
    clearExportPreview();setExportBusy(true);text('exportStatus','Preparing a sanitized local preview…');
    advancedSend('exportPreview',{format:$('exportFormat').value,includeLabels:$('exportLabels').checked});
  });
  $('saveExport').addEventListener('click',()=>{
    if(!exportToken||exportBusy)return;setExportBusy(true);text('exportStatus','Choose and confirm a new local destination…');
    advancedSend('exportSave',{preview:exportToken});
  });
  $('cancelExport').addEventListener('click',()=>{
    clearExportPreview();setExportBusy(false);advancedSend('exportCancel');
  });

  $('closeLearn').addEventListener('click',()=>$('learnDialog').close());
  document.querySelectorAll('[data-education]').forEach(b=>b.addEventListener('click',()=>showLearn(b.dataset.education)));
  $('analyst').addEventListener('click',()=>openAnalyst());
  document.querySelectorAll('[data-ai]').forEach(b=>{
    const metric=()=>b.dataset.ai==='table'?analytics.analystTableMetric(report?.group):b.dataset.ai;
    b.addEventListener('click',()=>openAnalyst(metric(),'run'));
    const preview=button('Preview AI context',()=>openAnalyst(metric(),'preview'));
    preview.className='metric-ai-preview secondary';
    preview.setAttribute('aria-label','Preview context: '+b.getAttribute('aria-label'));
    b.after(preview);
  });
  $('closeAnalyst').addEventListener('click',()=>$('analystDialog').close());
  $('analystDialog').addEventListener('close',()=>{
    if(suppressAnalystClose){suppressAnalystClose=false;return;}
    if($('analystDialog').open)return;
    if(report&&epoch)vscode.postMessage({type:'analystCancel',epoch,id:++id});
    resetAnalyst();
  });
  $('discoverModels').addEventListener('click',()=>{
    clearPreview();setAnalystBusy(true);text('analystStatus','Checking available models…');
    analystSend('analystDiscoverDirect',{provider:$('analystProvider').value});
  });
  $('analystProvider').addEventListener('change',()=>{
    analystChoices=[];$('analystModel').replaceChildren(option('','Choose a model'));selectEfforts();
    if($('analystProvider').value==='copy')$('analystModel').replaceChildren(option('copy','Copy to chat (no AI call)'));
  });
  function saveSelection(){
    const provider=$('analystProvider').value,choice=provider==='copy'?'copy':$('analystModel').value;
    if(!choice){text('analystStatus','Choose an available model first.');return;}
    setAnalystBusy(true);analystSend('analystSelect',{provider,choice,effort:$('analystEffort').value||null});
  }
  $('analystModel').addEventListener('change',()=>{selectEfforts();if($('analystModel').value)saveSelection();});
  $('analystEffort').addEventListener('change',saveSelection);
  $('saveAnalystModel').addEventListener('click',saveSelection);
  function previewAnalysis(mode){
    if(analystBusy)return;
    const question=mode==='ask'?$('analystQuestion').value:'';
    if(mode==='ask'&&!question.trim()){text('analystStatus','Enter a question.');$('analystQuestion').focus();return;}
    setAnalystBusy(true);analystSend('analystContextPreview',{metric:analystMetric,mode,question});
  }
  $('previewAnalyst').addEventListener('click',()=>previewAnalysis($('previewAnalystMode').value));
  $('previewAnalystMode').addEventListener('change',clearPreview);
  $('analystQuestion').addEventListener('input',clearPreview);
  $('explainAI').addEventListener('click',()=>selectAnalysis('explain'));
  $('analyzeAI').addEventListener('click',()=>selectAnalysis('analyze'));
  $('askAI').addEventListener('click',()=>selectAnalysis('ask'));
  $('cancelAnalyst').addEventListener('click',()=>{
    clearPreview();setAnalystBusy(false);analystSend('analystStop');
  });
  $('scope').addEventListener('change',()=>{issue=null;session=null;availableModels.clear();$('model').replaceChildren(option('','All models'));syncNav();load();});
  $('period').addEventListener('change',()=>{
    if($('period').value==='custom'&&!$('start').value&&lastWindow){
      $('start').value=lastWindow.startLocal.slice(0,10);$('end').value=lastDay(lastWindow);
    }
    syncNav();load();
  });
  for(const field of ['start','end','model','phase'])$(field).addEventListener('change',()=>{
    if(field==='phase'){
      const value=$('phase').value;
      $('routingPhase').value=['analyze','plan','implement','review','unblock','deliver','work'].includes(value)?value:'unknown';
    }
    load();
  });
  document.querySelectorAll('nav button[data-view]').forEach(b=>b.addEventListener('click',()=>{group=b.dataset.view;syncNav();load();}));
  $('metadata').addEventListener('click',requestMetadata);
  $('clearSession').addEventListener('click',()=>{session=null;syncNav();load();});
  $('clearIssue').addEventListener('click',()=>{issue=null;syncNav();load();});
  $('reset').addEventListener('click',()=>reset());
  $('refresh').addEventListener('click',()=>load('refresh',false));
  $('cancel').addEventListener('click',cancel);
  // Opening the text report keeps a finished report on screen; only an in-flight load is cancelled.
  $('textReport').addEventListener('click',()=>{if(loading)cancel();vscode.postMessage({type:'fallback',epoch});});
  $('prev').addEventListener('click',()=>{if(report&&page>1){page--;load('query',false);}});
  $('next').addEventListener('click',()=>{if(report?.hasMore){page++;load('query',false);}});
  $('search').addEventListener('input',()=>{
    const q=$('search').value.trim().toLowerCase();
    if(grid){if(q)grid.setFilter('label','like',q);else grid.clearFilter();}
    renderAccessible(rows.filter(row=>row.label.toLowerCase().includes(q)));
  });
  new ResizeObserver(()=>chart?.resize()).observe($('chart'));
  new MutationObserver(()=>{if(report&&group!=='quality')renderChart(report);}).observe(document.body,{attributes:true,attributeFilter:['class','style']});
  vscode.postMessage({type:'ready'});
})();
