'use strict';

const vscode = require('vscode');
const fs = require('fs');
const fsp = require('fs/promises');
const path = require('path');
const { execFile } = require('child_process');
const { promisify } = require('util');

const execFileAsync = promisify(execFile);
const WORK_ITEMS_RELATIVE = path.join('docs', 'work-items');
const ID_FROM_NAME = /^([A-Za-z][A-Za-z0-9]*-\d+)(?:-|$)/;
const ID_FROM_BRANCH = /(?:^|\/)((?:[A-Za-z][A-Za-z0-9]*-\d+)|(?:[1-9]\d*))(?:-|\/|$)/i;
const MARKER = /<!--\s*project-forge-work-item:\s*([A-Za-z][A-Za-z0-9]*-\d+)\s*-->/gi;
const REFRESH_INTERVAL_MS = 120000;
const REVIEW_TOOL_NAME = 'projectForge_openReviewArtifact';

function normalizeId(value) {
  return value ? value.toUpperCase() : undefined;
}

function workItemIdFromFolderName(name) {
  const match = ID_FROM_NAME.exec(name);
  return match ? normalizeId(match[1]) : undefined;
}

function workItemIdFromBranch(name) {
  const ids = branchIds(name);
  return ids.size === 1 ? [...ids][0] : undefined;
}

function branchIds(name) {
  const ids = new Set();
  for (const segment of String(name || '').split('/')) {
    const match = ID_FROM_BRANCH.exec(segment);
    if (match) ids.add(normalizeId(match[1]));
  }
  return ids;
}

// Keep GitHub reads explicitly bound to the checkout's verified origin.
const GITHUB_REPO = /^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+$/;
const CONFIG_RELATIVE = path.join('.github', 'project-forge-workspace.json');
const MAX_OUTPUT = 8 * 1024 * 1024;

function githubOrigin(remote) {
  const match = /^(?:https:\/\/github\.com\/|git@github\.com:|ssh:\/\/git@github\.com\/)([A-Za-z0-9-]+\/[A-Za-z0-9_.-]+?)(?:\.git)?\/?$/i.exec(remote || '');
  return match && GITHUB_REPO.test(match[1]) ? match[1] : undefined;
}

