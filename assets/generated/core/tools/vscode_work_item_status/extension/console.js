'use strict';

// A thin native editor surface over trusted, workspace-owned tasks and Git.
// No shell snippets from issue text, automatic model invocation or collector.
const fs = require('fs');
const os = require('os');
const path = require('path');
const {execFile, execFileSync, spawn} = require('child_process');
const {promisify} = require('util');
const {createHash, randomBytes} = require('crypto');

const execFileAsync = promisify(execFile);
const MAX_OUTPUT = 8 * 1024 * 1024;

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
  ['restart', 'Restart', 'debug-restart'], ['debug', 'Preview / Debug (F5)', 'debug-alt'],
  ['deployLocal', 'Deploy Local', 'cloud-upload'], ['stopLocal', 'Stop Local', 'debug-stop'],
  ['test', 'Test', 'beaker'], ['status', 'Status', 'pulse'], ['setup', 'Setup', 'gear'],
  ['pullLatest', 'Pull Latest', 'cloud-download'], ['gitStatus', 'Git Status', 'git-branch'],
  ['ciStatus', 'PR / CI Status', 'checklist'], ['backlog', 'Open Backlog', 'list-tree'],
  ['deliver', 'Deliver', 'git-pull-request'],
  ['platformRelease', 'Platform Release', 'package'],
  ['copyReview', 'Copy Review Command', 'clippy'],
  ['runImplement', 'Run Implementation…', 'play'],
  ['runReview', 'Run Independent Review (Terra)', 'eye'],
  ['runUnblock', 'Run Unblock…', 'terminal'],
  ['doctor','Environment Check','check-circle'], ['docs','Open Documentation','book-open'],
  ['learning','Learning & Coaching','mortar-board'],
  ['update','Update Project Forge','cloud-download'],
  ['usageFlags','Usage & Cost Flags','warning'],
  ['issueUsage','Issue Usage & Cost','graph'],
  ['toggleUsageStatus','Toggle Copilot Usage Status Bar','graph'],
];
const prefix = 'projectForge.console.';
const taskActions = new Set(['build', 'run', 'stop', 'restart', 'test', 'status', 'setup', 'debug preparation', ...TEST_ACTIONS.keys()]);
const GROUPS = [
  {name:'Development', actions:['debug','test']},
  {name:'Deployment', actions:['deployLocal','stopLocal']},
  {name:'Testing', actions:[...TEST_ACTIONS.keys()]},
  {name:'Workspace', actions:['status','gitStatus','pullLatest','ciStatus','backlog','deliver']},
  {name:'Project Forge', actions:['doctor','setup','update','platformRelease','docs']},
  {name:'Usage', actions:['usageFlags','issueUsage','toggleUsageStatus']},
  {name:'Learning & Coaching', actions:['learning']},
];
const GROUP_STATE = 'projectForge.console.hiddenGroups';
const DEFAULT_HIDDEN = ['Learning & Coaching'];
const LOCAL_DEPLOY_ACTIONS = new Set(['deployLocal','stopLocal']);
function rolloutConfirmation(plan,stop) {
  const image=/^sha256:[0-9a-f]{64}$/;
  const scope=plan?.identity;
  if(plan?.publicOrigin!=='https://localhost'||!/^[0-9a-f]{64}$/.test(plan?.expectedState||'')||
     !scope||!/^[-.\w]+\/[-.\w]+$/.test(scope.ownerRepo)||!/^[-\w]+$/.test(scope.appSlug)||
     !/^[-\w]+$/.test(scope.environment)||!image.test(plan.priorImage||'')||
     !['active','enrolled-stopped'].includes(plan.lifecycle)||!/^[0-9a-f]{64}$/.test(plan.appContainerId||''))
    throw Error('Unsupported or incomplete dedicated enrollment evidence');
  const detail=[`${scope.ownerRepo} / ${scope.appSlug} / ${scope.environment}`,
    plan.publicOrigin, `Current custody: ${plan.lifecycle} (${plan.appContainerId})`,
    `Current image: ${plan.priorImage}`];
  if(stop) {
    if(plan.operation!=='stop-custody'||plan.lifecycle!=='active') throw Error('Unsupported local stop subject');
    return [...detail,'Stop only the exact enrolled app. Keep its volumes and Caddy route.'].join('\n');
  }
  const schema=value=>Number.isSafeInteger(value?.schemaVersion)&&/^[0-9a-f]{64}$/.test(value?.currentSchema||'');
  const effects=new Map([
    ['stop-enrolled-app','Stop the exact enrolled app.'],
    ['create-and-verify-backup','Create and verify a backup.'],
    ['migrate-schema','Apply the confirmed schema migration.'],
    ['remove-exact-stopped-container','Remove the exact stopped predecessor container, leaving its data and image.'],
    ['create-exact-successor','Create the exact successor container.'],
    ['start-enrolled-app','Start the enrolled app.'],
    ['verify-exact-https-health','Verify the exact enrolled app returns HTTPS 200.'],
  ]);
  if(!image.test(plan.successorImage||'')||!/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(plan.sourceCommit||'')||
      !schema(plan.sourceSchema)||!schema(plan.targetSchema)||typeof plan.backupRequired!=='boolean'||
      plan.operation!==(plan.backupRequired?'migrate-schema':'preserve-schema')||
      !Array.isArray(plan.effects)||!plan.effects.length||plan.effects.some(effect=>!effects.has(effect)))
    throw Error('Unsupported or incomplete local deploy subject');
  return [...detail,`Source: ${plan.sourceCommit}`,`Successor image: ${plan.successorImage}`,
    `Schema: ${plan.sourceSchema.schemaVersion} (${plan.sourceSchema.currentSchema}) → ${plan.targetSchema.schemaVersion} (${plan.targetSchema.currentSchema})`,
    ...plan.effects.map(effect=>effects.get(effect)),
    ...(plan.backupRequired?[]:['Preserve the current schema; no backup or migration.'])].join('\n');
}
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
  try {return !fs.lstatSync(target).isSymbolicLink() && contained(root,target) && fs.statSync(target).isFile() ? target : undefined;}
  catch {return undefined;}
}
function rolloutAvailable(root) {
  return Boolean(safeFile(root,'LOCAL_ROLLOUT.json')&&safeFile(root,'tools/project-forge-core/forge_cli.py'));
}
function artifactDirectory(root) {
  const directory=path.join(root,'.project-forge');
  try {
    return fs.lstatSync(directory).isDirectory()?directory:undefined;
  } catch {return undefined;}
}
const specName=/^spec[^/\\]*\.md$/i;
const blockerName=/^blocker-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$/i;
const reviewName=/^review-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$/i;

function resolveCopilotCommand(deps) {
  if(deps && Object.prototype.hasOwnProperty.call(deps, 'copilotPath')) {
    return typeof deps.copilotPath === 'string' && deps.copilotPath ? deps.copilotPath : undefined;
  }
  const exeNames = process.platform === 'win32' ? ['copilot.exe', 'copilot.cmd', 'copilot'] : ['copilot'];
  const dirs = String(process.env.PATH || '').split(path.delimiter).filter(Boolean);
  dirs.push(path.join(os.homedir(), '.local', 'bin'));
  for(const dir of dirs) {
    for(const name of exeNames) {
      const candidate = path.join(dir, name);
      try {
        const resolved = fs.realpathSync(candidate);
        const st = fs.statSync(resolved);
        if(!st.isFile()) continue;
        if(process.platform !== 'win32') fs.accessSync(resolved, fs.constants.X_OK);
        return resolved;
      } catch {}
    }
  }
  return undefined;
}

const CARRY_FORWARD_REJECT_PREFIXES = [
  '.github/','.agents/','.codex/','.vscode/','.project-forge/',
  'contracts/','evidence/','experiments/','config/',
  'packages/npm/','packages/core/core/','packages/core/docs/','packages/core/distributions/',
  'packages/deployment/src/','packages/deployment/distributions/',
  'packages/bootstrap/','packages/adoption/',
  'kits/authentication/src/','kits/authentication/distributions/',
  'kits/feedback/adapters/dotnet/projectforge.feedback.github/','kits/feedback/distributions/',
  'kits/release-notes/src/','kits/release-notes/distributions/',
  'tools/dev/','tools/npm/','tools/release/','tools/shared/','tools/monorepo/','tools/feedback/',
  'docs/development/','docs/chatgpt/','docs/adrs/','docs/project-forge/','docs/process/',
  'docs/p0_','docs/adr_',
];
const CARRY_FORWARD_REJECT_NAMES = new Set([
  'agents.md','claude.md','workflow.md','rtk.md','constitution.md','review.md','skill.md',
  'human_gates.md','human_in_loop_gates.md','platform_release_runbook.md','source_workflow_adapter.md',
  'release_process.md','sync_contract.md',
  'core_baseline.json','project_forge_baseline.json','compatibility.json','project_bootstrap.json','local_rollout.json',
]);
const CARRY_FORWARD_REJECT_SEGMENTS = new Set(['.github','.agents','.codex','.vscode','.project-forge','distributions']);
const CARRY_FORWARD_TEST_DIRS = new Set(['tests','test','__tests__']);
const CARRY_FORWARD_TEST_EXTS = new Set(['.py','.ts','.tsx','.js','.jsx','.mjs','.cjs','.cs']);
const CARRY_FORWARD_TEST_FILE_RE = /^(?:test_[\w.-]+\.py|[\w.-]+_test\.py|[\w.-]+\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)|[\w.-]+tests\.cs)$/i;

function isCarryForwardDocOrTestPath(relPath) {
  if(typeof relPath !== 'string' || !relPath || relPath.startsWith('/') || relPath.includes('\\') || /[\x00-\x1f\x7f]/.test(relPath)) return false;
  const parts = relPath.split('/');
  if(parts.some(p => !p || p === '.' || p === '..')) return false;
  const lower = relPath.toLowerCase();
  if(CARRY_FORWARD_REJECT_PREFIXES.some(p => lower.startsWith(p))) return false;
  const lowerParts = parts.map(p => p.toLowerCase());
  if(lower.startsWith('packages/core/tools/') && !lowerParts.slice(0, -1).includes('tests')) return false;
  if(lowerParts.slice(0, -1).some(p => CARRY_FORWARD_REJECT_SEGMENTS.has(p))) return false;
  const nameLower = lowerParts[lowerParts.length - 1];
  if(CARRY_FORWARD_REJECT_NAMES.has(nameLower) ||
     nameLower.endsWith('.instructions.md') || nameLower.endsWith('.agent.md') || nameLower.endsWith('.prompt.md')) return false;
  if(nameLower.endsWith('.md')) return true;
  const ext = path.posix.extname(nameLower);
  if(!CARRY_FORWARD_TEST_EXTS.has(ext) || nameLower.includes('.config.')) return false;
  const inTestDir = lowerParts.slice(0, -1).some(
    p => CARRY_FORWARD_TEST_DIRS.has(p) || p.endsWith('.tests') || p.endsWith('.contracttests') || p.endsWith('.integrationtests'),
  );
  return inTestDir || CARRY_FORWARD_TEST_FILE_RE.test(nameLower);
}

function isCarryForwardReadySync(root, parsed, receipt) {
  try {
    const shaRe = /^[0-9a-f]{40}$/;
    const reviewHead = parsed?.head;
    const receiptHead = receipt?.head;
    const recBranch = parsed?.branch;
    const recBase = parsed?.base;
    if(parsed?.verdict !== 'READY' || !shaRe.test(reviewHead || '') || !shaRe.test(receiptHead || '') ||
       reviewHead === receiptHead || typeof recBranch !== 'string' || !recBranch.startsWith('work/') ||
       recBranch !== receipt?.branch || !shaRe.test(recBase || '') || recBase !== receipt?.base ||
       !fs.existsSync(path.join(root, '.git'))) return false;
    const env = {...process.env, GIT_OPTIONAL_LOCKS:'0', GIT_TERMINAL_PROMPT:'0'};
    const gitOut = args => execFileSync('git', ['--no-optional-locks', ...args], {
      cwd:root, env, encoding:'buffer', stdio:['ignore','pipe','ignore'], timeout:5000, maxBuffer:MAX_OUTPUT,
    });
    const tip = gitOut(['rev-parse', '--verify', `refs/heads/${recBranch}^{commit}`]).toString('utf8').trim();
    if(tip !== receiptHead) return false;
    gitOut(['merge-base', '--is-ancestor', recBase, reviewHead]);
    gitOut(['merge-base', '--is-ancestor', reviewHead, receiptHead]);
    const merges = gitOut(['rev-list', '--merges', `${reviewHead}..${receiptHead}`]).toString('utf8').trim();
    if(merges) return false;
    const commits = gitOut(['rev-list', `${reviewHead}..${receiptHead}`]).toString('utf8').split(/\r?\n/).filter(Boolean);
    if(!commits.length) return false;
    const delta = new Set(
      gitOut(['diff', '--no-renames', '--name-only', '-z', reviewHead, receiptHead, '--']).toString('utf8').split('\0').filter(Boolean),
    );
    for(const sha of commits) {
      if(!shaRe.test(sha)) return false;
      for(const p of gitOut(['diff-tree', '--no-commit-id', '--root', '-r', '--no-renames', '--name-only', '-z', sha, '--']).toString('utf8').split('\0').filter(Boolean)) {
        delta.add(p);
      }
    }
    return delta.size > 0 && [...delta].every(isCarryForwardDocOrTestPath);
  } catch {
    return false;
  }
}

function localReviewState(root, receipt) {
  const required = receipt?.risk === 'elevated';
  const slug = typeof receipt?.subject === 'string' ? receipt.subject : '';
  const relative = slug ? '.project-forge/review-' + slug + '.md' : '';
  const target = relative ? safeFile(root, relative) : undefined;
  if(!target) {
    return {required, pass:0, verdict:null, head:null, currentHeadMatch:false, carriedForward:false, ready:!required, path:relative};
  }
  try {
    const text = fs.readFileSync(target, 'utf8');
    const prefixText = '# Review: ' + slug + '\n\n```json\n';
    const suffixText = '\n```\n';
    if(!text.startsWith(prefixText) || !text.endsWith(suffixText)) {
      return {required, pass:0, verdict:null, head:null, currentHeadMatch:false, carriedForward:false, ready:false, path:relative};
    }
    const parsed = JSON.parse(text.slice(prefixText.length, -suffixText.length));
    const head = typeof parsed?.head === 'string' ? parsed.head : null;
    const verdict = typeof parsed?.verdict === 'string' ? parsed.verdict : null;
    const pass = Number.isSafeInteger(parsed?.pass) ? parsed.pass : 0;
    const headMatch = Boolean(head && head === receipt.head);
    const carriedForward = Boolean(!headMatch && verdict === 'READY' && isCarryForwardReadySync(root, parsed, receipt));
    return {
      required,
      pass,
      verdict,
      head,
      currentHeadMatch: headMatch,
      carriedForward,
      ready: !required || (verdict === 'READY' && (headMatch || carriedForward)),
      path: relative,
    };
  } catch {
    return {required, pass:0, verdict:null, head:null, currentHeadMatch:false, carriedForward:false, ready:false, path:relative};
  }
}

const DELIVERY_PHASE_LABELS = {
  workspace: 'Inspecting local Git, receipts & GitHub state…',
  prepare_pr: 'Pushing work branch & creating pull request…',
  push_pr: 'Fast-forward pushing commit update to open pull request…',
  watch_ci: 'Watching required PR checks live…',
  rerun_ci: 'Re-triggering failed GitHub Actions jobs…',
  merge: 'Verifying PR guards, squash-merging & finalizing local checkout…',
  cleanup: 'Fast-forwarding main, pruning merged branch & archiving spec…',
  rebase: 'Syncing branch with origin/main & re-running validations…',
  review: 'Streaming independent review (Terra)…',
  accept_risk: 'Recording Owner risk acceptance…',
};

function createEventParser(onEvent) {
  let partial = '';
  let bytes = 0;
  let finished = false;
  const MAX_TOTAL = 2 * 1024 * 1024;
  const MAX_LINE = 64 * 1024;
  return {
    push(chunk) {
      bytes += Buffer.byteLength(chunk, 'utf8');
      if(bytes > MAX_TOTAL) throw new Error('Event stream exceeded output bound');
      const lines = (partial + chunk).split('\n');
      partial = lines.pop();
      if(partial.length > MAX_LINE) throw new Error('Event stream line exceeded bound');
      for(const raw of lines) {
        const line = raw.trim();
        if(!line) continue;
        if(finished || line.length > MAX_LINE) throw new Error('Invalid event stream framing');
        const parsed = JSON.parse(line);
        if(!parsed || parsed.schemaVersion !== 1 || typeof parsed.event !== 'string') {
          throw new Error('Unsupported event stream payload');
        }
        if(parsed.event === 'result' || parsed.event === 'error') finished = true;
        onEvent(parsed);
      }
    },
    finish() {
      if(partial.trim() || !finished) {
        throw new Error('Event stream ended without a terminal event');
      }
    },
  };
}

function computeDeliverySteps(cockpitState) {
  if(cockpitState === 'IDLE' || cockpitState === 'COMPLETE') return ['done', 'done', 'done', 'done'];
  if(cockpitState === 'AWAITING_REVIEW' || cockpitState === 'NEEDS_REBASE') return ['active', 'pending', 'pending', 'pending'];
  if(cockpitState === 'NEEDS_PR' || cockpitState === 'PR_NEEDS_PUSH') return ['done', 'active', 'pending', 'pending'];
  if(cockpitState === 'PR_CHECKS_PENDING') return ['done', 'done', 'active', 'pending'];
  if(cockpitState === 'PR_CHECKS_FAILED') return ['done', 'done', 'error', 'pending'];
  if(cockpitState === 'PR_READY_TO_MERGE' || cockpitState === 'POST_MERGE_CLEANUP') return ['done', 'done', 'done', 'active'];
  return ['error', 'pending', 'pending', 'pending'];
}

function verifiedRepoLinks(repo, urls) {
  if(!repo || !/^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+$/.test(repo) || !urls || typeof urls !== 'object') {
    return [];
  }
  const escaped = repo.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const specs = [
    ['issue', 'Issue', new RegExp('^https://github\\.com/' + escaped + '/issues/[1-9]\\d*$', 'i')],
    ['pullRequest', 'Pull Request', new RegExp('^https://github\\.com/' + escaped + '/pull/[1-9]\\d*$', 'i')],
    ['ciRun', 'CI Run', new RegExp('^https://github\\.com/' + escaped + '/actions/runs/[1-9]\\d*(?:/job/[1-9]\\d*)?$', 'i')],
  ];
  const out = [];
  for(const [key, label, pattern] of specs) {
    const value = urls[key];
    if(typeof value === 'string' && pattern.test(value)) {
      out.push({key, label, url:value});
    }
  }
  return out;
}

