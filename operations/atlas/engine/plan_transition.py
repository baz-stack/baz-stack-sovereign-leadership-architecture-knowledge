"""Prepare one connector SHA-CAS update. This script never performs a remote write.

Usage: python plan_transition.py state.current.json current_blob_sha command.json out --repository owner/name
The caller must execute out.operation.json once and reconcile any ambiguous result.
"""
import argparse
import json
from pathlib import Path

from atlas_state import Ledger, serialize

STATE_PATH = "operations/atlas/state.json"


class PlanningStore:
    def __init__(self, value, revision):
        self.value, self.revision, self.proposed = value, revision, None

    def read(self):
        return self.value, self.revision

    def compare_and_swap(self, expected_revision, value):
        assert expected_revision == self.revision
        self.proposed = value
        return "REMOTE_COMMIT_REQUIRED"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("state")
    p.add_argument("expected_blob_sha")
    p.add_argument("command")
    p.add_argument("out_prefix")
    p.add_argument("--repository", required=True, help="Explicit verified owner/name; no implicit destination")
    p.add_argument("--state-path", default=STATE_PATH)
    args = p.parse_args()
    value = json.loads(Path(args.state).read_text())
    command = json.loads(Path(args.command).read_text())
    action = command.pop("action")
    if action not in {"claim", "prepare", "arm", "record_write", "uncertain", "verify",
                      "observe_scheduled_publication"}:
        raise ValueError("Unknown action")
    store = PlanningStore(value, args.expected_blob_sha)
    result = getattr(Ledger(store), action)(**command)
    content = serialize(store.proposed)
    operation = {"repository_full_name": args.repository, "branch": "main", "path": args.state_path,
                 "content": content, "sha": args.expected_blob_sha,
                 "message": f"Atlas {action}: {result.resource}"}
    Path(args.out_prefix + ".state.json").write_text(content)
    Path(args.out_prefix + ".operation.json").write_text(serialize(operation))
    print(serialize({"resource": result.resource, "proposed_phase": result.phase,
        "expected_blob_sha": args.expected_blob_sha, "idempotency_key": result.idempotency_key,
        "status": "PLAN_ONLY_NOT_A_REMOTE_LOCK", "operation_file": args.out_prefix + ".operation.json"}))


if __name__ == "__main__":
    main()