function failureCode(error) {
  if (error && error.code === 'ENOENT') return 'CLI missing';
  if (error && (error.killed || error.code === 'ETIMEDOUT')) return 'request timed out';
  if (error && error.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') return 'response exceeds limit';
  const stderr = String(error && error.stderr || '');
  if (/Another local usage operation is active/.test(stderr)) return 'Another local usage operation is active';
  if (/Usage reporting: (Unsupported native|No supported usage span records|Malformed native JSONL|Content or named identity attribute found)/.test(stderr)) return 'Unsupported native export';
  if (/rate limit/i.test(stderr)) return 'GitHub rate limit';
  if (/not logged|auth login|authentication|HTTP 401|HTTP 403/i.test(stderr)) return 'GitHub authentication or access unavailable';
  if (/HTTP 404/i.test(stderr)) return 'repository or evidence unavailable';
  if (/network|connect|resolve host|timeout|TLS/i.test(stderr)) return 'GitHub network unavailable';
  return 'command failed';
}

async function command(commandName, args, cwd, timeout = 15000, input) {
  try {
    const execution = execFileAsync(commandName, args, {
      cwd, encoding: 'utf8', timeout, windowsHide: true, maxBuffer: MAX_OUTPUT,
      env: { ...process.env, GH_PROMPT_DISABLED: '1', GIT_TERMINAL_PROMPT: '0', GH_NO_UPDATE_NOTIFIER: '1' },
    });
    const [result] = await Promise.all([execution, input === undefined ? undefined : new Promise((resolve, reject) => {
      execution.child.stdin.once('error', reject);
      execution.child.stdin.end(input, resolve);
    })]);
    return { ok: true, value: (result.stdout || '').trim() };
  } catch (error) {
    // Never include CLI stderr, tokens, URLs with credentials or issue bodies in diagnostics.
    return { ok: false, error: failureCode(error) };
  }
}

async function jsonCommand(args, cwd, execute = command) {
  const result = await execute('gh', args, cwd);
  if (!result.ok) return result;
  try { return { ok: true, value: JSON.parse(result.value) }; }
  catch { return { ok: false, error: 'invalid GitHub response' }; }
}

async function githubPages(repo, endpoint, root, execute = command) {
  const result = await jsonCommand(['api', '--hostname', 'github.com', '--method', 'GET',
    '--paginate', '--slurp', 'repos/' + repo + '/' + endpoint + '&per_page=100'], root, execute);
  if (!result.ok) return result;
  if (!Array.isArray(result.value) || !result.value.length || !result.value.every(Array.isArray)) {
    return { ok: false, error: 'invalid or incomplete pagination' };
  }
  return { ok: true, value: result.value.flat() };
}

async function githubIssueStatuses(repo, root, execute = command) {
  const [owner, name] = repo.split('/');
  let cursor;
  const statuses = new Map();
  const cursors = new Set();
  for (let page = 0; page < 100; page++) {
    const cursorClause = cursor ? ', $cursor: String!' : '';
    const afterClause = cursor ? ', after: $cursor' : '';
    const query = 'query IssueStatuses($owner: String!, $name: String!' + cursorClause +
      ') { repository(owner: $owner, name: $name) { issues(first: 100, states: [OPEN, CLOSED]' +
      afterClause + ') { nodes { number status { name category { key } } } ' +
      'pageInfo { hasNextPage endCursor } } } }';
    const args = ['api', '--hostname', 'github.com', 'graphql',
      '-f', 'query=' + query, '-F', 'owner=' + owner, '-F', 'name=' + name];
    if (cursor) args.push('-F', 'cursor=' + cursor);
    const result = await jsonCommand(args, root, execute);
    if (!result.ok) return result;
    const errors = result.value && result.value.errors;
    if (Array.isArray(errors) && errors.length) {
      const detail = errors.map(item => String(item?.message || '')).join('; ');
      const unsupported = /(?:cannot query field|does not exist|doesn't exist|unknown field|unsupported).*(?:status|issues)|(?:status|issues).*(?:cannot query field|does not exist|doesn't exist|unknown field|unsupported)/i.test(detail);
      return { ok: false, error: unsupported ? 'native status preview unavailable' : 'GraphQL status query failed' };
    }
    const connection = result.value?.data?.repository?.issues;
    if (!connection || !Array.isArray(connection.nodes) ||
        typeof connection.pageInfo?.hasNextPage !== 'boolean') {
      return { ok: false, error: 'invalid or incomplete GraphQL status response' };
    }
    for (const item of connection.nodes) {
      if (!Number.isSafeInteger(item?.number) || item.number < 1 ||
          (item.status !== null && (!item.status || typeof item.status.name !== 'string' ||
            typeof item.status.category?.key !== 'string'))) {
        return { ok: false, error: 'invalid GraphQL Issue status entry' };
      }
      if (statuses.has(item.number)) return { ok: false, error: 'duplicate GraphQL Issue status entry' };
      statuses.set(item.number, item.status || undefined);
    }
    if (!connection.pageInfo.hasNextPage) return { ok: true, value: statuses };
    const next = connection.pageInfo.endCursor;
    if (typeof next !== 'string' || !next || cursors.has(next)) {
      return { ok: false, error: 'GraphQL status pagination did not advance' };
    }
    cursors.add(next);
    cursor = next;
  }
  return { ok: false, error: 'GraphQL status pagination exceeded its safety limit' };
}

async function workspaceSource(root) {
  const config = path.join(root, CONFIG_RELATIVE);
  try {
    if (!isPathInside(root, config)) return { error: 'workspace configuration outside root' };
    const data = JSON.parse(await fsp.readFile(config, 'utf8'));
    if (!data || data.schemaVersion !== 1 || typeof data.workItemSource !== 'string') {
      return { error: 'invalid workspace configuration' };
    }
    if (data.workItemSource === 'jira') return { source: data.workItemSource, unsupported: true };
    if (!['local-docs', 'github-issues', 'hybrid'].includes(data.workItemSource)) return { error: 'unsupported workItemSource' };
    return { source: data.workItemSource };
  } catch (error) {
    if (error.code === 'ENOENT') return { source: 'local-docs' };
    return { error: 'workspace configuration unreadable or invalid' };
  }
}

async function listWorkItemFolders(root) {
  const directory = path.join(root, WORK_ITEMS_RELATIVE);
  try {
    if (!isPathInside(root, directory)) return [];
    const entries = await fsp.readdir(directory, { withFileTypes: true });
    return entries.filter(entry => entry.isDirectory()).map(entry => ({
      id: workItemIdFromFolderName(entry.name),
      name: entry.name,
      uri: vscode.Uri.file(path.join(directory, entry.name)),
    })).filter(entry => entry.id && isPathInside(root, entry.uri.fsPath));
  } catch { return []; }
}

async function checkoutEvidence(root, execute = command) {
  const top = await execute('git', ['rev-parse', '--show-toplevel'], root);
  if (!top.ok || canonicalExistingPath(top.value) !== canonicalExistingPath(root)) {
    return { error: 'workspace root is not an independently verified Git checkout' };
  }
  const [remote, branch] = await Promise.all([
    execute('git', ['remote', 'get-url', 'origin'], root),
    execute('git', ['branch', '--show-current'], root),
  ]);
  const repo = remote.ok && githubOrigin(remote.value);
  if (!repo) return { branch: branch.ok ? branch.value : '', error: 'origin is not a supported github.com repository' };
  const details = await jsonCommand(['api', '--hostname', 'github.com', '--method', 'GET', 'repos/' + repo], root, execute);
  if (!details.ok) return { branch: branch.ok ? branch.value : '', error: details.error };
  const data = details.value;
  if (!data || typeof data.full_name !== 'string' || data.full_name.toLowerCase() !== repo.toLowerCase() ||
      typeof data.default_branch !== 'string' || !data.default_branch) {
    return { branch: branch.ok ? branch.value : '', error: 'GitHub origin identity mismatch' };
  }
  return { repo: data.full_name, base: data.default_branch, branch: branch.ok ? branch.value : '',
    branchError: branch.ok ? undefined : branch.error };
}

function markerIds(body) {
  const ids = new Set();
  for (const match of String(body || '').matchAll(new RegExp(MARKER.source, 'gi'))) ids.add(normalizeId(match[1]));
  return ids;
}

function exactGitHubUrl(url, repo, kind, number) {
  return typeof url === 'string' &&
    url.toLowerCase() === ('https://github.com/' + repo + '/' + kind + '/' + number).toLowerCase();
}

function explicitIssueNumbers(body, repo) {
  const numbers = new Set();
  // Only exact same-repository links or explicit closing references, never arbitrary #numbers.
  for (const match of String(body || '').matchAll(/https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/issues\/([1-9]\d*)(?![\w/-])/gi)) {
    if (match[1].toLowerCase() === repo.toLowerCase()) numbers.add(Number(match[2]));
  }
  for (const match of String(body || '').matchAll(/\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+(?:([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+))?#([1-9]\d*)\b/gi)) {
    if (!match[1] || match[1].toLowerCase() === repo.toLowerCase()) numbers.add(Number(match[2]));
  }
  return numbers;
}

function branchClaims(branch, byId) {
  const ids = branchIds(branch);
  const claims = [];
  for (const id of ids) {
    const issueNumber = /^([1-9]\d*)$/.exec(id);
    if (issueNumber) {
      claims.push({ number: Number(issueNumber[1]) });
      continue;
    }
    const numeric = /^ISSUE-([1-9]\d*)$/.exec(id);
    if (numeric) {
      claims.push({ number: Number(numeric[1]) });
      // A stable ISSUE-N ID is possible too; do not let numeric syntax override it.
      if (byId.has(id)) claims.push({ id });
    } else claims.push({ id });
  }
  return { claims, ambiguous: ids.size > 1 };
}

// Shared by mapping, tree rendering and click-time navigation. Require the
// exact named folder and file, not just a path somewhere in the workspace.
function verifiedSpecification(root, folder, relative) {
  if (!root || !folder || !relative) return undefined;
  try {
    const segments = relative.split(path.sep);
    if (segments.length < 4 || segments[0] !== 'docs' || segments[1] !== 'work-items' ||
        segments[2] !== folder.name || segments.some(s => !/^[A-Za-z0-9_.-]+$/.test(s) || s === '.' || s === '..')) return undefined;
    const expectedFolder = path.resolve(root, WORK_ITEMS_RELATIVE, folder.name);
    const candidate = path.resolve(root, relative);
    const realRoot = fs.realpathSync(root);
    const realFolder = fs.realpathSync(expectedFolder);
    const realCandidate = fs.realpathSync(candidate);
    if (path.resolve(folder.uri.fsPath) !== expectedFolder ||
        realFolder !== path.join(realRoot, WORK_ITEMS_RELATIVE, folder.name) ||
        !isPathInside(root, candidate) || !isPathInside(expectedFolder, candidate) ||
        realCandidate !== path.join(realFolder, ...segments.slice(3)) ||
        !fs.statSync(candidate).isFile()) return undefined;
    return realCandidate;
  } catch { return undefined; }
}

const NON_IDENTITY_HEADING = /^#+\s*(?:Dependencies|Out\s+of\s+Scope|Non-scope|Related(?:\s+Work)?|See\s+Also)\b/i;
const NON_IDENTITY_LINE = /^\s*(?:[-*]\s*)?(?:depends\s+on|dependency|dependencies|blocked\s+by|blocks|related\s+to|see\s+also|prerequisite(?:s)?|after|requires)\b/i;

function extractIdentityLinkBody(body) {
  const kept = [];
  let skipSection = false;
  for (const line of String(body || '').split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed.startsWith('#')) {
      skipSection = NON_IDENTITY_HEADING.test(trimmed);
      continue;
    }
    if (skipSection || NON_IDENTITY_LINE.test(trimmed)) continue;
    kept.push(line);
  }
  return kept.join('\n');
}

function specificationLinks(body, repo, base, folders, root) {
  const prefix = 'https://github.com/' + repo + '/blob/';
  const expectedPath = base + '/docs/work-items/';
  const links = [];
  for (const match of extractIdentityLinkBody(body).matchAll(/\]\((https:\/\/github\.com\/[^)\s]+)\)/g)) {
    const url = match[1];
    if (!url.toLowerCase().startsWith(prefix.toLowerCase())) continue;
    const resource = url.slice(prefix.length);
    if (!resource.startsWith(expectedPath)) continue;
    const relative = resource.slice(expectedPath.length);
    const segments = relative.split('/');
    const id = workItemIdFromFolderName(segments[0]);
    const safe = segments.length >= 2 && segments.every(s => /^[A-Za-z0-9_.-]+$/.test(s) && s !== '.' && s !== '..');
    const folder = folders.find(f => f.name === segments[0]);
    const local = safe ? path.join(WORK_ITEMS_RELATIVE, ...segments) : undefined;
    const verified = Boolean(id && verifiedSpecification(root, folder, local));
    links.push({ id, folder, relative: local, verified });
  }
  return links;
}

