#!/usr/bin/env python3
"""Bounded, read-only GitHub Actions evidence; never authorizes delivery."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import subprocess
import sys
import time
from urllib.parse import quote, urlencode

MAX_WAIT = 600
POLL = 30
MAX_PAGES = 5
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")
PENDING = {"queued", "requested", "waiting", "pending", "in_progress"}
FAILED = {"failure", "timed_out", "action_required", "startup_failure", "stale"}


class EvidenceError(Exception):
    pass


class StaleHead(EvidenceError):
    pass


class EvidenceChanged(EvidenceError):
    pass


class GitHub:
    def __init__(self, deadline, clock=time.monotonic, runner=subprocess.run):
        self.deadline, self.clock, self.runner = deadline, clock, runner

    def get(self, path, *, array=False):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise EvidenceError("observation budget exhausted")
        try:
            proc = self.runner(
                ["gh", "api", "--hostname", "github.com", "--method", "GET", path],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=min(remaining, 20), check=False,
            )
            if proc.returncode or len(proc.stdout) > 8_000_000:
                raise EvidenceError("GitHub read unavailable or response too large")
            value = json.loads(proc.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise EvidenceError("GitHub read unavailable or invalid") from exc
        if not isinstance(value, list if array else dict):
            raise EvidenceError("unexpected GitHub response")
        return value

    def pages(self, path, key, **query):
        seen = {}
        expected_total = None
        for page in range(1, MAX_PAGES + 1):
            value = self.get(path + "?" + urlencode(
                {**query, "per_page": 100, "page": page}))
            rows, total = value.get(key), value.get("total_count")
            if (not isinstance(rows, list) or type(total) is not int
                    or total < 0 or len(rows) > 100
                    or (expected_total is not None and total != expected_total)):
                raise EvidenceError("incomplete or changing GitHub pagination")
            expected_total = total
            for row in rows:
                if (not isinstance(row, dict) or type(row.get("id")) is not int
                        or row["id"] <= 0 or row["id"] in seen):
                    raise EvidenceError("invalid or duplicate paginated identity")
                seen[row["id"]] = row
            if len(seen) == total:
                return list(seen.values())
            if len(seen) > total or len(rows) < 100:
                raise EvidenceError("incomplete GitHub pagination")
        raise EvidenceError("GitHub pagination limit reached")


def state_of(status, conclusion):
    if status in PENDING:
        return "QUEUED" if status in {"queued", "requested"} else "WAITING"
    if status != "completed":
        return "UNKNOWN"
    if conclusion == "success":
        return "PASSED"
    if conclusion == "cancelled":
        return "CANCELLED"
    if conclusion in FAILED:
        return "FAILED"
    # A skipped/neutral required job is not evidence of a successful test.
    return "UNKNOWN"


def identity(api, repo, pr, head):
    if pr is not None:
        p = api.get(f"repos/{repo}/pulls/{pr}")
        if (p.get("number") != pr or p.get("state") != "open"
                or p.get("base", {}).get("repo", {}).get("full_name", "").lower() != repo.lower()):
            raise EvidenceError("open PR identity unavailable")
        if p.get("head", {}).get("sha") != head:
            raise StaleHead("PR head changed")
        ref = p.get("head", {}).get("ref")
        origin = p.get("head", {}).get("repo", {}).get("full_name")
        if not isinstance(ref, str) or not ref or not isinstance(origin, str) or not REPO.fullmatch(origin):
            raise EvidenceError("PR source identity unavailable")
        base_ref = p.get("base", {}).get("ref")
        base_sha = p.get("base", {}).get("sha")
        if not isinstance(base_ref, str) or not base_ref or not isinstance(base_sha, str) or not SHA.fullmatch(base_sha):
            raise EvidenceError("PR base identity unavailable")
        return ref, origin.lower(), base_ref, base_sha
    metadata = api.get(f"repos/{repo}")
    branch = metadata.get("default_branch")
    if metadata.get("full_name", "").lower() != repo.lower() or not isinstance(branch, str) or not branch:
        raise EvidenceError("default branch identity unavailable")
    ref = api.get(f"repos/{repo}/branches/{quote(branch, safe='')}")
    if ref.get("commit", {}).get("sha") != head:
        raise StaleHead("default branch head changed")
    return branch, repo.lower(), branch, head


def snapshot(api, repo, pr, head, expected):
    target = identity(api, repo, pr, head)
    branch, origin = target[:2]
    event = "pull_request" if pr is not None else "push"
    runs = api.pages(f"repos/{repo}/actions/runs", "workflow_runs", head_sha=head)
    relevant = []
    other = []
    unique_pr = None
    ambiguous_workflows = set()
    for run in runs:
        if run.get("head_sha") != head:
            raise EvidenceError("run query returned a different head")
        if run.get("event") != event:
            other.append({"id": run["id"], "event": run.get("event"),
                          "attempt": run.get("run_attempt"), "status": run.get("status")})
            continue
        if (run.get("head_branch") != branch
                or run.get("head_repository", {}).get("full_name", "").lower() != origin
                or run.get("repository", {}).get("full_name", "").lower() != repo.lower()):
            other.append({"id": run["id"], "event": event,
                          "attempt": run.get("run_attempt"), "status": run.get("status"),
                          "association": "unverified"})
            ambiguous_workflows.add(run.get("name"))
            continue
        if pr is not None:
            links = run.get("pull_requests")
            linked = isinstance(links, list) and len(links) == 1 and (
                isinstance(links[0], dict) and links[0].get("number") == pr)
            if links == []:
                # GitHub commonly omits PR links. Only accept a unique PR for
                # this exact source branch across all states, not just open PRs.
                if unique_pr is None:
                    query = urlencode({"state": "all", "head": origin.split("/")[0] + ":" + branch,
                                       "per_page": 100})
                    prs = api.get(f"repos/{repo}/pulls?" + query, array=True)
                    unique_pr = (len(prs) == 1 and prs[0].get("number") == pr
                                 and prs[0].get("head", {}).get("sha") == head
                                 and prs[0].get("head", {}).get("ref") == branch
                                 and prs[0].get("head", {}).get("repo", {}).get("full_name", "").lower() == origin)
                linked = unique_pr
            if not linked:
                ambiguous_workflows.add(run.get("name"))
                # A same-SHA PR run without a unique association is not proof.
                other.append({"id": run["id"], "event": event,
                              "attempt": run.get("run_attempt"), "status": run.get("status"),
                              "association": "unverified"})
                continue
        relevant.append(run)

    checks, selected = [], {}
    jobs_cache = {}
    for workflow, job in expected:
        candidates = [r for r in relevant if r.get("name") == workflow]
        row = {"workflow": workflow, "job": job, "state": "NOT_TRIGGERED"}
        if workflow in ambiguous_workflows:
            row.update(state="UNKNOWN", reason="same-head workflow association ambiguous")
        elif not candidates:
            pass
        elif len(candidates) != 1:
            row.update(state="UNKNOWN", reason="multiple matching workflow runs",
                       candidate_run_ids=[r["id"] for r in candidates])
        else:
            r = candidates[0]
            rid, attempt = r["id"], r.get("run_attempt")
            if type(attempt) is not int or attempt < 1:
                raise EvidenceError("run attempt unavailable")
            run_state = state_of(r.get("status"), r.get("conclusion"))
            selected[rid] = {"id": rid, "attempt": attempt, "workflow": workflow,
                             "status": r.get("status"), "conclusion": r.get("conclusion")}
            row.update(run_id=rid, attempt=attempt)
            if run_state != "PASSED":
                row["state"] = run_state
            else:
                if rid not in jobs_cache:
                    jobs_cache[rid] = api.pages(
                        f"repos/{repo}/actions/runs/{rid}/attempts/{attempt}/jobs", "jobs")
                jobs = [j for j in jobs_cache[rid] if j.get("name") == job]
                if len(jobs) != 1:
                    row.update(state="UNKNOWN", reason="expected job missing or ambiguous")
                else:
                    j = jobs[0]
                    if j.get("run_id") != rid or j.get("run_attempt") != attempt:
                        raise EvidenceError("job attempt does not match the selected run")
                    row.update(job_id=j["id"], state=state_of(j.get("status"), j.get("conclusion")))
        checks.append(row)

    # Recheck selected attempts and delivery identity after the evidence reads.
    for r in selected.values():
        live = api.get(f"repos/{repo}/actions/runs/{r['id']}")
        if (live.get("id") != r["id"] or live.get("head_sha") != head
                or live.get("run_attempt") != r["attempt"]
                or live.get("status") != r["status"]
                or live.get("conclusion") != r["conclusion"]):
            raise EvidenceChanged("workflow attempt or status changed; refresh")
    if identity(api, repo, pr, head) != target:
        raise StaleHead("delivery identity changed")
    # Do not accept a green snapshot if another run appeared during inspection.
    if all(row["state"] == "PASSED" for row in checks):
        latest = api.pages(f"repos/{repo}/actions/runs", "workflow_runs", head_sha=head)
        def signature(rows):
            return {(r["id"], r.get("run_attempt"), r.get("status"), r.get("conclusion"))
                    for r in rows}
        if signature(latest) != signature(runs):
            raise EvidenceChanged("workflow inventory changed; refresh")
        if unique_pr:
            prs = api.get(f"repos/{repo}/pulls?" + query, array=True)
            if len(prs) != 1 or prs[0].get("number") != pr or prs[0].get("head", {}).get("sha") != head:
                raise EvidenceError("PR association changed; refresh")
        if identity(api, repo, pr, head) != target:
            raise StaleHead("delivery identity changed")

    states = {row["state"] for row in checks}
    if "FAILED" in states:
        state = "FAILED"
    elif "CANCELLED" in states:
        state = "CANCELLED"
    elif states == {"PASSED"}:
        state = "PASSED"
    elif "UNKNOWN" in states:
        state = "UNKNOWN"
    elif states == {"NOT_TRIGGERED"}:
        state = "NOT_TRIGGERED"
    elif states <= {"QUEUED", "PASSED"}:
        state = "QUEUED"
    else:
        state = "WAITING"
    return {"state": state, "head_ref": branch, "head_repository": origin,
            "base_ref": target[2], "base_sha": target[3],
            "checks": checks, "runs": list(selected.values()),
            "other_same_head_runs": other}


def observe(repo, pr, head, expected, wait_seconds=0, prior_seconds=0, *,
            clock=time.monotonic, sleep=time.sleep, api_factory=GitHub, progress=None):
    start = clock()
    allowance = min(wait_seconds, MAX_WAIT - prior_seconds)
    # A one-shot status read is independently bounded; it does not sleep.
    deadline = start + (allowance if allowance else min(30, MAX_WAIT - prior_seconds))
    result = {}
    while True:
        try:
            result = snapshot(api_factory(deadline, clock), repo, pr, head, expected)
        except StaleHead as exc:
            result = {"state": "STALE_HEAD", "reason": str(exc)}
        except EvidenceChanged as exc:
            result = {"state": "WAITING", "reason": str(exc)}
        except EvidenceError as exc:
            result = {"state": "UNKNOWN", "reason": str(exc)}
        except (AttributeError, TypeError, KeyError):
            result = {"state": "UNKNOWN", "reason": "malformed GitHub evidence"}
        state = result["state"]
        if state not in {"QUEUED", "WAITING", "NOT_TRIGGERED"} or not allowance:
            break
        remaining = deadline - clock()
        if remaining <= POLL:
            result["last_observed_state"] = state
            result["state"] = "TIMED_OUT"
            break
        if progress:
            progress(state)
        sleep(POLL)
    elapsed = max(0, math.ceil(clock() - start))
    next_action = {
        "PASSED": "revalidate current applicable policy and existing delivery gates",
        "FAILED": "inspect exact failed run; use existing authorized correction workflow",
        "CANCELLED": "inspect cancellation; do not infer success",
        "STALE_HEAD": "reconcile new head and invalidate stale acceptance as applicable",
        "NOT_TRIGGERED": "check applicability and delayed or manual runs before authorized retry",
        "TIMED_OUT": "checkpoint and resume from live evidence within remaining budget",
    }.get(result["state"], "checkpoint and inspect live evidence; do not merge from this result")
    return {"repository": repo, "pr": pr, "head": head,
            "expected": [{"workflow": workflow, "job": job} for workflow, job in expected],
            "phase": "pull_request" if pr is not None else "default_branch",
            "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "elapsed_seconds": elapsed, "cumulative_seconds": prior_seconds + elapsed,
            "next_action": next_action, **result,
            "authority": "observed Actions only; not merge or policy authorization"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int)
    parser.add_argument("--head", required=True, help="exact PR or default-branch commit SHA")
    parser.add_argument("--expect", action="append", required=True, metavar="WORKFLOW::JOB")
    parser.add_argument("--wait-seconds", type=int, default=0)
    parser.add_argument("--prior-seconds", type=int, default=0,
                        help="observation time already spent in this delivery phase")
    parser.add_argument("--compact", action="store_true",
                        help="omit supplementary run inventory; retain exact named-check evidence")
    args = parser.parse_args(argv)
    expected = [tuple(item.split("::")) for item in args.expect]
    if (not REPO.fullmatch(args.repo) or any(part in {".", ".."} for part in args.repo.split("/"))
            or not SHA.fullmatch(args.head) or (args.pr is not None and args.pr <= 0)
            or not 0 <= args.wait_seconds <= MAX_WAIT
            or not 0 <= args.prior_seconds < MAX_WAIT
            or any(len(pair) != 2 or not all(part.strip() for part in pair) for pair in expected)
            or len(set(expected)) != len(expected)):
        parser.error("supply an exact repository/head, unique workflow::job names, and bounded budget")
    result = observe(args.repo, args.pr, args.head, expected, args.wait_seconds,
                     args.prior_seconds, progress=lambda state: print(
                         f"CI {state}; bounded observation continues", file=sys.stderr, flush=True))
    if args.compact:
        for field in ("runs", "other_same_head_runs"):
            if field in result:
                result[field + "_count"] = len(result.pop(field))
    print(json.dumps(result, indent=None if args.compact else 2))
    return 0 if result["state"] == "PASSED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
