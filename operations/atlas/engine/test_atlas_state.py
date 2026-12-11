import copy
import threading
import unittest

from atlas_state import AlreadyApplied, Conflict, Hold, Ledger, digest, empty_state, serialize

AT = "2026-12-11T01:00:00Z"
ACCOUNT = "oAlPEtjNOE5jgybihQRP"
POST = "6b199cdbc472dd56bafccc81"
URL = "https://bazporter.com/post/still-struggling-after-coaching"
KEY = f"ghl:{ACCOUNT}:{POST}"
PAYLOAD = digest("reviewed content projection")


class MemoryCAS:
    """Test double only; not production storage."""
    def __init__(self):
        self.value = empty_state()
        self.revision = 1
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            return copy.deepcopy(self.value), str(self.revision)

    def compare_and_swap(self, expected_revision, value):
        with self.lock:
            if expected_revision != str(self.revision):
                raise Conflict("shared revision changed")
            self.value = copy.deepcopy(value)
            self.revision += 1
            return str(self.revision)


class Cases(unittest.TestCase):
    def setUp(self):
        self.store = MemoryCAS()
        self.ledger = Ledger(self.store)

    def claim(self, **kwargs):
        params = dict(platform="ghl", account=ACCOUNT, remote_id=POST,
                      destination=URL, attempt="owner-a", payload_hash=PAYLOAD,
                      operation="update", at=AT)
        params.update(kwargs)
        return self.ledger.claim(**params)

    def prepare(self):
        return self.ledger.prepare(KEY, "owner-a", rollback_ref="private://snapshot-1",
            baseline_revision="ghl-version-1", release_receipt="private://review-1",
            payload_hash=PAYLOAD, request_hash=digest("exact mutation request"), at=AT)

    def ready(self):
        self.claim(); self.prepare(); self.ledger.arm(KEY, "owner-a", at=AT)

    def confirmed(self):
        self.ready()
        self.ledger.record_write(KEY, "owner-a", remote_id=POST, response_ref="response-1", at=AT)

    def verify(self, **kwargs):
        params = dict(observed_hash=PAYLOAD, destination_revision="ghl-version-2",
            readback_ref="readback-1", observed_status="PUBLISHED", observed_remote_id=POST, at=AT)
        params.update(kwargs)
        return self.ledger.verify(KEY, "owner-a", **params)

    def test_url_lock_survives_changed_content(self):
        self.claim()
        with self.assertRaises(Hold):
            self.claim(attempt="owner-b", payload_hash=digest("changed draft"))
        self.assertIsNone(self.store.value["assets"][KEY]["expires_at"])

    def test_same_destination_with_different_id_is_blocked(self):
        self.claim()
        with self.assertRaises(Hold):
            self.claim(remote_id="another-post", destination=URL + "/?utm_source=test#faq")

    def test_racing_snapshots_only_one_commit_wins(self):
        a, rev_a = self.store.read(); b, rev_b = self.store.read()
        a["producer"] = "a"; b["producer"] = "b"
        self.store.compare_and_swap(rev_a, a)
        with self.assertRaises(Conflict):
            self.store.compare_and_swap(rev_b, b)
        self.assertEqual(self.store.value["producer"], "a")

    def test_wrong_owner_cannot_arm(self):
        self.claim(); self.prepare()
        with self.assertRaises(Hold):
            self.ledger.arm(KEY, "owner-b", at=AT)

    def test_missing_review_or_wrong_digest_cannot_prepare(self):
        self.claim()
        with self.assertRaises(Hold):
            self.ledger.prepare(KEY, "owner-a", rollback_ref="snapshot", baseline_revision="v1",
                release_receipt="", payload_hash=PAYLOAD, request_hash=digest("request"), at=AT)
        with self.assertRaises(Hold):
            self.ledger.prepare(KEY, "owner-a", rollback_ref="snapshot", baseline_revision="v1",
                release_receipt="review", payload_hash=digest("other"), request_hash=digest("request"), at=AT)

    def test_armed_write_cannot_be_repeated(self):
        self.ready()
        with self.assertRaises(Hold):
            self.ledger.arm(KEY, "owner-a", at=AT)
        with self.assertRaises(Hold):
            self.claim(attempt="owner-b")

    def test_uncertain_write_requires_readback(self):
        self.ready()
        self.ledger.uncertain(KEY, "owner-a", reason="connection lost after request", at=AT)
        with self.assertRaises(Hold):
            self.claim(attempt="owner-b")
        with self.assertRaises(Hold):
            self.verify(observed_hash=digest("old content"))
        result = self.verify()
        self.assertEqual(result.phase, "VERIFIED_PUBLISHED")

    def test_readback_must_match_stable_post_id(self):
        self.ready()
        self.ledger.uncertain(KEY, "owner-a", reason="timeout", at=AT)
        with self.assertRaises(Hold):
            self.verify(observed_remote_id="wrong-post")

    def test_published_dedup_and_revision_baseline(self):
        self.confirmed(); self.verify()
        with self.assertRaises(AlreadyApplied):
            self.claim(attempt="owner-b")
        with self.assertRaises(Hold):
            self.claim(attempt="owner-b", payload_hash=digest("new draft"))
        with self.assertRaises(Hold):
            self.claim(attempt="owner-b", payload_hash=digest("new draft"), previous_revision="wrong")
        result = self.claim(attempt="owner-b", payload_hash=digest("new draft"), previous_revision="ghl-version-2")
        self.assertEqual(result.phase, "LOCKED")
        self.assertEqual(len(self.store.value["assets"][KEY]["history"]), 1)

    def test_schedule_is_not_publication_proof(self):
        self.confirmed()
        self.assertEqual(self.verify(observed_status="SCHEDULED").phase, "VERIFIED_SCHEDULED")

    def test_scheduled_publication_watcher_requires_actual_matching_publication(self):
        self.confirmed(); self.verify(observed_status="SCHEDULED")
        params = dict(observed_hash=PAYLOAD, destination_revision="ghl-version-3",
            readback_ref="live-publication-readback", observed_remote_id=POST,
            observed_status="PUBLISHED", at=AT)
        for change in ({"observed_status": "SCHEDULED"}, {"observed_status": "SCHEDULE_FAILED"},
                       {"observed_hash": digest("changed")}, {"observed_remote_id": "wrong"},
                       {"readback_ref": ""}):
            with self.assertRaises(Hold):
                self.ledger.observe_scheduled_publication(KEY, "owner-a", **(params | change))
        result = self.ledger.observe_scheduled_publication(KEY, "owner-a", **params)
        self.assertEqual(result.phase, "VERIFIED_PUBLISHED")
        self.assertEqual(self.store.value["assets"][KEY]["publication_readback_ref"], "live-publication-readback")
        with self.assertRaises(Hold):
            self.ledger.arm(KEY, "owner-a", at=AT)

    def test_epoch_change_revokes_previous_owner(self):
        self.claim(); self.prepare()
        self.store.value["epoch"] = 2
        with self.assertRaises(Hold):
            self.ledger.arm(KEY, "owner-a", at=AT)

    def test_credentials_and_unexpected_ports_rejected(self):
        with self.assertRaises(Hold):
            self.claim(destination="https://secret:secret@bazporter.com/post/test")
        with self.assertRaises(Hold):
            self.claim(destination="https://bazporter.com:8443/post/test")

    def test_cas_failure_does_not_produce_publish_permit(self):
        self.claim(); self.prepare()
        original = self.store.compare_and_swap
        def reject(*args): raise Conflict("another writer committed")
        self.store.compare_and_swap = reject
        with self.assertRaises(Conflict):
            self.ledger.arm(KEY, "owner-a", at=AT)
        self.store.compare_and_swap = original
        self.assertEqual(self.store.value["assets"][KEY]["phase"], "PREPARED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