function nativeIssueDisposition(issue) {
  const status = issue.nativeStatus;
  if (!status || typeof status.name !== 'string' ||
      typeof status.category?.key !== 'string') return undefined;
  const name = status.name.toLowerCase();
  const category = status.category.key.toLowerCase();
  if (issue.state === 'open') {
    const open = {
      backlog: ['backlog', 'Backlog'],
      todo: ['planned', 'Todo'],
      'in progress': ['started', 'In progress'],
      'in review': ['started', 'In review'],
    }[name];
    if (open && open[0] === category) {
      return { state: name === 'in progress' || name === 'in review' ? 'in-progress' : 'open',
        group: open[1], detail: 'Native GitHub status: ' + open[1] };
    }
  }
  if (issue.state === 'closed') {
    if (name === 'done' && category === 'completed' && issue.state_reason === 'completed') {
      return { state: 'complete', group: 'Done', detail: 'Native GitHub status: Done (completed)' };
    }
    if ((name === 'not planned' || name === 'duplicate') &&
        category === 'not_planned' &&
        ['not_planned', 'duplicate'].includes(issue.state_reason)) {
      return { state: 'closed', group: 'Not planned / Duplicate',
        detail: 'Native GitHub status: ' + status.name };
    }
  }
  return undefined;
}

function issueDisposition(issue, active) {
  const labels = new Set((Array.isArray(issue.labels) ? issue.labels : []).map(l => typeof l === 'string' ? l.toLowerCase() : String(l?.name || '').toLowerCase()));
  const waitingBlocked = labels.has('blocked') || labels.has('waiting') || labels.has('waiting for acceptance');
  const native = nativeIssueDisposition(issue);
  if (native) {
    if (issue.state === 'open' && waitingBlocked) {
      return { ...native, detail: native.detail + '; explicit waiting/blocked Issue label' };
    }
    return native;
  }
  if (issue.state === 'closed') {
    if (issue.state_reason === 'completed') return { state: 'complete', group: 'Done', detail: 'Issue closed as completed; acceptance is not independently verified' };
    if (issue.state_reason === 'not_planned' || issue.state_reason === 'duplicate') {
      return { state: 'closed', group: 'Not planned / Duplicate',
        detail: issue.state_reason === 'not_planned' ? 'Issue closed as not planned' : 'Issue closed as duplicate' };
    }
    return { state: 'closed', group: 'Closed — other / unknown', detail: 'Issue closure reason unknown or other' };
  }
  if (issue.state !== 'open') return { state: 'unknown', group: 'Unknown', detail: 'Issue state unavailable' };
  if (waitingBlocked) return { state: active ? 'in-progress' : 'open', group: 'Waiting / blocked', detail: active ? 'Explicit waiting/blocked Issue label; ' + active : 'Explicit waiting/blocked Issue label' };
  if (active) return { state: 'in-progress', group: 'In progress', detail: active };
  if (labels.has('planned') || /^\*\*Target:\*\*\s+V\d+\s+—\s+PLANNED\b/m.test(issue.body || '')) return { state: 'open', group: 'Todo', detail: 'Explicit roadmap evidence' };
  return { state: 'open', group: 'Backlog', detail: 'Open Issue; readiness not asserted' };
}

