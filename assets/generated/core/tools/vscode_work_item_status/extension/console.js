'use strict';

// A thin native editor surface over trusted, workspace-owned tasks and Git.
// No shell snippets from issue text, automatic model invocation or collector.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

// Exact repository-declared task labels; never synthesize or infer a test command.
const TEST_ACTIONS = new Map([["testAll","test all"],["testUnit","test unit"],["testIntegration","test integration"],["testBrowser","test browser"],["testCoverage","test coverage"],["testAccessibility","test accessibility"]]);
const ACTIONS = [
  ['testAll', 'Run All Tests', 'checklist'],
  ['testUnit', 'Run Unit Tests', 'beaker'],
  ['testIntegration', 'Run Integration Tests', 'beaker'],
  ['testBrowser', 'Run Browser Tests', 'globe'],
  ['testCoverage', 'Generate Coverage Report', 'graph'],
  ['testAccessibility', 'Run Accessibility Tests', 'accessibility'],
  ['build', 'Build', 'tools'], ['run', 'Run (:18443 HTTPS)', 'play'], ['stop', 'Stop (:18443 HTTPS)', 'debug-stop'],
  ['restart', 'Restart', 'debug-restart'], ['debug', 'Debug (F5 Fast Loopback)', 'debug-alt'],
  ['test', 'Test', 'beaker'], ['status', 'Status', 'pulse'], ['setup', 'Setup', 'gear'],
  ['pullLatest', 'Pull Latest', 'cloud-download'], ['gitStatus', 'Git Status', 'git-branch'],
  ['ciStatus', 'PR / CI Status', 'checklist'], ['backlog', 'Open Backlog', 'list-tree'],
  ['shipPr', 'Ship PR', 'git-pull-request-create'],
  ['doctor','Environment Check','check-circle'], ['docs','Open Documentation','book-open'],
  ['learning','Learning & Coaching','mortar-board'],
  ['update','Update Project Forge','cloud-download'], ['usageReport','Usage Report','graph'],
  ['usageSetup','Usage Setup','gear'],
  ['usageInsights','Usage Insights','graph-line'],
  ['usageWatchStart','Start Usage Watch','play'],
  ['usageWatchStop','Stop Usage Watch','debug-stop'],
];
const prefix = 'projectForge.console.';
const taskActions = new Set(['build', 'run', 'stop', 'restart', 'test', 'status', 'setup', 'debug preparation', ...TEST_ACTIONS.keys()]);
const GROUPS = [
  {name:'Development', actions:['build','run','stop','restart','debug','test']},
  {name:'Testing', actions:[...TEST_ACTIONS.keys()]},
  {name:'Workspace', actions:['status','gitStatus','pullLatest','ciStatus','backlog','shipPr']},
  {name:'Project Forge', actions:['doctor','setup','update','docs']},
  {name:'Usage', actions:['usageReport','usageSetup','usageInsights','usageWatchStart','usageWatchStop']},
  {name:'Learning & Coaching', actions:['learning']},
];
const GROUP_STATE = 'projectForge.console.hiddenGroups';
const DEFAULT_HIDDEN = ['Usage'];
function observedConsoleActivation(vscode,row) {
  if(!row || !['already-complete','completed'].includes(row.state) || !row.installedPath) return false;
  const extension=vscode.extensions?.getExtension('project-forge.project-forge-work-item-status');
  try {
    return extension?.isActive===true && extension.packageJSON?.version===row.installedVersion &&
      fs.realpathSync(extension.extensionPath)===fs.realpathSync(row.installedPath);
  } catch {return false;}
}
function hiddenGroups(value) {
  return Array.isArray(value) ? GROUPS.map(g=>g.name).filter(name=>value.includes(name)) : [...DEFAULT_HIDDEN];
}
function safeFile(root,relative) {
  const target=path.join(root,relative);
  try {return contained(root,target) && fs.statSync(target).isFile() ? target : undefined;}
  catch {return undefined;}
}
function readObject(root,relative) {
  const target=safeFile(root,relative);
  if (!target) return undefined;
  try {const v=JSON.parse(fs.readFileSync(target,'utf8'));return v && typeof v==='object'&&!Array.isArray(v)?v:undefined;}
  catch {return undefined;}
}
function installedVersion(root) {
  if (isSource(root)) return 'Source · no consumer package';
  const baseline=readObject(root,'PROJECT_FORGE_BASELINE.json');
  if (![1,2].includes(baseline?.schemaVersion) || baseline.package!=='@mriekki/project-forge' ||
      !/^\d+\.\d+\.\d+$/.test(baseline.version) || !/^[a-z0-9-]{1,100}$/.test(baseline.profile)) return 'Installed package unknown';
  return baseline.version+' · '+baseline.profile;
}
const DOCS = [
  ['Workflow cheat sheet','WORKFLOW.md'], ['Project README','README.md'],
  ['Product requirements','docs/product/PRODUCT_BRIEF.md'],
  ['Implementation roadmap','docs/product/IMPLEMENTATION_ROADMAP.md'],
  ['Architecture','docs/architecture/OVERVIEW.md'], ['Architecture','docs/architecture/overview.md'],
  ['Project Forge engineering guide','docs/project-forge/PROJECT_FORGE_ENGINEERING_GUIDE.md'],
  ['Developer environments','docs/project-forge/DEVELOPER_ENVIRONMENTS.md'],
  ['Local development commands','docs/process/LOCAL_DEVELOPMENT_COMMANDS.md'],
  ['Local development commands','docs/project-forge/LOCAL_DEVELOPMENT_COMMANDS.md'],
  ['AI development','docs/development/AI_DEVELOPMENT.md'],
  ['Testing','docs/development/TESTING.md'],
  ['Project Forge update skill','.agents/skills/project-forge-update/SKILL.md'],
];
const LEARNING_DOCS = [
  ['Engineering learning workbook','learning/ENGINEERING_LEARNING_WORKBOOK.md'],
  ['Learning map','learning/LEARNING_MAP.md'], ['Learning progress','learning/LEARNING_PROGRESS.md'],
];
const LEARNING_SKILLS=['learn'];
function documentationChoices(root,learning=false) {
  const candidates=learning ? LEARNING_DOCS : DOCS;
  const choices=[];
  for(const [label,relative] of candidates) {
    const alternatives=[relative];
    if (isSource(root) && !relative.startsWith('.agents/')) {
      if(relative.startsWith('learning/')) alternatives.push('packages/core/core/'+relative);
      if(relative.startsWith('docs/process/')) alternatives.push('packages/core/core/process/'+path.basename(relative));
      if(relative.startsWith('docs/product/')) alternatives.push('packages/core/core/docs/product/'+path.basename(relative));
      if(relative.startsWith('docs/project-forge/')) alternatives.push('packages/core/core/docs/project-forge/'+path.basename(relative));
    }
    for(const rel of alternatives) {
      const target=safeFile(root,rel);
      if(target) {choices.push({label,description:rel,relative:rel});break;}
    }
  }
  if(learning) for(const skill of LEARNING_SKILLS) {
    const candidates=['.agents/skills/','.github/skills/',...(isSource(root)?['packages/core/core/skills/']:[])];
    if(candidates.some(prefix=>safeFile(root,prefix+skill+'/SKILL.md')))
      choices.push({label:'/'+skill,description:'AI-assisted · copy explicit skill command',skill});
  }
  return choices;
}
function toolCompatibility(installed,pin) {
  if(!pin) return 'version policy not pinned';
  if(typeof installed!=='string'||!/^\d+\.\d+\.\d+$/.test(installed)||typeof pin!=='string'||!/^\d+(?:\.\d+){0,2}$/.test(pin)) return 'compatibility unknown';
  return installed.split('.').slice(0,pin.split('.').length).join('.')===pin?'matches declared pin':'pin differs; inspect /setup status';
}
function compareVersions(a,b) {
  const aa=a.split('.').map(Number), bb=b.split('.').map(Number);
  for(let i=0;i<3;i++) if(aa[i]!==bb[i]) return aa[i]>bb[i]?1:-1;
  return 0;
}
async function stableEvidence(root,execute,installed) {
  const repo='repos/mriekki/project-forge-platform';
  async function json(name,args) {
    const result=await execute(name,args,root);
    if(!result.ok) throw Error('Stable package evidence unavailable; use /project-forge-update');
    try{return JSON.parse(result.value);}catch{throw Error('Malformed stable evidence; use /project-forge-update');}
  }
  const gh=endpoint=>json('gh',['api','--hostname','github.com','--method','GET',endpoint]);
  const branch=await gh(repo+'/branches/main'), commit=branch.commit?.sha;
  if(!/^[a-f0-9]{40}$/.test(commit)) throw Error('Stable descriptor commit unavailable');
  async function bytes(relative) {
    const f=await gh(repo+'/contents/'+relative+'?ref='+commit);
    if(f.type!=='file'||f.encoding!=='base64'||typeof f.content!=='string') throw Error('Pinned public evidence unavailable');
    return Buffer.from(f.content,'base64');
  }
  const hash=data=>require('crypto').createHash('sha256').update(data).digest('hex');
  const parse=data=>{try{return JSON.parse(data.toString('utf8'));}catch{throw Error('Invalid pinned public evidence');}};
  const descriptor=parse(await bytes('chatgpt/current.json')), g=descriptor.generation;
  const version=g?.packageVersion;
  if(descriptor.schemaVersion!==1||descriptor.channel!=='stable'||g?.package!==installed.package||
      !/^\d+\.\d+\.\d+$/.test(version)||![g.profile,...(Array.isArray(g.optionalProfiles)?g.optionalProfiles:[])].includes(installed.profile))
    throw Error('Stable package/profile evidence does not match installed Project');
  const snapshot=descriptor.snapshotPath;
  const required=['ADMIN.md','EXISTING_PROJECT.md','NEW_PROJECT.md','ONBOARDING.md','PROJECT_INSTRUCTIONS.md','PROJECT_RULES.md','USER_PROFILE.schema.json'];
  if(!/^chatgpt\/contracts\/v[0-9]+$/.test(snapshot)||!Array.isArray(descriptor.documents)||descriptor.documents.length!==required.length||
      !required.every(name=>descriptor.documents.some(doc=>doc.path===snapshot+'/'+name&&/^[a-f0-9]{64}$/.test(doc.sha256))))
    throw Error('Immutable contract descriptor unavailable');
  await Promise.all(descriptor.documents.map(async doc=>{
    if(hash(await bytes(doc.path))!==doc.sha256) throw Error('Immutable contract digest mismatch');
  }));
  const receipt=parse(await bytes('release/receipts/'+version+'.json'));
  if(![2,3].includes(receipt.schemaVersion)||receipt.package?.name!==installed.package||receipt.package?.version!==version||
      !/^[a-f0-9]{40}$/.test(receipt.platformSource)||receipt.publication?.registryIdentity!=='verified'||receipt.publication?.neutralNpxSmoke!=='verified'||
      receipt.publication?.publisher!=='github-oidc'||receipt.publication?.provenance?.signed!==true||
      !/^[a-f0-9]{64}$/.test(receipt.artifact?.releaseCandidateSha256)||!/^sha512-[A-Za-z0-9+/]+=*$/.test(receipt.artifact?.registryIntegrity)||
      !/^[a-f0-9]{40}$/.test(receipt.artifact?.registryShasum)||!receipt.components||
      !Object.keys(installed.components||{}).every(id=>/^[a-f0-9]{40}$/.test(receipt.components[id]?.revision))||
      !/^\d+\.\d+\.\d+$/.test(receipt.source?.previousVersion)||!(/^[a-f0-9]{64}$/.test(receipt.source?.previousReceiptSha256)))
    throw Error('Stable receipt identity evidence incomplete; use canonical /project-forge-update');
  if(hash(await bytes('release/receipts/'+receipt.source.previousVersion+'.json'))!==receipt.source.previousReceiptSha256)
    throw Error('Stable receipt predecessor digest mismatch');
  const registry=await json('npm',['view',installed.package+'@'+version,'version','dist.integrity','dist.shasum','--json']);
  if(registry.version!==version||registry['dist.integrity']!==receipt.artifact.registryIntegrity||registry['dist.shasum']!==receipt.artifact.registryShasum)
    throw Error('Exact npm registry identity differs from stable receipt');
  // This is read-only identity evidence, not the canonical receipt validator,
  // independent cryptographic provenance, full baseline check or apply gate.
  return {version,commit};
}
const knownPrefix = /^(?:foundation|project|project forge|source):\s*/i;

