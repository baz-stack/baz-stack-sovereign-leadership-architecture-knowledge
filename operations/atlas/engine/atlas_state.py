"""Atlas cross-run state machine. Transport must atomically compare file revisions.

No credentials, platform calls, timers, or automatic lock stealing live here.
The GitHub connector protocol is documented in README.md. Local tests prove the
state transitions; a remote SHA-conflict test is required before commissioning.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from typing import Callable, Protocol
from urllib.parse import urlsplit, urlunsplit

SCHEMA = "atlas-state/1"
ACTIVE = {"LOCKED", "PREPARED", "IN_FLIGHT", "WRITE_CONFIRMED", "RECONCILE"}
TERMINAL = {"VERIFIED_PUBLISHED", "VERIFIED_SCHEDULED", "VERIFIED_DRAFT", "CANCELLED"}


class Conflict(RuntimeError):
    """The shared revision changed. Reread; never blindly retry the write."""


class Hold(RuntimeError):
    """A required invariant is unproven or another attempt owns the resource."""


class AlreadyApplied(Hold):
    pass


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def canonical_url(value: str) -> str:
    p = urlsplit(value)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise Hold("An explicit credential-free HTTPS destination is required")
    if p.port not in (None, 443):
        raise Hold("Unexpected destination port")
    return urlunsplit(("https", p.hostname.lower(), p.path.rstrip("/") or "/", "", ""))


def resource_key(platform: str, account: str, remote_id: str) -> str:
    if not all((platform, account, remote_id)):
        raise Hold("Platform, tenant/account and stable remote ID are required")
    return f"{platform}:{account}:{remote_id}"


def empty_state() -> dict:
    return {"schema": SCHEMA, "epoch": 1, "producer": "atlas", "assets": {}, "events": []}


class Store(Protocol):
    def read(self) -> tuple[dict, str]: ...
    def compare_and_swap(self, expected_revision: str, value: dict) -> str: ...


@dataclass
class Receipt:
    resource: str
    phase: str
    revision: str
    idempotency_key: str


class Ledger:
    def __init__(self, store: Store):
        self.store = store

    def _mutate(self, action: Callable[[dict], tuple[str, dict]], at: str) -> Receipt:
        state, version = self.store.read()
        if state.get("schema") != SCHEMA or state.get("producer") != "atlas":
            raise Hold("Shared state schema/producer mismatch")
        state = copy.deepcopy(state)
        key, row = action(state)
        state["events"].append({"resource": key, "attempt": row["owner_attempt"],
                                "phase": row["phase"], "at": at})
        new_version = self.store.compare_and_swap(version, state)
        return Receipt(key, row["phase"], new_version, row["idempotency_key"])

    def claim(self, *, platform: str, account: str, remote_id: str,
              destination: str, attempt: str, payload_hash: str, operation: str,
              at: str, previous_revision: str | None = None) -> Receipt:
        key = resource_key(platform, account, remote_id)
        destination = canonical_url(destination)
        if not attempt or len(payload_hash) != 64 or operation not in {"update", "create"}:
            raise Hold("Invalid attempt, payload hash or operation")

        def action(state: dict) -> tuple[str, dict]:
            assets = state["assets"]
            if any(k != key and canonical_url(v["destination"]) == destination
                   and v["phase"] != "CANCELLED" for k, v in assets.items()):
                raise Hold("Destination already belongs to another resource")
            old = assets.get(key)
            if old and old["phase"] in ACTIVE:
                raise Hold(f"Resource held by {old['owner_attempt']} in {old['phase']}; reconcile first")
            if old and old["payload_sha256"] == payload_hash and old["phase"] != "CANCELLED":
                raise AlreadyApplied("Identical payload already has verified destination state")
            if old and (operation != "update" or not previous_revision
                        or old.get("destination_revision") != previous_revision):
                raise Hold("A revision requires the last verified destination revision")
            history = list(old.get("history", [])) if old else []
            if old:
                history.append({k: v for k, v in old.items() if k != "history"})
            row = {"destination": destination, "owner_attempt": attempt,
                   "epoch": state["epoch"], "operation": operation,
                   "intended_remote_id": remote_id if operation == "update" else None,
                   "payload_sha256": payload_hash, "phase": "LOCKED",
                   "claimed_at": at, "expires_at": None,
                   "idempotency_key": "atlas-" + digest(serialize({"resource": key,
                       "payload": payload_hash, "operation": operation}))[:48],
                   "history": history}
            assets[key] = row
            return key, row
        return self._mutate(action, at)

    @staticmethod
    def _owned(state: dict, key: str, attempt: str, phases: set[str]) -> dict:
        row = state["assets"].get(key)
        if (not row or row["owner_attempt"] != attempt or row["epoch"] != state["epoch"]
                or row["phase"] not in phases):
            raise Hold("Wrong owner/epoch/phase; no platform mutation is allowed")
        return row

    def prepare(self, key: str, attempt: str, *, rollback_ref: str,
                baseline_revision: str, release_receipt: str, payload_hash: str,
                request_hash: str, at: str) -> Receipt:
        def action(state):
            row = self._owned(state, key, attempt, {"LOCKED"})
            if (not all((rollback_ref, baseline_revision, release_receipt)) or len(request_hash) != 64
                    or row["payload_sha256"] != payload_hash):
                raise Hold("Rollback, baseline, exact payload review receipt are required")
            row.update(phase="PREPARED", rollback_ref=rollback_ref,
                       baseline_revision=baseline_revision, release_receipt=release_receipt,
                       request_sha256=request_hash)
            return key, row
        return self._mutate(action, at)

    def arm(self, key: str, attempt: str, *, at: str) -> Receipt:
        """Must commit successfully BEFORE one upstream mutation. No automatic repeat."""
        def action(state):
            row = self._owned(state, key, attempt, {"PREPARED"})
            row.update(phase="IN_FLIGHT", armed_at=at)
            return key, row
        return self._mutate(action, at)

    def record_write(self, key: str, attempt: str, *, remote_id: str,
                     response_ref: str, at: str) -> Receipt:
        def action(state):
            row = self._owned(state, key, attempt, {"IN_FLIGHT"})
            if not remote_id or not response_ref:
                raise Hold("A response with destination ID is required")
            row.update(phase="WRITE_CONFIRMED", remote_id=remote_id, response_ref=response_ref)
            return key, row
        return self._mutate(action, at)

    def uncertain(self, key: str, attempt: str, *, reason: str, at: str) -> Receipt:
        def action(state):
            row = self._owned(state, key, attempt, {"IN_FLIGHT", "WRITE_CONFIRMED"})
            row.update(phase="RECONCILE", reconciliation_reason=reason)
            return key, row
        return self._mutate(action, at)

    def verify(self, key: str, attempt: str, *, observed_hash: str,
               destination_revision: str, readback_ref: str, observed_status: str,
               observed_remote_id: str, at: str) -> Receipt:
        def action(state):
            row = self._owned(state, key, attempt, {"WRITE_CONFIRMED", "RECONCILE"})
            if (observed_hash != row["payload_sha256"] or not destination_revision
                    or not readback_ref or observed_status not in {"PUBLISHED", "SCHEDULED", "DRAFT"}
                    or not observed_remote_id
                    or (row.get("intended_remote_id") and observed_remote_id != row["intended_remote_id"])
                    or (row.get("remote_id") and observed_remote_id != row["remote_id"])):
                raise Hold("Readback must prove exact reviewed payload, ID, revision and status")
            row.update(phase="VERIFIED_" + observed_status, remote_id=observed_remote_id,
                       destination_revision=destination_revision, readback_ref=readback_ref,
                       verified_at=at)
            return key, row
        return self._mutate(action, at)

    def observe_scheduled_publication(self, key: str, attempt: str, *, observed_hash: str,
                                     destination_revision: str, readback_ref: str,
                                     observed_remote_id: str, observed_status: str,
                                     at: str) -> Receipt:
        """Readback-only promotion after GHL publishes an already scheduled asset.

        Does not issue or permit another platform mutation. A still-scheduled,
        failed, missing, changed, or different post remains unproven.
        """
        def action(state):
            row = self._owned(state, key, attempt, {"VERIFIED_SCHEDULED"})
            if (observed_status != "PUBLISHED" or observed_hash != row["payload_sha256"]
                    or not destination_revision or not readback_ref
                    or observed_remote_id != row.get("remote_id")):
                raise Hold("Scheduled asset has not published as the exact reviewed post")
            row.update(phase="VERIFIED_PUBLISHED", destination_revision=destination_revision,
                       publication_readback_ref=readback_ref, published_verified_at=at)
            return key, row
        return self._mutate(action, at)