function resolveIssueRows(issues, prs, folders, evidence) {
  const diagnostics = [];
  const records = [];
  const seenNumbers = new Set();
  for (const issue of issues) {
    if (issue?.pull_request) continue;
    if (!issue || !Number.isSafeInteger(issue.number) || issue.number <= 0 ||
        !exactGitHubUrl(issue.html_url, evidence.repo, 'issues', issue.number)) {
      diagnostics.push('Ignored Issue with invalid or mismatched repository identity');
      continue;
    }
    if (seenNumbers.has(issue.number)) return {
      rows: [],
      diagnostics: ['duplicate Issue numbers in GitHub response'],
      blockedIds: folders.map(folder => folder.id).filter(Boolean),
    };
    seenNumbers.add(issue.number);
    const markers = markerIds(issue.body);
    const links = specificationLinks(issue.body, evidence.repo, evidence.base, folders, evidence.root);
    // Index ALL claims, including unverified/conflicting paths, to prevent another
    // record from benefiting from ambiguity. Only a marker or verified link can establish identity.
    const claims = new Set(markers);
    const verifiedIds = new Set(markers);
    for (const link of links) {
      if (link.id) claims.add(link.id);
      if (link.verified) verifiedIds.add(link.id);
      else diagnostics.push('Issue #' + issue.number + ': linked specification not verified in this workspace');
    }
    const titleMatch = /^\[([A-Za-z][A-Za-z0-9]*-\d+)\]/.exec(String(issue.title || ''));
    const titleId = titleMatch && normalizeId(titleMatch[1]);
    if (titleId && [...claims].every(id => id === titleId) && !links.some(link => !link.id)) {
      claims.add(titleId);
      verifiedIds.add(titleId);
    } else if (titleId && ([...claims].some(id => id !== titleId) || links.some(link => !link.id))) {
      claims.add(titleId);
    }
    const conflict = claims.size > 1 || links.some(link => !link.id);
    if (conflict) diagnostics.push('Issue #' + issue.number + ': conflicting stable IDs or specification paths');
    const id = !conflict && verifiedIds.size === 1 ? [...verifiedIds][0] : undefined;
    records.push({ issue, id, claims, links, conflict });
  }
  const byId = new Map();
  for (const record of records) {
    for (const id of record.claims) {
      if (!byId.has(id)) byId.set(id, []);
      byId.get(id).push(record);
    }
  }
  const blockedIds = new Set();
  for (const [id, matches] of byId) if (matches.length > 1) {
    diagnostics.push(id + ': multiple Issues claim this stable ID');
    for (const record of matches) {
      record.conflict = true;
      blockedIds.add(id);
    }
  }
  for (const record of records) {
    const matching = folders.filter(f => f.id === record.id);
    if (matching.length > 1) {
      diagnostics.push(record.id + ': ambiguous local folders');
      record.conflict = true;
    }
    // Preserve the explicit marker on an Issue-only checkout. In a checkout
    // that has a matching folder, a contradictory or unverified link cannot
    // support a positive folder decoration or inferred active state.
    if (matching.length === 1 && record.links.some(link => !link.verified || link.folder !== matching[0])) {
      diagnostics.push(record.id + ': local specification path mismatch or unverified');
      record.conflict = true;
    }
    if (record.conflict) for (const id of record.claims) blockedIds.add(id);
  }
  const byNumber = new Map(records.map(r => [r.issue.number, r]));
  const uniqueRecord = id => {
    const matches = byId.get(id);
    return matches?.length === 1 && !matches[0].conflict && matches[0].id === id ? matches[0] : undefined;
  };
  function association(claims, ambiguous) {
    const candidates = new Set();
    let unresolved = ambiguous;
    for (const claim of claims) {
      const record = claim.id ? uniqueRecord(claim.id) : byNumber.get(claim.number);
      if (!record || record.conflict) unresolved = true;
      else candidates.add(record);
    }
    return { record: !unresolved && candidates.size === 1 ? [...candidates][0] : undefined,
      invalid: unresolved || candidates.size > 1 };
  }
  const prByNumber = new Map();
  for (const pr of prs) {
    if (!pr || !Number.isSafeInteger(pr.number) || !exactGitHubUrl(pr.html_url, evidence.repo, 'pull', pr.number) ||
        pr.base?.repo?.full_name?.toLowerCase() !== evidence.repo.toLowerCase()) continue;
    const claims = [...explicitIssueNumbers(pr.body, evidence.repo)].map(number => ({ number }));
    for (const id of markerIds(pr.body)) claims.push({ id });
    let ambiguous = false;
    if (pr.head?.repo?.full_name?.toLowerCase() === evidence.repo.toLowerCase()) {
      const branch = branchClaims(pr.head.ref, byId);
      claims.push(...branch.claims);
      ambiguous = branch.ambiguous;
    }
    const linked = association(claims, ambiguous);
    if (linked.invalid) diagnostics.push('PR #' + pr.number + ': ambiguous or unresolved Issue association');
    if (!linked.record) continue;
    const number = linked.record.issue.number;
    if (!prByNumber.has(number)) prByNumber.set(number, []);
    prByNumber.get(number).push({ number: pr.number, url: pr.html_url, open: pr.state === 'open' });
  }
  const branch = branchClaims(evidence.branch, byId);
  const current = association(branch.claims, branch.ambiguous);
  if (current.invalid) diagnostics.push('Current branch: ambiguous or unresolved Issue association');
  const rows = records.map(record => {
    const { issue } = record;
    const linkedPrs = record.conflict ? [] : (prByNumber.get(issue.number) || []);
    const active = !record.conflict && (current.record === record ? 'Current work-item branch' :
      linkedPrs.some(pr => pr.open) ? 'Open linked PR' : undefined);
    const status = issueDisposition(issue, active);
    const folder = !record.conflict && record.id ? folders.find(f => f.id === record.id) : undefined;
    const artifact = folder && record.links.find(link => link.verified && link.folder === folder);
    return { ...status, number: issue.number, id: record.conflict ? undefined : record.id,
      title: String(issue.title || 'Issue #' + issue.number), url: issue.html_url, prs: linkedPrs,
      folder, artifact: artifact && artifact.relative };
  });
  return { rows, diagnostics, blockedIds: [...blockedIds] };
}

