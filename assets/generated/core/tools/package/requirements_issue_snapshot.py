#!/usr/bin/env python3
"""Metadata-only comparison of evidence retrieved by an authenticated host.

This is not a GitHub client, requirements classifier, or approval authority.
Input is transient JSON on stdin; raw source content is never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _timestamp(value):
    _require(isinstance(value, str), "missing timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("invalid timestamp") from None
    _require(parsed.tzinfo is not None, "timestamp requires timezone")
    return value


def _positive(value):
    _require(type(value) is int and value > 0, "invalid Issue/comment identity")
    return value


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _fingerprint(record, keys):
    _require(isinstance(record, dict) and all(key in record for key in keys),
             "incomplete Issue/comment record")
    # Hash the full selected evidence, including author and mutable content.
    return hashlib.sha256(_json({key: record[key] for key in keys}).encode("ascii")).hexdigest()


def capture(data):
    _require(isinstance(data, dict) and data.get("complete") is True,
             "incomplete source retrieval")
    repo, commit = data.get("repository"), data.get("commit")
    _require(isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo),
             "invalid repository")
    _require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit),
             "invalid source commit")
    scope = data.get("scope")
    if scope != "all":
        _require(isinstance(scope, list), "invalid linked Issue scope")
        scope = sorted(_positive(n) for n in scope)
        _require(len(scope) == len(set(scope)), "duplicate linked Issue")
    retrieved = _timestamp(data.get("retrievedAt"))
    entries = data.get("issues")
    _require(isinstance(entries, list), "missing Issue inventory")
    origin = "https://github.com/" + repo + "/issues"
    issues, seen, issue_ids, comment_ids = [], set(), set(), set()
    for entry in entries:
        _require(isinstance(entry, dict), "invalid Issue inventory entry")
        issue, comments = entry.get("issue"), entry.get("comments")
        _require(isinstance(issue, dict) and "pull_request" not in issue,
                 "expected Issue, not pull request")
        n, identity = _positive(issue.get("number")), _positive(issue.get("id"))
        _require(n not in seen and identity not in issue_ids, "duplicate Issue")
        seen.add(n)
        issue_ids.add(identity)
        url = f"{origin}/{n}"
        _require(issue.get("html_url") == url and issue.get("state") in ("open", "closed"),
                 "wrong Issue repository or state")
        count = issue.get("comments")
        _require(type(count) is int and isinstance(comments, list) and count == len(comments),
                 "incomplete comment inventory")
        selected = []
        for comment in comments:
            _require(isinstance(comment, dict), "invalid comment record")
            cid = _positive(comment.get("id"))
            curl = f"{url}#issuecomment-{cid}"
            _require(cid not in comment_ids and comment.get("html_url") == curl,
                     "duplicate or wrong Issue comment")
            comment_ids.add(cid)
            selected.append({"id": cid, "url": curl, "updatedAt": _timestamp(comment.get("updated_at")),
                             "sha256": _fingerprint(comment, ("body", "user", "author_association"))})
        # Labels are unordered. Avoid hashing pagination/response order.
        labels = issue.get("labels")
        _require(isinstance(labels, list) and all(isinstance(x, dict) and isinstance(x.get("name"), str)
                                                  for x in labels), "incomplete Issue labels")
        record = dict(issue, labels=sorted(x["name"] for x in labels))
        issues.append({"number": n, "id": identity, "url": url,
                       "updatedAt": _timestamp(issue.get("updated_at")),
                       "sha256": _fingerprint(record, ("title", "body", "state", "state_reason",
                                                        "labels", "user", "author_association")),
                       "comments": sorted(selected, key=lambda x: x["id"])})
    if scope != "all":
        _require(seen == set(scope), "missing or unexpected linked Issue")
    snapshot = {"sourceCommit": commit, "scope": scope, "retrievedAt": retrieved,
                "issues": sorted(issues, key=lambda x: x["number"])}
    return {"path": origin, "kind": "github-issue-snapshot", "authority": "evidence-only",
            "treatment": "reference", "reason": _json(snapshot)}


def check(reviewed, current):
    fresh = capture(current)
    _require(isinstance(reviewed, dict) and isinstance(reviewed.get("reason"), str),
             "missing reviewed snapshot")
    try:
        before = json.loads(reviewed["reason"])
        after = json.loads(fresh["reason"])
    except (ValueError, TypeError):
        raise ValueError("invalid reviewed snapshot") from None
    _require(isinstance(before, dict), "invalid reviewed snapshot")
    _timestamp(before.get("retrievedAt"))
    before.pop("retrievedAt")
    after.pop("retrievedAt")
    _require(dict(reviewed, reason=_json(before)) == dict(fresh, reason=_json(after)),
             "reviewed Issue evidence changed; refresh and reconcile")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "check"))
    args = parser.parse_args()
    try:
        data = json.load(sys.stdin)
        if args.action == "capture":
            print(json.dumps(capture(data), indent=2))
        else:
            _require(isinstance(data, dict), "missing check input")
            check(data.get("reviewed"), data.get("current"))
            print("Issue snapshot matches reviewed evidence")
    except json.JSONDecodeError:
        print("Issue snapshot refused: invalid JSON", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Issue snapshot refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