function sameFolder(a, b) {
  return Boolean(a?.uri && b?.uri && a.uri.toString() === b.uri.toString());
}
function matchingTasks(tasks, folder, action) {
  if (!taskActions.has(action)) return [];
  return tasks.filter(t => {
    if (!sameFolder(t.scope, folder) || !['process', 'shell'].includes(t.definition?.type) || !t.execution) return false;
    const label = String(t.name || '').trim().toLowerCase();
    if (label.startsWith('source: ') && !isSource(folder.uri.fsPath)) return false;
    const short = label.replace(knownPrefix, '');
    if (TEST_ACTIONS.has(action)) return short === TEST_ACTIONS.get(action);
    // Keep the legacy Test operation separate from specialized test tasks.
    if (action === 'test' && [...TEST_ACTIONS.values()].includes(short)) return false;
    return short === action || (['build','test'].includes(action) && t.group?.id === action) ||
      (label.startsWith('source: ') && short.startsWith(action + ' '));
  });
}
function contained(root, candidate) {
  try {
    const rel = path.relative(fs.realpathSync(root), fs.realpathSync(candidate));
    return rel !== '..' && !rel.startsWith('..' + path.sep) && !path.isAbsolute(rel);
  } catch { return false; }
}
function isSource(root) {
  try {
    const p = path.join(root,'config/platform-development.json');
    return contained(root,p) && JSON.parse(fs.readFileSync(p,'utf8')).kind === 'project-forge-internal-development-registry';
  } catch { return false; }
}
function isProject(root) {
  return isSource(root) || ['PROJECT_FORGE_BASELINE.json','.github/project-forge-workspace.json'].some(p => contained(root,path.join(root,p)));
}
function requireValue(result, message) {
  if (!result?.ok) throw Error(message);
  return result.value;
}
async function rootGit(root, execute) {
  const top = requireValue(await execute('git',['rev-parse','--show-toplevel'],root),'Git checkout unavailable');
  if (!contained(root,top) || !contained(top,root)) throw Error('Selected folder is not an exact Git root');
}
async function gitSnapshot(root, execute) {
  await rootGit(root,execute);
  const git = async (...args) => requireValue(await execute('git',args,root),'Git state unavailable: '+args[0]);
  const branch = await git('symbolic-ref','--quiet','--short','HEAD');
  const head = await git('rev-parse','--verify','HEAD');
  const dirty = await git('status','--porcelain=v1','--untracked-files=all','--ignore-submodules=none');
  if (!branch || !/^[0-9a-f]{40,64}$/.test(head) || dirty) throw Error('Detached, dirty or unverified checkout; preserve local work');
  const indexed = await git('ls-files','-v');
  if (indexed.split('\n').some(line => /^[a-zS] /.test(line))) throw Error('Hidden index flags; inspect manually');
  for (const marker of ['MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply','sequencer','BISECT_START']) {
    const p = await git('rev-parse','--git-path',marker);
    if (!p || fs.existsSync(path.resolve(root,p))) throw Error('Git operation in progress');
  }
  const remote = await git('config','--get','branch.'+branch+'.remote');
  const merge = await git('config','--get','branch.'+branch+'.merge');
  const upstream = await git('rev-parse','--symbolic-full-name','@{upstream}');
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(remote) || !merge.startsWith('refs/heads/') ||
      upstream !== 'refs/remotes/'+remote+'/'+merge.slice('refs/heads/'.length)) throw Error('Ambiguous upstream; inspect manually');
  await git('check-ref-format',merge);
  await git('check-ref-format',upstream);
  const url = await git('remote','get-url',remote);
  if (!url) throw Error('Remote unavailable');
  return {branch,head,remote,merge,upstream,url};
}
function sameGit(a,b) {
  return a && b && ['branch','head','remote','merge','upstream','url'].every(k => a[k] === b[k]);
}
async function pullLatest(root, execute, confirm, stillSelected = () => true) {
  const before = await gitSnapshot(root,execute);
  if (!(await confirm(before))) return 'CANCELLED — no Git update';
  if (!stillSelected() || !sameGit(before,await gitSnapshot(root,execute))) throw Error('Checkout changed; retry after inspection');
  const git = async (...args) => requireValue(await execute('git',args,root),'Git operation failed: '+args[0]);
  // Explicitly refresh only the selected remote-tracking ref, never a local branch.
  await git('fetch','--no-tags','--no-prune','--no-recurse-submodules','--refmap=',before.remote,'+'+before.merge+':'+before.upstream);
  if (!stillSelected() || !sameGit(before,await gitSnapshot(root,execute))) throw Error('Checkout changed during fetch; no pull');
  const target = await git('rev-parse','--verify',before.upstream+'^{commit}');
  if (!/^[0-9a-f]{40,64}$/.test(target)) throw Error('Upstream commit unavailable');
  const counts = await git('rev-list','--left-right','--count',before.head+'...'+target);
  if (!/^\d+\s+\d+$/.test(counts)) throw Error('Ahead/behind state unknown');
  const [ahead,behind] = counts.split(/\s+/).map(Number);
  if (ahead) return (behind?'DIVERGED':'LOCAL AHEAD')+' — no pull';
  if (!behind) return 'ALREADY CURRENT — '+before.branch+' '+before.head;
  if (!stillSelected() || !sameGit(before,await gitSnapshot(root,execute))) throw Error('Checkout changed; no pull');
  if (target !== await git('rev-parse','--verify',before.upstream+'^{commit}')) throw Error('Upstream changed; no pull');
  await git('-c','submodule.recurse=false','merge','--ff-only','--no-autostash','--no-overwrite-ignore',target);
  const after = await gitSnapshot(root,execute);
  if (after.head !== target || after.branch !== before.branch || after.upstream !== before.upstream ||
      after.url !== before.url || target !== await git('rev-parse','--verify',before.upstream+'^{commit}')) {
    throw Error('Update outcome changed or unverified; inspect checkout');
  }
  return 'UPDATED — '+after.branch+' '+after.head;
}

async function runTask(vscode, task) {
  // Register before launch so even a very short process is observed.
  let execution;
  const early = new Map();
  let finish;
  const result = new Promise(resolve => {finish=resolve;});
  const processEnd = vscode.tasks.onDidEndTaskProcess(e => {
    if (e.execution === execution) finish(e.exitCode);
    else if (!execution) early.set(e.execution,e.exitCode);
  });
  const taskEnd = vscode.tasks.onDidEndTask(e => {
    if (e.execution === execution) finish(undefined);
    else if (!execution && !early.has(e.execution)) early.set(e.execution,undefined);
  });
  try {
    execution = await vscode.tasks.executeTask(task);
    if (early.has(execution)) finish(early.get(execution));
    return await result;
  } finally {
    processEnd.dispose(); taskEnd.dispose();
  }
}
// Workspace extension runs on the selected editor host. Be deliberately
// conservative about automatic discovery: only the observed stable WSL
// versions qualify, and only a positively identified local distro/filesystem.
// Editor settings are an inspection result, never effective exporter proof.
function usageNativeState(vscode, folder, host={platform:process.platform,distro:process.env.WSL_DISTRO_NAME}) {
  const remote=vscode.env?.remoteName, scheme=folder.uri?.scheme;
  const wsl=remote==='wsl' && host.platform==='linux' && typeof host.distro==='string' &&
    /^[A-Za-z0-9._ -]{1,100}$/.test(host.distro) &&
    (scheme==='file' || (scheme==='vscode-remote' &&
      folder.uri.authority==='wsl+'+host.distro));
  const manual=wsl || (!remote && ['linux','darwin'].includes(host.platform) && scheme==='file');
  if(!wsl || vscode.env?.appName!=='Visual Studio Code' || !['1.149.0','1.150.0'].includes(vscode.version))
    return {state:'unsupported',manual};
  try {
    const config=vscode.workspace.getConfiguration('chat.agentHost.otel',folder.uri);
    const values={}, explicit={};
    const keys=['enabled','exporterType','outfile','captureContent','captureIdentity'];
    let identitySetting=false;
    for(const key of keys) {
      const entry=config.inspect(key);
      if(!entry) {
        if(key==='captureIdentity') continue;
        return {state:'unsupported',manual};
      }
      if(key==='captureIdentity') identitySetting=true;
      // A workspace or language-specific override is not machine scope.
      if(['workspaceValue','workspaceFolderValue','defaultLanguageValue','globalLanguageValue',
          'workspaceLanguageValue','workspaceFolderLanguageValue'].some(k=>entry[k]!==undefined))
        return {state:'conflict',manual};
      const expected=entry.globalValue===undefined?entry.defaultValue:entry.globalValue;
      if(config.get(key)!==expected) return {state:'conflict',manual};
      values[key]=expected; explicit[key]=entry.globalValue!==undefined;
    }
    const hostKey=crypto.createHash('sha256').update('wsl-stable\0'+host.distro).digest('hex');
    if(values.enabled===true && values.exporterType==='file' && values.captureContent===false &&
       (!identitySetting || values.captureIdentity===false) &&
       typeof values.outfile==='string' && path.posix.isAbsolute(values.outfile) &&
       !/[\r\n\0]/.test(values.outfile))
      return {state:'configured',manual,hostKey,path:values.outfile,identitySetting};
    if(values.enabled===false && (values.outfile===undefined || values.outfile==='') &&
       (!explicit.exporterType || values.exporterType==='file') &&
       !(explicit.captureContent && values.captureContent!==false) &&
       !(explicit.captureIdentity && values.captureIdentity!==false))
      return {state:'unconfigured',manual,hostKey,identitySetting};
    return {state:'conflict',manual};
  } catch {return {state:'unsupported',manual};}
}