function sanitizeDeliveryViewReport(report) {
  if(!report || typeof report !== 'object' || typeof report.cockpitState !== 'string' ||
     !/^[a-f0-9]{64}$/.test(report.subject || '')) {
    throw new Error('Invalid Delivery Cockpit report payload');
  }
  const repo = typeof report.repo === 'string' ? report.repo : '';
  const ds = report.deliverySubject && typeof report.deliverySubject === 'object' ? report.deliverySubject : null;
  const links = verifiedRepoLinks(repo, report.urls);
  const localArtifacts = [];
  if(typeof report.specPath === 'string' && /^\.project-forge\/spec[^/\\]*\.md$/i.test(report.specPath)) {
    localArtifacts.push({key:'spec', label:'Open Spec', relative:report.specPath});
  }
  if(report.review && typeof report.review.path === 'string' &&
     /^\.project-forge\/review-[a-z0-9-]+\.md$/i.test(report.review.path) && report.review.pass > 0) {
    localArtifacts.push({key:'review', label:'Open Review', relative:report.review.path});
  }
  if(report.failureDigest && typeof report.failureDigest.path === 'string' &&
     /(?:^|[\\/])failures[\\/](?:ci|rebase)-[a-z0-9.-]+\.md$/i.test(report.failureDigest.path)) {
    localArtifacts.push({key:'digest', label:'Open Digest', fullPath:report.failureDigest.path});
  }
  const activeDeliveries = Array.isArray(report.activeDeliveries)
    ? report.activeDeliveries
        .filter(item => item && safeDeliverySlug(item.workItem) === item.workItem)
        .map(item => ({
          workItem: String(item.workItem),
          label: `${String(item.label || item.workItem)} · ${String(item.branch || '')}${item.prNumber ? ` (PR #${item.prNumber})` : ''}${item.bucket === 'housekeeping' ? ' [merged]' : ''}`,
          selected: Boolean(item.selected),
        }))
    : [];
  const closureOptions = [];
  if(report.cockpitState === 'NEEDS_PR' && report.issue?.status === 'verified' &&
     Number.isSafeInteger(report.issue.number) && report.issue.number > 0) {
    const num = report.issue.number;
    closureOptions.push(
      {value:'close:' + num, label:`Close #${num} on merge`},
      {value:'keep:' + num, label:`Keep #${num} open`},
    );
  }
  const checks = Array.isArray(report.requiredChecks)
    ? report.requiredChecks.map(c => ({
        label: String(c?.name || 'check'),
        state: String(c?.bucket || c?.state || 'pending').toUpperCase(),
      }))
    : [];
  const rev = report.review;
  const readyLabel = rev?.ownerAcceptedHead
    ? `READY ✓ (owner override @ ${String(rev.ownerAcceptedHead).slice(0, 10)})`
    : rev?.carriedForward && rev?.head
      ? `READY ✓ (carried from ${String(rev.head).slice(0, 10)})`
      : 'READY ✓';
  const riskText = report.risk
    ? (report.risk === 'elevated'
        ? `elevated · ${rev?.ready ? readyLabel : rev?.verdict ? `${rev.verdict}${rev.currentHeadMatch ? '' : ' (stale HEAD)'}` : 'awaiting review'}`
        : `${report.risk} · self-review`)
    : '—';
  const scopeList = Array.isArray(report.scope) ? report.scope.map(String) : [];
  const impactComps = Array.isArray(report.mappedNpmImpact?.components) && report.mappedNpmImpact.components.length
    ? ` · npm: ${report.mappedNpmImpact.components.join(', ')}`
    : '';
  const scopeText = scopeList.length ? `${scopeList.length} file${scopeList.length === 1 ? '' : 's'}${impactComps}` : '—';
  const closureStatus = report.prClosure?.status === 'closing-keywords'
    ? (Array.isArray(report.prClosure.references) && report.prClosure.references.length
        ? report.prClosure.references.join(', ')
        : 'closes Issue')
    : report.prClosure?.status === 'no-closing-keyword'
      ? 'keeps Issue open'
      : '';
  const prText = ds?.pr?.number
    ? `PR #${ds.pr.number}${closureStatus ? ' · ' + closureStatus : ''}`
    : 'Not created';
  const workItemText = ds?.workItem
    ? `${workItemLabel(String(ds.workItem))}${report.issue?.status === 'verified' ? ` (Issue #${report.issue.number} open)` : ''}`
    : 'None active';
  const baseHeadText = ds?.base && ds?.head
    ? `${String(ds.base).slice(0, 10)} → ${String(ds.head).slice(0, 10)}`
    : '—';
  const failureExcerpt = typeof report.failureDigest?.excerpt === 'string' && report.failureDigest.excerpt.trim()
    ? report.failureDigest.excerpt
    : '';
  return {
    view: {
      cockpitState: report.cockpitState,
      subject: report.subject,
      workItem: ds?.workItem ? String(ds.workItem) : '',
      branch: ds?.branch ? String(ds.branch) : 'main',
      headline: String(report.headline || ''),
      detail: String(report.detail || ''),
      error: report.error ? String(report.error) : '',
      failureExcerpt,
      metaWorkItem: workItemText,
      metaRisk: riskText,
      metaBranch: ds?.branch ? String(ds.branch) : 'main',
      metaBaseHead: baseHeadText,
      metaScope: scopeText,
      metaPR: prText,
      activeDeliveries,
      closureOptions,
      action: report.action ? {id:String(report.action.id), label:String(report.action.label)} : null,
      secondaryAction: report.secondaryAction ? {id:String(report.secondaryAction.id), label:String(report.secondaryAction.label)} : null,
      steps: computeDeliverySteps(report.cockpitState),
      checks,
      links: links.map(({key, label}) => ({key, label})),
      localArtifacts: localArtifacts.map(({key, label}) => ({key, label})),
      updatedAt: new Date().toLocaleTimeString(),
    },
    links,
    localArtifacts,
  };
}

function deliveryWebviewClientScript() {
  const vscode = acquireVsCodeApi();
  const $ = id => document.getElementById(id);
  let startTime = Date.now();
  let timerId = null;
  let running = false;

  function renderTimer() {
    const total = Math.max(0, Math.floor((Date.now() - startTime) / 1000));
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    $('elapsed').textContent = mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
  }

  function appendLog(text, kind) {
    const row = document.createElement('div');
    row.className = 'log-row ' + (kind || '');
    const ts = new Date().toLocaleTimeString();
    row.textContent = `[${ts}] ${text}`;
    const box = $('log');
    box.appendChild(row);
    box.scrollTop = box.scrollHeight;
  }

  function setBusy(isBusy, bannerText) {
    running = isBusy;
    $('refreshBtn').disabled = isBusy;
    $('primaryBtn').disabled = isBusy;
    $('secondaryBtn').disabled = isBusy;
    $('ticketSelect').disabled = isBusy;
    $('closureSelect').disabled = isBusy;
    $('cancelBtn').style.display = isBusy ? 'inline-block' : 'none';
    $('spinner').style.display = isBusy ? 'inline-block' : 'none';
    if(isBusy) {
      startTime = Date.now();
      clearInterval(timerId);
      renderTimer();
      timerId = setInterval(renderTimer, 500);
      if(bannerText) $('liveBanner').textContent = bannerText;
    } else {
      clearInterval(timerId);
      renderTimer();
    }
  }

  $('refreshBtn').addEventListener('click', () => {
    if(!running) vscode.postMessage({type:'refresh', workItem:$('ticketSelect').value || undefined});
  });

  $('cancelBtn').addEventListener('click', () => {
    vscode.postMessage({type:'cancel'});
  });

  $('ticketSelect').addEventListener('change', () => {
    if(!running && $('ticketSelect').value) {
      vscode.postMessage({type:'selectTicket', workItem:$('ticketSelect').value});
    }
  });

  $('primaryBtn').addEventListener('click', () => {
    if(!running && $('primaryBtn').dataset.actionId) {
      vscode.postMessage({
        type:'runAction',
        actionId:$('primaryBtn').dataset.actionId,
        workItem:$('ticketSelect').value || undefined,
        closure:$('closureSelect').value || undefined,
      });
    }
  });

  $('secondaryBtn').addEventListener('click', () => {
    if(!running && $('secondaryBtn').dataset.actionId) {
      vscode.postMessage({
        type:'runAction',
        actionId:$('secondaryBtn').dataset.actionId,
        workItem:$('ticketSelect').value || undefined,
        closure:$('closureSelect').value || undefined,
      });
    }
  });

  window.addEventListener('message', ({data}) => {
    if(data.type === 'start') {
      setBusy(true, data.message || 'Running…');
      $('errorBox').style.display = 'none';
      appendLog(data.message || 'Started operation', 'info');
      return;
    }
    if(data.type === 'activity') {
      $('liveBanner').textContent = data.message;
      if(data.checkLabel && data.checkState) {
        const checksBox = $('checks');
        let pill = Array.from(checksBox.children).find(el => el.dataset.checkLabel === data.checkLabel);
        if(!pill) {
          pill = document.createElement('span');
          pill.dataset.checkLabel = data.checkLabel;
          checksBox.appendChild(pill);
        }
        pill.className = 'pill check-' + String(data.checkState).toLowerCase();
        pill.textContent = `${data.checkLabel}: ${data.checkState}`;
      }
      appendLog(data.message, data.kind || 'step');
      return;
    }
    if(data.type === 'error') {
      setBusy(false);
      $('primaryBtn').dataset.actionId = '';
      $('primaryBtn').style.display = 'none';
      $('secondaryBtn').dataset.actionId = '';
      $('secondaryBtn').style.display = 'none';
      $('liveBanner').textContent = 'Stopped — click Refresh Status to inspect live state';
      $('errorBox').textContent = data.message;
      $('errorBox').style.display = 'block';
      appendLog('ERROR: ' + data.message, 'err');
      return;
    }
    if(data.type === 'report') {
      setBusy(false);
      const v = data.view;
      const hasErr = v.cockpitState === 'BLOCKED' || v.cockpitState === 'MISSING_EVIDENCE' || Boolean(v.error);
      $('errorBox').style.display = hasErr ? 'block' : 'none';
      if(hasErr) $('errorBox').textContent = v.error || v.detail || v.headline;

      if(v.failureExcerpt) {
        $('digestPre').textContent = v.failureExcerpt;
        $('digestWrap').style.display = 'block';
      } else {
        $('digestPre').textContent = '';
        $('digestWrap').style.display = 'none';
      }

      $('headline').textContent = v.headline;
      $('detail').textContent = v.detail;
      $('liveBanner').textContent = `Updated at ${v.updatedAt}`;
      $('metaWorkItem').textContent = v.metaWorkItem;
      $('metaRisk').textContent = v.metaRisk;
      $('metaBranch').textContent = v.metaBranch;
      $('metaBaseHead').textContent = v.metaBaseHead;
      $('metaScope').textContent = v.metaScope;
      $('metaPR').textContent = v.metaPR;

      const stepNames = ['1. Local & Review', '2. Push & PR', '3. Required CI', '4. Merge & Cleanup'];
      const stepper = $('stepper');
      stepper.replaceChildren();
      v.steps.forEach((st, idx) => {
        const el = document.createElement('div');
        el.className = 'step step-' + st;
        const badge = st === 'done' ? '✓ ' : st === 'active' ? '● ' : st === 'error' ? '✕ ' : '○ ';
        el.textContent = badge + stepNames[idx];
        stepper.appendChild(el);
      });

      const ticketWrap = $('ticketWrap');
      const ticketSelect = $('ticketSelect');
      ticketSelect.replaceChildren();
      if(v.activeDeliveries.length > 1) {
        for(const item of v.activeDeliveries) {
          const opt = document.createElement('option');
          opt.value = item.workItem;
          opt.textContent = item.label;
          if(item.selected) opt.selected = true;
          ticketSelect.appendChild(opt);
        }
        ticketWrap.style.display = 'inline-flex';
      } else {
        if(v.workItem) {
          const opt = document.createElement('option');
          opt.value = v.workItem;
          opt.textContent = v.workItem;
          opt.selected = true;
          ticketSelect.appendChild(opt);
        }
        ticketWrap.style.display = 'none';
      }

      const closureWrap = $('closureWrap');
      const closureSelect = $('closureSelect');
      closureSelect.replaceChildren();
      if(v.closureOptions.length > 0) {
        for(const optItem of v.closureOptions) {
          const opt = document.createElement('option');
          opt.value = optItem.value;
          opt.textContent = optItem.label;
          closureSelect.appendChild(opt);
        }
        closureWrap.style.display = 'inline-flex';
      } else {
        closureWrap.style.display = 'none';
      }

      const pBtn = $('primaryBtn');
      if(v.action) {
        pBtn.textContent = v.action.label;
        pBtn.dataset.actionId = v.action.id;
        pBtn.style.display = 'inline-block';
      } else {
        pBtn.dataset.actionId = '';
        pBtn.style.display = 'none';
      }

      const sBtn = $('secondaryBtn');
      if(v.secondaryAction) {
        sBtn.textContent = v.secondaryAction.label;
        sBtn.dataset.actionId = v.secondaryAction.id;
        sBtn.style.display = 'inline-block';
      } else {
        sBtn.dataset.actionId = '';
        sBtn.style.display = 'none';
      }

      const checksBox = $('checks');
      checksBox.replaceChildren();
      for(const c of v.checks) {
        const pill = document.createElement('span');
        pill.dataset.checkLabel = c.label;
        pill.className = 'pill check-' + c.state.toLowerCase();
        pill.textContent = `${c.label}: ${c.state}`;
        checksBox.appendChild(pill);
      }

      const linksBox = $('links');
      linksBox.replaceChildren();
      for(const item of v.links) {
        const b = document.createElement('button');
        b.className = 'secondary-btn';
        b.textContent = '↗ ' + item.label;
        b.addEventListener('click', () => vscode.postMessage({type:'openLink', key:item.key}));
        linksBox.appendChild(b);
      }
      for(const art of v.localArtifacts) {
        const b = document.createElement('button');
        b.className = 'secondary-btn';
        b.textContent = '📄 ' + art.label;
        b.addEventListener('click', () => vscode.postMessage({type:'openArtifact', key:art.key}));
        linksBox.appendChild(b);
      }
      appendLog(`Status: ${v.headline}`, 'ok');
    }
  });

  vscode.postMessage({type:'ready'});
}

function renderDeliveryCockpitHtml() {
  const nonce = randomBytes(18).toString('base64');
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}';">
<title>Delivery Cockpit</title>
<style nonce="${nonce}">
  body { font-family: var(--vscode-font-family, sans-serif); color: var(--vscode-foreground); background: var(--vscode-editor-background); padding: 20px 24px; margin: 0; line-height: 1.45; }
  .header-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 4px; }
  h1 { font-size: 18px; margin: 0; font-weight: 600; }
  .banner-bar { display: flex; align-items: center; gap: 10px; font-size: 12px; color: var(--vscode-descriptionForeground); margin-bottom: 16px; }
  .spinner { width: 12px; height: 12px; border: 2px solid var(--vscode-progressBar-background, #0e70c0); border-top-color: transparent; border-radius: 50%; display: none; animation: spin 0.8s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .stepper { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 16px; }
  .step { padding: 8px 10px; border-radius: 4px; font-size: 12px; font-weight: 600; border: 1px solid var(--vscode-widget-border, #444); background: var(--vscode-editorWidget-background); }
  .step-done { border-color: #2ea043; color: #3fb950; }
  .step-active { border-color: var(--vscode-focusBorder, #007fd4); background: var(--vscode-list-activeSelectionBackground, rgba(0,127,212,0.18)); }
  .step-error { border-color: #f85149; color: #f85149; }
  .step-pending { opacity: 0.65; }
  .card { border: 1px solid var(--vscode-widget-border, #444); border-radius: 6px; padding: 16px; margin-bottom: 16px; background: var(--vscode-editorWidget-background); }
  .headline { font-size: 15px; font-weight: 600; margin: 0 0 6px 0; }
  .detail { font-size: 13px; color: var(--vscode-descriptionForeground); margin: 0 0 14px 0; }
  .actions-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
  button { cursor: pointer; border-radius: 4px; font-size: 13px; padding: 7px 14px; border: none; font-weight: 500; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .primary-btn { background: var(--vscode-button-background); color: var(--vscode-button-foreground); }
  .primary-btn:hover:not(:disabled) { background: var(--vscode-button-hoverBackground); }
  .secondary-btn { background: var(--vscode-button-secondaryBackground); color: var(--vscode-button-secondaryForeground); padding: 6px 12px; font-size: 12px; }
  .danger-btn { background: #b91c1c; color: #fff; padding: 6px 12px; font-size: 12px; display: none; }
  select { background: var(--vscode-dropdown-background); color: var(--vscode-dropdown-foreground); border: 1px solid var(--vscode-dropdown-border, #555); border-radius: 4px; padding: 6px 8px; font-size: 13px; }
  .meta-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; font-size: 12px; margin-bottom: 14px; }
  .meta-item span { display: block; color: var(--vscode-descriptionForeground); font-size: 11px; }
  .meta-item strong { font-family: var(--vscode-editor-font-family, monospace); font-size: 12px; word-break: break-all; }
  .pills { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .pill { font-size: 11px; padding: 3px 8px; border-radius: 10px; border: 1px solid var(--vscode-widget-border, #555); }
  .check-pass, .check-success { border-color: #2ea043; color: #3fb950; }
  .check-pending, .check-waiting { border-color: #d29922; color: #e3b341; }
  .check-fail, .check-failed, .check-cancel, .check-skipping { border-color: #f85149; color: #f85149; }
  .error-box { display: none; border: 1px solid #f85149; background: rgba(248,81,73,0.12); color: #ff7b72; padding: 10px 12px; border-radius: 4px; font-size: 12px; margin-bottom: 14px; white-space: pre-wrap; }
  .digest-wrap { display: none; margin-bottom: 14px; }
  .digest-pre { font-family: var(--vscode-editor-font-family, monospace); font-size: 11.5px; max-height: 180px; overflow-y: auto; border: 1px solid #f85149; border-radius: 4px; padding: 8px 10px; margin: 4px 0 0 0; background: var(--vscode-terminal-background, rgba(0,0,0,0.25)); white-space: pre-wrap; word-break: break-word; }
  .log-box { font-family: var(--vscode-editor-font-family, monospace); font-size: 11.5px; max-height: 220px; overflow-y: auto; border: 1px solid var(--vscode-widget-border, #333); border-radius: 4px; padding: 8px 10px; background: var(--vscode-terminal-background, rgba(0,0,0,0.2)); }
  .log-row { padding: 2px 0; white-space: pre-wrap; word-break: break-word; }
  .log-row.err { color: #ff7b72; }
  .log-row.ok { color: #3fb950; }
</style>
</head>
<body>
  <div class="header-row">
    <h1>Delivery Cockpit</h1>
    <label id="ticketWrap" style="display:none;align-items:center;gap:6px;font-size:12px;">
      Active Ticket: <select id="ticketSelect"></select>
    </label>
  </div>
  <div class="banner-bar">
    <span id="spinner" class="spinner"></span>
    <span id="liveBanner" aria-live="polite">Initializing…</span>
    <span>· Elapsed: <strong id="elapsed">0s</strong></span>
  </div>
  <div id="stepper" class="stepper"></div>
  <div id="errorBox" class="error-box"></div>
  <div id="digestWrap" class="digest-wrap">
    <strong style="font-size:12px;color:#ff7b72;">Pre-Extracted Failure Excerpt (0 Tokens)</strong>
    <pre id="digestPre" class="digest-pre"></pre>
  </div>
  <div class="card">
    <p id="headline" class="headline">Inspecting delivery state…</p>
    <p id="detail" class="detail">Checking local receipts, branch refs, and GitHub PR state (0 AI tokens).</p>
    <div class="meta-grid">
      <div class="meta-item"><span>Work Item / Issue</span><strong id="metaWorkItem">—</strong></div>
      <div class="meta-item"><span>Risk &amp; Review</span><strong id="metaRisk">—</strong></div>
      <div class="meta-item"><span>Branch</span><strong id="metaBranch">—</strong></div>
      <div class="meta-item"><span>Base → Head</span><strong id="metaBaseHead">—</strong></div>
      <div class="meta-item"><span>Scope / Impact</span><strong id="metaScope">—</strong></div>
      <div class="meta-item"><span>Pull Request &amp; Closure</span><strong id="metaPR">—</strong></div>
    </div>
    <div class="actions-row">
      <label id="closureWrap" style="display:none;align-items:center;gap:6px;font-size:12px;">
        Issue: <select id="closureSelect"></select>
      </label>
      <button id="primaryBtn" class="primary-btn" style="display:none;"></button>
      <button id="secondaryBtn" class="secondary-btn" style="display:none;"></button>
      <button id="refreshBtn" class="secondary-btn">↻ Refresh Status</button>
      <button id="cancelBtn" class="danger-btn">✕ Cancel Active Step</button>
    </div>
    <div id="checks" class="pills"></div>
    <div id="links" class="pills"></div>
  </div>
  <details open>
    <summary style="cursor:pointer;font-size:12px;font-weight:600;margin-bottom:6px;">Live Activity Stream</summary>
    <div id="log" class="log-box"></div>
  </details>
  <script nonce="${nonce}">(${deliveryWebviewClientScript.toString()})();</script>
</body>
</html>`;
}

async function openDeliveryCockpit({
  vscode, root, helper, channel, verifyRoot, panels, deps,
  launchCopilotTerminal, finalizeUpdate, initialWorkItem, autoRunReview,
}) {
  const validSlug = safeDeliverySlug;
  const existing = panels.get(root);
  if(existing) {
    existing.panel.reveal();
    const nextItem = validSlug(initialWorkItem);
    if(nextItem) existing.selectWorkItem(nextItem, Boolean(autoRunReview));
    else if(autoRunReview) existing.triggerReview();
    return existing.panel;
  }

  const panel = vscode.window.createWebviewPanel(
    'projectForge.deliveryCockpit',
    'Delivery Cockpit',
    vscode.ViewColumn?.Active ?? 1,
    {enableScripts:true, retainContextWhenHidden:true, localResourceRoots:[]},
  );

  let disposed = false;
  let activeRun = null;
  let currentReport = null;
  let allowedLinks = [];
  let allowedArtifacts = [];
  let selectedWorkItem = validSlug(initialWorkItem);
  let pendingCiFix = null;
  let autoReviewQueued = Boolean(autoRunReview);

  const post = msg => {
    if(!disposed) void panel.webview.postMessage(msg);
  };

  const stopActive = () => {
    const prev = activeRun;
    activeRun = null;
    if(prev) prev.cancel();
  };

  function runStream(subcommandArgs, startMessage, onCompleteReport, onCleanup) {
    stopActive();
    let child = null;
    let timer = null;
    const cleanupOnce = () => {
      if(typeof onCleanup === 'function') {
        const fn = onCleanup;
        onCleanup = null;
        try { fn(); } catch {}
      }
    };
    const token = {
      cancel() {
        clearTimeout(timer);
        if(child && !child.killed) child.kill();
        cleanupOnce();
      },
    };
    activeRun = token;
    post({type:'start', message:startMessage});

    const fail = msg => {
      cleanupOnce();
      if(activeRun !== token) return;
      stopActive();
      currentReport = null;
      allowedLinks = [];
      allowedArtifacts = [];
      channel.appendLine(`Deliver: ${msg}`);
      post({type:'error', message:msg});
    };

    (async () => {
      try {
        await verifyRoot();
        if(activeRun !== token) return;
        let finalEvent = null;
        const parser = createEventParser(ev => {
          if(ev.event === 'progress') {
            const text = DELIVERY_PHASE_LABELS[ev.phase] || `Stage: ${ev.phase}`;
            post({type:'activity', message:text, kind:'step'});
          } else if(ev.event === 'substep' || ev.event === 'heartbeat') {
            post({type:'activity', message:String(ev.message || ''), kind:'step'});
          } else if(ev.event === 'ci_poll') {
            const label = `${ev.target}: ${ev.state}${ev.pr ? ` (PR #${ev.pr})` : ''}`;
            post({
              type:'activity',
              message:label,
              kind:'ci',
              checkLabel:String(ev.target || ''),
              checkState:String(ev.state || ''),
            });
          } else if(ev.event === 'result' || ev.event === 'error') {
            finalEvent = ev;
          }
        });

        const executable = process.platform === 'win32' ? 'python' : 'python3';
        const spawner = deps?.spawnDelivery || spawn;
        child = spawner(executable, ['-B', helper, ...subcommandArgs], {
          cwd:root,
          stdio:['ignore', 'pipe', 'ignore'],
          windowsHide:true,
        });
        timer = setTimeout(
          () => fail('Operation timed out after 45 minutes; click Refresh Status to resume safely.'),
          2700000,
        );
        child.stdout.setEncoding('utf8');
        child.stdout.on('data', chunk => {
          if(activeRun !== token) return;
          try {
            parser.push(chunk);
          } catch {
            fail('Malformed event received from delivery runner.');
          }
        });
        child.on('error', () => fail('Failed to launch Python delivery runner.'));
        child.on('close', code => {
          cleanupOnce();
          if(activeRun !== token) return;
          clearTimeout(timer);
          try {
            parser.finish();
            if(finalEvent.event === 'error') {
              fail(String(finalEvent.diagnostic || 'Delivery operation stopped.'));
              return;
            }
            const {view, links, localArtifacts} = sanitizeDeliveryViewReport(finalEvent.report);
            activeRun = null;
            currentReport = finalEvent.report;
            if(view.cockpitState === 'COMPLETE' || view.cockpitState === 'IDLE' ||
               (view.activeDeliveries.length > 0 && !view.activeDeliveries.some(item => item.workItem === view.workItem))) {
              selectedWorkItem = undefined;
            } else if(view.workItem) {
              selectedWorkItem = view.workItem;
            }
            allowedLinks = links;
            allowedArtifacts = localArtifacts;
            post({type:'report', view});
            if(onCompleteReport && code === 0) {
              void onCompleteReport(finalEvent.report);
            }
          } catch(err) {
            fail(err instanceof Error && err.message ? err.message : `Delivery runner exited unexpectedly (code ${code ?? 'unknown'}).`);
          }
        });
      } catch(err) {
        fail(err instanceof Error && err.message ? err.message : 'Workspace verification failed.');
      }
    })();
  }

  function loadStatus(workItemOverride, afterLoad) {
    const targetItem = validSlug(workItemOverride) || selectedWorkItem;
    const args = ['deliver', '--cockpit-status'];
    if(targetItem) args.push('--work-item', targetItem);
    runStream(args, 'Inspecting local Git, receipts & GitHub state…', afterLoad);
  }

  function startStreamedReview(slug) {
    const safe = validSlug(slug);
    if(!safe) return;
    const args = isSource(root) && /^\d+$/.test(safe)
      ? ['run-review', '--issue', safe, '--stream']
      : ['run-review', safe, '--stream'];
    runStream(args, `Running independent review (Terra) for ${workItemLabel(safe)}…`);
  }

  async function handleAction(actionId, closureValue) {
    if(!currentReport || activeRun) return;
    const report = currentReport;
    await verifyRoot();
    const slug = validSlug(report.deliverySubject?.workItem) || selectedWorkItem;

    if(actionId === 'finalize-update' && report.action?.id === actionId &&
       /^\d+\.\d+\.\d+$/.test(report.updateCandidate?.version || '') &&
       typeof finalizeUpdate === 'function') {
      await finalizeUpdate(report.updateCandidate.version);
      return;
    }

    if(actionId === 'run-review' && slug) {
      startStreamedReview(slug);
      return;
    }

    if(actionId === 'copy-review' && slug) {
      await vscode.env.clipboard.writeText('/review-work-item ' + slug);
      post({type:'activity', message:`Copied "/review-work-item ${slug}" to clipboard.`, kind:'info'});
      return;
    }

    if(actionId === 'accept-risk' && slug && report.deliverySubject?.head) {
      const fullHead = String(report.deliverySubject.head);
      const shortHead = fullHead.slice(0, 12);
      const typed = await vscode.window.showInputBox({
        prompt: `Type ACCEPT RISK to accept residual review risk on HEAD ${shortHead}`,
        placeHolder: 'ACCEPT RISK',
        ignoreFocusOut: true,
      });
      if(typed === undefined) {
        post({type:'activity', message:'Owner risk acceptance cancelled.', kind:'info'});
        return;
      }
      if(typed !== 'ACCEPT RISK') {
        post({type:'error', message:'Cancelled: exact case-sensitive "ACCEPT RISK" is required.'});
        return;
      }
      const note = await vscode.window.showInputBox({
        prompt: 'Optional reason for accepting residual risk (Enter for default)',
        placeHolder: 'Owner accepted residual risk; remaining items deferred to backlog',
        ignoreFocusOut: true,
      });
      if(note === undefined) {
        post({type:'activity', message:'Owner risk acceptance cancelled.', kind:'info'});
        return;
      }
      const handshakePath = path.join(
        os.tmpdir(),
        `pf-accept-risk-${randomBytes(12).toString('hex')}.json`,
      );
      fs.writeFileSync(
        handshakePath,
        JSON.stringify({
          schema: 'project-forge-vscode-accept-risk-v1',
          subject: report.subject,
          head: fullHead,
          confirmation: typed,
          reason: String(note || '').trim(),
        }),
        {encoding: 'utf8', mode: 0o600},
      );
      runStream(
        [
          'deliver', '--orchestrate', '--phase', 'accept-risk',
          '--expected-subject', report.subject,
          '--work-item', slug,
          '--handshake-file', handshakePath,
        ],
        `Recording Owner risk acceptance at ${shortHead}…`,
        null,
        () => {
          try { fs.unlinkSync(handshakePath); } catch {}
        },
      );
      return;
    }

    if(actionId === 'copilot-fix-ci' && slug) {
      const priorHead = report.deliverySubject?.head || '';
      const model = await launchCopilotTerminal('fix-ci', slug, report.failureDigest?.path);
      if(!model) return;
      pendingCiFix = {workItem:slug, priorHead};
      post({
        type:'activity',
        message:`Launched Copilot CLI (${model}) for ${workItemLabel(slug)} — Cockpit will auto-detect the new ship receipt.`,
        kind:'info',
      });
      return;
    }

    if(actionId === 'copilot-fix-review' && slug) {
      const model = await launchCopilotTerminal('fix-review', slug);
      if(!model) return;
      post({
        type:'activity',
        message:`Launched Copilot CLI (${model}) to address review findings for ${workItemLabel(slug)}.`,
        kind:'info',
      });
      return;
    }

    if(actionId === 'copilot-fix-rebase' && slug) {
      const model = await launchCopilotTerminal('fix-rebase', slug, report.failureDigest?.path);
      if(!model) return;
      post({
        type:'activity',
        message:`Launched Copilot CLI (${model}) to sync & re-validate ${workItemLabel(slug)}.`,
        kind:'info',
      });
      return;
    }

    if((actionId === 'copy-fix-ci' || actionId === 'copy-fix-review' || actionId === 'copy-fix-rebase') && slug) {
      const role = actionId.replace('copy-', '');
      await launchCopilotTerminal(role, slug, report.failureDigest?.path, true);
      post({type:'activity', message:`Copied ${role} prompt for ${workItemLabel(slug)} to clipboard.`, kind:'info'});
      return;
    }

    const validPhases = new Set([
      'prepare-pr', 'push-pr', 'watch-ci', 'rerun-ci',
      'merge-and-cleanup', 'merge-only', 'cleanup', 'cleanup-merged', 'rebase',
    ]);
    if(!validPhases.has(actionId)) return;

    const args = ['deliver', '--orchestrate', '--phase', actionId, '--expected-subject', report.subject];
    if(slug && actionId !== 'cleanup-merged') args.push('--work-item', slug);
    if(report.deliverySubject?.pr?.number && actionId !== 'cleanup-merged') {
      args.push('--pr', String(report.deliverySubject.pr.number));
    }
    if(actionId === 'prepare-pr' && typeof closureValue === 'string') {
      const m = /^(close|keep):([1-9]\d*)$/.exec(closureValue);
      if(m) {
        args.push(m[1] === 'close' ? '--close-issue' : '--keep-issue-open', m[2]);
      }
    }
    const labelMap = {
      'prepare-pr': `Pushing ${report.deliverySubject?.branch || 'branch'}, creating PR & watching CI…`,
      'push-pr': `Pushing update to PR #${report.deliverySubject?.pr?.number || ''} & watching CI…`,
      'watch-ci': `Watching required CI checks on PR #${report.deliverySubject?.pr?.number || ''}…`,
      'rerun-ci': `Re-running failed CI jobs & watching PR #${report.deliverySubject?.pr?.number || ''}…`,
      'merge-and-cleanup': `Squash-merging PR #${report.deliverySubject?.pr?.number || ''} & finalizing local checkout…`,
      'merge-only': `Squash-merging PR #${report.deliverySubject?.pr?.number || ''}…`,
      'cleanup': 'Syncing main, deleting work branch & archiving spec…',
      'cleanup-merged': 'Cleaning up all merged deliveries…',
      'rebase': `Syncing ${report.deliverySubject?.branch || 'branch'} with origin/main & re-validating…`,
    };
    runStream(args, labelMap[actionId] || 'Running delivery phase…');
  }

  const listener = panel.webview.onDidReceiveMessage(async msg => {
    if(disposed || !msg || typeof msg.type !== 'string') return;
    if(msg.type === 'ready') {
      loadStatus(selectedWorkItem, loaded => {
        if(autoReviewQueued) {
          autoReviewQueued = false;
          const slug = validSlug(loaded.deliverySubject?.workItem) || selectedWorkItem;
          if(slug) startStreamedReview(slug);
        }
      });
      return;
    }
    if(msg.type === 'cancel') {
      stopActive();
      currentReport = null;
      allowedLinks = [];
      allowedArtifacts = [];
      post({type:'error', message:'Operation cancelled locally. Click Refresh Status to inspect live state.'});
      return;
    }
    if(msg.type === 'refresh') {
      loadStatus(msg.workItem);
      return;
    }
    if(msg.type === 'selectTicket') {
      const next = validSlug(msg.workItem);
      if(next) {
        selectedWorkItem = next;
        loadStatus(selectedWorkItem);
      }
      return;
    }
    if(msg.type === 'runAction' && typeof msg.actionId === 'string') {
      const next = validSlug(msg.workItem);
      if(next) selectedWorkItem = next;
      try {
        await handleAction(msg.actionId, msg.closure);
      } catch(err) {
        post({type:'error', message:err instanceof Error ? err.message : 'Action failed.'});
      }
      return;
    }
    if(msg.type === 'openLink' && typeof msg.key === 'string') {
      const entry = allowedLinks.find(item => item.key === msg.key);
      if(!entry) return;
      try {
        await verifyRoot();
        if(!disposed) await vscode.env.openExternal(vscode.Uri.parse(entry.url));
      } catch {
        post({type:'error', message:'Unable to open verified GitHub link.'});
      }
      return;
    }
    if(msg.type === 'openArtifact' && typeof msg.key === 'string') {
      const art = allowedArtifacts.find(item => item.key === msg.key);
      if(!art) return;
      try {
        await verifyRoot();
        if(art.fullPath) {
          const commonOut = await deps.command('git', ['rev-parse', '--git-common-dir'], root);
          if(!commonOut?.ok) throw new Error('Git common directory unavailable');
          const failuresRoot = path.join(path.resolve(root, commonOut.value), 'project-forge', 'failures');
          if(fs.lstatSync(art.fullPath).isSymbolicLink()) throw new Error('Digest symlink refused');
          const resolved = fs.realpathSync(art.fullPath);
          const resolvedRoot = fs.realpathSync(failuresRoot);
          if(!contained(resolvedRoot, resolved) || !fs.statSync(resolved).isFile()) {
            throw new Error('Digest path is outside the failures directory');
          }
          await vscode.commands.executeCommand('markdown.showPreview', vscode.Uri.file(resolved));
          return;
        }
        const target = safeFile(root, art.relative);
        if(!target) throw new Error('Artifact file is unavailable');
        await vscode.commands.executeCommand('projectForge.openReviewArtifact', {path:target});
      } catch(err) {
        post({type:'error', message:err instanceof Error ? err.message : 'Unable to open artifact preview.'});
      }
    }
  });

  const entry = {
    panel,
    selectWorkItem(slug, runReviewNow = false) {
      selectedWorkItem = slug;
      if(!activeRun) {
        loadStatus(selectedWorkItem, () => {
          if(runReviewNow) startStreamedReview(slug);
        });
      }
    },
    triggerReview() {
      const slug = validSlug(currentReport?.deliverySubject?.workItem) || selectedWorkItem;
      if(slug && !activeRun) startStreamedReview(slug);
    },
    onExternalChange() {
      if(disposed || activeRun) return;
      if(pendingCiFix) {
        const watched = pendingCiFix;
        loadStatus(watched.workItem, fresh => {
          const newHead = fresh?.deliverySubject?.head || '';
          if(newHead && newHead !== watched.priorHead) {
            pendingCiFix = null;
            if(fresh.cockpitState === 'PR_NEEDS_PUSH' && fresh.risk !== 'elevated') {
              const args = [
                'deliver', '--orchestrate', '--phase', 'push-pr',
                '--expected-subject', fresh.subject,
                '--work-item', watched.workItem,
              ];
              if(fresh.deliverySubject?.pr?.number) {
                args.push('--pr', String(fresh.deliverySubject.pr.number));
              }
              runStream(args, `Auto-pushing CI fix (${newHead.slice(0, 10)}) to PR & watching CI…`);
            }
          }
        });
        return;
      }
      loadStatus(selectedWorkItem);
    },
    dispose() {
      panel.dispose();
    },
  };

  panels.set(root, entry);
  panel.onDidDispose(() => {
    disposed = true;
    stopActive();
    listener.dispose();
    panels.delete(root);
  });

  panel.webview.html = renderDeliveryCockpitHtml();
  return panel;
}
function workspaceArtifacts(root, pattern) {
  const directory=artifactDirectory(root);
  if(!directory) return [];
  try {
    return fs.readdirSync(directory,{withFileTypes:true})
      .filter(entry=>pattern.test(entry.name))
      .map(entry=>'.project-forge/'+entry.name)
      .filter(relative=>Boolean(safeFile(root,relative)))
      .sort();
  } catch {return [];}
}
const workspaceSpecs=root=>workspaceArtifacts(root,specName);
const workspaceBlockers=root=>workspaceArtifacts(root,blockerName);
function previewArtifact(root, relative) {
  const [directory,name,extra]=relative.split('/');
  if(directory!=='.project-forge'||!name||extra!==undefined||
     !(specName.test(name)||blockerName.test(name))||!artifactDirectory(root)) return undefined;
  return safeFile(root,relative);
}
function artifactFingerprint(root, relative) {
  const target=previewArtifact(root,relative);
  if(!target) return undefined;
  const canonical=fs.realpathSync(target);
  if(!contained(root,canonical)||!fs.lstatSync(canonical).isFile()) return undefined;
  return {target:canonical,digest:createHash('sha256').update(fs.readFileSync(canonical)).digest('hex')};
}
function workItemFromSpec(relative) {
  const name=path.posix.basename(relative);
  if(name.toLowerCase()==='spec.md') return undefined;
  const match=/^spec-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$/i.exec(name);
  if(!match) return undefined;
  const slug=match[1];
  if(/^[1-9]\d*$/.test(slug)) return slug;
  return /^(?:fb|en)-[a-z0-9]+(?:-[a-z0-9]+)*$/i.test(slug)?slug.toUpperCase():undefined;
}
function workItemFromBranch(branch) {
  if(typeof branch!=='string'||!branch.startsWith('work/')||/[\r\n]/.test(branch)) return undefined;
  const suffix=branch.slice(5);
  if(!suffix) return undefined;
  const issue=/^(?:issue-)?([1-9]\d*)(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?$/i.exec(suffix);
  if(issue) return issue[1];
  const named=/^((?:fb|en)-\d+)(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?$/i.exec(suffix);
  if(named) return named[1].toLowerCase();
  return suffix;
}
function workItemLabel(subject) {
  if(/^[1-9]\d*$/.test(subject)) return '#'+subject;
  if(/^(?:fb|en)-[a-z0-9]+(?:-[a-z0-9]+)*$/i.test(subject)) return subject.toUpperCase();
  return subject;
}
function safeDeliverySlug(value) {
  if(typeof value !== 'string') return undefined;
  const slug=value.toLowerCase();
  return /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug) ||
    /^pf-update-\d+(?:\.\d+){2}(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?$/.test(slug)
    ? slug : undefined;
}
function validDeliveryReceipt(value,name) {
  if(!value||typeof value!=='object'||Array.isArray(value)||
     value.schemaVersion!==1||typeof value.subject!=='string'||
     safeDeliverySlug(value.subject)!==value.subject||
     name!==value.subject+'.json'||typeof value.repo!=='string'||
     typeof value.branch!=='string'||!/^work\/[^\r\n]+$/.test(value.branch)||
     typeof value.base!=='string'||!/^[0-9a-f]{40,64}$/.test(value.base)||
     typeof value.head!=='string'||!/^[0-9a-f]{40,64}$/.test(value.head)||
     !['light','standard','elevated'].includes(value.risk)||
     !Array.isArray(value.scope)||value.scope.some(item=>typeof item!=='string')) return false;
  if(value.kind==='package-update'||value.subject.startsWith('pf-update-')&&value.subject.includes('.')) {
    if(value.kind!=='package-update'||
       !/^pf-update-\d+(?:\.\d+){2}(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?$/.test(value.subject)||
       value.branch!=='work/project-forge-update-'+value.subject.slice('pf-update-'.length)||
       value.risk!=='standard'||value.spec!==null||
       typeof value.integrity!=='string'||!/^sha512-[A-Za-z0-9+/]{86}==$/.test(value.integrity)) return false;
  }
  const spec=value.spec;
  return spec===null||(spec&&typeof spec==='object'&&!Array.isArray(spec)&&
    typeof spec.path==='string'&&/^\.project-forge\/spec[^/]*\.md$/i.test(spec.path)&&
    typeof spec.sha256==='string'&&/^[0-9a-f]{64}$/.test(spec.sha256));
}
function optionalStat(target) {
  try {return fs.lstatSync(target);}
  catch(error) {
    if(error?.code==='ENOENT'||error?.code==='ENOTDIR') return undefined;
    throw error;
  }
}
function repositoryFromOrigin(origin) {
  if(typeof origin!=='string') return undefined;
  const raw=origin.trim();
  const url=/^(?:https:\/\/github\.com\/|ssh:\/\/git@github\.com\/)([\w.-]+\/[\w.-]+?)(?:\.git)?\/?$/i.exec(raw);
  if(url) return url[1];
  const scp=/^git@github\.com:([\w.-]+\/[\w.-]+?)(?:\.git)?$/i.exec(raw);
  return scp?.[1];
}
async function localDeliveryReceipt(root,execute) {
  await rootGit(root,execute);
  const git=async (...args)=>requireValue(await execute('git',args,root),'Local Git evidence unavailable');
  const branchResult=await execute('git',['symbolic-ref','--quiet','--short','HEAD'],root);
  const branch=branchResult?.ok?branchResult.value:undefined;
  const head=await git('rev-parse','--verify','HEAD');
  if(!workItemFromBranch(branch)||!/^[0-9a-f]{40,64}$/.test(head)) return undefined;
  const origin=await execute('git',['remote','get-url','origin'],root);
  const repo=(origin?.ok&&repositoryFromOrigin(origin.value))||'local';
  const commonValue=await git('rev-parse','--git-common-dir');
  const common=path.resolve(root,commonValue);
  const commonInfo=optionalStat(common);
  if(!commonInfo||commonInfo.isSymbolicLink()||!commonInfo.isDirectory()) return undefined;
  const directory=path.join(common,'project-forge','receipts');
  for(const parent of [path.join(common,'project-forge'),directory]) {
    const info=optionalStat(parent);
    if(!info||info.isSymbolicLink()||!info.isDirectory()) return undefined;
  }
  let entries;
  try {entries=fs.readdirSync(directory,{withFileTypes:true});}
  catch(error) {
    if(error?.code==='ENOENT'||error?.code==='ENOTDIR') return undefined;
    throw error;
  }
  const matches=[];
  for(const entry of entries) {
    if(!entry.name.endsWith('.json')||entry.isSymbolicLink()) continue;
    const receiptPath=path.join(directory,entry.name);
    if(!contained(directory,receiptPath)) continue;
    const info=optionalStat(receiptPath);
    if(!info||info.isSymbolicLink()||!info.isFile()) continue;
    let text;
    try {text=fs.readFileSync(receiptPath,'utf8');}
    catch(error) {
      if(error?.code==='ENOENT') continue;
      throw error;
    }
    let value;
    try {value=JSON.parse(text);}
    catch(error) {
      if(error instanceof SyntaxError) continue;
      throw error;
    }
    if(validDeliveryReceipt(value,entry.name)&&value.repo.toLowerCase()===repo.toLowerCase()&&
       value.branch===branch&&value.head===head) matches.push(value);
  }
  return matches.length===1?matches[0]:undefined;
}
function readObject(root,relative) {
  const target=safeFile(root,relative);
  if (!target) return undefined;
  try {const v=JSON.parse(fs.readFileSync(target,'utf8'));return v && typeof v==='object'&&!Array.isArray(v)?v:undefined;}
  catch {return undefined;}
}
async function coreBaselineStatus(root,runCheck) {
  const baseline=readObject(root,'CORE_BASELINE.json');
  const schema=baseline?.schemaVersion;
  const helper=Number.isInteger(schema)&&schema>=2
    ?'tools/project-forge-package/check-managed-baselines.py'
    :Number.isInteger(schema)&&schema===1
      ?'tools/project-forge-core/check-core-baseline.py':undefined;
  if(!helper||!safeFile(root,helper)) return {status:'UNAVAILABLE',helper};
  const result=await runCheck(root,helper,['--root',root]);
  return {status:result?.ok===true?'PASS':'UNAVAILABLE',helper};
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
const archifyLauncher=root=>isSource(root)?'packages/core/tools/setup_maintenance/archify.py':'tools/project-forge-setup/archify.py';
function learningSkill(root,skill) {
  const candidates=['.agents/skills/','.github/skills/',...(isSource(root)?['packages/core/core/skills/']:[])];
  return candidates.some(prefix=>safeFile(root,prefix+skill+'/SKILL.md'));
}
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
  if(learning) {
    const visualize=learningSkill(root,'visualize');
    const launcher=safeFile(root,archifyLauncher(root));
    for(const skill of LEARNING_SKILLS) if(learningSkill(root,skill))
      choices.push({label:'/'+skill,description:'AI-assisted · copy explicit skill command',skill});
    if(visualize)
      choices.push({label:'Visualize Architecture',description:'AI-assisted · copy /visualize',skill:'visualize'});
    if(launcher) {
      choices.push({label:'Open Generated Artifacts',description:'Offline WSL viewer · no AI',visualization:'artifacts'},
        {label:'Visualization Setup',description:'Check or change optional Archify setup · no AI',visualization:'setup'});
    }
    if(visualize||launcher) {
      choices.push({label:'Visualize Changes',description:'Unavailable · planned in Stage 5',visualization:'later'},
        {label:'Architecture Diagnosis',description:'Unavailable · planned in Stage 5',visualization:'later'});
    }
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
const releaseHelper='tools/dev/forge.py';
const releaseCockpit='tools/dev/release_cockpit.cjs';
const SOURCE_ORIGIN_DIGESTS=new Set([
  '8273c444c836068920d8b1c6e83815451c617092ecccee4fa04959ec00f211f5',
  '374c601b0ca9f24710a375895d31e6860c2454cb09984a4517ec55ee02299c2a',
  '8f3b6d5a7d7784e4c48846250258a0b6ae03600e3bb4c5417f0766db2b2cac4a',
  '0d69012a90123714f099a11c0e0235301792a2f1a7da1bb1165ab90131de1b0c',
  'e1ccabd4631b3c1345ac03cb621c39090e9ae0a6919208503c32b7945c01cc36',
  '54824127596b2154ccd7fd149b58dc0372e2b8973b4d98e884693a145cbc3dc6',
]);
function isSourceOrigin(value) {
  return typeof value==='string'&&value.length<=120&&
    SOURCE_ORIGIN_DIGESTS.has(createHash('sha256').update(value).digest('hex'));
}
function releaseAvailable(root) {
  return isSource(root)&&Boolean(safeFile(root,releaseHelper))&&Boolean(safeFile(root,releaseCockpit));
}
function releaseGateUrl(report) {
  const url=report.urls?.humanGate;
  if(typeof url!=='string') return undefined;
  if(['OWNER_OIDC_DISPATCH','OWNER_VERIFY_RECOVERY'].includes(report.humanGate)&&
      url==='https://github.com/mriekki/project-forge-platform/actions/workflows/npm-publish.yml') return url;
  if(report.humanGate==='CONTROL_PLANE_PROTECTED_CHANGE'&&
      /^https:\/\/github\.com\/mriekki\/project-forge-control-plane\/pull\/[1-9]\d*$/.test(url)) return url;
  throw Error('Release helper returned an unexpected owner gate URL');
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
async function chooseSpecPath(specs, vscode, requested) {
  if (requested !== undefined) {
    if (!specs.includes(requested)) throw Error('Workspace spec is unavailable or not contained in this Project');
    return requested;
  }
  if (!specs.length) throw Error('No workspace spec is available');
  const choices = specs.map(relative => ({label:relative,relative}));
  return (await vscode.window.showQuickPick(
    choices,{placeHolder:'Select the exact workspace spec'},
  ))?.relative;
}

const USAGE_REFRESH_MS=60_000;
const USAGE_STATUS_PREFERENCE='projectForge.console.usageStatusRoot';
const USAGE_ATTRIBUTION_OPTOUT='projectForge.console.issueAttributionOptOut';
const USAGE_SETUP_CHOICES={
  attribution:{label:'Issue cost attribution',
    detail:'Installs local hooks and keeps bounded, pseudonymous usage metadata in private workstation SQLite.'},
  bar:{label:'Copilot usage status bar',
    detail:'Read-only observed Copilot tokens and approximate cost; does not require Issue attribution.'},
};
const ATTRIBUTION_SETUP_STATES=new Map([
  ['unset',['disabled']],['disabled',['disabled']],['enabled',['enabled','hook-missing','hook-conflict']],
  ['unknown',['unavailable']],
]);
function nativeRemoteWsl(vscode) {
  return vscode.env?.remoteName==='wsl'&&process.platform==='linux'&&/microsoft/i.test(os.release());
}
function usageMetric(value) {
  return value===null||(typeof value==='number'&&Number.isFinite(value)&&value>=0);
}
function usageCounts(metric,calls) {
  return metric&&usageMetric(metric.value)&&Number.isSafeInteger(metric.known)&&
    Number.isSafeInteger(metric.missing)&&metric.known>=0&&metric.missing>=0&&
    metric.known+metric.missing===calls&&
    (metric.known===0)===(metric.value===null);
}
function validUsageTotals(value, maxCalls=10_000) {
  if(!value||!Number.isSafeInteger(value.calls)||value.calls<0||value.calls>maxCalls||
     !usageMetric(value.tokens)||!usageMetric(value.usdEquivalent)||
     !usageMetric(value.cacheHitPercent)||(value.cacheHitPercent!==null&&value.cacheHitPercent>100)||
     typeof value.tokensComplete!=='boolean') return false;
  return ['input','output','cache_read','cache_write','nano_aiu'].every(k=>usageCounts(value[k],value.calls))&&
    value.tokensComplete===Boolean(value.calls&&value.input.known===value.calls&&value.output.known===value.calls)&&
    (value.usdEquivalent===null)===(value.nano_aiu.value===null);
}
function parseUsageSummary(raw) {
  if(typeof raw!=='string'||raw.length>24_000) throw Error('Usage summary unavailable');
  const value=JSON.parse(raw);
  const iso=/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/;
  if(value?.schemaVersion!==1||value.scope!=='exact-workspace'||value.period!=='today'||
     !['ok','no-observations'].includes(value.status)||!iso.test(value.start)||!iso.test(value.through)||
     !Number.isFinite(Date.parse(value.start))||!Number.isFinite(Date.parse(value.through))||
     Date.parse(value.start)>Date.parse(value.through)||
     typeof value.timezone!=='string'||!/^[A-Za-z0-9+:_ /-]{1,40}$/.test(value.timezone)||
     !validUsageTotals(value.totals)||(value.status==='ok')!==Boolean(value.totals.calls)||
     !Array.isArray(value.models)||value.models.length>7||
     !value.models.every(m=>validUsageTotals(m)&&typeof m.model==='string'&&/^[a-z0-9.\- ]{1,48}$/.test(m.model))||
     (value.latestSessionToday!==null&&!validUsageTotals(value.latestSessionToday)))
    throw Error('Unsupported usage summary');
  return value;
}
function compactTokens(value) {
  if(value===null) return 'tokens unavailable';
  if(value>=1e6) return (value/1e6).toFixed(value>=10e6?0:1).replace(/\.0$/,'')+'M tokens';
  if(value>=1000) return (value/1000).toFixed(value>=10000?0:1).replace(/\.0$/,'')+'k tokens';
  return String(value)+' tokens';
}
function estimatedUsd(value) {
  return value===null?'cost unavailable':value>0&&value<0.005?'~<$0.01':'~$'+value.toFixed(2);
}
// Use the recorded wall clock and explicit offset, not the viewer's timezone.
// A DST transition can give midnight and the observation different offsets.
function usageDisplayTime(value) {
  const match=typeof value==='string'&&/^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d{1,6})?(Z|[+-]\d\d:\d\d)$/.exec(value);
  if(!match||!Number.isFinite(Date.parse(value))) return null;
  const [,year,month,day,hour,minute,second,offset]=match;
  const y=Number(year),m=Number(month),d=Number(day),h=Number(hour);
  const days=[31,(y%4===0&&(y%100!==0||y%400===0))?29:28,31,30,31,30,31,31,30,31,30,31];
  if(m<1||m>12||d<1||d>days[m-1]||h>23||Number(minute)>59||Number(second)>59) return null;
  const date=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][m-1]+' '+d+', '+year;
  return {date,time:(h%12||12)+':'+minute+' '+(h<12?'AM':'PM'),
    offset:offset==='Z'||offset==='+00:00'||offset==='-00:00'?'UTC':'UTC'+offset};
}
function usageObservationPeriod(summary) {
  const from=usageDisplayTime(summary.start),to=usageDisplayTime(summary.through);
  const zone=to&&typeof summary.timezone==='string'&&/^[A-Za-z0-9+:_ /-]{1,40}$/.test(summary.timezone)&&
    summary.timezone!=='local'?summary.timezone:to?.offset;
  const changed=from&&to&&from.offset!==to.offset;
  const endZone=changed&&zone!==to.offset?zone+' ('+to.offset+')':zone;
  const last=to?to.time+' '+endZone:'unavailable';
  if(!from||!to||Date.parse(summary.start)>Date.parse(summary.through))
    return {period:'unavailable',last,valid:false};
  const first=from.date+' · '+from.time+(changed?' '+from.offset:'');
  const sameDay=from.date===to.date;
  return {period:first+(sameDay?'–':' – '+to.date+' · ')+last,last,valid:true};
}
function usagePartial(t) {
  return t.calls>0&&(!t.tokensComplete||t.nano_aiu.missing>0);
}
function usageSubtotal(t) {
  return compactTokens(t.tokens)+' · '+estimatedUsd(t.usdEquivalent)+(usagePartial(t)?' (partial)':'');
}
function usageCoverage(t) {
  if(!t.calls) return ['No observed calls; coverage not applicable.'];
  const known=k=>t[k].known+'/'+t.calls;
  if(['input','output','nano_aiu','cache_read','cache_write'].every(k=>t[k].missing===0))
    return [t.calls+' calls; complete coverage (input, output, cost and cache).'];
  return [t.calls+' calls observed.',
    'Input known '+known('input')+' · output known '+known('output'),
    'Cost known '+known('nano_aiu'),
    'Cache read known '+known('cache_read')+' · cache write known '+known('cache_write')];
}
function usageStatusPresentation(summary,state,scopeName) {
  const strong=text=>({text,bold:true});
  const groups=[];
  const group=(...rows)=>groups.push(rows.map(row=>{
    const entry=typeof row==='string'?{text:row}:row;
    return {...entry,text:entry.text.replace(/\s+/g,' ').trim()};
  }));
  group(strong('Project Forge — Observed Copilot usage'),'Workspace: '+scopeName);
  const finish=text=>{
    group('Observed Copilot only; estimated USD, not billed charges. Excludes unobserved Copilot, ChatGPT and Codex activity.',
      'Click to open Usage & Cost Flags.');
    return {text,groups,lines:groups.flat().map(row=>row.text)};
  };
  if(!summary) {
    const reason=state==='paused'?'paused':state==='loading'?'loading':'unavailable';
    group(strong('Today — workspace total'),reason);
    if(reason!=='loading') group(strong('Attention'),
      reason==='paused'?'Observation paused; no previous result available.':'Observation unavailable; no total can be reported.');
    return finish('$(graph) Copilot usage: '+reason);
  }

  const t=summary.totals,empty=summary.status==='no-observations';
  const previous=state==='stale'||state==='paused';
  const subtitle=empty?'no observed usage':usageSubtotal(t);
  const prefix=state==='stale'?'Copilot last observed (stale)':state==='paused'?'Copilot last observed (paused)':'Copilot today (observed)';
  const latest=empty?null:summary.latestSessionToday;
  group(strong('Latest observed workspace session ('+(previous?'recorded day':'today')+' portion)'),
    latest?strong(usageSubtotal(latest)):empty?'No observed session.':'Unavailable or ambiguous.',
    'The latest observed session is not necessarily active.');
  group(strong(previous?'Previous — workspace total':'Today — workspace total'),strong(subtitle));

  const observation=usageObservationPeriod(summary);
  const concerns=[];
  if(previous) concerns.push('Observation '+state+'; current usage has not been refreshed.');
  if(!observation.valid) concerns.push('Observation time unavailable or invalid.');
  if(!empty) {
    if(!latest) concerns.push('Latest observed session unavailable or ambiguous.');
    if(!t.tokensComplete) concerns.push('Token coverage incomplete; total may be understated.');
    if(t.nano_aiu.missing) concerns.push('Cost missing for '+t.nano_aiu.missing+' of '+t.calls+' calls; estimate may be understated.');
    if(t.cache_read.missing||t.cache_write.missing) concerns.push('Cache coverage incomplete; see counts below.');
    if(latest&&usagePartial(latest)) concerns.push('Latest session has partial token or cost coverage.');
  }
  if(concerns.length) group(strong('Attention'),...concerns,'Open Usage & Cost Flags for details.');
  group('Period: '+observation.period,'Last observed: '+observation.last);

  if(!empty) {
    group(strong('Usage breakdown'),'Input: '+compactTokens(t.input.value),'Output: '+compactTokens(t.output.value));
    if(summary.models.length) group(strong('By model'),...summary.models.map(model=>model.model+': '+usageSubtotal(model)));
    group(strong('Cache'),'Read: '+compactTokens(t.cache_read.value)+' · write: '+compactTokens(t.cache_write.value),
      'Hit rate: '+(t.cacheHitPercent===null?'unavailable':t.cacheHitPercent.toFixed(1)+'%'),
      'Cache counters are not added to total input/output.');
  }
  group(strong('Coverage'),...usageCoverage(t));
  if(latest&&usagePartial(latest)) group(strong('Latest session coverage'),...usageCoverage(latest));
  return finish('$(graph) '+prefix+': '+subtitle);
}

// Independent of the minute-based status bar. The user explicitly selects
// one Issue in one verified repository; no native chat/branch guessing.
function issueUsageNumber(value) {
  return Number.isSafeInteger(value)&&value>0&&value<=2147483647;
}
function validAttributionTotals(value) {
  if(!validUsageTotals(value,1_000_000)||!Number.isSafeInteger(value.sessions)||
     value.sessions<0||value.sessions>value.calls||Boolean(value.calls)!==Boolean(value.sessions)) return false;
  if(!value.calls) return value.firstObserved===null&&value.lastObserved===null;
  return Boolean(usageDisplayTime(value.firstObserved)&&usageDisplayTime(value.lastObserved))&&
    Date.parse(value.firstObserved)<=Date.parse(value.lastObserved);
}
function parseIssueUsage(raw,repository,issue=null) {
  const invalid=()=>{throw Error('Unsupported or out-of-scope Issue usage report');};
  if(typeof raw!=='string'||raw.length>512_000) invalid();
  let value;
  try {value=JSON.parse(raw);} catch {invalid();}
  if(!value||value.repository!==repository) invalid();
  if(value.status==='disabled') return {status:'disabled'};
  if(value.schemaVersion!==1||value.scope!==(issue===null?'repository':'issue')||value.issue!==issue||
     !['ok','partial'].includes(value.status)||!validAttributionTotals(value.totals)||
     value.retentionDays!==180||value.eventCapacity!==1_000_000||
     !value.refresh||!['ok','partial','disabled','native-unavailable','retry','capacity','unavailable-or-busy',
       'hook-ready','hook-conflict','hook-missing','hook-unavailable','hook-disabled'].includes(value.refresh.status)) invalid();
  const c=value.coverage;
  if(!c||c.scope!=='repository'||c.completeProviderCoverage!==false||
     !['observedCalls','attributedCalls','unattributedCalls','conflictingCalls'].every(k=>
       Number.isSafeInteger(c[k])&&c[k]>=0&&c[k]<=value.eventCapacity)||
     c.attributedCalls+c.unattributedCalls!==c.observedCalls||c.conflictingCalls>c.unattributedCalls||
     (issue===null?value.totals.calls!==c.observedCalls:value.totals.calls>c.attributedCalls)) invalid();
  if(!Array.isArray(value.workspaceCoverage)||value.workspaceCoverage.length!==1) invalid();
  const w=value.workspaceCoverage[0];
  if(w?.repository!==repository||
     !['enrolledWorkspaces','refreshedWorkspaces','pendingWorkspaces'].every(k=>Number.isSafeInteger(w[k])&&w[k]>=0)||
     w.enrolledWorkspaces<1||w.refreshedWorkspaces>w.enrolledWorkspaces||w.pendingWorkspaces>w.enrolledWorkspaces||
     (w.oldestRefresh!==null&&!usageDisplayTime(w.oldestRefresh))) invalid();
  const labels={
    models:r=>typeof r.model==='string'&&/^[a-z0-9.\-]{1,48}$/.test(r.model),
    phases:r=>r.phase===null||['analyze','plan','implement','review','unblock','deliver','work','mixed','unknown'].includes(r.phase),
    sessions:r=>typeof r.session==='string'&&/^session-[0-9a-f]{16}$/.test(r.session),
    issues:r=>r.repo===repository&&(r.issue===null||issueUsageNumber(r.issue))&&(issue===null||r.issue===issue),
  };
  for(const [name,validLabel] of Object.entries(labels)) {
    const rows=value[name];
    if(!Array.isArray(rows)||rows.length>50||typeof value[name+'Truncated']!=='boolean'||
       !rows.every(r=>validAttributionTotals(r)&&r.calls>0&&r.calls<=value.totals.calls&&validLabel(r))||
       rows.reduce((sum,r)=>sum+r.calls,0)>value.totals.calls) invalid();
  }
  const numbers=value.issues.map(r=>r.issue);
  if(new Set(numbers).size!==numbers.length) invalid();
  return value;
}
function issueUsageDetail(report) {
  const total=report.totals,c=report.coverage,w=report.workspaceCoverage[0];
  const lines=[
    report.repository+'#'+report.issue+' — observed Copilot cost so far',
    total.calls?usageSubtotal(total):'No attributed observations in the retained data; cost unknown.',
    total.sessions+' observed associated sessions · '+total.calls+' attributed calls',
    'Observation period (UTC): '+(total.calls?total.firstObserved+' – '+total.lastObserved:'unavailable'),
    'Retained history: '+report.retentionDays+' days; '+report.eventCapacity.toLocaleString('en-US')+' event capacity.',
    'Refresh: '+report.status+' ('+report.refresh.status+'); only the selected workspace was reconciled.',
    'Repository coverage: '+c.attributedCalls+' attributed / '+c.observedCalls+' observed calls; '+
      c.unattributedCalls+' unattributed ('+c.conflictingCalls+' conflicting). These are repository-wide, not Issue totals.',
    'Workspaces: '+w.refreshedWorkspaces+'/'+w.enrolledWorkspaces+' previously refreshed; '+w.pendingWorkspaces+' pending.',
    'Other opted-in workspaces may be stale. Oldest recorded refresh: '+(w.oldestRefresh||'unavailable'),
    ...usageCoverage(total),
    'Observed Copilot only, approximate USD—not billed charges or total engineering cost. ChatGPT, Codex and unobserved usage are excluded.',
  ];
  for(const [name,key] of [['models','model'],['phases','phase'],['sessions','session']]) {
    lines.push('',name[0].toUpperCase()+name.slice(1)+':');
    for(const row of report[name]) lines.push('  '+(row[key]||'unknown')+' — '+usageSubtotal(row)+' · '+row.calls+' calls');
    if(report[name+'Truncated']) lines.push('  Additional breakdown rows omitted; totals include them.');
    if(!report[name].length) lines.push('  No observations.');
  }
  return lines;
}

const ISSUE_USAGE_MARKER = '<!-- project-forge-issue-cost-summary:v1 -->';
const ISSUE_USAGE_COMMENT_HEADING = '### Observed Copilot Issue cost';
function issueUsageComment(report) {
  const total=report.totals;
  if(!total?.calls) return null;
  const usd=total.usdEquivalent;
  const cost=usd===null?'unknown':usd>0&&usd<0.0001?'< $0.0001':'~$'+usd.toFixed(4);
  const tokens=total.tokens===null?'unknown':total.tokens.toLocaleString('en-US');
  const incomplete=report.status!=='ok'||report.refresh.status!=='ok'||
    report.workspaceCoverage[0].pendingWorkspaces>0;
  return [
    ISSUE_USAGE_MARKER, ISSUE_USAGE_COMMENT_HEADING, '',
    `- Approximate USD: ${cost}${usd!==null&&total.nano_aiu.missing?' (partial)':''}`,
    `- Tokens: ${tokens}${total.tokens!==null&&!total.tokensComplete?' (partial)':''}`,
    `- Observed associated sessions: ${total.sessions}; attributed calls: ${total.calls}`,
    `- Observed dates (UTC): ${new Date(total.firstObserved).toISOString().slice(0,10)} to ${new Date(total.lastObserved).toISOString().slice(0,10)}`,
    '',
    ...(incomplete?['Local reconciliation is incomplete; the subtotal may be stale or partial.']:[]),
    'The subtotal may not include the latest observations.',
    'Retained, attributed Copilot observations only. Unobserved or unattributed usage and other providers are excluded, not zero. This is not billed cost or total engineering cost.',
  ].join('\n');
}

async function issueUsageGitHub(root, execute, method, endpoint, extra=[], body) {
  const result=await execute('gh',['api','--hostname','github.com','--method',method,endpoint,...extra],root,15000,body);
  const failure=method==='GET'?'GitHub Issue summary verification failed':
    'Comment write could not be verified; inspect the Issue before trying again';
  if(!result.ok) throw Error(failure);
  try {return JSON.parse(result.value);} catch {throw Error(failure);}
}

async function issueUsageTarget(root, execute, repository, issue) {
  const get=endpoint=>issueUsageGitHub(root,execute,'GET',endpoint);
  const repo=await get('repos/'+repository), owner=await get('user');
  if(!repo||repo.private!==true||repo.visibility!=='private'||repo.owner?.type!=='User'||
     !Number.isSafeInteger(repo.id)||repo.id<=0||!Number.isSafeInteger(owner?.id)||owner.id<=0||
     owner.id!==repo.owner.id||typeof owner.login!=='string'||
     owner.login.toLowerCase()!==repository.split('/')[0]||
     typeof repo.full_name!=='string'||repo.full_name.toLowerCase()!==repository)
    throw Error('Publishing requires the authenticated personal owner of this private GitHub repository');
  const endpoint=`repos/${repo.full_name}/issues/${issue}`;
  const url=`https://github.com/${repo.full_name}/issues/${issue}`;
  const apiUrl=`https://api.github.com/${endpoint}`;
  const item=await get(endpoint);
  if(!item||item.pull_request!==undefined||item.number!==issue||
     !Number.isSafeInteger(item.id)||item.id<=0||item.html_url!==url||
     item.repository_url!==`https://api.github.com/repos/${repo.full_name}`)
    throw Error('A genuine Issue in the verified private repository is required');
  if(!Number.isSafeInteger(item.comments)||item.comments<0||item.comments>2000)
    throw Error('Managed comment discovery is incomplete; nothing was written');
  const pages=await issueUsageGitHub(root,execute,'GET',endpoint+'/comments?per_page=100',['--paginate','--slurp']);
  if(!Array.isArray(pages)||!pages.length||pages.length>20||pages.some(page=>!Array.isArray(page)||page.length>100))
    throw Error('Managed comment discovery is incomplete; nothing was written');
  const comments=pages.flat();
  if(comments.length!==item.comments||comments.some(comment=>typeof comment?.body!=='string'||
     !Number.isSafeInteger(comment.id)||comment.id<=0)||new Set(comments.map(comment=>comment.id)).size!==comments.length)
    throw Error('Managed comment discovery is incomplete; nothing was written');
  const matches=comments.filter(comment=>comment.body.includes(ISSUE_USAGE_MARKER));
  const existing=matches[0];
  if(matches.length>1||(existing&&(!existing.body.startsWith(ISSUE_USAGE_MARKER+'\n'+ISSUE_USAGE_COMMENT_HEADING+'\n')||
     !verifiedIssueUsageComment(existing,owner.id,apiUrl,url))))
    throw Error('An ambiguous or foreign managed comment exists; nothing was written');
  return {repoId:repo.id,ownerId:owner.id,ownerLogin:owner.login,issueId:item.id,endpoint,apiUrl,url,
    comment:existing?{id:existing.id,body:existing.body,updated:existing.updated_at}:null};
}

function verifiedIssueUsageComment(comment, ownerId, apiUrl, issueUrl) {
  return Number.isSafeInteger(comment?.id)&&comment.id>0&&comment.user?.id===ownerId&&
    comment.issue_url===apiUrl&&comment.html_url===`${issueUrl}#issuecomment-${comment.id}`&&
    typeof comment.updated_at==='string'&&Number.isFinite(Date.parse(comment.updated_at));
}

async function withIssueUsagePublishGuard(target, publish) {
  const parent=path.join(os.homedir(),'.project-forge');
  if(typeof process.getuid!=='function'||!path.isAbsolute(parent))
    throw Error('Local Issue summary publish guard unavailable');
  fs.mkdirSync(parent,{recursive:true,mode:0o700});
  if(fs.realpathSync(parent)!==parent) throw Error('Local Issue summary publish guard unavailable');
  const root=path.join(parent,'issue-cost-publish');
  fs.mkdirSync(root,{recursive:true,mode:0o700});
  const directory=fs.lstatSync(root);
  if(!directory.isDirectory()||directory.uid!==process.getuid()||(directory.mode&0o077)!==0)
    throw Error('Local Issue summary publish guard unavailable');
  const lock=path.join(root,`issue-cost-${target.repoId}-${target.issueId}.lock`);
  let fd;
  try {fd=fs.openSync(lock,'wx',0o600);}
  catch(error) {
    if(error.code!=='EEXIST') throw error;
    throw Error(`Issue summary publication is active. If no window is publishing, inspect the Issue and then remove the stale lock ${lock}`);
  }
  try {return await publish();}
  finally {
    try {fs.closeSync(fd);}
    finally {fs.unlinkSync(lock);}
  }
}

function activateUsageStatusBar(context,vscode,{getScope,readSummary,clock=Date.now,schedule=setTimeout,cancel=clearTimeout}) {
  if(!context.workspaceState||!context.globalState||!vscode.window.createStatusBarItem||!vscode.window.onDidChangeWindowState)
    return null;
  const item=vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 10);
  item.name='Project Forge: Copilot Usage';
  item.command=prefix+'usageFlags';
  let disposed=false, timer=null, epoch=0, current=null, lastAttempt=-Infinity, inFlight=false, last=null, failed=false;
  const stopTimer=()=>{if(timer!==null){cancel(timer);timer=null;}};
  const focus=()=>vscode.window.state?.focused===true;
  const preferenceKey=scope=>USAGE_STATUS_PREFERENCE+'.'+scope.key;
  function preference(scope) {
    const value=context.globalState.get(preferenceKey(scope));
    if(value===true||value===false)return value;
    if(context.workspaceState.get(USAGE_STATUS_PREFERENCE)===scope.key)return true;
    return undefined;
  }
  const eligible=()=>{
    const scope=getScope();
    return scope&&preference(scope)===true?scope:null;
  };
  function render(scope,state) {
    if(!scope||disposed){item.hide();return;}
    if(last) {
      const now=new Date(clock());
      const today=[now.getFullYear(),String(now.getMonth()+1).padStart(2,'0'),String(now.getDate()).padStart(2,'0')].join('-');
      if(last.start.slice(0,10)!==today&&state!=='paused')state='stale';
    }
    const detail=usageStatusPresentation(last,state,scope.name);
    item.text=detail.text;
    // Only static Markdown formatting. All values go through appendText;
    // disable command, HTML and icon interpretation of workspace/store text.
    if(vscode.MarkdownString) {
      const tooltip=new vscode.MarkdownString();
      tooltip.isTrusted=false;
      tooltip.supportHtml=false;
      tooltip.supportThemeIcons=false;
      detail.groups.forEach((rows,i)=>{
        if(i) tooltip.appendMarkdown('\n\n');
        rows.forEach((row,j)=>{
          if(j) tooltip.appendMarkdown('  \n');
          if(row.bold) tooltip.appendMarkdown('**');
          // appendText preserves spaces as nonbreaking spaces in VS Code.
          // Separate escaped words with static ordinary spaces for narrow hovers.
          row.text.split(' ').forEach((word,k)=>{
            if(k) tooltip.appendMarkdown(' ');
            tooltip.appendText(word);
          });
          if(row.bold) tooltip.appendMarkdown('**');
        });
      });
      item.tooltip=tooltip;
    } else item.tooltip=detail.groups.map(rows=>rows.map(row=>row.text).join('\n')).join('\n\n');
    item.show();
  }
  function align() {
    const scope=eligible();
    const key=scope?.key??null;
    if(key!==current) {
      ++epoch;current=key;last=null;failed=false;
    }
    return scope;
  }
  function queue() {
    stopTimer();
    if(disposed||!eligible()||!focus()||inFlight)return;
    const delay=Math.max(0,USAGE_REFRESH_MS-(clock()-lastAttempt));
    timer=schedule(()=>{timer=null;void sync();},delay);
  }
  async function sync() {
    stopTimer();
    const scope=align();
    if(disposed||!scope){item.hide();return;}
    if(!focus()){render(scope,'paused');return;}
    render(scope,failed?'stale':last?'ready':inFlight?'loading':'unavailable');
    if(inFlight)return;
    if(clock()-lastAttempt<USAGE_REFRESH_MS){queue();return;}
    const generation=epoch;
    const valid=()=>!disposed&&generation===epoch&&eligible()?.key===scope.key&&focus();
    inFlight=true;lastAttempt=clock();
    render(scope,last?(failed?'stale':'ready'):'loading');
    try {
      const result=await readSummary(scope,valid);
      if(valid()){
        if(!result?.ok)throw Error('Usage summary unavailable');
        last=parseUsageSummary(result.value);failed=false;
        render(scope,'ready');
      }
    } catch {
      if(valid()){failed=true;render(scope,last?'stale':'unavailable');}
    } finally {
      inFlight=false;
      if(!disposed)queue();
    }
  }
  const changed=()=>{
    ++epoch;
    void sync();
  };
  const listeners=[vscode.window.onDidChangeWindowState(changed),
    vscode.workspace.onDidChangeWorkspaceFolders(changed)];
  if(vscode.workspace.onDidGrantWorkspaceTrust)listeners.push(vscode.workspace.onDidGrantWorkspaceTrust(changed));
  const controller={
    preference,
    async fromSetup(scope,selected) {
      if(disposed||getScope()?.key!==scope.key) throw Error('Status bar workspace changed');
      const current=preference(scope);
      if(current!==undefined)return current?'already on; unchanged':'paused; unchanged';
      await context.globalState.update(preferenceKey(scope),selected);
      changed();
      if(disposed||getScope()?.key!==scope.key||preference(scope)!==selected)
        throw Error('Status bar preference was not verified');
      return selected?'preference saved; check the bar for observations':'not enabled; choice saved';
    },
    async toggle() {
      const scope=getScope();
      if(!scope)throw Error('Usage status requires a trusted, single Project Forge workspace');
      const enabled=preference(scope)!==true;
      await context.globalState.update(preferenceKey(scope),enabled);
      if(!enabled&&context.workspaceState.get(USAGE_STATUS_PREFERENCE)===scope.key)
        await context.workspaceState.update(USAGE_STATUS_PREFERENCE,undefined);
      changed();
      return enabled;
    },
    dispose() {
      disposed=true;++epoch;stopTimer();
      for(const listener of listeners)listener.dispose();
      item.dispose();
    }
  };
  context.subscriptions.push(controller);
  void sync();
  return controller;
}

function activateConsole(context, vscode, deps) {
  const {command, checkoutEvidence, workspaceSource, githubOrigin, deliveryCommand:runDeliveryCommand} = deps;
  const channel = vscode.window.createOutputChannel('Project Forge Developer Console');
  const emitter = new vscode.EventEmitter();
  const busy = new Set();
  const folders = () => (vscode.workspace.workspaceFolders || []).filter(f => isProject(f.uri.fsPath));
  const allowed = folder => vscode.workspace.isTrusted === true && folders().some(f => sameFolder(f,folder));
  async function releaseSource(folder) {
    const root=folder.uri.fsPath;
    if(!allowed(folder)||!releaseAvailable(root)) return false;
    const [raw,effective]=await Promise.all([
      command('git',['config','--get-all','remote.origin.url'],root),
      command('git',['remote','get-url','origin'],root),
    ]);
    return allowed(folder)&&raw.ok&&effective.ok&&isSourceOrigin(raw.value)&&isSourceOrigin(effective.value);
  }
  const notify = msg => { void vscode.window.showInformationMessage('Project Forge: '+msg); };
  const refuse = msg => vscode.window.showWarningMessage('Project Forge: '+msg);
  const refresh = () => emitter.fire();
  const getTasks = () => vscode.tasks.fetchTasks();
  const deliveryPanels = new Map();
  context.subscriptions.push({dispose(){
    for(const entry of deliveryPanels.values()) entry.dispose();
    deliveryPanels.clear();
  }});
  const notifyDeliveryPanels = root => {
    try {deliveryPanels.get(root)?.onExternalChange?.();} catch {}
  };
  const specWatchers = new Map();
  const receiptWatchers = new Map();
  function updateSpecWatchers() {
    const activeFolders=folders();
    const activeRoots=new Set(activeFolders.map(folder=>folder.uri.fsPath));
    for(const [root,handle] of specWatchers) if(!activeRoots.has(root)) {
      handle.dispose();
      specWatchers.delete(root);
    }
    if(typeof vscode.workspace.createFileSystemWatcher!=='function'||
       typeof vscode.RelativePattern!=='function') return;
    for(const folder of activeFolders) {
      const root=folder.uri.fsPath;
      if(specWatchers.has(root)) continue;
      const handles=[], pending=new Map(), fingerprints=new Map();
      const dispose=()=>{
        for(const handle of handles) handle.dispose();
        for(const timer of pending.values()) clearTimeout(timer);
        pending.clear();
        fingerprints.clear();
      };
      const clear=relative=>{
        clearTimeout(pending.get(relative));
        pending.delete(relative);
        fingerprints.delete(relative);
      };
      const update=async (relative, seed=false)=>{
        pending.delete(relative);
        if(!allowed(folder)) return;
        try {
          const fingerprint=artifactFingerprint(root,relative);
          if(!fingerprint) {clear(relative);return;}
          const {target,digest}=fingerprint;
          const previous=fingerprints.get(relative);
          fingerprints.set(relative,fingerprint);
          if(seed||(previous?.target===target&&previous.digest===digest)) return;
          if(vscode.workspace.getConfiguration?.('projectForge.console',folder.uri)?.get('autoOpenSpecs',true)===false) return;
          await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
        } catch {
          channel.appendLine('Ticket Markdown preview unavailable; use the manual artifact action to retry.');
        }
      };
      try {
        for(const pattern of ['.project-forge','.project-forge/spec*.md','.project-forge/blocker*.md','.project-forge/review*.md']) {
          const watcher=vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(folder,pattern));
          const listeners=[watcher];
          handles.push({dispose(){for(const listener of listeners) listener?.dispose?.();}});
          const change=uri=>{
            refresh();
            notifyDeliveryPanels(root);
            if(pattern==='.project-forge'||pattern==='.project-forge/review*.md'||!uri?.fsPath||!allowed(folder)) return;
            const relative=path.relative(root,uri.fsPath).split(path.sep).join('/');
            if(!previewArtifact(root,relative)) return;
            clearTimeout(pending.get(relative));
            pending.set(relative,setTimeout(()=>void update(relative),120));
          };
          listeners.push(watcher.onDidChange(change),watcher.onDidCreate(change),watcher.onDidDelete(uri=>{
            refresh();
            notifyDeliveryPanels(root);
            if(pattern==='.project-forge') {
              for(const relative of [...pending.keys(),...fingerprints.keys()]) clear(relative);
            } else if(uri?.fsPath) clear(path.relative(root,uri.fsPath).split(path.sep).join('/'));
          }));
        }
        if(allowed(folder)) for(const relative of [...workspaceSpecs(root),...workspaceBlockers(root)])
          void update(relative,true);
        specWatchers.set(root,{dispose});
      } catch {
        dispose();
        channel.appendLine('Ticket Markdown watcher unavailable; refresh the Console to inspect artifacts.');
      }
    }
  }
  context.subscriptions.push({dispose(){
    for(const handle of specWatchers.values()) handle.dispose();
    specWatchers.clear();
  }});
  updateSpecWatchers();
  async function updateReceiptWatchers(activeFolders=folders()) {
    const activeRoots=new Set(activeFolders.map(folder=>folder.uri.fsPath));
    for(const [root,state] of receiptWatchers) if(!activeRoots.has(root)) {
      for(const watcher of state.handles) watcher.close();
      receiptWatchers.delete(root);
    }
    for(const folder of activeFolders) {
      const root=folder.uri.fsPath;
      let state=receiptWatchers.get(root);
      if(!state) {
        state={paths:new Set(),handles:[]};
        receiptWatchers.set(root,state);
      }
      try {
        const git=async (...args)=>requireValue(await command('git',args,root),'Local Git watcher evidence unavailable');
        const common=path.resolve(root,await git('rev-parse','--git-common-dir'));
        const gitDir=path.resolve(root,await git('rev-parse','--git-dir'));
        const headFile=path.resolve(root,await git('rev-parse','--git-path','HEAD'));
        const watchCandidate=candidate=>{
          if(!contained(common,candidate)) return;
          let current=candidate;
          while(contained(common,current)) {
            const info=optionalStat(current);
            if(info&&!info.isSymbolicLink()&&info.isDirectory()) {
              if(!state.paths.has(current)) {
                const watcher=fs.watch(current,{persistent:false},()=>{
                  refresh();
                  notifyDeliveryPanels(root);
                  void updateReceiptWatchers(folders());
                });
                state.paths.add(current);
                state.handles.push(watcher);
              }
              break;
            }
            if(current===common) break;
            current=path.dirname(current);
          }
        };
        for(const candidate of [common,path.join(common,'project-forge'),
          path.join(common,'project-forge','receipts'),gitDir,path.dirname(headFile)]) {
          watchCandidate(candidate);
        }
        const branchResult=await command('git',['symbolic-ref','--quiet','--short','HEAD'],root);
        const branch=branchResult?.ok?branchResult.value:undefined;
        if(workItemFromBranch(branch)) {
          const refResult=await command('git',['rev-parse','--git-path','refs/heads/'+branch],root);
          if(refResult?.ok) watchCandidate(path.dirname(path.resolve(root,refResult.value)));
        }
      } catch {
        channel.appendLine('Local delivery shortcut refresh watcher unavailable; use Console Refresh to recheck.');
      }
    }
  }
  context.subscriptions.push({dispose(){
    for(const state of receiptWatchers.values()) for(const watcher of state.handles) watcher.close();
    receiptWatchers.clear();
  }});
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
    if (action === 'deliver') roots = roots.filter(f => Boolean(safeFile(f.uri.fsPath,
      isSource(f.uri.fsPath) ? 'tools/dev/forge.py' : 'tools/project-forge-core/forge_cli.py')));
    if (action === 'platformRelease') {
      const verified=await Promise.all(roots.map(releaseSource));
      roots=roots.filter((_folder,index)=>verified[index]);
    }
    if (LOCAL_DEPLOY_ACTIONS.has(action)) roots = roots.filter(f=>rolloutAvailable(f.uri.fsPath));
    if (action === 'openSpec') roots = roots.filter(f => workspaceSpecs(f.uri.fsPath).length>0);
    if (action === 'copyUnblock') roots = roots.filter(f => workspaceBlockers(f.uri.fsPath).length>0);
    if (action === 'workflowCheatSheet') roots = roots.filter(f => Boolean(safeFile(f.uri.fsPath, 'WORKFLOW.md')));
    if (!roots.length) throw Error(LOCAL_DEPLOY_ACTIONS.has(action) ? 'Dedicated rollout declaration or Core helper unavailable' :
      action === 'deliver' ? 'Delivery helper unavailable' :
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
    const selected=await vscode.window.showQuickPick(choices,{placeHolder:learning?'Open learning resources, copy a skill or use offline visualization':'Open Project documentation'});
    if(!selected) return;
    ensureSelected(folder);
    if(selected.skill) {
      if(!documentationChoices(root,true).some(c=>c.skill===selected.skill)) throw Error('Learning skill changed; retry');
      await vscode.env.clipboard.writeText('/'+selected.skill);
      await notify('Skill copied. Paste into your chosen AI assistant only if wanted; this may consume tokens.');
      return;
    }
    if(selected.visualization==='later') {
      notify(`${selected.label} is not available yet.`);
      return;
    }
    if(selected.visualization==='setup') {
      await visualizationSetup(folder);
      return;
    }
    if(selected.visualization==='artifacts') {
      await openGeneratedArtifact(folder);
      return;
    }
    const target=safeFile(root,selected.relative);
    if(!target) throw Error('Documentation unavailable or moved');
    await vscode.commands.executeCommand('projectForge.openReviewArtifact',{path:target});
  }
  function visualizationWorkspace(folder) {
    ensureSelected(folder);
    if(!nativeRemoteWsl(vscode))
      throw Error('Visualization setup and offline artifacts require a native VS Code WSL workspace.');
    const root=fs.realpathSync(folder.uri.fsPath);
    const target=safeFile(root,archifyLauncher(root));
    if(!target) throw Error('The declared Archify launcher is unavailable in this Project.');
    return {root,target:fs.realpathSync(target)};
  }
  async function archify(folder,scope,args,timeout=15000) {
    const now=visualizationWorkspace(folder);
    if(now.root!==scope.root||now.target!==scope.target) throw Error('Visualization workspace or launcher changed; reopen the picker.');
    let stdout;
    try {
      ({stdout}=await (deps.archifyExec||execFileAsync)('/usr/bin/python3',['-B',scope.target,...args],{
        cwd:scope.root,encoding:'utf8',timeout,maxBuffer:MAX_OUTPUT,
      }));
    } catch(error) {
      let failed;
      try {failed=JSON.parse(error.stderr);} catch {}
      const detail=failed?.status==='failed'&&typeof failed.error==='string'&&failed.error.length<=1400
        ? ': '+failed.error.replace(/[\x00-\x1f\x7f]+/g,' ')
        : '';
      throw Error('Archify '+args[0]+' failed'+detail+'.');
    }
    try {return JSON.parse(stdout);} catch {throw Error('Archify returned invalid status.');}
  }
  async function visualizationSetup(folder) {
    const scope=visualizationWorkspace(folder);
    const before=await archify(folder,scope,['status']);
    if(before?.status==='unsupported-host') throw Error('Archify is not supported on this execution host.');
    if(before?.status==='conflict') throw Error('Archify cache conflicts with the pinned setup; no changes made.');
    if(!['absent','present-unverified'].includes(before?.status)||!/^\d+\.\d+\.\d+$/.test(before.version)||
       !/^[0-9a-f]{64}$/.test(before.pinSha256)||typeof before.path!=='string'||!path.isAbsolute(before.path))
      throw Error('Archify did not return a valid pin and cache status.');
    const absent=before.status==='absent';
    const action=absent?'Install':'Verify / Update';
    const choice=await vscode.window.showInformationMessage(
      `Archify ${before.version}: ${absent?'not installed':'present, not verified'}`,
      {modal:true,detail:`${action} the pinned version at ${before.path}. ${absent?'This may download the official release.':'The launcher verifies the cached version before reporting it current.'}`},
      action,
    );
    if(choice!==action) return;
    const now=await archify(folder,scope,['status']);
    if(!now||['status','version','path','pinSha256'].some(key=>before[key]!==now[key]))
      throw Error('Archify pin or cache state changed; request setup again.');
    const done=await archify(folder,scope,[absent?'install':'update','--confirm','--expect-pin',before.pinSha256],120000);
    if(done?.status!==(absent?'installed':'current')||done.version!==before.version||
       done.pinSha256!==before.pinSha256||done.path!==before.path)
      throw Error('Archify setup did not confirm the selected pin.');
    notify(`Archify ${done.version}: ${absent?'installed':'verified current'}. Render and viewer prerequisites are checked when used.`);
  }
  async function openGeneratedArtifact(folder) {
    const scope=visualizationWorkspace(folder);
    const result=await archify(folder,scope,['list-artifacts','--repo-root',scope.root]);
    if(result?.status!=='listed'||!/^[0-9a-f]{40}$/.test(result.revision)||!Array.isArray(result.artifacts)
       ||!Number.isSafeInteger(result.rejected)||result.rejected<0)
      throw Error('Archify did not return a valid artifact list.');
    const digest=/^[0-9a-f]{64}$/;
    const id=/^[0-9a-f]{32}$/;
    const artifactTypes=new Set(['architecture','workflow','sequence','dataflow','lifecycle','erd','class','tree','timeline','waterfall']);
    if(result.artifacts.some(row=>!row||row.revision!==result.revision||!artifactTypes.has(row.type)||
       typeof row.title!=='string'||!/^[^\x00-\x1f\x7f]{1,120}$/u.test(row.title)||!id.test(row.id)||!digest.test(row.sha256))||
       new Set(result.artifacts.map(row=>row.id)).size!==result.artifacts.length)
      throw Error('Archify returned malformed or ambiguous artifact identities.');
    if(result.rejected) await refuse(`${result.rejected} Archify output(s) failed verification and will not be shown.`);
    if(!result.artifacts.length) {
      notify('No verified Archify artifacts for this workspace revision. Render one explicitly with /visualize.');
      return;
    }
    const choices=result.artifacts.map(row=>({label:row.title,description:`${row.type} · ${row.id.slice(0,8)}`,detail:row.revision,row}));
    const selected=await vscode.window.showQuickPick(choices,{placeHolder:'Select a verified diagram to open offline'});
    if(!selected) return;
    const {row}=selected;
    const closed=await archify(folder,scope,['open-artifact','--repo-root',scope.root,'--id',row.id,'--revision',row.revision,'--sha256',row.sha256],0);
    if(closed?.status!=='closed'||['id','type','title','revision','sha256'].some(key=>row[key]!==closed[key]))
      throw Error('Offline viewer did not confirm the selected Archify artifact.');
  }
  async function python(root,relative,args,timeout=15000) {
    const target=safeFile(root,relative);
    if(!target) return {ok:false,error:'Supported helper not present'};
    const executable=process.platform==='win32'?'python':'python3';
    return command(executable,['-B',target,...args],root,timeout);
  }
  async function updateWorkflow(root,args) {
    const target=safeFile(root,'tools/project-forge-core/forge_cli.py');
    if(!target) throw Error('Update helper unavailable');
    const executable=process.platform==='win32'?'python':'python3';
    let output;
    try {
      const result=await (deps.updateExec||execFileAsync)(executable,['-B',target,'update-workflow',...args],{
        cwd:root,encoding:'utf8',timeout:1800000,maxBuffer:MAX_OUTPUT,windowsHide:true,
        env:{...process.env,GH_PROMPT_DISABLED:'1',GIT_TERMINAL_PROMPT:'0',GH_NO_UPDATE_NOTIFIER:'1'},
      });
      output=result.stdout;
    } catch(error) {
      let failure;
      try {failure=JSON.parse(error.stdout);} catch {}
      const steps=['observe','prepare_branch','apply_package','migrate_consumer','apply_readiness','verify_update','commit_and_receipt'];
      if(failure?.status==='FAILED'&&steps.includes(failure.failedStep)) {
        const completed=Array.isArray(failure.completedSteps)
          ? failure.completedSteps.filter(step=>steps.includes(step)) : [];
        channel.appendLine(`Update interrupted at ${failure.failedStep}; completed: ${completed.join(', ')||'none'}.`);
        channel.show(true);
        throw Error(`Update interrupted at ${failure.failedStep}; inspect status and retry the same version and integrity.`);
      }
      throw Error('Update failed or was interrupted; inspect update-workflow --status --json before retrying.');
    }
    try {return JSON.parse(output);} catch {throw Error('Update response is invalid');}
  }
  async function localDeploy(folder,stop) {
    const root=folder.uri.fsPath, helper='tools/project-forge-core/forge_cli.py';
    const common=['deploy','local','--json',...(stop?['--stop']:[])];
    if(!stop) {
      channel.appendLine('Preparing one declared local build and read-only inspections. The enrolled runtime and data will not change before confirmation.');
      channel.show(true);
    }
    const prepared=await python(root,helper,[...common,'--prepare'],1800000);
    ensureSelected(folder);
    if(!prepared.ok) throw Error('Local rollout preparation refused; verify the installed kit and LOCAL_ROLLOUT.json');
    const plan=JSON.parse(prepared.value);
    const detail=rolloutConfirmation(plan,stop);
    const action=stop?'Stop Local':'Deploy Local';
    if(await vscode.window.showWarningMessage(detail,{modal:true},action)!==action) return;
    ensureSelected(folder);
    const result=await python(root,helper,[...common,'--apply','--expected-state',plan.expectedState,
      ...(stop?[]:['--no-build','--image',plan.successorImage])],1800000);
    ensureSelected(folder);
    if(!result.ok) throw Error(action+' failed or was refused; run the local CLI for structured step evidence');
    const evidence=JSON.parse(result.value);
    if(evidence.failedStep||evidence.state!==(stop?'enrolled-stopped':'ready'))
      throw Error(action+' did not verify completion');
    await notify(stop?'Exact enrolled app stopped':'Exact enrolled successor returned HTTPS 200');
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
  async function initializeBacklog(folder) {
    const root=folder.uri.fsPath;
    const manifestFile=safeFile(root,'PROJECT_BOOTSTRAP.json');
    if(isSource(root)||!manifestFile) return;
    const actionNeeded=message=>{
      channel.appendLine('Initial GitHub backlog: '+message);
      channel.show(true);
    };
    let manifest;
    try {manifest=JSON.parse(fs.readFileSync(manifestFile,'utf8'));}
    catch {actionNeeded('generated manifest unavailable; inspect /setup status.');return;}
    if(manifest?.schemaVersion!==2||manifest.state!=='generated'||
        manifest.generation?.workItemSource!=='github-issues') return;
    ensureSelected(folder);
    const source=await workspaceSource(root);
    if(source.error||source.source!=='github-issues') {
      actionNeeded('tracker authority is unavailable or differs from the generated manifest; reconcile before initialization.');
      return;
    }
    const relative='tools/project-forge-core/forge_cli.py';
    const previewArgs=['sync-issues','--initialize','--dry-run','--json'];
    const result=await python(root,relative,previewArgs,180000);
    ensureSelected(folder);
    let preview;
    try {if(result.ok) preview=JSON.parse(result.value);} catch {}
    const expectedRepo=manifest.project?.repository;
    const validId=id=>typeof id==='string'&&/^(FB|EN)-[A-Z0-9]+(?:-[A-Z0-9]+)*$/.test(id);
    if(preview?.status!=='DRY_RUN'||preview.remoteObserved!==true||preview.writes!==false||
        typeof expectedRepo!=='string'||typeof preview.repo!=='string'||
        preview.repo.toLowerCase()!==expectedRepo.toLowerCase()||
        !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(preview.repo)||
        !/^[a-f0-9]{64}$/.test(preview.planSha256)||typeof preview.createLabel!=='boolean'||
        !Array.isArray(preview.items)||!preview.items.every(row=>row&&validId(row.id)&&['create','preserved'].includes(row.action))||
        new Set(preview.items.map(row=>row.id)).size!==preview.items.length) {
      actionNeeded('preview unavailable or invalid; run sync-issues --initialize --dry-run --json in the selected Project, or update the installed package.');
      return;
    }
    const missing=preview.items.filter(row=>row.action==='create').map(row=>row.id);
    if(preview.counts?.create!==missing.length||preview.counts?.preserved!==preview.items.length-missing.length) {
      actionNeeded('preview counts are invalid; inspect the create-only preview.');return;
    }
    if(!missing.length) {
      actionNeeded('all approved initial Issues already exist (open or closed).');
      await vscode.commands.executeCommand('projectForge.refreshWorkItemStatus');
      return;
    }
    const answer=await vscode.window.showWarningMessage(
      'Initialize '+missing.length+' missing initial GitHub Issue(s) in '+preview.repo+'? '+
      missing.join(', ')+(preview.createLabel?' (also create missing v1 label)':'')+
      '. Existing open and closed Issues will not be edited.',
      {modal:true},'Initialize Issues');
    if(answer!=='Initialize Issues') {
      actionNeeded('not initialized; rerun Setup when ready. No Issues were created.');return;
    }
    ensureSelected(folder);
    const applied=await python(root,relative,
      ['sync-issues','--initialize','--apply','--expected-plan',preview.planSha256,'--json'],600000);
    ensureSelected(folder);
    let report;
    try {if(applied.ok) report=JSON.parse(applied.value);} catch {}
    if(report?.status!=='APPLIED'||report.planSha256!==preview.planSha256||
        report.repo!==preview.repo||!Array.isArray(report.items)||
        report.items.length!==preview.items.length||
        !report.items.every(row=>row&&row.action==='preserved'&&validId(row.id)&&Number.isInteger(row.issueNumber)&&row.issueNumber>0)||
        new Set(report.items.map(row=>row.id)).size!==preview.items.length||
        !preview.items.every(row=>report.items.some(verified=>verified.id===row.id))) {
      actionNeeded('not verified; remote writes may have succeeded. Rerun Setup to preview before retrying.');
      return;
    }
    actionNeeded('verified '+report.items.length+' approved initial Issues.');
    await vscode.commands.executeCommand('projectForge.refreshWorkItemStatus');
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
      const baseline=await coreBaselineStatus(root,python);
      lines.push('Local Core baseline: '+(baseline.status==='PASS'
        ?'PASS ('+(baseline.helper.includes('managed')?'managed':'legacy schema 1')+' check exit 0)'
        :'action needed or unavailable; schema-appropriate checker required'));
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
  async function openSpec(rootPath,relative) {
    const folder=await selectedShortcutFolder(rootPath,'openSpec');
    if(!folder) return;
    const selected=await chooseSpecPath(workspaceSpecs(folder.uri.fsPath),vscode,relative);
    if(!selected) return;
    const target=workspaceSpecs(folder.uri.fsPath).includes(selected)
      ?safeFile(folder.uri.fsPath,selected):undefined;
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
  async function copyImplementWorkItem(rootPath,relative) {
    const folder=await selectedShortcutFolder(rootPath,'openSpec');
    if(!folder) return;
    const selected=await chooseSpecPath(workspaceSpecs(folder.uri.fsPath),vscode,relative);
    if(!selected) return;
    if(!workspaceSpecs(folder.uri.fsPath).includes(selected)) throw Error('Workspace spec is unavailable or changed');
    ensureSelected(folder);
    const slug=workItemFromSpec(selected);
    const commandText='/implement-work-item'+(slug?' '+slug:'');
    await vscode.env.clipboard.writeText(commandText);
    await vscode.window.showInformationMessage('Copied "'+commandText+'". No AI was invoked.');
  }
  async function copyUnblock(rootPath,relative) {
    const folder=await selectedShortcutFolder(rootPath,'copyUnblock');
    if(!folder) return;
    const root=folder.uri.fsPath;
    if(relative===undefined) {
      relative=(await vscode.window.showQuickPick(
        workspaceBlockers(root).map(value=>({label:value})),{placeHolder:'Select the exact workspace blocker'}
      ))?.label;
      if(!relative) return;
    }
    ensureSelected(folder);
    if(!workspaceBlockers(root).includes(relative)) throw Error('Workspace blocker is unavailable or changed');
    const slug=blockerName.exec(path.posix.basename(relative))[1].toLowerCase();
    await vscode.env.clipboard.writeText('/unblock '+slug);
    await notify('Copied "/unblock '+slug+'". No AI was invoked.');
  }
  async function launchCopilotForFolder(folder,role,slug,digestPath,copyOnly=false) {
    ensureSelected(folder);
    const root=folder.uri.fsPath;
    if(!/^[a-z0-9]+(?:-[a-z0-9]+)*$/i.test(slug||'')) throw Error('Invalid work-item identifier');
    const sourceRepo=isSource(root);
    const relative=sourceRepo?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py';
    if(!safeFile(root,relative)) throw Error('Workflow CLI helper unavailable');
    const copilotBin=resolveCopilotCommand(deps);
    const cliArgs=['copilot-args',role];
    if(sourceRepo&&/^\d+$/.test(slug)) cliArgs.push('--issue',slug);
    else cliArgs.push(slug);
    if(typeof digestPath==='string'&&digestPath) cliArgs.push('--digest-path',digestPath);
    cliArgs.push('--json');
    const resolveSpec=async extra=>{
      const res=await python(root,relative,[...cliArgs,...extra],15000);
      ensureSelected(folder);
      if(!res.ok) throw Error('Unable to resolve Copilot CLI arguments');
      let parsed;
      try {parsed=JSON.parse(res.value);} catch {throw Error('Invalid Copilot CLI specification');}
      if(!parsed||!Array.isArray(parsed.args)||typeof parsed.model!=='string') {
        throw Error('Incomplete Copilot CLI specification');
      }
      return parsed;
    };
    let spec=await resolveSpec([]);
    if(copyOnly||!copilotBin) {
      const text=String(spec.fallbackCommand||spec.prompt||'');
      await vscode.env.clipboard.writeText(text);
      notify(`Copied "${text}". Install GitHub Copilot CLI for 1-click terminal execution.`);
      return;
    }
    if(typeof vscode.window.createTerminal!=='function') {
      throw Error('Terminal host unavailable for Copilot CLI');
    }
    const roleTitle={
      implement:'Implement',
      unblock:'Unblock',
      'fix-ci':'CI Fix',
      'fix-review':'Review Fix',
      'fix-rebase':'Rebase Sync',
    }[role]||role;
    let selection=[];
    if(Array.isArray(spec.choices)&&spec.choices.length>1) {
      const picked=await vscode.window.showQuickPick(
        spec.choices.map((model,index)=>({label:model,description:index===0?'default':'',model})),
        {placeHolder:`Select the model for ${roleTitle} ${workItemLabel(slug)}`},
      );
      ensureSelected(folder);
      if(!picked) return;
      selection=['--model',picked.model];
    }
    spec=await resolveSpec([...selection,'--record-launch']);
    const terminal=vscode.window.createTerminal({
      name:`Forge ${roleTitle} ${workItemLabel(slug)} (${spec.model})`,
      cwd:root,
      shellPath:copilotBin,
      shellArgs:spec.args,
    });
    terminal.show(false);
    return spec.model;
  }
  async function runImplement(rootPath,relative) {
    const folder=await selectedShortcutFolder(rootPath,'openSpec');
    if(!folder) return;
    const selected=await chooseSpecPath(workspaceSpecs(folder.uri.fsPath),vscode,relative);
    if(!selected) return;
    if(!workspaceSpecs(folder.uri.fsPath).includes(selected)) throw Error('Workspace spec is unavailable or changed');
    const slug=workItemFromSpec(selected);
    if(!slug) throw Error('Ticket-scoped spec-<id>.md required to launch Run Implementation');
    await launchCopilotForFolder(folder,'implement',slug.toLowerCase());
  }
  async function runUnblock(rootPath,relative) {
    const folder=await selectedShortcutFolder(rootPath,'copyUnblock');
    if(!folder) return;
    const root=folder.uri.fsPath;
    if(relative===undefined) {
      relative=(await vscode.window.showQuickPick(
        workspaceBlockers(root).map(value=>({label:value})),{placeHolder:'Select the exact workspace blocker'}
      ))?.label;
      if(!relative) return;
    }
    ensureSelected(folder);
    if(!workspaceBlockers(root).includes(relative)) throw Error('Workspace blocker is unavailable or changed');
    const slug=blockerName.exec(path.posix.basename(relative))[1].toLowerCase();
    await launchCopilotForFolder(folder,'unblock',slug);
  }
  async function deliver(folder,workItem,autoRunReview=false) {
    const root=folder.uri.fsPath;
    const relative=isSource(root)?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py';
    const helper=safeFile(root,relative);
    if(!helper) throw Error('Delivery helper unavailable');
    async function verifyRoot() {
      ensureSelected(folder);
      await rootGit(root,command);
      ensureSelected(folder);
    }
    await verifyRoot();
    await openDeliveryCockpit({
      vscode,
      root,
      helper,
      channel,
      verifyRoot,
      panels:deliveryPanels,
      deps,
      launchCopilotTerminal:(role,slug,digestPath,copyOnly)=>
        launchCopilotForFolder(folder,role,slug,digestPath,copyOnly),
      finalizeUpdate:version=>updateForge(folder,version),
      initialWorkItem:workItem,
      autoRunReview,
    });
  }
  const releasePanels=new Map();
  context.subscriptions.push({dispose(){
    for(const panel of releasePanels.values()) panel.dispose();
    releasePanels.clear();
  }});
  async function platformRelease(folder) {
    const root=folder.uri.fsPath;
    if(!releaseAvailable(root)) throw Error('Platform Release requires the canonical Source workspace');
    async function verifyRoot() {
      ensureSelected(folder);
      if(!await releaseSource(folder)) throw Error('Platform Release requires the canonical Source origin');
      ensureSelected(folder);
    }
    await verifyRoot();
    const target=safeFile(root,releaseCockpit);
    const helper=safeFile(root,releaseHelper);
    if(!target||!helper) throw Error('Platform Release Cockpit unavailable in workspace');
    const resolved=fs.realpathSync(target);
    if(!contained(root,resolved)) throw Error('Unsafe Platform Release Cockpit path');
    delete require.cache[resolved];
    const mod=require(resolved);
    if(typeof mod?.openReleaseCockpit!=='function') throw Error('Invalid Platform Release Cockpit module');
    await mod.openReleaseCockpit({
      vscode,
      folder,
      root,
      helper,
      channel,
      verifyRoot,
      ensureSelected,
      panels:releasePanels,
      deps,
      createEventParser,
      resolveCopilotCommand,
      openDeliveryCockpitForWorkItem:workItem=>deliver(folder,workItem,false),
    });
  }
  const stableByRoot=new Map();
  const usageHelper=root=>isSource(root)?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py';
  function usageScope() {
    const all=vscode.workspace.workspaceFolders||[];
    if(vscode.workspace.isTrusted!==true||all.length!==1||!allowed(all[0]))return null;
    try {
      const folder=all[0], root=fs.realpathSync(folder.uri.fsPath), helper=usageHelper(root);
      if(!safeFile(root,helper))return null;
      return {key:createHash('sha256').update(root).digest('hex'),root,helper,name:folder.name};
    } catch {return null;}
  }
  const usageStatus=activateUsageStatusBar(context,vscode,{
    getScope:usageScope,
    readSummary:async(scope,valid)=>{
      const top=await command('git',['rev-parse','--show-toplevel'],scope.root,3000);
      if(!valid()||!top.ok||!contained(scope.root,top.value)||!contained(top.value,scope.root))return {ok:false};
      if(!valid())return {ok:false};
      return python(scope.root,scope.helper,['usage','--summary','--json'],5000);
    }
  });
  const attributionOptOut=scope=>USAGE_ATTRIBUTION_OPTOUT+'.'+scope.key;
  async function setupUsageScope(folder) {
    const exactScope=()=>{
      const scope=usageScope();
      return nativeRemoteWsl(vscode)&&usageStatus&&sameFolder(vscode.workspace.workspaceFolders?.[0],folder)&&
        scope?.root===folder.uri.fsPath?scope:null;
    };
    const scope=exactScope();
    if(!scope)return null;
    const {root,helper}=scope;
    if(!isSource(root)&&installedVersion(root)==='Installed package unknown')return null;
    await rootGit(root,command);
    const origin=await command('git',['remote','get-url','origin'],root,3000);
    const repo=origin.ok&&repositoryFromOrigin(origin.value)?.toLowerCase();
    if(!repo||(isSource(root)&&!isSourceOrigin(origin.value))||exactScope()?.key!==scope.key)return null;
    const result=await python(root,helper,['usage','--attribution-setup-status','--json'],5000);
    if(!result.ok||exactScope()?.key!==scope.key)return null;
    let attribution;
    try {attribution=JSON.parse(result.value);} catch {return null;}
    if(attribution?.repository!==repo||!ATTRIBUTION_SETUP_STATES.get(attribution.preference)?.includes(attribution.status))
      return null;
    return {...scope,repo,attribution};
  }
  async function confirmSetup(folder,task) {
    const root=folder.uri.fsPath;
    const title='Run '+task.name+' in this workspace?';
    let scope;
    try {scope=await setupUsageScope(folder);} catch {scope=null;}
    if(!scope) {
      const answer=await vscode.window.showWarningMessage(title,{modal:true,detail:root+
        '\n\nIssue cost attribution and the Copilot usage status bar will not be changed. Usage Setup requires a verified, trusted, single Forge Git workspace on native Remote-WSL.'},'Run Setup');
      return answer==='Run Setup'?{}:null;
    }
    const personal='Personal Workspace', without='Run Without Usage Options';
    const answer=await vscode.window.showWarningMessage('Is this a personal workspace, not work-managed?',
      {modal:true,detail:root+'\n\nOptional local Copilot usage choices are for personal workspaces only.'},personal,without);
    if(answer===without)return {};
    if(answer!==personal)return null;

    const choices=[];
    if(scope.attribution.preference==='unset'&&context.globalState.get(attributionOptOut(scope))!==true)
      choices.push('attribution');
    if(usageStatus.preference(scope)===undefined)choices.push('bar');
    let selected=[];
    if(choices.length) {
      const first='First-Time Usage Setup', unsure='Used Before or Unsure';
      const history=await vscode.window.showWarningMessage('Is this your first usage Setup for the choices without a saved preference?',
        {modal:true,detail:root+'\n\nIf you previously used or disabled a feature, or are unsure, its choice starts unchecked.'},first,unsure);
      if(history!==first&&history!==unsure)return null;
      const items=choices.map(id=>({...USAGE_SETUP_CHOICES[id],id,picked:history===first}));
      const picked=await vscode.window.showQuickPick(items,{canPickMany:true,ignoreFocusOut:true,
        title:'Optional Copilot usage for '+root,placeHolder:'Select either, both, or neither; Escape cancels Setup'});
      if(!picked)return null;
      selected=picked.map(item=>item.id);
    }
    const lines=Object.entries(USAGE_SETUP_CHOICES).map(([id,choice])=>choice.label+': '+
      (!choices.includes(id)?(id==='attribution'&&scope.attribution.preference==='unknown'?'unverified':'unchanged'):
        selected.includes(id)?'enable':'do not enable')+'. '+choice.detail);
    const confirmed=await vscode.window.showWarningMessage(title,{modal:true,detail:
      [root,...lines,'Change later: forge usage --attribution disable or Toggle Copilot Usage Status Bar.'].join('\n\n')},'Run Setup');
    return confirmed==='Run Setup'?{scope,choices,selected}:null;
  }
  async function applyUsageSetup(folder,plan) {
    const {scope,choices,selected}=plan;
    async function verify() {
      const live=await setupUsageScope(folder);
      if(!live||live.key!==scope.key||live.repo!==scope.repo||live.helper!==scope.helper)
        throw Error('Usage Setup scope changed');
      return live;
    }
    let attribution,bar,unverified=false;
    try {
      const live=await verify();
      const {preference,status}=live.attribution;
      if(preference==='unknown'||(preference==='enabled'&&status!=='enabled'))
        throw Error('Issue attribution state unavailable');
      if(preference==='enabled') {
        attribution='already on; unchanged. Installed hooks do not prove execution';
      } else if(preference==='disabled'||context.globalState.get(attributionOptOut(live))===true) {
        attribution='off; saved choice preserved';
      } else if(!choices.includes('attribution')) {
        attribution='not enabled; no selection confirmed';
      } else if(!selected.includes('attribution')) {
        await context.globalState.update(attributionOptOut(live),true);
        attribution='not enabled; choice saved';
      } else {
        const result=await python(live.root,live.helper,['usage','--attribution-setup-enable',live.repo,'--json'],5000);
        const applied=result.ok&&JSON.parse(result.value);
        if(applied?.repository!==live.repo) throw Error('Issue attribution response unverified');
        if(applied.status==='disabled'&&applied.preference==='disabled') {
          attribution='off; saved choice preserved';
        } else if(applied.status==='enabled'&&applied.hook==='ready'&&applied.nativeAcceptance==='required') {
          attribution='hooks installed; native execution unverified';
          unverified=true;
        } else if(applied.status==='enabled'&&applied.hook==='ready'&&applied.preference==='enabled') {
          attribution='already on; unchanged. Installed hooks do not prove execution';
        } else throw Error('Issue attribution result unverified');
      }
    } catch {
      unverified=true;
      attribution='blocked or unverified; check forge usage --attribution status before retrying';
    }
    try {
      const live=await verify();
      bar=choices.includes('bar')?await usageStatus.fromSetup(live,selected.includes('bar')):'unchanged';
    } catch {
      unverified=true;
      bar='blocked or unverified; check Toggle Copilot Usage Status Bar';
    }
    const outcomes=['Issue cost attribution: '+attribution+'.','Copilot usage status bar: '+bar+'.'];
    for(const line of outcomes)channel.appendLine(line);
    channel.show(true);
    if(unverified)await refuse(outcomes.join(' '));
    else await notify(outcomes.join(' '));
  }
  async function usageFlags(folder) {
    ensureSelected(folder);
    const root=folder.uri.fsPath, helper=usageHelper(root);
    if(!safeFile(root,helper)) throw Error('Local Forge usage command unavailable');
    const result=await python(root,helper,['usage'],60000);
    if(!result.ok) throw Error('Usage report unavailable; run the local Forge usage command to inspect its safe error');
    const report=typeof result.value==='string'?result.value.trim():'';
    if(!report||report.length>5000||report.includes('\0')) throw Error('Unsupported or empty Usage & Cost Flags report');
    ensureSelected(folder);
    for(const line of report.split(/\r?\n/)) channel.appendLine(line);
    channel.show(true);
  }

  async function issueUsage(folder) {
    const root=folder.uri.fsPath,helper=usageHelper(root);
    const verify=async()=>{
      ensureSelected(folder);
      await rootGit(root,command);
      const origin=await command('git',['remote','get-url','origin'],root,3000);
      const repo=origin.ok&&repositoryFromOrigin(origin.value)?.toLowerCase();
      ensureSelected(folder);
      if(!repo||!safeFile(root,helper))throw Error('Verified local Forge GitHub workspace required');
      return repo;
    };
    const repo=await verify();
    const read=async(issue=null)=>{
      if(await verify()!==repo)throw Error('Workspace repository changed');
      const args=['usage','--attribution-report','--json'];
      if(issue!==null)args.push('--issue',String(issue));
      const result=await python(root,helper,args,60000);
      if(!result.ok)throw Error('Issue attribution unavailable; check forge usage --attribution status');
      if(await verify()!==repo)throw Error('Workspace repository changed');
      return parseIssueUsage(result.value,repo,issue);
    };
    const report=await read();
    if(report.status==='disabled'){
      await notify('Issue attribution is disabled for this workspace. Enable explicitly with forge usage --attribution enable.');
      return;
    }
    const items=[{label:'$(search) Enter an Issue number…',manual:true}];
    // A verified local receipt is evidence of the delivery subject, not of an
    // active Copilot chat. No branch-name/spec filename fallback.
    let receipt;
    try {receipt=await localDeliveryReceipt(root,command);}
    catch {channel.appendLine('Current delivery shortcut unavailable; select or enter an Issue number.');}
    const current=receipt&&receipt.repo.toLowerCase()===repo&&workItemFromBranch(receipt.branch)===receipt.subject&&
      /^[1-9]\d{0,9}$/.test(receipt.subject)?Number(receipt.subject):null;
    if(issueUsageNumber(current))items.push({label:'$(target) Issue #'+current+' — cost so far',
      description:'Verified current delivery subject',issue:current});
    for(const row of report.issues)if(row.issue!==null&&row.issue!==current)items.push({
      label:'Issue #'+row.issue,description:usageSubtotal(row),detail:row.sessions+' associated sessions',issue:row.issue});
    if(await verify()!==repo)throw Error('Workspace repository changed');
    const selected=await vscode.window.showQuickPick(items,{placeHolder:
      repo+' — '+(report.issuesTruncated?'bounded retained list; enter any Issue number':'select an Issue or enter its number')});
    if(!selected)return;
    let issue=selected.issue;
    if(selected.manual){
      const input=await vscode.window.showInputBox({prompt:'Issue number in '+repo,
        validateInput:value=>/^[1-9]\d{0,9}$/.test(value)&&issueUsageNumber(Number(value))?undefined:'Enter a positive Issue number'});
      if(input===undefined)return;
      if(!/^[1-9]\d{0,9}$/.test(input)||!issueUsageNumber(Number(input))) throw Error('Invalid Issue number');
      issue=Number(input);
    }
    if(!issueUsageNumber(issue))throw Error('Invalid Issue number');
    const detail=await read(issue);
    if(detail.status==='disabled'){await notify('Issue attribution is now disabled');return;}
    if(await verify()!==repo)throw Error('Workspace repository changed');
    for(const line of issueUsageDetail(detail))channel.appendLine(line);
    channel.show(true);
    const body=issueUsageComment(detail);
    if(body) void offerIssueUsagePublish(folder,repo,issue,body,read,verify).catch(error=>
      refuse(error instanceof Error&&!error.code?error.message:'Issue summary publication unavailable; inspect the Issue before retrying'));
  }

  async function offerIssueUsagePublish(folder,repo,issue,body,read,verify) {
    const action='Publish Issue Cost Summary';
    if(await vscode.window.showInformationMessage('Project Forge: Issue cost detail is in Output.',action)!==action) return;
    const root=folder.uri.fsPath;
    const verifyOrigin=async()=>{
      const origin=await command('git',['config','--get-all','remote.origin.url'],root,3000);
      if(!origin.ok||repositoryFromOrigin(origin.value)?.toLowerCase()!==repo||await verify()!==repo)
        throw Error('Workspace repository changed; nothing was written');
    };
    await verifyOrigin();
    const target=await issueUsageTarget(root,command,repo,issue);
    if(target.comment?.body===body) {
      await notify('The managed Issue cost summary is already up to date.');
      return;
    }
    const verb=target.comment?'Update':'Create';
    const confirmation=`${verb} GitHub Comment`;
    const preview=target.comment?`${target.url}#issuecomment-${target.comment.id}`:target.url;
    if(await vscode.window.showWarningMessage(`${confirmation} for ${repo}#${issue}?`,{
      modal:true,detail:`${preview}\nAuthenticated owner: ${target.ownerLogin}\nVisible to everyone with access to this private Issue.\n\n${body}`,
    },confirmation)!==confirmation) return;
    await withIssueUsagePublishGuard(target,async()=>{
      if(issueUsageComment(await read(issue))!==body)
        throw Error('Observed Issue data changed; reopen the report before publishing');
      await verifyOrigin();
      const current=await issueUsageTarget(root,command,repo,issue);
      if(JSON.stringify(current)!==JSON.stringify(target))
        throw Error('GitHub Issue, owner or managed comment changed; nothing was written');
      await verifyOrigin();
      const endpoint=current.comment?`repos/${repo}/issues/comments/${current.comment.id}`:current.endpoint+'/comments';
      const saved=await issueUsageGitHub(root,command,current.comment?'PATCH':'POST',endpoint,
        ['--input','-'],JSON.stringify({body}));
      if(!verifiedIssueUsageComment(saved,current.ownerId,current.apiUrl,current.url)||
         (current.comment&&saved.id!==current.comment.id)||saved.body!==body)
        throw Error('Comment write could not be verified; inspect the Issue before trying again');
      ensureSelected(folder);
      channel.appendLine('Verified managed Issue cost comment: '+saved.html_url);
      channel.show(true);
      await notify('Managed Issue cost summary '+(current.comment?'updated.':'published.'));
    });
  }

  async function updateForge(folder,requestedVersion) {
    const root=folder.uri.fsPath;
    if(isSource(root)) {
      await notify('Source is the platform implementation workspace; use its existing Git and release workflow, not a consumer package update.');
      return;
    }
    if(installedVersion(root)==='Installed package unknown') throw Error('Package-managed Project baseline unavailable; use existing setup/update guidance');
    stableByRoot.delete(folder.uri.toString());
    const versionArgs=requestedVersion?['--version',requestedVersion]:[];
    const preview=await updateWorkflow(root,['--status','--json',...versionArgs]);
    ensureSelected(folder);
    if(!preview||!['PREVIEW','NOOP','READY'].includes(preview.status)||
       !/^\d+\.\d+\.\d+$/.test(preview.version||'')||
       !/^sha512-[A-Za-z0-9+/]{86}==$/.test(preview.integrity||'')||
       preview.branch!=='work/project-forge-update-'+preview.version||
       preview.subject!=='pf-update-'+preview.version||!Array.isArray(preview.operations))
      throw Error('Update preview response is invalid');
    if(/^\d+\.\d+\.\d+$/.test(preview.stableVersion||'')) stableByRoot.set(folder.uri.toString(),preview.stableVersion);
    channel.appendLine('Verified Project Forge update preview:');
    channel.appendLine(JSON.stringify({version:preview.version,integrity:preview.integrity,branch:preview.branch,
      publicCommit:preview.publicCommit,resumable:preview.resumable,operations:preview.operations,
      baselineDeltas:preview.baselineDeltas},null,2));
    channel.show(true);
    if(preview.status==='NOOP') {
      await notify('Project Forge is already current; no update is pending.');
      return;
    }
    if(preview.status==='READY') {
      await deliver(folder,preview.subject);
      return;
    }
    const action=`Apply Update ${preview.version} & Open in Delivery Cockpit`;
    const choice=await vscode.window.showInformationMessage(
      `Apply Project Forge ${preview.version}?`,
      {modal:true,detail:`Exact integrity: ${preview.integrity}\nReview the verified path preview in Output.`},
      action,'Cancel',
    );
    if(choice!==action) return;
    ensureSelected(folder);
    const result=await updateWorkflow(root,['--apply','--json','--version',preview.version,
      '--expected-integrity',preview.integrity]);
    ensureSelected(folder);
    if(!result||result.status!=='READY'||result.subject!==preview.subject||result.integrity!==preview.integrity)
      throw Error('Update completion was not verified; inspect status before retrying');
    channel.appendLine('Update branch and delivery receipt verified: '+result.subject);
    await deliver(folder,result.subject);
    if((result.readiness?.reloadRequired===true||result.readiness?.reloadSuggested===true) &&
       await vscode.window.showInformationMessage('The Project Forge extension may need a reload. Reload VS Code to verify activation.','Reload Window')==='Reload Window')
      await vscode.commands.executeCommand('workbench.action.reloadWindow');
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
  async function dispatch(action,rootPath,expectedSubject) {
    let key;
    try {
      const folder = rootPath
        ?folders().find(candidate=>candidate.uri.fsPath===rootPath)
        :await chooseFolder(action);
      if (!folder) return;
      ensureSelected(folder);
      const root = folder.uri.fsPath;
      await rootGit(root,command);
      ensureSelected(folder);
      key = folder.uri.toString()+'|'+(LOCAL_DEPLOY_ACTIONS.has(action)?'local-deployment':action);
      if (busy.has(key)) {key=undefined; throw Error('This operation is already running');}
      busy.add(key);
      if(action==='copyReview') {
        const receipt=await localDeliveryReceipt(root,command);
        if(!receipt||receipt.risk!=='elevated'||
           (expectedSubject!==undefined&&receipt.subject!==expectedSubject))
          throw Error('Review subject changed; refresh the Console');
        ensureSelected(folder);
        await vscode.env.clipboard.writeText('/review-work-item '+receipt.subject);
        await notify('Copied /review-work-item '+receipt.subject+'; no chat was opened.');
      } else if(action==='runReview') {
        const receipt=await localDeliveryReceipt(root,command);
        const targetSubject=expectedSubject||receipt?.subject;
        if(!targetSubject||(receipt&&expectedSubject!==undefined&&receipt.subject!==expectedSubject)) {
          throw Error('Review subject changed; refresh the Console');
        }
        await deliver(folder,targetSubject,true);
      } else if (LOCAL_DEPLOY_ACTIONS.has(action)) {
        await localDeploy(folder,action==='stopLocal');
      } else if (taskActions.has(action)) {
        const task = await chooseTask(folder,action);
        if (!task) return;
        const setup=action==='setup'?await confirmSetup(folder,task):null;
        if(action==='setup'&&!setup)return;
        const code = await executeTask(folder,task);
        if (code===0) {
          await notify(task.name+' completed');
          if(action==='setup') {
            if(setup.scope)await applyUsageSetup(folder,setup);
            await localReadiness(folder,true);
            await initializeBacklog(folder);
            await configureGlobalRouting(folder);
          }
        }
        else await refuse(task.name+(code===undefined?' ended; exit unknown or cancelled':' failed (exit '+code+')')+
          '; inspect the task terminal.'+(setup?.scope?' Neither usage choice was applied.':''));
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
      } else if(action==='usageFlags') {
        await usageFlags(folder);
      } else if(action==='issueUsage') {
        await issueUsage(folder);
      } else if(action==='toggleUsageStatus') {
        if(!usageStatus)throw Error('Copilot usage status unavailable');
        const enabled=await usageStatus.toggle();
        await notify(enabled?'Copilot usage status enabled for this workspace':'Copilot usage status paused');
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
      } else if (action==='deliver') {
        await deliver(folder,expectedSubject);
      } else if (action==='platformRelease') {
        await platformRelease(folder);
      } else if (action==='backlog') {
        const source = await workspaceSource(root);
        if (source.error) throw Error('Workspace work-item authority unavailable');
        if (isSource(root) || source.source==='github-issues' || source.source==='hybrid') {
          const identity = await checkoutEvidence(root,command);
          ensureSelected(folder);
          if (identity.error) throw Error('Verified GitHub origin required');
          const issuesUrl='https://github.com/'+identity.repo+'/issues';
          await vscode.env.openExternal(vscode.Uri.parse(issuesUrl));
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
        await updateReceiptWatchers(roots);
        const hidden=hiddenGroups(context.globalState?.get(GROUP_STATE));
        const shortcuts=[];
        for(const folder of roots) for(const blockerPath of workspaceBlockers(folder.uri.fsPath)) {
          const name=path.posix.basename(blockerPath);
          const slug=blockerName.exec(name)[1].toLowerCase();
          shortcuts.push({group:'Blocker ('+workItemLabel(slug)+' · '+name+')',
            description:roots.length>1?folder.name:undefined,blockerRoot:folder.uri.fsPath,blockerPath,slug});
        }
        for(const folder of roots) for(const specPath of workspaceSpecs(folder.uri.fsPath))
          shortcuts.push({group:'Spec Ready ('+specPath+')',description:roots.length>1?folder.name:undefined,
            specRoot:folder.uri.fsPath,specPath});
        const receiptRows=[];
        for(const folder of roots) {
          try {
            const receipt=await localDeliveryReceipt(folder.uri.fsPath,command);
            if(receipt) receiptRows.push({folder,receipt});
          } catch {
            channel.appendLine('Local delivery shortcut evidence unavailable for a workspace; refresh to retry.');
          }
        }
        const receiptCounts=new Map();
        for(const {receipt} of receiptRows) {
          const key=JSON.stringify([receipt.repo.toLowerCase(),receipt.branch,receipt.head]);
          receiptCounts.set(key,(receiptCounts.get(key)||0)+1);
        }
        for(const {folder,receipt} of receiptRows) {
          const key=JSON.stringify([receipt.repo.toLowerCase(),receipt.branch,receipt.head]);
          if(receiptCounts.get(key)!==1) continue;
          const review=localReviewState(folder.uri.fsPath,receipt);
          const needsReview=receipt.risk==='elevated'&&!review.ready;
          const title=needsReview?'Needs Review':'Ready to Deliver';
          shortcuts.push({
            group:title+' ('+workItemLabel(receipt.subject)+' · '+receipt.branch+')',
            description:roots.length>1?folder.name:undefined,
            deliveryShortcut:true,deliveryRoot:folder.uri.fsPath,
            deliverySubject:receipt.subject,deliveryRisk:receipt.risk,
            needsReview,
          });
        }
        return [...shortcuts,...GROUPS.filter(g=>!hidden.includes(g.name) &&
          (g.name!=='Testing'||g.actions.some(hasTesting)) &&
          (g.name!=='Deployment'||roots.some(f=>rolloutAvailable(f.uri.fsPath)))).map(g=>({group:g.name,
          description:g.name==='Project Forge'&&single?installedVersion(single.uri.fsPath)+(stableByRoot.has(single.uri.toString())?' · stable observed '+stableByRoot.get(single.uri.toString()):''):undefined}))];
      }
      const copilotAvailable=Boolean(resolveCopilotCommand(deps));
      if(node.deliveryShortcut) {
        const actions=[];
        if(node.needsReview) {
          if(copilotAvailable) actions.push({
            action:['runReview','Run Independent Review (Terra)','eye'],
            available:true,arguments:[node.deliveryRoot,node.deliverySubject],
          });
          actions.push({
            action:['copyReview','Copy "/review-work-item '+node.deliverySubject+'" (+ New Chat -> Terra)','clippy'],
            available:true,arguments:[node.deliveryRoot,node.deliverySubject],
          });
        }
        actions.push({
          action:['deliver','Deliver','git-pull-request'],
          available:true,arguments:[node.deliveryRoot,node.deliverySubject],
        });
        return actions;
      }
      if(node.blockerRoot) {
        const actions=[
          {action:['openReviewArtifact','Open Blocker','file'],available:true,command:'projectForge.openReviewArtifact',
            arguments:[{path:path.join(node.blockerRoot,node.blockerPath)}]},
        ];
        if(copilotAvailable) actions.push({
          action:['runUnblock','Run Unblock…','terminal'],
          available:true,arguments:[node.blockerRoot,node.blockerPath],
        });
        actions.push({
          action:['copyUnblock','Copy "/unblock '+node.slug+'" (+ New Chat -> Sol)','clippy'],
          available:true,arguments:[node.blockerRoot,node.blockerPath],
        });
        return actions;
      }
      if(node.specRoot) {
        const specWorkItem=workItemFromSpec(node.specPath);
        const actions=[
          {action:['openSpec','Open Spec','file'],available:true,arguments:[node.specRoot,node.specPath]},
        ];
        if(copilotAvailable&&specWorkItem) actions.push({
          action:['runImplement','Run Implementation…','play'],
          available:true,arguments:[node.specRoot,node.specPath],
        });
        actions.push({
          action:['copyImplementWorkItem','Copy "/implement-work-item'+
            (specWorkItem?' '+specWorkItem:'')+'"','clippy'],
          available:true,arguments:[node.specRoot,node.specPath],
        });
        return actions;
      }
      const group=GROUPS.find(g=>g.name===node.group);
      if(!group) return [];
      if(group.name==='Testing') return group.actions.filter(hasTesting).map(id=>({
        action:ACTIONS.find(a=>a[0]===id), available:true,
      }));
      let tasks=[],configs=[];
      if(single) {try {tasks=await getTasks();configs=launchConfigs(single);} catch {}}
      function available(id) {
        if(LOCAL_DEPLOY_ACTIONS.has(id)) return roots.some(f=>rolloutAvailable(f.uri.fsPath));
        if(id==='deliver') return roots.some(folder=>Boolean(safeFile(folder.uri.fsPath,
          isSource(folder.uri.fsPath)?'tools/dev/forge.py':'tools/project-forge-core/forge_cli.py')));
        if(id==='toggleUsageStatus')return Boolean(usageStatus&&single&&(vscode.workspace.workspaceFolders||[]).length===1&&safeFile(single.uri.fsPath,usageHelper(single.uri.fsPath)));
        if(!single) return true;
        const root=single.uri.fsPath;
        if(id==='usageFlags'||id==='issueUsage') return Boolean(safeFile(root,usageHelper(root)));
        if(id==='docs'||id==='learning') return documentationChoices(root,id==='learning').length>0;
        if(id==='update') return isSource(root)||installedVersion(root)!=='Installed package unknown';
        if(id==='debug') return configs.length>0;
        if(taskActions.has(id)) return matchingTasks(tasks,single,id).length>0;
        return true;
      }
      const hasRelease=group.name==='Project Forge'&&(await Promise.all(roots.map(releaseSource))).some(Boolean);
      return group.actions.filter(id=>id!=='platformRelease'||hasRelease)
        .map(id=>ACTIONS.find(a=>a[0]===id)).filter(Boolean).map(a=>({
        action:a, available:available(a[0]),
      }));
    },
    getTreeItem(node) {
      if(node.group) {
        const item=new vscode.TreeItem(node.group,node.blockerRoot||node.specRoot||node.deliveryShortcut||node.group==='Development'?vscode.TreeItemCollapsibleState.Expanded:vscode.TreeItemCollapsibleState.Collapsed);
        item.id=node.blockerRoot
          ?'projectForge.console.blocker.'+node.blockerRoot+'|'+node.blockerPath
          :node.specRoot
          ?'projectForge.console.spec.'+node.specRoot+'|'+node.specPath
          :node.deliveryShortcut
            ?'projectForge.console.delivery.'+node.deliveryRoot+'|'+node.deliverySubject
            :'projectForge.console.group.'+node.group;
        if(node.description) item.description=node.description;
        return item;
      }
      const [id,label,icon]=node.action;
      const item=new vscode.TreeItem(label,vscode.TreeItemCollapsibleState.None);
      item.iconPath=new vscode.ThemeIcon(icon);
      if(node.available) item.command={command:node.command||prefix+id,title:label,...(node.arguments?{arguments:node.arguments}:{})};
      else {item.description='Unavailable';item.tooltip='No applicable declared task, helper or documentation is available in this Project.';}
      if(id==='deliver') item.tooltip='Opens the Delivery Cockpit for streaming PR creation, live CI watch, and guarded merge/cleanup (0 AI tokens).';
      return item;
    }
  };
  context.subscriptions.push(channel,emitter,vscode.window.registerTreeDataProvider('projectForge.console',tree),
    vscode.workspace.onDidChangeWorkspaceFolders(()=>{
      updateSpecWatchers();
      void updateReceiptWatchers();
      refresh();
    }),vscode.workspace.onDidChangeConfiguration(()=>refresh()),
    vscode.commands.registerCommand(prefix+'refresh',refresh),
    vscode.commands.registerCommand(prefix+'configureGroups',()=>configureGroups()),
    vscode.commands.registerCommand(prefix+'restoreGroups',()=>configureGroups(true)),
    vscode.commands.registerCommand(prefix+'workflowCheatSheet',async rootPath=>{
      try {await openWorkflow(rootPath);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Workflow guide unavailable');}
    }),
    vscode.commands.registerCommand(prefix+'openSpec',async (rootPath,relative)=>{
      try {await openSpec(rootPath,relative);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Workspace spec unavailable');}
    }),
    vscode.commands.registerCommand(prefix+'copyImplementWorkItem',async (rootPath,relative)=>{
      try {await copyImplementWorkItem(rootPath,relative);}
      catch {await refuse('Clipboard unavailable; no AI was invoked.');}
    }),
    vscode.commands.registerCommand(prefix+'copyUnblock',async (rootPath,relative)=>{
      try {await copyUnblock(rootPath,relative);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Blocker or clipboard unavailable; no AI was invoked.');}
    }),
    vscode.commands.registerCommand(prefix+'runImplement',async (rootPath,relative)=>{
      try {await runImplement(rootPath,relative);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Unable to launch Copilot CLI implementation');}
    }),
    vscode.commands.registerCommand(prefix+'runUnblock',async (rootPath,relative)=>{
      try {await runUnblock(rootPath,relative);}
      catch(error) {await refuse(error instanceof Error&&!error.code?error.message:'Unable to launch Copilot CLI unblock');}
    }),
    vscode.commands.registerCommand(prefix+'open',async () => {
      if (vscode.workspace.isTrusted !== true || !folders().length) {
        await refuse('Open a trusted Project Forge workspace');
        return;
      }
      try { await vscode.commands.executeCommand('projectForge.console.focus'); }
      catch { await refuse('Developer Commands view unavailable; inspect extension activation'); }
    }));
  const customShortcutCommands=new Set(['runImplement','runUnblock']);
  for (const [id] of ACTIONS) {
    if(customShortcutCommands.has(id)) continue;
    const handler=id==='deliver'||id==='copyReview'||id==='runReview'
      ?(rootPath,subject)=>dispatch(id,rootPath,subject)
      :()=>dispatch(id);
    context.subscriptions.push(vscode.commands.registerCommand(prefix+id,handler));
  }
}

module.exports={
  activateConsole,matchingTasks,pullLatest,runTask,hiddenGroups,documentationChoices,
  installedVersion,toolCompatibility,stableEvidence,compareVersions,observedConsoleActivation,
  coreBaselineStatus,chooseSpecPath,workItemFromSpec,workItemFromBranch,workItemLabel,
  repositoryFromOrigin,validDeliveryReceipt,localDeliveryReceipt,localReviewState,
  workspaceSpecs,rolloutConfirmation,releaseGateUrl,isSourceOrigin,
  resolveCopilotCommand,createEventParser,computeDeliverySteps,
  sanitizeDeliveryViewReport,openDeliveryCockpit,activateUsageStatusBar,parseUsageSummary,usageStatusPresentation,parseIssueUsage,issueUsageDetail,
};
