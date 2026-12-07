'use strict';

// A thin native editor surface over trusted, workspace-owned tasks and Git.
// No shell snippets from issue text, no language-model invocation or telemetry.
const fs = require('fs');
const path = require('path');

const ACTIONS = [
  ['build', 'Build', 'tools'], ['run', 'Run', 'play'], ['stop', 'Stop', 'debug-stop'],
  ['restart', 'Restart', 'debug-restart'], ['debug', 'Debug', 'debug-alt'],
  ['test', 'Test', 'beaker'], ['status', 'Status', 'pulse'], ['setup', 'Setup', 'gear'],
  ['pullLatest', 'Pull Latest', 'cloud-download'], ['gitStatus', 'Git Status', 'git-branch'],
  ['ciStatus', 'PR / CI Status', 'checklist'], ['backlog', 'Open Backlog', 'list-tree'],
];
const prefix = 'projectForge.console.';
const taskActions = new Set(['build', 'run', 'stop', 'restart', 'test', 'status', 'setup', 'debug preparation']);
const gitActions = new Set(['pullLatest', 'gitStatus', 'ciStatus', 'backlog']);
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
  const {command, checkoutEvidence, workspaceSource} = deps;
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
  async function chooseFolder() {
    if (vscode.workspace.isTrusted !== true) throw Error('A trusted Project workspace is required');
    const roots = folders();
    if (!roots.length) throw Error('Open a supported Project Forge workspace');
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
  async function dispatch(action) {
    let key;
    try {
      const folder = await chooseFolder();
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
        if (action==='setup' && await vscode.window.showWarningMessage('Run '+task.name+' in '+folder.name+'? Use only the declared setup operation.',{modal:true},'Run Setup')!=='Run Setup') return;
        const code = await executeTask(folder,task);
        if (code===0) await notify(task.name+' completed');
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
      if (!node) return [{group:'Development'},{group:'Git & GitHub'}];
      if (!node.group) return [];
      const roots=folders(), single=roots.length===1?roots[0]:null;
      let tasks=[],configs=[];
      if (single && node.group==='Development') {
        try {tasks=await getTasks();configs=launchConfigs(single);} catch {}
      }
      return ACTIONS.filter(a=>gitActions.has(a[0])===(node.group==='Git & GitHub')).map(a=>({
        action:a, available:!single||gitActions.has(a[0])||(a[0]==='debug'?configs.length>0:matchingTasks(tasks,single,a[0]).length>0),
      }));
    },
    getTreeItem(node) {
      if (node.group) return new vscode.TreeItem(node.group,vscode.TreeItemCollapsibleState.Expanded);
      const [id,label,icon]=node.action;
      const item=new vscode.TreeItem(label,vscode.TreeItemCollapsibleState.None);
      item.iconPath=new vscode.ThemeIcon(icon);
      if(node.available) item.command={command:prefix+id,title:label};
      else {item.description='Unavailable';item.tooltip='No supported task or debugger configuration is declared for this Project.';}
      return item;
    }
  };
  context.subscriptions.push(channel,emitter,vscode.window.registerTreeDataProvider('projectForge.console',tree),
    vscode.workspace.onDidChangeWorkspaceFolders(refresh),vscode.workspace.onDidChangeConfiguration(refresh),
    vscode.commands.registerCommand(prefix+'refresh',refresh),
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

module.exports={activateConsole,matchingTasks,pullLatest,runTask};