function resolveLocalRows(folders, prs, evidence) {
  const rows = [];
  for (const folder of folders) {
    if (folders.filter(f => f.id === folder.id).length !== 1) continue;
    const linked = prs.filter(pr => pr && exactGitHubUrl(pr.html_url, evidence.repo, 'pull', pr.number) &&
      pr.base?.repo?.full_name?.toLowerCase() === evidence.repo?.toLowerCase() &&
      (markerIds(pr.body).has(folder.id) || (pr.head?.repo?.full_name?.toLowerCase() === evidence.repo?.toLowerCase() && workItemIdFromBranch(pr.head.ref) === folder.id)));
    const open = linked.find(pr => pr.state === 'open');
    const merged = linked.find(pr => pr.merged_at && pr.base?.ref === evidence.base);
    const active = workItemIdFromBranch(evidence.branch) === folder.id ? 'Current work-item branch' : open ? 'Open PR #' + open.number : undefined;
    const status = active ? { state: 'in-progress', group: 'In progress', detail: active } :
      merged ? { state: 'complete', group: 'Merged PR', detail: 'Merged PR #' + merged.number + '; acceptance is not independently verified' } :
      { state: 'unknown', group: 'No execution evidence', detail: 'No execution status asserted' };
    rows.push({ ...status, id: folder.id, title: folder.name, folder, prs: linked.map(pr => ({ number: pr.number, url: pr.html_url })) });
  }
  return rows;
}

async function computeRootStatus(root, execute = command) {
  const [config, folders] = await Promise.all([
    workspaceSource(root), listWorkItemFolders(root),
  ]);
  if (config.error) return { source: 'unknown', rows: [], diagnostics: [config.error] };
  if (config.unsupported) return { source: config.source, rows: [], diagnostics: ['Configured work-item source is not supported for decorations'] };
  if (!folders.length) return { source: config.source, rows: [], diagnostics: ['No local work-item folders'] };
  const evidence = await checkoutEvidence(root, execute);
  const diagnostics = [];
  if (evidence.error) {
    return { source: config.source, rows: ['local-docs', 'hybrid'].includes(config.source) ? resolveLocalRows(folders, [], evidence) : [],
      diagnostics: [evidence.error] };
  }
  if (evidence.branchError) diagnostics.push('Git branch: ' + evidence.branchError);
  const queries = [githubPages(evidence.repo, 'pulls?state=all', root, execute)];
  if (['github-issues', 'hybrid'].includes(config.source)) queries.push(githubPages(evidence.repo, 'issues?state=all', root, execute));
  const [prResult, issueResult] = await Promise.all(queries);
  if (!prResult.ok) diagnostics.push('PR evidence unavailable: ' + prResult.error);
  const prs = prResult.ok ? prResult.value : [];
  const nativeStatusResult = issueResult?.ok
    ? await githubIssueStatuses(evidence.repo, root, execute)
    : { ok: false, error: 'Issue evidence unavailable' };
  if (issueResult?.ok && !nativeStatusResult.ok) {
    diagnostics.push('Native Issue status unavailable: ' + nativeStatusResult.error);
  }
  // Recheck local authority after the remote read, including linked worktree
  // configurations or changes that were not delivered as watcher events.
  const [currentConfig, currentRemote, currentBranch] = await Promise.all([
    workspaceSource(root),
    execute('git', ['remote', 'get-url', 'origin'], root),
    execute('git', ['branch', '--show-current'], root),
  ]);
  if (currentConfig.error || currentConfig.source !== config.source ||
      !currentRemote.ok || githubOrigin(currentRemote.value)?.toLowerCase() !== evidence.repo.toLowerCase() ||
      (currentBranch.ok ? currentBranch.value : '') !== evidence.branch) {
    return { source: 'unknown', rows: [], diagnostics: ['Workspace authority or branch changed during refresh; refresh again'] };
  }
  if (config.source === 'local-docs') return { source: config.source, repo: evidence.repo, rows: resolveLocalRows(folders, prs, evidence), diagnostics };
  if (config.source === 'hybrid' && (!prResult.ok || !issueResult.ok)) {
    if (!issueResult.ok) diagnostics.push('Issue evidence unavailable: ' + issueResult.error);
    return { source: config.source, repo: evidence.repo, rows: resolveLocalRows(folders, [], evidence), diagnostics };
  }
  if (!issueResult.ok) return {
    source: config.source,
    repo: evidence.repo,
    rows: config.source === 'hybrid' ? resolveLocalRows(folders, [], evidence) : [],
    diagnostics: [...diagnostics, 'Issue evidence unavailable: ' + issueResult.error],
  };
  const nativeStatuses = nativeStatusResult.ok ? nativeStatusResult.value : new Map();
  const issues = issueResult.value.map(item => ({
    ...item, nativeStatus: nativeStatuses.get(item.number),
  }));
  const result = resolveIssueRows(issues, prs, folders, {
    ...evidence, root,
  });
  const rows = config.source === 'hybrid'
    ? [...result.rows, ...resolveLocalRows(folders.filter(folder =>
      !result.rows.some(row => row.id === folder.id) && !result.blockedIds.includes(folder.id)), prs, evidence)]
    : result.rows;
  return { source: config.source, repo: evidence.repo, rows, diagnostics: [...diagnostics, ...result.diagnostics] };
}

