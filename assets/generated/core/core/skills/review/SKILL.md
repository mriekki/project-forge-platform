---
name: review
description: "Review an exact implementation diff and observed evidence."
user-invocable: true
disable-model-invocation: true
---

# Review

Review the accepted work item, current base/head, exact diff, relevant tests, and observed CI. Keep the review bounded to changed behavior and necessary ownership or contract context. Do not edit files or broaden scope.

Apply the Constitution's material-risk rule. Reserve **BLOCKING** for concrete defects, security or credential leaks, or ownership/contract breaks; do not block on hypothetical local races or theoretical edge cases. State missing evidence without claiming it passed.

Report path, evidence, remedy, and a single **READY**, **CHANGES REQUIRED**, or **INSUFFICIENT EVIDENCE** verdict. Review is not human approval or authority to merge, release, or deploy Production.