// Pure decision logic. A late/changed historical observation is not a new
// completed request and cannot generate a limit or pattern notification.
function watchDecision(previous, current, limit, warned, now, lastAdvice) {
  const a=previous.diagnostics,b=current.diagnostics;
  const continuous=a.latest_completion && b.prior_identity===a.observation_identity &&
    b.latest_completion>a.latest_completion && b.observed_chat_count>a.observed_chat_count &&
    !current.coverage.partial_lines && !current.coverage.contradictory_linkage_traces &&
    !a.ambiguous_order && !b.ambiguous_order &&
    a.uncertain_diagnostic_linkage===0 && b.uncertain_diagnostic_linkage===0;
  const known=x=>Number.isSafeInteger(x)&&x>=0;
  const crossed=Boolean(continuous&&!warned&&limit>0&&known(a.observed_token_subtotal)&&
    known(b.observed_token_subtotal)&&a.observed_token_subtotal<limit&&b.observed_token_subtotal>=limit);
  const previousKinds=new Set(a.findings.map(f=>f.kind));
  // Tool failures remain manual Insights evidence. Their historical arrival
  // is not a new completed failure, and the chat prefix cannot prove it.
  const pattern=continuous&&now-lastAdvice>=300000&&b.findings.find(f=>
    f.kind==='input-growth'&&f.new_completed_evidence===true&&!previousKinds.has(f.kind));
  return {crossed,pattern:pattern||null,continuous:Boolean(continuous)};
}