function canonicalExistingPath(value) {
  try {
    return fs.realpathSync.native
      ? fs.realpathSync.native(value)
      : fs.realpathSync(value);
  } catch {
    return path.resolve(value);
  }
}

function isPathInside(root, candidate) {
  const canonicalRoot = canonicalExistingPath(root);
  const canonicalCandidate = canonicalExistingPath(candidate);
  const relative = path.relative(canonicalRoot, canonicalCandidate);
  return relative === '' || (
    relative !== '..' &&
    !relative.startsWith(`..${path.sep}`) &&
    !path.isAbsolute(relative)
  );
}

function reviewTargetPath(target) {
  if (typeof target === 'string') {
    return target.trim();
  }
  if (target && typeof target.fsPath === 'string') {
    return target.fsPath;
  }
  if (target && typeof target.path === 'string') {
    return target.path.trim();
  }
  return '';
}

function isRegularFile(candidate) {
  try {
    return fs.statSync(candidate).isFile();
  } catch {
    return false;
  }
}

async function resolveReviewUri(target) {
  let requested = reviewTargetPath(target);
  if (!requested) {
    requested = (await vscode.window.showInputBox({
      prompt: 'Workspace-relative Project Forge review artifact path',
      placeHolder: '.project-forge/spec-<slug>.md (or legacy .project-forge/spec.md)',
      ignoreFocusOut: true,
    })) || '';
  }
  requested = requested.trim();
  if (!requested) {
    return undefined;
  }

  const folders = vscode.workspace.workspaceFolders || [];
  if (!folders.length) {
    throw new Error('No VS Code workspace is open.');
  }

  if (path.isAbsolute(requested)) {
    const candidate = canonicalExistingPath(requested);
    const owner = folders.find((folder) => isPathInside(folder.uri.fsPath, candidate));
    if (!owner) {
      throw new Error('Review artifact must be inside the open workspace.');
    }
    if (!isRegularFile(candidate)) {
      throw new Error(`Review artifact was not found: ${requested}`);
    }
    return vscode.Uri.file(candidate);
  }

  const matches = [];
  for (const folder of folders) {
    const candidate = canonicalExistingPath(path.resolve(folder.uri.fsPath, requested));
    if (!isPathInside(folder.uri.fsPath, candidate) || !isRegularFile(candidate)) {
      continue;
    }
    matches.push({ folder, uri: vscode.Uri.file(candidate) });
  }

  if (matches.length === 1) {
    return matches[0].uri;
  }
  if (!matches.length) {
    throw new Error(`Review artifact was not found in the open workspace: ${requested}`);
  }

  throw new Error(`Review artifact path is ambiguous across workspace folders: ${requested}`);
}

function requestedReviewMode(uri) {
  const extension = path.extname(uri.fsPath).toLowerCase();
  return extension === '.md' || extension === '.markdown'
    ? 'markdown-preview'
    : 'editor-preview';
}

async function presentReviewArtifact(target, options = {}) {
  const notify = options.notify !== false;
  let uri;
  try {
    uri = await resolveReviewUri(target);
    if (!uri) {
      return {
        status: 'cancelled',
        uri: null,
        requestedMode: null,
        openedMode: null,
        message: 'No review artifact was selected.',
      };
    }

    const requestedMode = requestedReviewMode(uri);
    if (requestedMode === 'markdown-preview') {
      try {
        await vscode.commands.executeCommand('markdown.showPreview', uri);
        return {
          status: 'opened',
          uri: uri.toString(),
          requestedMode,
          openedMode: 'rendered-markdown',
          message: 'Rendered Markdown preview opened.',
        };
      } catch {
        // Fall back to the normal editor preview surface when Markdown preview is unavailable.
      }
    }

    await vscode.commands.executeCommand('vscode.open', uri, {
      preview: true,
      preserveFocus: false,
    });
    return {
      status: 'opened',
      uri: uri.toString(),
      requestedMode,
      openedMode: 'editor-preview',
      message: requestedMode === 'markdown-preview'
        ? 'Rendered Markdown preview was unavailable; editor preview opened instead.'
        : 'Editor preview opened.',
    };
  } catch (error) {
    const message = error && error.message ? error.message : String(error);
    if (notify) {
      await vscode.window.showWarningMessage(`Project Forge review artifact: ${message}`);
    }
    return {
      status: 'failed',
      uri: uri ? uri.toString() : null,
      requestedMode: uri ? requestedReviewMode(uri) : null,
      openedMode: null,
      message,
    };
  }
}

async function openReviewArtifact(target) {
  return presentReviewArtifact(target, { notify: true });
}

class OpenReviewArtifactTool {
  async invoke(options) {
    const result = await presentReviewArtifact(options && options.input, { notify: false });
    return new vscode.LanguageModelToolResult([
      new vscode.LanguageModelTextPart(JSON.stringify(result)),
    ]);
  }
}

class WorkItemDecorationProvider {
  constructor() {
    this._onDidChangeFileDecorations = new vscode.EventEmitter();
    this.onDidChangeFileDecorations = this._onDidChangeFileDecorations.event;
    this.byPath = new Map();
    this.uris = [];
  }

  provideFileDecoration(uri) {
    const entry = this.byPath.get(path.normalize(uri.fsPath));
    if (!entry) return undefined;
    if (entry.state === 'complete') {
      return {
        badge: '✓',
        color: new vscode.ThemeColor('gitDecoration.addedResourceForeground'),
        tooltip: 'Project Forge: ' + entry.group + ' — ' + entry.detail,
        propagate: false,
      };
    }
    if (entry.state === 'in-progress') {
      return {
        badge: '●',
        color: new vscode.ThemeColor('gitDecoration.modifiedResourceForeground'),
        tooltip: 'Project Forge: ' + entry.group + ' — ' + entry.detail,
        propagate: false,
      };
    }
    return undefined;
  }

  setSnapshots(snapshots) {
    const next = new Map();
    const nextUris = [];
    for (const snapshot of snapshots) {
      for (const row of snapshot.rows) {
        if (!row.folder) continue;
        nextUris.push(row.folder.uri);
        next.set(path.normalize(row.folder.uri.fsPath), row);
      }
    }
    const changed = [...this.uris, ...nextUris];
    this.byPath = next;
    this.uris = nextUris;
    if (changed.length) this._onDidChangeFileDecorations.fire(changed);
  }

