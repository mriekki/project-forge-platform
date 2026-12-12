'use strict';

// A thin native editor surface over trusted, workspace-owned tasks and Git.
// No shell snippets from issue text, automatic model invocation or collector.
const fs = require('fs');
const path = require('path');

// Exact repository-declared task labels; never synthesize or infer a test command.
const TEST_ACTIONS = new Map([["testAll","test all"],["testUnit","test unit"],["testIntegration","test integration"],["testBrowser","test browser"],["testCoverage","test coverage"],["testAccessibility","test accessibility"]]);
const ACTIONS = [
  ['testAll', 'Run All Tests', 'checklist'],
  ['testUnit', 'Run Unit Tests', 'beaker'],
  ['testIntegration', 'Run Integration Tests', 'beaker'],
  ['testBrowser', 'Run Browser Tests', 'globe'],
  ['testCoverage', 'Generate Coverage Report', 'graph'],
  ['testAccessibility', 'Run Accessibility Tests', 'accessibility'],
  ['build', 'Build', 'tools'], ['run', 'Run', 'play'], ['stop', 'Stop', 'debug-stop'],
  ['restart', 'Restart', 'debug-restart'], ['debug', 'Debug', 'debug-alt'],
  ['test', 'Test', 'beaker'], ['status', 'Status', 'pulse'], ['setup', 'Setup', 'gear'],
  ['pullLatest', 'Pull Latest', 'cloud-download'], ['gitStatus', 'Git Status', 'git-branch'],
  ['ciStatus', 'PR / CI Status', 'checklist'], ['backlog', 'Open Backlog', 'list-tree'],
  ['doctor','Environment Check','check-circle'], ['docs','Open Documentation','book-open'],
  ['learning','Learning & Coaching','mortar-board'],
  ['update','Update Project Forge','cloud-download'], ['usageReport','Usage Report','graph'],
  ['usageSetup','Usage Setup','gear'],
];
const prefix = 'projectForge.console.';
const taskActions = new Set(['build', 'run', 'stop', 'restart', 'test', 'status', 'setup', 'debug preparation', ...TEST_ACTIONS.keys()]);
const GROUPS = [
  {name:'Development', actions:['build','run','stop','restart','debug','test']},
  {name:'Testing', actions:[...TEST_ACTIONS.keys()]},
  {name:'Workspace', actions:['status','gitStatus','pullLatest','ciStatus','backlog']},
  {name:'Project Forge', actions:['doctor','setup','update','docs']},
  {name:'Usage', actions:['usageReport','usageSetup']},
  {name:'Learning & Coaching', actions:['learning']},
];
const GROUP_STATE = 'projectForge.console.hiddenGroups';
const DEFAULT_HIDDEN = ['Usage','Learning & Coaching'];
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
  ['Project README','README.md'], ['Product requirements','docs/product/PRODUCT_BRIEF.md'],
  ['Implementation roadmap','docs/product/IMPLEMENTATION_ROADMAP.md'],
  ['Architecture','docs/architecture/OVERVIEW.md'], ['Architecture','docs/architecture/overview.md'],
  ['Local development commands','docs/process/LOCAL_DEVELOPMENT_COMMANDS.md'],
  ['Setup acceptance','docs/process/SETUP_ACCEPTANCE_CHECKLIST.md'],
  ['Workstation maintenance','docs/process/WORKSTATION_MAINTENANCE.md'],
  ['PR workflow','docs/process/PR_WORKFLOW.md'], ['Source development','docs/development/AI_DEVELOPMENT.md'],
  ['Source validation','docs/development/TESTING.md'],
  ['Forge update workflow','.agents/skills/project-forge-update/SKILL.md'],
];
const LEARNING_DOCS = [
  ['Engineering learning workbook','learning/ENGINEERING_LEARNING_WORKBOOK.md'],
  ['Learning map','learning/LEARNING_MAP.md'], ['Learning progress','learning/LEARNING_PROGRESS.md'],
  ['Coaching guide','docs/process/COACHING_GUIDE.md'],
  ['Database workbench','docs/process/DATABASE_LEARNING_WORKBENCH.md'],
  ['System design workbench','docs/process/SYSTEM_DESIGN_LEARNING_WORKBENCH.md'],
];
const LEARNING_SKILLS=['coach','code-walkthrough','learning-review','db-lab','system-lab'];
function documentationChoices(root,learning=false) {
  const candidates=learning ? LEARNING_DOCS : DOCS;
  const choices=[];
  for(const [label,relative] of candidates) {
    const alternatives=[relative];
    if (isSource(root) && !relative.startsWith('.agents/')) {
      if(relative.startsWith('learning/')) alternatives.push('packages/core/core/'+relative);
      if(relative.startsWith('docs/process/')) alternatives.push('packages/core/core/process/'+path.basename(relative));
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
function activateConsole(context, vscode, deps) {
  const {command, checkoutEvidence, workspaceSource, githubOrigin} = deps;
  const channel = vscode.window.createOutputChannel('Project Forge Developer Console');
  const emitter = new vscode.EventEmitter();
  const busy = new Set();
  const folders = () => (vscode.workspace.workspaceFolders || []).filter(f => isProject(f.uri.fsPath));
  const allowed = folder => vscode.workspace.isTrusted === true && folders().some(f => sameFolder(f,folder));
  const notify = msg => vscode.window.showInformationMessage('Project Forge: '+msg);
  const refuse = msg => vscode.window.showWarningMessage('Project Forge: '+msg);
  const refresh = () => emitter.fire();
  const getTasks = () => vscode.tasks.fetchTasks();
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
      'Usage operation unavailable or refused. Use Usage Setup and the reporter README for the focused diagnostic.');
    try {return JSON.parse(result.value);}
    catch {throw Error('Unsupported usage reporter response; update Project Forge or use the existing reporter CLI');}
  }
  async function usageStatus(folder,repo) {
    return usageCommand(folder,['project-status','--repository',repo],15000);
  }
  async function usageReport(folder) {
    const repo=await repoFor(folder);
    const period=await vscode.window.showQuickPick(['week','day','month'],{placeHolder:'Usage period (UTC), week is default'});
    if(!period) return;
    if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
    const result=await usageCommand(folder,['report-project','--repository',repo,'--period',period]);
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
  function aliasInput(prompt,value) {
    return vscode.window.showInputBox({prompt,value,ignoreFocusOut:true,
      validateInput:v=>/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(v)?undefined:'Use a non-secret alias (letters, digits, dot, underscore, hyphen)'});
  }
  async function usageSetup(folder) {
    const repo=await repoFor(folder);
    const status=await usageStatus(folder,repo);
    const choices=[];
    if(status.project_state==='registered') {
      choices.push({label:'Usage Report',id:'report'},{label:'Disable local reporter refresh (all configured Projects)',id:'disable'});
    } else if(status.host_configured) {
      choices.push({label:status.reporting_enabled?'Reuse consented local configuration':'Explicitly resume local reporting',id:'reuse'});
    } else choices.push({label:'Configure from an existing private Agent Host export',id:'configure'});
    choices.push({label:'Read native exporter setup and disablement guidance',id:'docs'});
    if(status.project_state!=='registered') {
      if(readinessAvailable(folder.uri.fsPath)||isSource(folder.uri.fsPath)) choices.push({label:'Later — keep Usage Setup available',id:'later'});
      choices.push({label:'Skip optional usage onboarding',id:'skip'});
    }
    const selected=await vscode.window.showQuickPick(choices,{placeHolder:'Usage: '+String(status.project_state||'unknown')+' · native exporter not inspected'});
    if(!selected) return;
    if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
    if(selected.id==='report') return usageReport(folder);
    if(selected.id==='docs') {
      const target=safeFile(folder.uri.fsPath,path.join(path.dirname(usageHelper(folder.uri.fsPath)),'README.md'));
      if(!target) throw Error('Reporter README unavailable');
      await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
      return;
    }
    if(selected.id==='skip'||selected.id==='later') {
      await usageCommand(folder,[selected.id==='later'?'defer-project':'skip-project','--repository',repo],15000);
      await notify('Optional usage onboarding '+(selected.id==='later'?'deferred':'skipped')+'; no exporter or reporting database enabled.');
      return;
    }
    if(selected.id==='disable') {
      if(await vscode.window.showWarningMessage('Disable local reporter refresh for all configured personal Projects? Native exporter is separate; follow README to disable and verify it.',{modal:true},'Disable reporting')!=='Disable reporting') return;
      await usageCommand(folder,['disable'],15000);
      await notify('Reporter disabled. Native collection is not controlled or verified by this action.');
      return;
    }
    const consent='Use only personal VS Code Agent Host metadata in private local files. Other personal Project metadata may be present. Exclude employer/shared-device activity; keep prompt/tool content and named identity capture off. No network exporter, automatic sharing or billing import. Native settings are not changed by Forge.';
    if(await vscode.window.showWarningMessage(consent,{modal:true},'Continue with personal reporting')!=='Continue with personal reporting') return;
    const alias=status.project_alias || await aliasInput('Choose this Project’s local reporting alias',folder.name.replace(/[^A-Za-z0-9._-]/g,'-').slice(0,64));
    if(!alias) return;
    if(selected.id==='reuse') {
      if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
      const result=await usageCommand(folder,['register-project','--repository',repo,'--alias',alias,...(status.reporting_enabled?[]:['--resume'])]);
      await notify('Project registered; non-storing format probe completed. Observations for selected Project: '+result.project_observations+'. Zero observations do not establish capture compatibility; native collection remains unverified.');
      return;
    }
    const developer=await aliasInput('Choose your private non-secret Developer reporting alias');
    if(!developer) return;
    const files=await vscode.window.showOpenDialog({canSelectMany:true,canSelectFiles:true,canSelectFolders:false,
      openLabel:'Select owner-private local Agent Host export file(s)'});
    if(!files?.length) return;
    const selection=['--project',alias+'='+repo,...files.flatMap(file=>['--trace',file.fsPath])];
    const probe=await usageCommand(folder,['probe',...selection]);
    if(probe.stored!==false || !probe.coverage) throw Error('Non-storing compatibility probe not established');
    if(await vscode.window.showWarningMessage('Probe completed: '+probe.normalized_observations+' attributable observations. No storage was created by probe; current native collection is unverified. Configure local reporting for this selection?',{modal:true},'Configure reporting')!=='Configure reporting') return;
    if(await repoFor(folder)!==repo) throw Error('Project identity changed; retry');
    await usageCommand(folder,['configure','--initial-only','--developer',developer,...selection]);
    await notify('Local reporting configured. Native exporter remains separately controlled and unverified.');
  }
  async function offerUsage(folder,report) {
    if(!safeFile(folder.uri.fsPath,usageHelper(folder.uri.fsPath))) return;
    try {
      if(readinessAvailable(folder.uri.fsPath)&&report?.actions?.usage?.offer!==true) return;
      const repo=await repoFor(folder), status=await usageStatus(folder,repo);
      if(!['not-configured','not-registered'].includes(status.project_state)) return;
      const options=readinessAvailable(folder.uri.fsPath)||isSource(folder.uri.fsPath)?['Usage Setup','Later','Skip']:['Usage Setup','Skip'];
      const choice=await vscode.window.showInformationMessage('Optional: configure personal local Copilot usage reporting? No AI or telemetry is required for setup.',...options);
      if(choice==='Usage Setup') await usageSetup(folder);
      else if(['Later','Skip'].includes(choice) && await repoFor(folder)===repo) await usageCommand(folder,[choice==='Later'?'defer-project':'skip-project','--repository',repo],15000);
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
      } else if (action==='backlog') {
        const source = await workspaceSource(root);
        if (source.error) throw Error('Workspace work-item authority unavailable');
        if (isSource(root) || source.source==='github-issues') {
          const identity = await checkoutEvidence(root,command);
          ensureSelected(folder);
          if (identity.error) throw Error('Verified GitHub origin required');
          await vscode.env.openExternal(vscode.Uri.parse('https://github.com/'+identity.repo+'/issues'));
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
        return GROUPS.filter(g=>!hidden.includes(g.name) && (g.name!=='Testing' || g.actions.some(hasTesting))).map(g=>({group:g.name,
          description:g.name==='Project Forge'&&single?installedVersion(single.uri.fsPath)+(stableByRoot.has(single.uri.toString())?' · stable observed '+stableByRoot.get(single.uri.toString()):''):undefined}));
      }
      const group=GROUPS.find(g=>g.name===node.group);
      if(!group) return [];
      if(group.name==='Testing') return group.actions.filter(hasTesting).map(id=>({
        action:ACTIONS.find(a=>a[0]===id), available:true,
      }));
      let tasks=[],configs=[];
      if(single) {try {tasks=await getTasks();configs=launchConfigs(single);} catch {}}
      function available(id) {
        if(!single) return true;
        const root=single.uri.fsPath;
        if(id==='usageReport'||id==='usageSetup') return Boolean(safeFile(root,usageHelper(root)));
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
        const item=new vscode.TreeItem(node.group,node.group==='Development'?vscode.TreeItemCollapsibleState.Expanded:vscode.TreeItemCollapsibleState.Collapsed);
        item.id='projectForge.console.group.'+node.group;
        if(node.description) item.description=node.description;
        return item;
      }
      const [id,label,icon]=node.action;
      const item=new vscode.TreeItem(label,vscode.TreeItemCollapsibleState.None);
      item.iconPath=new vscode.ThemeIcon(icon);
      if(node.available) item.command={command:prefix+id,title:label};
      else {item.description='Unavailable';item.tooltip='No applicable declared task, helper or documentation is available in this Project.';}
      return item;
    }
  };
  context.subscriptions.push(channel,emitter,vscode.window.registerTreeDataProvider('projectForge.console',tree),
    vscode.workspace.onDidChangeWorkspaceFolders(refresh),vscode.workspace.onDidChangeConfiguration(refresh),
    vscode.commands.registerCommand(prefix+'refresh',refresh),
    vscode.commands.registerCommand(prefix+'configureGroups',()=>configureGroups()),
    vscode.commands.registerCommand(prefix+'restoreGroups',()=>configureGroups(true)),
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

module.exports={activateConsole,matchingTasks,pullLatest,runTask,hiddenGroups,documentationChoices,installedVersion,toolCompatibility,stableEvidence,compareVersions,observedConsoleActivation};
