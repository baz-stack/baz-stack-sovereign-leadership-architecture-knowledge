# Atlas publication state machine

This small state machine coordinates a single publishing producer with a shared
GitHub state file. Specialist agents submit article candidates and reviews; only
the publisher makes external changes.

The repository is always passed explicitly. The current approved public knowledge
repository is `baz-stack/baz-stack-sovereign-leadership-architecture-knowledge`.
No credentials, unpublished copy, customer data, email addresses, private file
links or internal source contents belong in public state. Use opaque SHA256
references for review and rollback artifacts and keep the underlying files private.

## Shared locking

Read the state file and its blob SHA with the supported GitHub connector. Build
one proposed transition and use `update_file` with that same expected SHA. A stale
SHA rejection or uncertain response grants no publication permission. Reread and
reconcile rather than blindly retrying. Local files and SQLite are not shared locks.

Resource identity is platform + account + stable destination ID. Changing article
copy cannot evade a lock. Canonical URL collisions are also blocked. Locks have no
automatic timeout or owner takeover. `epoch` revokes earlier ownership but must not
be changed while an upstream mutation may still be active.

```
python plan_transition.py current.json ACTUAL_BLOB_SHA command.json transition \
  --repository baz-stack/baz-stack-sovereign-leadership-architecture-knowledge
```

The planner prepares connector arguments only. Its output is not a remote lock.
The caller must perform the supported SHA-checked update and retain its receipt.

## Publication sequence

1. Claim the destination by successful shared-state update: LOCKED.
2. Verify exact content, independent review, rights, destination, duplicate intent
   and private rollback snapshot. Record opaque artifact hashes: PREPARED.
3. Commit IN_FLIGHT before making one authorized platform mutation with the
   recorded idempotency key.
4. Save the successful response: WRITE_CONFIRMED. Any uncertain result remains
   blocked in IN_FLIGHT or RECONCILE until destination readback resolves it.
5. Read the actual platform and live page. Match the reviewed content, stable ID,
   revision and observed status. Only then record VERIFIED_PUBLISHED,
   VERIFIED_SCHEDULED or VERIFIED_DRAFT.
6. A scheduled article is not a published article. After its due time, the watcher
   calls `observe_scheduled_publication` only after the same content and ID read
   back PUBLISHED. This transition never issues or permits another platform write.

`payload_sha256` covers a deterministic content projection. Exclude mutable
lifecycle fields such as status, updatedAt and currentVersion. Verify scheduling
metadata separately. `request_sha256` covers the complete exact mutation request.
Readback must normalize related objects to their IDs consistently.

## Scope and evidence

This code does not make platform calls, schedule a background runtime, create
content or send email. It records and validates the publication transitions.
The controller must provide the supported connector and actual live evidence.
The full state is authoritative only when every producer uses the same shared file.

`python -m unittest -v test_atlas_state.py` exercises 14 local cases, including
concurrent stale snapshots, wrong owners, changed drafts, duplicate writes,
uncertain results, revision baselines and scheduled publication readback.
Passing these tests does not prove a remote connector, search indexing, page rank,
AI citation or future unattended execution.