  dispose() { this._onDidChangeFileDecorations.dispose(); }
}

// One in-flight load, at most one start per interval, and one trailing load.
// Ordinary events do not discard valid results. Authority changes explicitly
// invalidate in-flight results; the caller immediately removes old evidence.
function createRefreshQueue(load, publish, onError = () => {}, options = {}) {
  const { intervalMs = 15000, now = Date.now, schedule = setTimeout,
    cancel = clearTimeout, onStart = () => {} } = options;
  let lastStart = -Infinity;
  let epoch = 0;
  let running = false;
  let disposed = false;
  let timer;
  let waiting = [];
  let active = [];

  function pump() {
    if (disposed || running || timer !== undefined || !waiting.length) return;
    const delay = Math.max(0, lastStart + intervalMs - now());
    if (delay > 0) {
      timer = schedule(() => { timer = undefined; pump(); }, delay);
      return;
    }
    running = true;
    lastStart = now();
    const observed = epoch;
    active = waiting;
    waiting = [];
    void (async () => {
      try {
        onStart();
        const snapshots = await load();
        if (!disposed && observed === epoch) publish(snapshots);
      } catch {
        if (!disposed && observed === epoch) onError();
      } finally {
        if (!disposed && observed !== epoch) waiting.unshift(...active);
        else for (const resolve of active) resolve();
        active = [];
        running = false;
        pump();
      }
    })();
  }

  return {
    request({ invalidate = false } = {}) {
      if (disposed) return Promise.resolve();
      if (invalidate) epoch += 1;
      return new Promise(resolve => {
        waiting.push(resolve);
        pump();
      });
    },
    dispose() {
      disposed = true;
      if (timer !== undefined) cancel(timer);
      timer = undefined;
      for (const resolve of [...active, ...waiting]) resolve();
      active = [];
      waiting = [];
    },
  };
}

function pendingSnapshot(folder) {
  return { root: folder.uri.fsPath, name: folder.name, source: 'unknown', rows: [],
    diagnostics: ['Refreshing — previous status and links are not current'] };
}

// Resolve the actual Git paths, not root-relative .git assumptions. Linked
// worktrees share the common config but have their own HEAD/worktree config.
async function readRootAuthority(root, execute = command) {
  const [config, top, layout, remote, branch] = await Promise.all([
    workspaceSource(root),
    execute('git', ['rev-parse', '--show-toplevel'], root),
    execute('git', ['rev-parse', '--path-format=absolute', '--git-path', 'config',
      '--git-path', 'config.worktree', '--git-path', 'HEAD'], root),
    execute('git', ['remote', 'get-url', 'origin'], root),
    execute('git', ['branch', '--show-current'], root),
  ]);
  if (config.error) return { error: config.error };
  if (!top.ok || canonicalExistingPath(top.value) !== canonicalExistingPath(root) || !layout.ok || !branch.ok) {
    return { error: 'Git authority layout or branch could not be verified' };
  }
  const paths = layout.value.split(/\r?\n/);
  const names = ['config', 'config.worktree', 'HEAD'];
  if (paths.length !== names.length || paths.some((p, i) => !path.isAbsolute(p) ||
      path.basename(p) !== names[i] || /[\0\r\n]/.test(p))) {
    return { error: 'Git authority paths could not be verified' };
  }
  return { source: config.source, repo: remote.ok ? githubOrigin(remote.value)?.toLowerCase() || null : null,
    branch: branch.value, paths: paths.map(p => path.normalize(p)) };
}

function sameAuthority(a, b) {
  return Boolean(a && b && !a.error && !b.error && a.source === b.source && a.repo === b.repo &&
    a.branch === b.branch && JSON.stringify(a.paths) === JSON.stringify(b.paths));
}

// Watch only exact Git-resolved authority filenames, including missing optional
// config.worktree creation and atomic config replacement. Directory watches
// work for both normal and linked checkouts. Never read or log config contents.
function watchAuthorityFiles(paths, onChange, onError) {
  const parents = new Map();
  for (const file of paths) {
    const parent = path.dirname(file);
    if (!parents.has(parent)) parents.set(parent, new Set());
    parents.get(parent).add(path.basename(file));
  }
  const handles = [];
  let active = true;
  function dispose() {
    active = false;
    for (const handle of handles) handle.close();
    handles.length = 0;
  }
  try {
    for (const [parent, names] of parents) {
      const handle = fs.watch(parent, { persistent: false }, (_event, name) => {
        if (active && (name === null || name === undefined || names.has(String(name)))) onChange();
      });
      handles.push(handle);
      handle.on('error', () => {
        if (!active) return;
        dispose();
        onError();
      });
    }
  } catch { dispose(); }
  return { paths, isActive: () => active, dispose };
}

function unavailableSnapshot(folder, reason) {
  return { root: folder.uri.fsPath, name: folder.name, source: 'unknown', rows: [], diagnostics: [reason] };
}

// Validate all authorities again AFTER all root loads, not merely after each
// individual request. Watch invalidation also rejects the in-flight epoch.
async function collectRootSnapshots(folders, compute, readAuthority, ensureWatch) {
  const loaded = [];
  for (const folder of folders) {
    const root = folder.uri.fsPath;
    const authority = await readAuthority(root);
    if (authority.error) {
      loaded.push({ folder, snapshot: unavailableSnapshot(folder, authority.error) });
      continue;
    }
    const watch = ensureWatch(root, authority.paths);
    if (!watch || !watch.isActive()) {
      loaded.push({ folder, snapshot: unavailableSnapshot(folder, 'Git authority files cannot be watched safely') });
      continue;
    }
    const result = await compute(root);
    loaded.push({ folder, authority, watch, snapshot: { ...result, root, name: folder.name } });
  }
  return Promise.all(loaded.map(async entry => {
    if (!entry.authority) return entry.snapshot;
    const current = await readAuthority(entry.folder.uri.fsPath);
    if (!entry.watch.isActive() || !sameAuthority(entry.authority, current)) {
      return unavailableSnapshot(entry.folder, 'Workspace authority changed during multi-root refresh; refresh again');
    }
    return entry.snapshot;
  }));
}