function activateConsole(context, vscode, deps) {
  const {command, checkoutEvidence, workspaceSource, githubOrigin} = deps;
  const channel = vscode.window.createOutputChannel('Project Forge Developer Console');
  const emitter = new vscode.EventEmitter();
  const busy = new Set();
  let watch=null, watchEpoch=0, watchStarting=false, watchReading=false, disposed=false;
  let watchStatus;
  const schedule=deps.watchSchedule || ((fn,ms)=>setTimeout(fn,ms));
  const cancelSchedule=deps.watchCancel || (handle=>clearTimeout(handle));
  function stopWatch(reason='Stopped') {
    watchEpoch++;
    const old=watch;
    watch=null;
    if(old?.timer!==undefined) cancelSchedule(old.timer);
    watchStatus?.hide();
    if(old&&!disposed) channel.appendLine('Usage Watch — '+reason+'; no further monitoring. Last snapshot is not current.');
    if(!disposed) refresh();
  }
  context.subscriptions.push({dispose(){disposed=true;stopWatch('Editor closed');watchStatus?.dispose();}});
  const folders = () => (vscode.workspace.workspaceFolders || []).filter(f => isProject(f.uri.fsPath));
  const allowed = folder => vscode.workspace.isTrusted === true && folders().some(f => sameFolder(f,folder));
  const notify = msg => vscode.window.showInformationMessage('Project Forge: '+msg);
  const refuse = msg => vscode.window.showWarningMessage('Project Forge: '+msg);
  const refresh = () => emitter.fire();
  const getTasks = () => vscode.tasks.fetchTasks();
  const specWatchers = new Map();
  function updateSpecWatchers() {
    const activeRoots=new Set(folders().map(folder=>folder.uri.fsPath));
    for(const [root,handles] of specWatchers) if(!activeRoots.has(root)) {
      for(const handle of handles) handle.dispose();
      specWatchers.delete(root);
    }
    if(typeof vscode.workspace.createFileSystemWatcher!=='function'||
       typeof vscode.RelativePattern!=='function') return;
    for(const root of activeRoots) {
      if(specWatchers.has(root)) continue;
      const handles=[];
      try {
        for(const pattern of ['.project-forge','.project-forge/spec.md']) {
          const watcher=vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(
            (vscode.workspace.workspaceFolders||[]).find(folder=>folder.uri.fsPath===root),pattern));
          const listeners=[];
          for(const method of ['onDidChange','onDidCreate','onDidDelete']) {
            if(typeof watcher[method]==='function') listeners.push(watcher[method](refresh));
          }
          handles.push({dispose(){for(const listener of listeners) listener?.dispose?.();watcher.dispose();}});
        }
        specWatchers.set(root,handles);
      } catch {
        for(const handle of handles) handle.dispose();
      }
    }
  }
  context.subscriptions.push({dispose(){
    for(const handles of specWatchers.values()) for(const handle of handles) handle.dispose();
    specWatchers.clear();
  }});
  updateSpecWatchers();
  const launchConfigs = f => {
    const declared = vscode.workspace.getConfiguration('launch',f.uri).inspect('configurations');
    // Never dispatch user-global launch settings or another root's configuration.
    const local = declared?.workspaceFolderValue ??
      ((vscode.workspace.workspaceFolders || []).length===1 && contained(f.uri.fsPath,path.join(f.uri.fsPath,'.vscode/launch.json')) ? declared?.workspaceValue : undefined);
    return (Array.isArray(local)?local:[]).filter(c => typeof c?.name === 'string' && c.name && typeof c.type === 'string' && ['launch','attach'].includes(c.request));
  };
  async function chooseFolder(action) {
    if (vscode.workspace.isTrusted !== true) throw Error('A trusted Project workspace is required');
    let roots = folders();
    if (!roots.length) throw Error('Open a supported Project Forge workspace');
    if (action === 'shipPr') roots = roots.filter(f => Boolean(safeFile(f.uri.fsPath,
      isSource(f.uri.fsPath) ? 'tools/dev/forge.py' : 'tools/project-forge-core/forge_cli.py')));
    if (action === 'openSpec') roots = roots.filter(f => Boolean(safeFile(f.uri.fsPath, '.project-forge/spec.md')));
    if (action === 'workflowCheatSheet') roots = roots.filter(f => Boolean(safeFile(f.uri.fsPath, 'WORKFLOW.md')));
    if (!roots.length) throw Error(action === 'shipPr' ? 'Read-only preflight helper unavailable' :
      action === 'openSpec' ? 'No workspace spec is available' : action === 'workflowCheatSheet' ?
        'WORKFLOW.md is unavailable in this workspace' : 'Open a supported Project Forge workspace');
    if (TEST_ACTIONS.has(action)) {
      const tasks = await getTasks();
      roots = roots.filter(f => matchingTasks(tasks,f,action).length > 0);
      if (!roots.length) throw Error('No declared '+TEST_ACTIONS.get(action)+' task. Use the Project local command contract or Tasks: Run Task.');
    }
    if (roots.length === 1) return roots[0];
    const pick = await vscode.window.showQuickPick(roots.map(folder => ({label:folder.name,description:folder.uri.fsPath,folder})),{placeHolder:'Select exact Project folder'});
    return pick?.folder;
  }
  async function chooseTask(folder,action) {
    const tasks = matchingTasks(await getTasks(),folder,action);
    if (!tasks.length) throw Error('No declared '+action+' task. Use the Project local command contract or Tasks: Run Task.');
    if (tasks.length === 1) return tasks[0];
    return (await vscode.window.showQuickPick(tasks.map(task=>({label:task.name,task})),{placeHolder:'Select '+action+' task'}))?.task;
  }
  function ensureSelected(folder) {
    if (!allowed(folder)) throw Error('Workspace changed or is not trusted');
  }
  async function executeTask(folder,task) {
    ensureSelected(folder);
    const code = await runTask(vscode,task);
    channel.appendLine(task.name+': '+(code===0?'completed (exit 0)':code===undefined?'ended; exit unknown/cancelled':'failed (exit '+code+')'));
    return code;
  }
  async function githubRead(root,args) {
    const out = requireValue(await command('gh',args,root),'GitHub evidence unavailable');
    try {return JSON.parse(out);} catch {throw Error('Invalid GitHub response');}
  }
  async function ciStatus(root) {
    const identity = await checkoutEvidence(root,command);
    if (identity.error || !identity.branch) throw Error('Verified GitHub origin/current branch required');
    const prs = await githubRead(root,['pr','list','--repo',identity.repo,'--state','open','--head',identity.branch,'--limit','100','--json','number,headRefName,headRefOid,isCrossRepository']);
    if (!Array.isArray(prs) || prs.length >= 100) throw Error('PR results incomplete');
    const candidates = prs.filter(p => Number.isSafeInteger(p.number) && p.number>0 && p.headRefName===identity.branch &&
      p.isCrossRepository===false && /^[0-9a-f]{40,64}$/.test(p.headRefOid));
    if (candidates.length !== 1) throw Error(candidates.length?'Multiple PRs; inspect GitHub directly':'No unique open PR for this branch');
    const pr = candidates[0];
    const detail = await githubRead(root,['pr','view',String(pr.number),'--repo',identity.repo,'--json','headRefOid,statusCheckRollup']);
    const now = await checkoutEvidence(root,command);
    if (now.error || now.repo!==identity.repo || now.branch!==identity.branch || detail.headRefOid!==pr.headRefOid)
      throw Error('PR or workspace authority changed; refresh');
    const head = requireValue(await command('git',['rev-parse','HEAD'],root),'Local HEAD unavailable');
    channel.appendLine('PR #'+pr.number+' — remote head '+pr.headRefOid+(head===pr.headRefOid?' (matches local HEAD)':' (different from local HEAD)'));
    const checks = Array.isArray(detail.statusCheckRollup)?detail.statusCheckRollup:[];
    if (!checks.length) channel.appendLine('Checks: UNKNOWN / not observed');
    for (const c of checks) channel.appendLine(String(c.name||c.context||'Check')+': '+String(c.status||c.state||'UNKNOWN')+(c.conclusion?' / '+String(c.conclusion):''));
    channel.show(true);
  }
  async function openDocs(folder,learning=false) {
    const root=folder.uri.fsPath;
    const choices=documentationChoices(root,learning);
    if(!choices.length) throw Error('No applicable documentation or learning resources in this Project');
    const selected=await vscode.window.showQuickPick(choices,{placeHolder:learning?'Open learning resources or copy an optional AI skill':'Open Project documentation'});
    if(!selected) return;
    ensureSelected(folder);
    if(selected.skill) {
      if(!documentationChoices(root,true).some(c=>c.skill===selected.skill)) throw Error('Learning skill changed; retry');
      await vscode.env.clipboard.writeText('/'+selected.skill);
      await notify('Skill copied. Paste into your chosen AI assistant only if wanted; this may consume tokens.');
      return;
    }
    const target=safeFile(root,selected.relative);
    if(!target) throw Error('Documentation unavailable or moved');
    await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
  }
  async function python(root,relative,args,timeout=15000) {
    const target=safeFile(root,relative);
    if(!target) return {ok:false,error:'Supported helper not present'};
    const executable=process.platform==='win32'?'python':'python3';
    return command(executable,['-B',target,...args],root,timeout);
  }
  function routingDetails(report) {
    const targets=[];
    function visit(value, relevant=false) {
      if(Array.isArray(value)) {
        for(const entry of value) visit(entry,relevant);
        return;
      }
      if(!value||typeof value!=='object') return;
      if(relevant&&typeof value.status==='string') {
        targets.push({name:typeof value.name==='string'?value.name:'routing',status:value.status});
      }
      for(const [key,child] of Object.entries(value)) {
        visit(child,relevant||/routing|subagent|target|model/i.test(key));
      }
    }
    visit(report);
    const needsUpdate=targets.some(row=>row.status==='needs-update');
    const known=targets.length>0&&targets.every(row=>['configured','updated','needs-update','missing'].includes(row.status));
    return {state:needsUpdate?'needs-update':known?'configured':'unknown',targets};
  }
  async function globalRouting(folder,apply=false) {
    const root=folder.uri.fsPath;
    const relative=isSource(root)?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py';
    if(!safeFile(root,relative)) return {state:'unavailable',targets:[]};
    ensureSelected(folder);
    const result=await python(root,relative,apply?['setup','--apply','--json']:['setup','--check','--json'],60000);
    if(!result.ok) return {state:'unavailable',targets:[]};
    try {
      const details=routingDetails(JSON.parse(result.value));
      ensureSelected(folder);
      return details;
    } catch {return {state:'unavailable',targets:[]};}
  }
  function routingLine(report) {
    const detail=report.targets.filter(row=>/^[A-Za-z0-9._-]{1,60}$/.test(row.name))
      .map(row=>row.name+'='+row.status).join(', ');
    return 'Global subagent routing (Luna / Terra): '+report.state+(detail?' · '+detail:'');
  }
  async function configureGlobalRouting(folder) {
    const report=await globalRouting(folder);
    channel.appendLine(routingLine(report));
    if(report.state!=='needs-update') return;
    const answer=await vscode.window.showWarningMessage(
      'Global subagent model routing needs an update. Apply it to user-global Copilot and VS Code settings? This is separate from Project setup.',
      {modal:true},'Apply Routing');
    if(answer!=='Apply Routing') {
      channel.appendLine('Global subagent routing was not changed.');
      return;
    }
    const applied=await globalRouting(folder,true);
    channel.appendLine('Global routing apply: '+applied.state+(applied.targets.length?
      ' · '+applied.targets.map(row=>row.name+'='+row.status).join(', '):''));
  }
  const readinessRelative='tools/project-forge-setup/readiness.py';
  function readinessAvailable(root) {return !isSource(root)&&Boolean(safeFile(root,readinessRelative));}
  async function localReadiness(folder,apply=false) {
    const root=folder.uri.fsPath;
    if(!readinessAvailable(root)) return undefined;
    ensureSelected(folder);
    const result=await python(root,readinessRelative,apply?['apply','--setup']:['status'],apply?120000:60000);
    if(!result.ok) {
      channel.appendLine('Post-update readiness: action needed/unavailable; use the readiness status helper or /setup status. Package adoption is separate.');
      return undefined;
    }
    let report;
    try {report=JSON.parse(result.value);}catch {throw Error('Unsupported readiness report');}
    if(!report.actions || typeof report.actions!=='object') throw Error('Unsupported readiness report');
    ensureSelected(folder);
    for(const [id,row] of Object.entries(report.actions)) {
      if(!['console','usage','auth','environments'].includes(id)||!row||!['AUTOMATIC','OPTIONAL','MANUAL'].includes(row.kind)||typeof row.state!=='string'||
          !/^[a-z-]{1,30}$/.test(row.state)) continue;
      channel.appendLine('Readiness '+id+': '+row.kind+' · '+row.state);
      if(id==='console' && ['already-complete','completed'].includes(row.state)) {
        channel.appendLine('Console activation: '+(observedConsoleActivation(vscode,row)?'observed active matching installed host/version':
          row.reloadRequired?'reload this VS Code host once; activation unverified':'unverified; run Project Forge: Work Item Diagnostics in the selected host'));
      }
      if(id==='usage' && row.offer===true) channel.appendLine('Optional Usage Setup available (no collection enabled).');
      if(id==='auth'||id==='environments') channel.appendLine('Protected/runtime readiness remains with the existing setup/deployment workflow.');
    }
    channel.show(true);
    return report;
  }
  async function doctor(folder) {
    const root=folder.uri.fsPath;
    const lines=['Environment Check — '+folder.name, 'Editor: '+(vscode.version||'unknown')+' · '+(vscode.env?.remoteName||'local')+' · trusted workspace',
      'Installed: '+installedVersion(root)];
    if(isSource(root)) {
      const result=await python(root,'tools/dev/workflow_helpers.py',['doctor']);
      if(result.ok) {
        try {
          const data=JSON.parse(result.value);
          lines.push('Python: '+(data.pythonSupported===true?'supported':'action needed'));
          for(const [name,present] of Object.entries(data.toolsOnPath||{})) if(/^[a-z]+$/.test(name))
            lines.push(name+': '+(present?'present (version/operation not verified)':'not found'));
          lines.push('Source workspace: '+(data.workspace?'observed':'unavailable'));
        } catch {lines.push('Source Doctor: unavailable');}
      } else lines.push('Source Doctor: unavailable');
    } else {
      const inventory=await python(root,'tools/project-forge-setup/maintenance.py',['status','--root',root],90000);
      const declaration=readObject(root,'DEV_ENVIRONMENT.json');
      if(inventory.ok) {
        try {
          const data=JSON.parse(inventory.value);
          for(const item of data.tools||[]) {
            if(!/^[a-z0-9-]+$/.test(item.id)) continue;
            const installed=typeof item.installedVersion==='string'&&/^\d+\.\d+\.\d+$/.test(item.installedVersion)?item.installedVersion:'unknown';
            lines.push(item.id+': '+(item.status==='INSTALLED'?'installed '+installed+' · '+toolCompatibility(item.installedVersion,item.projectPin):'action needed / unavailable'));
          }
          if(Array.isArray(declaration?.platforms)) lines.push('Declared OS: '+(declaration.platforms.includes(data.platform)?'matches host':'not declared'));
        } catch {lines.push('Declared tool inventory: unavailable');}
      } else lines.push('Declared tool inventory: unavailable; use /setup status');
      if(Array.isArray(declaration?.vscodeExtensions)) for(const id of declaration.vscodeExtensions)
        if(typeof id==='string'&&/^[A-Za-z0-9_.-]+$/.test(id)) lines.push(id+': '+(vscode.extensions?.getExtension(id)?'present; activation not verified':'not observed in this host'));
      const baseline=await python(root,'tools/project-forge-core/check-core-baseline.py',['--root',root]);
      lines.push('Local Core baseline: '+(baseline.ok&&/Core baseline integrity: PASS/.test(baseline.value)?'PASS (recorded hashes only)':'action needed or unavailable; use /project-forge-update'));
      await localReadiness(folder);
    }
    lines.push(routingLine(await globalRouting(folder)));
    const identity=await checkoutEvidence(root,command);
    lines.push('Git/GitHub access: '+(identity?.repo&&!identity.error?'verified repository access':'unavailable'));
    if(!isSource(root)) {
      const statusTasks=matchingTasks(await getTasks(),folder,'status');
      if(statusTasks.length===1) {
        // The Project's declared Status is its existing read-only local
        // runtime contract. Never substitute setup/build/remote operations.
        const code=await executeTask(folder,statusTasks[0]);
        lines.push('Declared local Status: '+(code===0?'completed; inspect task terminal for actual runtime evidence':
          'action needed or unverified; inspect task terminal'));
      } else lines.push('Local runtime/dependency readiness: unknown; use Status or /setup status for the exact declared operation.');
    }
    lines.push('No install, build, start, repair or remote/Production operation requested by Environment Check.');
    lines.push('Optional usage and remote configuration are separate from environment readiness.');
    ensureSelected(folder);
    for(const line of lines) channel.appendLine(line);
    channel.show(true);
  }
  async function selectedShortcutFolder(rootPath,action) {
    if(rootPath===undefined) return chooseFolder(action);
    const folder=folders().find(candidate=>candidate.uri.fsPath===rootPath);
    if(!folder) throw Error('Workspace changed; select the Project again');
    ensureSelected(folder);
    return folder;
  }
  async function openSpec(rootPath) {
    const folder=await selectedShortcutFolder(rootPath,'openSpec');
    if(!folder) return;
    const target=safeFile(folder.uri.fsPath,'.project-forge/spec.md');
    if(!target) throw Error('Workspace spec is unavailable or not contained in this Project');
    ensureSelected(folder);
    await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
  }
  async function openWorkflow(rootPath) {
    const folder=await selectedShortcutFolder(rootPath,'workflowCheatSheet');
    if(!folder) return;
    const target=safeFile(folder.uri.fsPath,'WORKFLOW.md');
    if(!target) throw Error('WORKFLOW.md is unavailable or not contained in this Project');
    ensureSelected(folder);
    try {await vscode.commands.executeCommand('markdown.showPreview',vscode.Uri.file(target));}
    catch {
      ensureSelected(folder);
      await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
    }
  }
  async function copyExec() {
    await vscode.env.clipboard.writeText('/exec');
    await vscode.window.showInformationMessage('Copied "/exec". Open + New Chat on Luna (gpt-6-luna) before pasting to keep 97% prompt-cache efficiency.');
  }
  async function shipPreflight(folder) {
    const root=folder.uri.fsPath;
    const sourceRepo=isSource(root);
    const relative=sourceRepo?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py';
    const args=sourceRepo?['preflight']:['preflight','--json'];
    const result=await python(root,relative,args,60000);
    if(!result.ok) throw Error('Read-only preflight unavailable');
    try {JSON.parse(result.value);}catch {throw Error('Read-only preflight returned invalid JSON');}
    ensureSelected(folder);
    channel.appendLine('Read-only preflight:');
    channel.appendLine(result.value);
    channel.show(true);
    const choice=await vscode.window.showInformationMessage(
      'Project Forge: Read-only preflight complete; no files were pushed and no PR was created.',
      'Copy forge ship command'
    );
    if(choice==='Copy forge ship command') {
      const cliCmd='python3 -B '+relative+' ship ';
      await vscode.env.clipboard.writeText(cliCmd);
    }
  }
  const stableByRoot=new Map();
  const usageHelper=root=>isSource(root)?'packages/core/tools/copilot_usage/usage.py':'tools/project-forge-copilot-usage/usage.py';
  async function repoFor(folder) {
    ensureSelected(folder);
    const root=folder.uri.fsPath;
    await rootGit(root,command);
    const remote=await command('git',['remote','get-url','origin'],root);
    const repo=remote.ok && githubOrigin?.(remote.value);
    if(!repo) throw Error('An exact local github.com origin is required for Project-scoped usage');
    return repo.toLowerCase();
  }
  async function usageCommand(folder,args,timeout=120000) {
    ensureSelected(folder);
    const root=folder.uri.fsPath;
    const result=await python(root,usageHelper(root),args,timeout);
    if(!result.ok) throw Error(result.error==='Another local usage operation is active'?
      'Another local usage operation is active; retry when it finishes':
      result.error==='Unsupported native export'? 'Unsupported native export; check Usage Setup and the reporter README before configuring':
      ['setup-source','setup-reuse'].includes(args[0])||args.includes('--setup-identity')?
      'Saved usage configuration or private export unavailable, changed or refused. Reopen Usage Setup; check same-host private permissions, no links, and location outside Git. Inspect native guidance if needed.':
      'Usage operation unavailable or refused. Use Usage Setup and the reporter README for the focused diagnostic.');
    try {return JSON.parse(result.value);}
    catch {throw Error('Unsupported usage reporter response; update Project Forge or use the existing reporter CLI');}
  }
  async function usageStatus(folder,repo) {
    return usageCommand(folder,['project-status','--repository',repo],15000);
  }
  async function usageReport(folder, initialPeriod, expectedRepo, setupIdentity) {
    const repo=await repoFor(folder);
    if(expectedRepo && repo!==expectedRepo) throw Error('Project identity changed; retry');
    const period=initialPeriod || await vscode.window.showQuickPick(['week','day','month'],{placeHolder:'Usage period (UTC), week is default'});
    if(!period) return;
    if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
    const result=await usageCommand(folder,['report-project','--repository',repo,'--period',period,
      ...(setupIdentity?['--setup-identity',setupIdentity]:[])]);
    ensureSelected(folder);
    if(result.refresh_state==='not-run') {
      await refuse('Usage '+String(result.project_state||'unavailable')+'; use Usage Setup. No refresh was run.');
      return;
    }
    if(!result.report || !Array.isArray(result.report.rows)) throw Error('No supported usage report returned');
    const report=result.report;
    channel.appendLine('Copilot usage — '+folder.name+' · '+report.start+' to '+report.end+' UTC (end exclusive)');
    channel.appendLine(result.stale?'STALE — refresh failed; last successful refresh: '+(report.last_refresh||'none'):
      'Last successful refresh: '+(report.last_refresh||'none'));
    if(result.stale) {
      const diagnostic=typeof result.diagnostic==='string'&&result.diagnostic.length<=180&&!/[\r\n]/.test(result.diagnostic)?result.diagnostic:'Refresh unavailable';
      channel.appendLine(diagnostic+'; inspect Usage Setup. Cached observations are not current.');
    }
    channel.appendLine('Observed requests/tokens only; unknown is not zero. Not personal billing. Cache and reasoning subsets are not additive.');
    channel.appendLine('Selected-file coverage (may include other approved personal Projects): '+JSON.stringify(report.capture_coverage||null));
    if(!report.rows.length) channel.appendLine('No attributable observations in this period.');
    for(const row of report.rows) channel.appendLine(row.day+' '+(row.model||'unknown-model')+' '+row.metric+' '+
      (row.total===null?'unknown':row.total)+' (known '+row.known+'; missing '+row.missing+')');
    channel.show(true);
  }
  const hashPattern=/^[0-9a-f]{64}$/;
  async function diagnosticSelection(folder, epoch) {
    const repo=await repoFor(folder);
    const status=await usageStatus(folder,repo);
    if(status.project_state!=='registered'||status.reporting_enabled!==true)
      throw Error('Enable personal reporting through Usage Setup first');
    const native=JSON.stringify(usageNativeState(vscode,folder));
    if(!JSON.parse(native).manual) throw Error('Private diagnostics unsupported on this host; use Usage Setup guidance');
    if(await vscode.window.showWarningMessage('Read existing consented personal local export metadata for Usage Insights/Watch? No new collection, AI calls, billing inference or sharing. Confirm effective native privacy controls separately.',{modal:true},'Inspect personal usage')!=='Inspect personal usage') return;
    if(epoch!==undefined&&epoch!==watchEpoch) return;
    const pre=await usageCommand(folder,['setup-reuse','--repository',repo],15000);
    if(!hashPattern.test(status.configuration_identity||'')||
       pre.configuration_identity!==status.configuration_identity||!hashPattern.test(pre.setup_identity||'')||
       !Array.isArray(pre.sources)||!pre.sources.length||pre.sources.some(s=>typeof s?.path!=='string'||
         !path.isAbsolute(s.path)||/[\x00-\x1f\x7f]/.test(s.path)||!hashPattern.test(s.identity||'')))
      throw Error('Saved private configuration changed or unavailable; use Usage Setup');
    if(await vscode.window.showWarningMessage('Confirm these exact saved sources are personal, local and consented. No source or settings will be changed.',
      {modal:true,detail:pre.sources.map(s=>s.path).join('\n')},'Use these private sources')!=='Use these private sources') return;
    if(epoch!==undefined&&epoch!==watchEpoch) return;
    if(await repoFor(folder)!==repo||JSON.stringify(await usageStatus(folder,repo))!==JSON.stringify(status)||
       JSON.stringify(usageNativeState(vscode,folder))!==native)
      throw Error('Project, host or reporting configuration changed; retry');
    return {folder,repo,identity:pre.setup_identity,configuration:status.configuration_identity,native};
  }
  async function diagnosticCurrent(selection, epoch) {
    const cancelled=()=>disposed||(epoch!==undefined&&epoch!==watchEpoch);
    if(cancelled()) return false;
    const repo=await repoFor(selection.folder);
    if(cancelled()) return false;
    if(repo!==selection.repo) throw Error('Project identity changed; reopen Usage Insights/Watch');
    // The subprocess releases the existing local operation lock before its
    // result reaches the Console. Recheck read-only consent/configuration
    // immediately before use, including cached Insights after a picker.
    const status=await usageStatus(selection.folder,selection.repo);
    if(cancelled()) return false;
    ensureSelected(selection.folder);
    if(status.project_state!=='registered'||status.reporting_enabled!==true||
       status.configuration_identity!==selection.configuration||
       JSON.stringify(usageNativeState(vscode,selection.folder))!==selection.native)
      throw Error('Reporting disabled or approved configuration/host changed; reopen Usage Insights/Watch');
    return true;
  }
  async function diagnosticRead(selection, args, epoch) {
    if(!await diagnosticCurrent(selection,epoch)||disposed||(epoch!==undefined&&epoch!==watchEpoch)) return;
    const result=await usageCommand(selection.folder,[args[0],'--repository',selection.repo,
      '--setup-identity',selection.identity,...args.slice(1)],30000);
    if(!await diagnosticCurrent(selection,epoch)||disposed||(epoch!==undefined&&epoch!==watchEpoch)) return;
    if(result.stored!==false||!['observed','unchanged','changing'].includes(result.state))
      throw Error('Invalid private diagnostic response');
    if(result.state==='observed'&&(!result.diagnostics||!Array.isArray(result.diagnostics.findings)||
       !Array.isArray(result.diagnostics.sessions)||!Number.isSafeInteger(result.diagnostics.uncertain_diagnostic_linkage)||
       result.diagnostics.uncertain_diagnostic_linkage<0||!result.coverage||!hashPattern.test(result.fingerprint||'')))
      throw Error('Invalid private diagnostic snapshot');
    return result;
  }
  function diagnosticOutput(result, heading) {
    const d=result.diagnostics;
    channel.appendLine(heading+' — observed source snapshot '+result.checked_at+' UTC; native activity not verified.');
    channel.appendLine('Observed chat requests: '+d.observed_chat_count+'; unknown session: '+d.unknown_session_chats+
      '; observed input+output subtotal: '+(d.observed_token_subtotal??'unknown')+' (not complete usage or charges).');
    for(const [key,m] of Object.entries(d.metrics)) channel.appendLine(key+': '+(m.total??'unknown')+
      ' (known '+m.known+', missing '+m.missing+')');
    channel.appendLine('Selected-file coverage, across configured Projects: '+JSON.stringify(result.coverage));
    channel.appendLine('Tool evidence: '+d.tool_coverage+'; observed agent invocations '+d.observed_agents+
      '; ambiguous tool metadata '+d.ambiguous_tool_metadata+'. Missing evidence is not zero activity.');
    for(const t of d.tools) channel.appendLine(t.tool+': '+t.count+' observed calls; '+t.failures+
      ' explicit failures; '+t.unknown_outcome+' unknown outcomes; '+t.duration_ms+' ms summed duration (not cost).');
    for(const f of d.findings) {
      const evidence=Object.fromEntries(Object.entries(f).filter(([k])=>!['kind','evidence','action'].includes(k)));
      channel.appendLine(f.evidence.toUpperCase()+' '+f.kind+' '+JSON.stringify(evidence)+' — '+f.action);
    }
    channel.appendLine('Source-backed observed chats only; timestamp order may be ambiguous ('+d.ambiguous_order+
      ' overlaps). '+d.uncertain_diagnostic_linkage+' chats have unverified diagnostic linkage; retained as observed chats, not eligible for Watch warnings. '+d.timeline_omitted+' earlier rows omitted. No aggregate fallback added to these chat totals.');
    for(const row of d.timeline) channel.appendLine(row.start+' — '+row.end+' '+row.project+' '+(row.model||'unknown model')+
      ' '+JSON.stringify(row.metrics));
    if(result.retained) {
      const r=result.retained;
      channel.appendLine('Separate retained canonical report '+r.start+' to '+r.end+
        '; last refresh '+(r.last_refresh||'none')+'; may be stale; '+r.session_coverage+
        '; '+r.rows_omitted+' rows omitted. Never add to source chat subtotal.');
      for(const row of r.rows) channel.appendLine(row.day+' '+row.project+' '+(row.model||'unknown model')+
        ' '+row.metric+' '+(row.total??'unknown')+' (known '+row.known+', missing '+row.missing+')');
    }
    channel.appendLine('Native diagnostics (may contain private content; inspect locally only): https://code.visualstudio.com/docs/agents/guides/monitoring-agents ; https://code.visualstudio.com/docs/agents/agent-troubleshooting/cache-explorer');
    channel.show(true);
  }
  let insightsActive=false;
  async function usageInsights(folder) {
    if(watch||watchStarting||watchReading||insightsActive) throw Error('Stop Usage Watch or finish the current Insights operation first');
    insightsActive=true;
    try {
    const selection=await diagnosticSelection(folder);
    if(!selection) return;
    const scope=await vscode.window.showQuickPick(['Project Usage','My Usage'],{placeHolder:'Select already approved personal reporting scope'});
    if(!scope) return;
    const period=await vscode.window.showQuickPick(['week','day','month'],{placeHolder:'Usage period (UTC)'});
    if(!period) return;
    const args=['insights','--period',period,...(scope==='My Usage'?['--mine']:[])];
    let result=await diagnosticRead(selection,args);
    if(result?.state!=='observed') return notify('Source changing or unavailable; retry Insights after ordinary activity.');
    const options=[{label:'All observed sessions',session:null},...result.diagnostics.sessions.map((s,i)=>({
      label:'Session '+(i+1)+' · '+s.project+' · '+s.day+' · '+(s.model||'unknown model'),session:s.session_key,project:s.project}))];
    const choice=await vscode.window.showQuickPick(options,{placeHolder:'Select source-backed session or period'});
    if(!choice) return;
    if(choice.session) result=await diagnosticRead(selection,[...args,'--session',choice.session,'--session-project',choice.project]);
    else if(!await diagnosticCurrent(selection)||disposed) return;
    if(result?.state==='observed'&&!disposed) diagnosticOutput(result,'Usage Insights');
    else await notify('Source changing or unavailable; retry Insights.');
    } finally {insightsActive=false;}
  }
  function watchIndicator(message, tooltip) {
    if(!watchStatus&&vscode.window.createStatusBarItem) {
      watchStatus=vscode.window.createStatusBarItem(vscode.StatusBarAlignment?.Left,10);
      watchStatus.command=prefix+'usageWatchStop';
    }
    if(watchStatus) {watchStatus.text=message;watchStatus.tooltip=tooltip;watchStatus.show();}
  }
  function nextWatch(state) {
    if(watch!==state||disposed) return;
    state.timer=schedule(()=>tickWatch(state),30000);
  }
  async function tickWatch(state) {
    if(watch!==state||disposed||watchReading) return;
    state.timer=undefined;
    watchReading=true;
    try {
      const old=state.snapshot;
      const d=old.diagnostics;
      const result=await diagnosticRead(state.selection,['watch-scan','--session',state.session,
        '--previous',old.fingerprint,...(d.latest_completion?['--through',d.latest_completion]:[])],state.epoch);
      if(watch!==state||!result) return;
      if(result.state==='changing') {
        state.stale=true;
        watchIndicator('$(warning) Usage Watch stale','Source changing; last snapshot not current. Click to stop.');
        return;
      }
      if(result.state==='unchanged') {
        if(!state.stale) watchIndicator('$(eye) '+(d.observed_token_subtotal??'unknown')+' observed tokens',
          'Source unchanged at '+result.checked_at+'; native exporter activity unverified. Click to stop.');
        return;
      }
      if(!Array.isArray(result.source_sizes)||result.source_sizes.length!==old.source_sizes.length||
         result.source_sizes.some((size,i)=>size<old.source_sizes[i])) {
        stopWatch('Source truncated or rotated; verify selection and explicitly restart');return;
      }
      const b=result.diagnostics;
      if(!b.observed_chat_count) {stopWatch('Selected session no longer observed; choose explicitly again');return;}
      const decision=watchDecision(old,result,state.limit,state.warned,Date.now(),state.lastAdvice);
      // Do not warn on a discontinuous or previously stale baseline. Rebase
      // observed state explicitly; no accumulated additions across scans.
      if(!state.stale&&decision.crossed) {
        state.warned=true;
        void vscode.window.showWarningMessage('Project Forge Usage Watch: observed input + output subtotal crossed your advisory limit. Review context at a safe task boundary; Copilot is not interrupted.');
      }
      if(!state.stale&&decision.pattern) {
        state.lastAdvice=Date.now();
        void vscode.window.showInformationMessage('Project Forge Usage Watch: '+decision.pattern.action);
      }
      if(d.latest_completion && b.prior_identity!==d.observation_identity)
        channel.appendLine('Usage Watch — earlier observations changed or arrived late; rebased observed subtotal, no crossing inferred.');
      state.snapshot=result;
      state.stale=false;
      watchIndicator('$(eye) '+(b.observed_token_subtotal??'unknown')+' observed tokens',
        'Observed requests '+b.observed_chat_count+'; input/output subtotal only; checked '+result.checked_at+
        '; partial coverage possible; uncertain diagnostic linkage '+b.uncertain_diagnostic_linkage+
        '; click to stop.');
      channel.appendLine('Usage Watch — '+result.checked_at+' · '+b.observed_chat_count+' observed requests · '+
        (b.observed_token_subtotal??'unknown')+' observed input+output tokens; selected-file coverage '+JSON.stringify(result.coverage));
    } catch {
      if(watch===state) {
        stopWatch('Source, trust, configuration or diagnostic check unavailable; use Usage Insights/Setup');
        void notify('Usage Watch stopped; last snapshot stale. Check Usage Setup or use manual Insights.');
      }
    } finally {
      watchReading=false;
      if(watch===state) nextWatch(state);
    }
  }
  async function startWatch(folder) {
    if(watch||watchStarting||watchReading||insightsActive) throw Error('Stop the existing Watch or wait for the bounded diagnostic operation to finish');
    watchStarting=true;
    const epoch=++watchEpoch;
    try {
      const selection=await diagnosticSelection(folder,epoch);
      if(!selection||epoch!==watchEpoch||disposed) return;
      const initial=await diagnosticRead(selection,['insights','--period','month'],epoch);
      if(epoch!==watchEpoch||!initial) return;
      if(initial.state!=='observed'||!initial.diagnostics.sessions.length) {
        await notify('No eligible observed session yet. Use ordinary Copilot activity, then explicitly start Watch again.');return;
      }
      const choices=initial.diagnostics.sessions.map((s,i)=>({label:'Session '+(i+1)+' · '+s.day+' · '+(s.model||'unknown model'),session:s.session_key}));
      const chosen=await vscode.window.showQuickPick(choices,{placeHolder:'Choose one observed Project session to monitor'});
      if(!chosen||epoch!==watchEpoch) return;
      const raw=await vscode.window.showInputBox({prompt:'Advisory observed input+output token limit (0 = no limit)',value:'0',
        validateInput:v=>/^\d{1,15}$/.test(v)&&Number.isSafeInteger(Number(v))?undefined:'Enter a nonnegative whole token limit'});
      if(raw===undefined||epoch!==watchEpoch||!/^\d{1,15}$/.test(raw)||!Number.isSafeInteger(Number(raw))) return;
      const baseline=await diagnosticRead(selection,['watch-scan','--session',chosen.session],epoch);
      if(epoch!==watchEpoch||disposed||!baseline) return;
      if(baseline.state!=='observed'||!baseline.diagnostics.observed_chat_count) {
        await notify('Selected session unavailable; explicitly start again.');return;
      }
      const limit=Number(raw), subtotal=baseline.diagnostics.observed_token_subtotal;
      watch={selection,session:chosen.session,epoch,limit,snapshot:baseline,
        warned:limit>0&&subtotal!==null&&subtotal>=limit,lastAdvice:Date.now(),stale:false};
      watchIndicator('$(eye) '+(subtotal??'unknown')+' observed tokens','Usage Watch · partial evidence; click to stop.');
      diagnosticOutput(baseline,'Usage Watch baseline');
      if(watch.warned) await notify('Observed subtotal is already at/above your advisory limit; no retrospective crossing warning.');
      if(watch&&watch.epoch===epoch) nextWatch(watch);
    } finally {watchStarting=false;}
  }
  function aliasInput(prompt,value) {
    return vscode.window.showInputBox({prompt,value,ignoreFocusOut:true,
      validateInput:v=>/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(v)?undefined:'Use a non-secret alias (letters, digits, dot, underscore, hyphen)'});
  }
  async function usageDocs(folder) {
    const target=safeFile(folder.uri.fsPath,path.join(path.dirname(usageHelper(folder.uri.fsPath)),'README.md'));
    if(!target) throw Error('Reporter README unavailable');
    await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
  }
  async function sourceCheck(folder, trace) {
    const result=await usageCommand(folder,['setup-source','--trace',trace],15000);
    if(!['present','empty','waiting-for-file'].includes(result.state) || result.path!==trace ||
       (result.state!=='waiting-for-file' && !/^[0-9a-f]{64}$/.test(result.identity||'')))
      throw Error('Private export identity unavailable; check Usage Setup guidance');
    return result;
  }
  async function usageSetup(folder) {
    const repo=await repoFor(folder);
    const status=await usageStatus(folder,repo);
    const choices=[];
    if(status.project_state==='registered') {
      choices.push({label:'Usage Report',id:'report'},
        {label:'Disable Usage Reporting (all configured Projects)',id:'disable'});
    } else {
      choices.push({label:status.host_configured?(status.reporting_enabled?
        'Enable Usage Reporting — reuse personal configuration':'Enable Usage Reporting — resume explicitly'):
        'Enable Usage Reporting (local only)',id:'enable'});
      if(!status.host_configured) choices.push({label:'Advanced: import an existing private export',id:'manual'});
      choices.push({label:'Later',id:'later'},{label:'Skip',id:'skip'});
    }
    choices.push({label:'Native settings and disablement guidance',id:'docs'});
    const selected=await vscode.window.showQuickPick(choices,
      {placeHolder:'Optional personal usage · '+String(status.project_state||'unknown')+' · exporter not verified'});
    if(!selected) return;
    if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
    if(selected.id==='report') return usageReport(folder);
    if(selected.id==='docs') return usageDocs(folder);
    if(selected.id==='skip'||selected.id==='later') {
      await usageCommand(folder,[selected.id==='later'?'defer-project':'skip-project','--repository',repo],15000);
      await notify('Optional usage '+(selected.id==='later'?'deferred':'skipped')+'; no exporter or reporting database enabled.');
      return;
    }
    if(selected.id==='disable') {
      if(await vscode.window.showWarningMessage('Disable local reporter refresh for all configured personal Projects? Raw files and history are retained. Native collection must also be disabled separately.',{modal:true},'Disable reporting')!=='Disable reporting') return;
      if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
      stopWatch('Reporting disabled by Developer');
      await usageCommand(folder,['disable'],15000);
      const after=await usageStatus(folder,repo);
      if(after.reporting_enabled!==false) throw Error('Reporter disablement not verified');
      const next=await vscode.window.showInformationMessage('Reporter disabled; native collection is NOT verified stopped. Disable the native exporter, remove its file destination and enabling overrides, restart the relevant host after saving work, and verify the file stops growing.','Open native guidance');
      if(next==='Open native guidance') await usageDocs(folder);
      return;
    }
    if(!['enable','manual'].includes(selected.id)) return;
    const consent='Personal, local only: raw metadata may include other personal Projects and a provider pseudonymous identifier. Never use for employer/shared-device activity. Keep prompt/response/tool content and named identity capture OFF, no network exporter, sharing or billing import. If reusing an exporter, confirm its actual personal host, private destination and effective settings (including inherited environment or managed overrides); if not verified, use native guidance instead. Forge will not change editor settings. Continue only within these boundaries.';
    if(await vscode.window.showWarningMessage(consent,{modal:true},'Enable personal reporting')!=='Enable personal reporting') return;
    if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
    if(JSON.stringify(await usageStatus(folder,repo))!==JSON.stringify(status))
      throw Error('Usage configuration changed; reopen Usage Setup');
    async function chooseAlias() {
      const alias=status.project_alias || await aliasInput('Private non-secret Project alias',repo.split('/').pop().slice(0,64));
      return alias;
    }
    if(status.host_configured) {
      const native=usageNativeState(vscode,folder);
      if(!native.manual) {
        await notify('Saved export custody cannot be verified on this editor host. No configuration changed; inspect native guidance.');
        return usageDocs(folder);
      }
      const preflight=await usageCommand(folder,['setup-reuse','--repository',repo],15000);
      const fingerprint=/^[0-9a-f]{64}$/;
      if(!fingerprint.test(status.configuration_identity||'') ||
         preflight.configuration_identity!==status.configuration_identity ||
         !fingerprint.test(preflight.setup_identity||'') ||
         !Array.isArray(preflight.sources)||!preflight.sources.length ||
         preflight.sources.some(s=>typeof s?.path!=='string'||!path.isAbsolute(s.path)||
           /[\x00-\x1f\x7f]/.test(s.path)||!fingerprint.test(s.identity||'')))
        throw Error('Saved usage configuration or private export changed; reopen Usage Setup');
      // Only this local consent dialog displays the saved paths. No paths or
      // fingerprints in general output. Offline imports are legitimate even
      // when there is no currently configured exporter.
      const confirm='Confirm these exact saved private sources on this editor host are personal and consented (including any offline imports). For live exports verify effective content/identity off and no network/managed/inherited override. No settings or saved paths will be replaced.';
      if(await vscode.window.showWarningMessage(confirm,{modal:true,detail:preflight.sources.map(s=>s.path).join('\n')},
          'Reuse these private sources')!=='Reuse these private sources') return;
      const alias=await chooseAlias();
      if(!alias) return;
      if(await repoFor(folder)!==repo || JSON.stringify(await usageStatus(folder,repo))!==JSON.stringify(status) ||
         JSON.stringify(usageNativeState(vscode,folder))!==JSON.stringify(native))
        throw Error('Project, editor host or usage configuration changed; retry');
      const result=await usageCommand(folder,['register-project','--repository',repo,'--alias',alias,
        ...(status.reporting_enabled?[]:['--resume']),'--setup-identity',preflight.setup_identity]);
      if(result.project_state!=='registered'||result.project_alias!==alias||result.reporting_enabled!==true||
         !fingerprint.test(result.setup_identity||'')) throw Error('Project registration not verified');
      await notify('Project registered using the existing personal configuration. Native exporter activity remains unverified.');
      if(JSON.stringify(usageNativeState(vscode,folder))!==JSON.stringify(native))
        throw Error('Editor host or native settings changed; reopen Usage Setup before reporting');
      return usageReport(folder,'week',repo,result.setup_identity);
    }
    const native=usageNativeState(vscode,folder);
    const checkNative=async()=>{
      if(await repoFor(folder)!==repo || JSON.stringify(usageNativeState(vscode,folder))!==JSON.stringify(native))
        throw Error('Project, editor host or native settings changed; reopen Usage Setup');
    };
    if(selected.id==='enable' && native.state==='unconfigured') {
      await checkNative();
      const prepared=await usageCommand(folder,['setup-source','--prepare','--host-key',native.hostKey],15000);
      if(!['empty','present'].includes(prepared.state) || typeof prepared.path!=='string' ||
         !path.posix.isAbsolute(prepared.path) || !/^[0-9a-f]{64}$/.test(prepared.identity||''))
        throw Error('Private export preparation not verified');
      await checkNative();
      const guidance=await vscode.window.showInformationMessage(
        'Private destination prepared; no collection enabled. Apply the copied keys only in the verified Remote-WSL Machine settings, preserving other settings. Confirm content and named identity capture off and no inherited/managed network or identity override. If unsure, do not enable. Save work and fully restart VS Code if needed; return to Usage Setup after ordinary usage.',
        'Copy native settings','Open native guidance');
      if(guidance==='Copy native settings') {
        await checkNative();
        const settings={'chat.agentHost.otel.enabled':true,'chat.agentHost.otel.exporterType':'file',
          'chat.agentHost.otel.outfile':prepared.path,'chat.agentHost.otel.captureContent':false};
        if(native.identitySetting) settings['chat.agentHost.otel.captureIdentity']=false;
        try {await vscode.env.clipboard.writeText(JSON.stringify(settings,null,2));}
        catch {throw Error('Unable to copy native settings; use native guidance');}
        await notify('Settings copied, not applied. Merge these keys in Preferences: Open Remote Settings (JSON), not Workspace settings. Verify effective privacy/host controls separately before enabling, then save and restart if required. Reopen Usage Setup after ordinary usage.');
      } else if(guidance==='Open native guidance') await usageDocs(folder);
      return;
    }
    let traces;
    if(selected.id==='manual') {
      if(!native.manual) {
        await notify('This editor host cannot verify a private local file automatically. Use the native guidance and explicit reporter CLI.');
        return usageDocs(folder);
      }
      const files=await vscode.window.showOpenDialog({canSelectMany:true,canSelectFiles:true,canSelectFolders:false,
        openLabel:'Select existing personal private export(s) — advanced'});
      if(!files?.length) return;
      if(files.some(file=>file.scheme!==folder.uri.scheme ||
          (file.scheme==='vscode-remote' && file.authority!==folder.uri.authority) ||
          !path.isAbsolute(file.fsPath))) throw Error('Select files on the same verified editor host');
      traces=[...new Set(files.map(file=>file.fsPath))];
    } else if(native.state==='configured') traces=[native.path];
    else {
      await notify(native.state==='conflict'?'Native exporter settings conflict or are not safe for automatic discovery. No configuration was replaced. Inspect native settings and overrides.':
        'Automatic discovery is not verified for this editor host/version. Use native guidance or advanced manual import on a supported private host.');
      return usageDocs(folder);
    }
    await checkNative();
    const sources=[];
    for(const trace of traces) sources.push(await sourceCheck(folder,trace));
    if(sources.some(s=>s.state!=='present')) {
      await notify('Waiting for ordinary Copilot activity in the selected private export. No reporting store configured; no extra AI request needed. Return to Usage Setup when the file contains data.');
      return;
    }
    const alias=await chooseAlias();
    if(!alias) return;
    const developer=await aliasInput('Private non-secret Developer alias','developer');
    if(!developer) return;
    const selection=['--project',alias+'='+repo,...traces.flatMap(trace=>['--trace',trace])];
    await checkNative();
    const probe=await usageCommand(folder,['probe',...selection]);
    if(probe.stored!==false || !probe.coverage || !Number.isSafeInteger(probe.normalized_observations) ||
       probe.normalized_observations<0) throw Error('Non-storing compatibility probe not established');
    await checkNative();
    for(let i=0;i<traces.length;i++) {
      const current=await sourceCheck(folder,traces[i]);
      if(current.state!=='present'||current.identity!==sources[i].identity)
        throw Error('Private export identity changed; reopen Usage Setup');
    }
    if(JSON.stringify(await usageStatus(folder,repo))!==JSON.stringify(status))
      throw Error('Usage configuration changed; reopen Usage Setup');
    await checkNative();
    await usageCommand(folder,['configure','--initial-only','--developer',developer,...selection]);
    const registered=await usageStatus(folder,repo);
    if(registered.project_state!=='registered'||registered.project_alias!==alias||registered.reporting_enabled!==true)
      throw Error('Reporting configuration not verified; reopen Usage Setup');
    await notify('Local reporting configured. Probe observed '+probe.normalized_observations+
      ' normalized observations (including aggregates or AIU records where present); not a request count. Zero or partial observations are not complete capture or billing. Native activity remains separately unverified.');
    return usageReport(folder,'week',repo);
  }
  async function offerUsage(folder,report) {
    if(!safeFile(folder.uri.fsPath,usageHelper(folder.uri.fsPath))) return;
    try {
      if(readinessAvailable(folder.uri.fsPath)&&report?.actions?.usage?.offer!==true) return;
      const repo=await repoFor(folder), status=await usageStatus(folder,repo);
      if(!['not-configured','not-registered'].includes(status.project_state)) return;
      await usageSetup(folder);
    } catch {await notify('Optional usage setup is unavailable; normal Project setup is unaffected.');}
  }
  async function updateForge(folder) {
    const root=folder.uri.fsPath;
    if(isSource(root)) {
      await notify('Source is the platform implementation workspace; use its existing Git and release workflow, not a consumer package update.');
      return;
    }
    const installed=readObject(root,'PROJECT_FORGE_BASELINE.json');
    if(installedVersion(root)==='Installed package unknown') throw Error('Package-managed Project baseline unavailable; use existing setup/update guidance');
    channel.appendLine('Installed: '+installed.version+' · '+installed.profile);
    stableByRoot.delete(folder.uri.toString());
    const observed=await stableEvidence(root,command,installed);
    ensureSelected(folder);
    stableByRoot.set(folder.uri.toString(),observed.version);
    channel.appendLine('Stable descriptor/receipt and exact registry identity observed: '+observed.version+' at public commit '+observed.commit);
    const dirty=await command('git',['status','--porcelain=v1','--untracked-files=all'],root);
    channel.appendLine('Workspace: '+(!dirty.ok?'unknown':dirty.value?'local changes present — preserve work':'clean visible status'));
    const comparison=compareVersions(observed.version,installed.version);
    channel.appendLine(comparison>0?'Stable update available; exact whole-profile verification/preview is still required.':comparison===0?
      'Installed version matches stable selection; full managed baseline not verified by this check.':'Installed version is newer than stable selection; no automatic downgrade.');
    channel.appendLine('No files updated, no target package executed. Existing /project-forge-update validates the canonical receipt, exact installed baseline, full preview and generated metadata before an approved apply.');
    await localReadiness(folder);
    if(comparison===0) channel.appendLine('Already current: use ordinary Setup to complete pending local readiness without a package change.');
    channel.show(true);
    if(comparison>0 && await vscode.window.showInformationMessage('Stable update available. Use the existing guarded /project-forge-update workflow; no automatic AI invocation.','Copy update skill')==='Copy update skill')
      await vscode.env.clipboard.writeText('/project-forge-update '+observed.version);
  }
  async function configureGroups(reset=false) {
    if(!context.globalState) return;
    const hidden=hiddenGroups(context.globalState.get(GROUP_STATE));
    if(reset) await context.globalState.update(GROUP_STATE,[...DEFAULT_HIDDEN]);
    else {
      const choices=GROUPS.map(g=>({label:g.name,picked:!hidden.includes(g.name)}));
      const selected=await vscode.window.showQuickPick(choices,{canPickMany:true,placeHolder:'Select visible Console groups'});
      if(!Array.isArray(selected)) return;
      await context.globalState.update(GROUP_STATE,GROUPS.map(g=>g.name).filter(name=>!selected.some(c=>c.label===name)));
    }
    refresh();
  }
  async function dispatch(action) {
    if(action==='usageWatchStop') {stopWatch();return;}
    let key;
    try {
      const folder = await chooseFolder(action);
      if (!folder) return;
      ensureSelected(folder);
      const root = folder.uri.fsPath;
      await rootGit(root,command);
      ensureSelected(folder);
      key = folder.uri.toString()+'|'+action;
      if (busy.has(key)) {key=undefined; throw Error('This operation is already running');}
      busy.add(key);
      if (taskActions.has(action)) {
        const task = await chooseTask(folder,action);
        if (!task) return;
        if (action==='setup' && await vscode.window.showWarningMessage('Run '+task.name+' in '+folder.name+'? Use only the declared setup operation and applicable managed Console refresh; optional reporting remains a separate choice.',{modal:true},'Run Setup')!=='Run Setup') return;
        const code = await executeTask(folder,task);
        if (code===0) {
          await notify(task.name+' completed');
          if(action==='setup') {
            const report=await localReadiness(folder,true);
            await configureGlobalRouting(folder);
            await offerUsage(folder,report);
          }
        }
        else await refuse(task.name+(code===undefined?' ended; exit unknown or cancelled':' failed (exit '+code+')')+'; inspect the task terminal.');
      } else if (action==='debug') {
        const configs = launchConfigs(folder);
        if (!configs.length) throw Error('No declared debugger configuration');
        const selected = configs.length===1?configs[0]:(await vscode.window.showQuickPick(configs.map(config=>({label:config.name,config})),{placeHolder:'Select debugger configuration'}))?.config;
        if (!selected) return;
        if (!selected.preLaunchTask) {
          const prep = matchingTasks(await getTasks(),folder,'debug preparation');
          if (prep.length>1) throw Error('Ambiguous debug preparation; use existing debug workflow');
          if (prep.length===1 && await executeTask(folder,prep[0])!==0) throw Error('Debug preparation did not complete successfully');
        }
        ensureSelected(folder);
        if (!launchConfigs(folder).some(c=>JSON.stringify(c)===JSON.stringify(selected))) throw Error('Debugger configuration changed');
        const started = await vscode.debug.startDebugging(folder,selected);
        await notify(started?'Debugger launch accepted; verify actual breakpoint behavior':'Debugger launch not started');
      } else if (action==='docs' || action==='learning') {
        await openDocs(folder,action==='learning');
      } else if(action==='usageReport') {
        await usageReport(folder);
      } else if(action==='usageSetup') {
        await usageSetup(folder);
      } else if(action==='usageInsights') {
        await usageInsights(folder);
      } else if(action==='usageWatchStart') {
        await startWatch(folder);
      } else if(action==='update') {
        await updateForge(folder);
      } else if(action==='doctor') {
        await doctor(folder);
      } else if (action==='pullLatest') {
        const result = await pullLatest(root,command,async before =>
          await vscode.window.showWarningMessage('Refresh and fast-forward '+before.branch+' from its configured upstream in '+folder.name+'? [GIT WRITE]',{modal:true},'Pull Latest')==='Pull Latest',()=>allowed(folder));
        await notify(result);
      } else if (action==='gitStatus') {
        channel.appendLine(requireValue(await command('git',['status','--short','--branch'],root),'Git status unavailable'));
        channel.show(true);
      } else if (action==='ciStatus') {
        await ciStatus(root);
      } else if (action==='shipPr') {
        await shipPreflight(folder);
      } else if (action==='backlog') {
        const source = await workspaceSource(root);
        if (source.error) throw Error('Workspace work-item authority unavailable');
        if (isSource(root) || source.source==='github-issues' || source.source==='hybrid') {
          const identity = await checkoutEvidence(root,command);
          ensureSelected(folder);
          if (identity.error) throw Error('Verified GitHub origin required');
          const issuesUrl='https://github.com/'+identity.repo+'/issues';
          if(source.source==='hybrid') {
            const selected=await vscode.window.showQuickPick([
              {label:'Project Forge Work Items',target:'workItems'},
              {label:'GitHub Issues',description:issuesUrl,target:'github'},
            ],{placeHolder:'Open local and linked work-item evidence'});
            if(selected?.target==='workItems') await vscode.commands.executeCommand('projectForge.workItems.focus');
            else if(selected?.target==='github') await vscode.env.openExternal(vscode.Uri.parse(issuesUrl));
          } else await vscode.env.openExternal(vscode.Uri.parse(issuesUrl));
        } else if (source.source==='local-docs') {
          await vscode.commands.executeCommand('projectForge.workItems.focus');
        } else throw Error('Use the configured work-item tracker directly; this console does not change authority');
      }
    } catch(error) {
      // Known messages above contain no raw CLI stderr or repository content.
      await refuse(error instanceof Error && !error.code?error.message:'Operation unavailable; inspect the existing task or Git status');
    } finally {if(key) busy.delete(key);refresh();}
  }
  const tree = {
    onDidChangeTreeData:emitter.event,
    async getChildren(node) {
      if (vscode.workspace.isTrusted!==true || !folders().length) return [];
      const roots=folders(), single=roots.length===1?roots[0]:null;
      let testingTasks=[];
      if (!node || node.group==='Testing') {
        try {testingTasks=await getTasks();} catch {}
      }
      const hasTesting=id=>roots.some(f=>matchingTasks(testingTasks,f,id).length>0);
      if (!node) {
        const hidden=hiddenGroups(context.globalState?.get(GROUP_STATE));
        const shortcuts=[];
        if(roots.some(folder=>safeFile(folder.uri.fsPath,'WORKFLOW.md')))
          shortcuts.push({action:['workflowCheatSheet','Workflow Cheat Sheet','book'],available:true});
        for(const folder of roots) if(safeFile(folder.uri.fsPath,'.project-forge/spec.md'))
          shortcuts.push({group:'Spec Ready (.project-forge/spec.md)',description:roots.length>1?folder.name:undefined,specRoot:folder.uri.fsPath});
        return [...shortcuts,...GROUPS.filter(g=>!hidden.includes(g.name) && (g.name!=='Testing' || g.actions.some(hasTesting))).map(g=>({group:g.name,
          description:g.name==='Project Forge'&&single?installedVersion(single.uri.fsPath)+(stableByRoot.has(single.uri.toString())?' · stable observed '+stableByRoot.get(single.uri.toString()):''):undefined}))];
      }
      if(node.specRoot) return [
        {action:['openSpec','Open Spec','file'],available:true,arguments:[node.specRoot]},
        {action:['copyExec','Copy "/exec" (+ New Chat -> Luna)','clippy'],available:true},
      ];
      const group=GROUPS.find(g=>g.name===node.group);
      if(!group) return [];
      if(group.name==='Testing') return group.actions.filter(hasTesting).map(id=>({
        action:ACTIONS.find(a=>a[0]===id), available:true,
      }));
      let tasks=[],configs=[];
      if(single) {try {tasks=await getTasks();configs=launchConfigs(single);} catch {}}
      function available(id) {
        if(id==='shipPr') return roots.some(folder=>Boolean(safeFile(folder.uri.fsPath,
          isSource(folder.uri.fsPath)?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py')));
        if(!single) return true;
        const root=single.uri.fsPath;
        if(id==='usageWatchStop') return Boolean(watch||watchStarting);
        if(['usageReport','usageSetup','usageInsights','usageWatchStart'].includes(id)) return Boolean(safeFile(root,usageHelper(root)));
        if(id==='docs'||id==='learning') return documentationChoices(root,id==='learning').length>0;
        if(id==='update') return isSource(root)||installedVersion(root)!=='Installed package unknown';
        if(id==='debug') return configs.length>0;
        if(taskActions.has(id)) return matchingTasks(tasks,single,id).length>0;
        return true;
      }
      return group.actions.map(id=>ACTIONS.find(a=>a[0]===id)).filter(Boolean).map(a=>({
        action:a, available:available(a[0]),
      }));
    },
    getTreeItem(node) {
      if (node.group) {
        const item=new vscode.TreeItem(node.group,node.specRoot||node.group==='Development'?vscode.TreeItemCollapsibleState.Expanded:vscode.TreeItemCollapsibleState.Collapsed);
        item.id='projectForge.console.group.'+node.group;
        if(node.description) item.description=node.description;
        return item;
      }
      const [id,label,icon]=node.action;
      const item=new vscode.TreeItem(label,vscode.TreeItemCollapsibleState.None);
      item.iconPath=new vscode.ThemeIcon(icon);
      if(node.available) item.command={command:prefix+id,title:label,...(node.arguments?{arguments:node.arguments}:{})};
      else {item.description='Unavailable';item.tooltip='No applicable declared task, helper or documentation is available in this Project.';}
      if(id==='shipPr') item.tooltip='Runs read-only preflight only; it does not push changes or create a PR.';
      return item;
    }
  };
  context.subscriptions.push(channel,emitter,vscode.window.registerTreeDataProvider('projectForge.console',tree),
    vscode.workspace.onDidChangeWorkspaceFolders(()=>{
      if(watch&&!allowed(watch.selection.folder)) stopWatch('Workspace changed');
      if(watchStarting) stopWatch('Workspace changed during setup');
      updateSpecWatchers();
      refresh();
    }),vscode.workspace.onDidChangeConfiguration(()=>{
      if(watch&&(!allowed(watch.selection.folder)||JSON.stringify(usageNativeState(vscode,watch.selection.folder))!==watch.selection.native))
        stopWatch('Trust or native settings changed');
      refresh();
    }),
    vscode.commands.registerCommand(prefix+'refresh',refresh),
    vscode.commands.registerCommand(prefix+'configureGroups',()=>configureGroups()),
    vscode.commands.registerCommand(prefix+'restoreGroups',()=>configureGroups(true)),
    vscode.commands.registerCommand(prefix+'workflowCheatSheet',async rootPath=>{
      try {await openWorkflow(rootPath);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Workflow guide unavailable');}
    }),
    vscode.commands.registerCommand(prefix+'openSpec',async rootPath=>{
      try {await openSpec(rootPath);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Workspace spec unavailable');}
    }),
    vscode.commands.registerCommand(prefix+'copyExec',async ()=>{
      try {await copyExec();}
      catch {await refuse('Clipboard unavailable; no AI was invoked.');}
    }),
    vscode.commands.registerCommand(prefix+'open',async () => {
      if (vscode.workspace.isTrusted !== true || !folders().length) {
        await refuse('Open a trusted Project Forge workspace');
        return;
      }
      try { await vscode.commands.executeCommand('projectForge.console.focus'); }
      catch { await refuse('Developer Commands view unavailable; inspect extension activation'); }
    }));
  for (const [id] of ACTIONS) context.subscriptions.push(vscode.commands.registerCommand(prefix+id,()=>dispatch(id)));
}

module.exports={activateConsole,watchDecision,usageNativeState,matchingTasks,pullLatest,runTask,hiddenGroups,documentationChoices,installedVersion,toolCompatibility,stableEvidence,compareVersions,observedConsoleActivation};