function activate(context, dependencies = {}) {
  require('./console.js').activateConsole(context, vscode, {command, checkoutEvidence, workspaceSource, githubOrigin});
  const provider = new WorkItemDecorationProvider();
  context.subscriptions.push(provider, vscode.window.registerFileDecorationProvider(provider));
  const roots = () => vscode.workspace.isTrusted === true ? vscode.workspace.workspaceFolders || [] : [];
  let snapshots = [];
  const publish = next => { snapshots = next; provider.setSnapshots(next); };
  const compute = dependencies.compute || computeRootStatus;
  const readAuthority = dependencies.readAuthority || readRootAuthority;
  const openAuthorityWatch = dependencies.watchAuthorityFiles || watchAuthorityFiles;
  const authorityWatches = new Map();
  let disposed = false;
  function ensureWatch(root, paths) {
    if (disposed || !roots().some(folder => folder.uri.fsPath === root)) return undefined;
    const previous = authorityWatches.get(root);
    if (previous?.isActive() && JSON.stringify(previous.paths) === JSON.stringify(paths)) return previous;
    previous?.dispose();
    const watch = openAuthorityWatch(paths, () => void invalidateRoot(root), () => void invalidateRoot(root));
    authorityWatches.set(root, watch);
    return watch;
  }
  // Only roots with real local item folders can display Explorer badges.
  // Keep local folder watchers to discover newly created items, but never
  // poll GitHub or inspect Git authority merely to populate an absent tree.
  let timer;
  const stopTimer = () => {
    if (timer !== undefined) (dependencies.clearInterval || clearInterval)(timer);
    timer = undefined;
  };
  const queue = createRefreshQueue(async () => {
    const eligible = [];
    for (const folder of roots()) {
      if ((await listWorkItemFolders(folder.uri.fsPath)).length) eligible.push(folder);
    }
    if (disposed) return [];
    const current = new Set(eligible.map(folder => folder.uri.fsPath));
    for (const [root, watch] of authorityWatches) {
      if (!current.has(root)) { watch.dispose(); authorityWatches.delete(root); }
    }
    if (!eligible.length) { stopTimer(); return []; }
    if (timer === undefined) timer = (dependencies.setInterval || setInterval)(() => void refresh(), REFRESH_INTERVAL_MS);
    return collectRootSnapshots(eligible, compute, readAuthority, ensureWatch);
  }, publish, () => publish([]), {
    ...dependencies.queueOptions,
    onStart: () => publish(roots().map(pendingSnapshot)),
  });
  context.subscriptions.push(queue, { dispose: () => {
    disposed = true;
    stopTimer();
    for (const watch of authorityWatches.values()) watch.dispose();
    authorityWatches.clear();
  } });
  const refresh = () => queue.request();
  const invalidateRoot = root => {
    if (disposed || !roots().some(folder => folder.uri.fsPath === root)) return Promise.resolve();
    const previous = new Map(snapshots.map(snapshot => [snapshot.root, snapshot]));
    publish(roots().map(folder => folder.uri.fsPath === root || !previous.has(folder.uri.fsPath)
      ? pendingSnapshot(folder) : previous.get(folder.uri.fsPath)));
    return queue.request({ invalidate: true });
  };
  context.subscriptions.push(
    vscode.commands.registerCommand('projectForge.refreshWorkItemStatus', refresh),
    vscode.commands.registerCommand('projectForge.openReviewArtifact', openReviewArtifact),
  );

  if (
    vscode.lm &&
    typeof vscode.lm.registerTool === 'function' &&
    typeof vscode.LanguageModelToolResult === 'function' &&
    typeof vscode.LanguageModelTextPart === 'function'
  ) {
    context.subscriptions.push(
      vscode.lm.registerTool(REVIEW_TOOL_NAME, new OpenReviewArtifactTool()),
    );
  }

  context.subscriptions.push(vscode.window.onDidChangeWindowState(event => {
    if (event.focused) void refresh();
  }));
  let watchers = [];
  function watchRoots() {
    for (const watcher of watchers) watcher.dispose();
    watchers = [];
    for (const folder of roots()) {
      for (const pattern of ['.git', '.git/HEAD', '.git/refs/heads/**', '.git/config',
        '.git/config.worktree', 'docs/work-items', 'docs/work-items/**',
        '.github/project-forge-workspace.json']) {
        const watcher = vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(folder, pattern));
        const authority = !pattern.startsWith('docs/work-items');
        const invalidate = () => void invalidateRoot(folder.uri.fsPath);
        watcher.onDidChange(authority ? invalidate : () => void refresh());
        watcher.onDidCreate(invalidate);
        watcher.onDidDelete(invalidate);
        watchers.push(watcher);
      }
    }
  }
  watchRoots();
  context.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(() => {
    publish([]);
    const currentRoots = new Set(roots().map(folder => folder.uri.fsPath));
    for (const [root, watch] of authorityWatches) if (!currentRoots.has(root)) {
      watch.dispose();
      authorityWatches.delete(root);
    }
    watchRoots();
    void queue.request({ invalidate: true });
  }));
  context.subscriptions.push({ dispose: () => { for (const watcher of watchers) watcher.dispose(); } });
  void refresh();
}

function deactivate() {}

module.exports = {
  activate, deactivate, openReviewArtifact, presentReviewArtifact, resolveReviewUri,
  // Pure/fixture-testable evidence and refresh functions; no new runtime dependencies.
  githubOrigin, failureCode, workspaceSource, githubPages, githubIssueStatuses,
  checkoutEvidence, resolveIssueRows, resolveLocalRows,
  computeRootStatus, createRefreshQueue, WorkItemDecorationProvider,
  readRootAuthority, watchAuthorityFiles, collectRootSnapshots,
};
