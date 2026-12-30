import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mesh_alerts.state import AlertStateStore


NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)
SENT = "2026-10-22T11:00:00Z"
EXPIRES = "2026-10-22T15:00:00Z"


class AlertStateStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "state" / "alerts.sqlite3"
        self.store = AlertStateStore(self.db_path)

    def tearDown(self):
        self.tempdir.cleanup()

    def add_alert(self, **overrides):
        args = {
            "sender": "civil.defesa@example.gov.br",
            "identifier": "alert-001",
            "sent": SENT,
            "msg_type": "Alert",
            "payload": {"headline": "Alerta de teste"},
            "matches_region": True,
            "message_text": "ALERTA: teste",
            "destination": "^all",
            "now": NOW,
        }
        args.update(overrides)
        return self.store.process_cap_alert(**args)

    def test_claim_next_orders_by_severity_urgency_then_age(self):
        def queue(identifier, severity, urgency, minutes_ago):
            self.add_alert(
                identifier=identifier,
                payload={"headline": identifier, "severity": severity,
                         "urgency": urgency},
                message_text=identifier,
                now=NOW - timedelta(minutes=minutes_ago),
            )

        queue("minor-old", "Minor", "Immediate", 50)
        queue("severe-expected", "Severe", "Expected", 40)
        queue("extreme-new", "Extreme", "Future", 1)
        queue("severe-immediate-newer", "Severe", "Immediate", 10)
        queue("severe-immediate-older", "Severe", "Immediate", 20)
        queue("unknown", "Unknown", "Unknown", 60)

        order = []
        while (item := self.store.claim_next()) is not None:
            order.append(item["identifier"])
            self.store.mark_sent(item["id"])
        self.assertEqual(order, [
            "extreme-new",
            "severe-immediate-older",
            "severe-immediate-newer",
            "severe-expected",
            "minor-old",
            "unknown",
        ])

    def test_alert_is_queued_once_even_after_store_reopens(self):
        self.assertEqual(self.add_alert(), "queued")
        self.assertEqual(self.add_alert(), "duplicate")
        reopened = AlertStateStore(self.db_path)
        self.assertEqual(len(reopened.list_outbox(status="pending")), 1)
        self.assertEqual(reopened.get_alert("civil.defesa@example.gov.br", "alert-001")["active"], 1)

    def test_same_identity_with_different_content_is_conflict_not_new_message(self):
        self.assertEqual(self.add_alert(), "queued")
        self.assertEqual(
            self.add_alert(payload={"headline": "conteúdo alterado"}),
            "conflict",
        )
        self.assertEqual(len(self.store.list_outbox()), 1)

    def test_update_deactivates_referenced_alert_even_outside_region(self):
        self.assertEqual(self.add_alert(), "queued")
        result = self.add_alert(
            identifier="alert-002",
            msg_type="Update",
            references=[("civil.defesa@example.gov.br", "alert-001")],
            matches_region=False,
            message_text="não deve ser enviado",
        )
        self.assertEqual(result, "recorded")
        old = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(old["active"], 0)
        self.assertEqual(old["lifecycle_state"], "superseded")
        self.assertEqual(len(self.store.list_outbox()), 1)

    def test_cancel_of_local_alert_queues_cancellation_and_deactivates_old(self):
        self.assertEqual(self.add_alert(), "queued")
        result = self.add_alert(
            identifier="cancel-001",
            msg_type="Cancel",
            references=[("civil.defesa@example.gov.br", "alert-001")],
            matches_region=False,
            message_text="CANCELADO: alerta anterior",
        )
        self.assertEqual(result, "queued")
        old = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(old["active"], 0)
        self.assertEqual(old["lifecycle_state"], "cancelled")
        self.assertEqual([item["action"] for item in self.store.list_outbox()], ["alert", "cancel"])

    def test_expired_alert_is_recorded_but_not_queued(self):
        result = self.add_alert(expires_at="2026-10-22T11:59:00Z")
        self.assertEqual(result, "expired")
        self.assertEqual(self.store.list_outbox(), [])
        self.assertEqual(self.store.get_alert("civil.defesa@example.gov.br", "alert-001")["active"], 0)

    def test_pending_alert_is_not_sent_after_expiry(self):
        self.assertEqual(self.add_alert(expires_at=EXPIRES), "queued")
        self.assertEqual(
            self.store.invalidate_stale_pending(now=datetime(2026, 10, 22, 16, 0, tzinfo=timezone.utc)),
            1,
        )
        self.assertEqual(self.store.list_outbox(status="pending"), [])
        self.assertEqual(self.store.list_outbox(status="failed")[0]["action"], "alert")

    def test_update_invalidates_old_pending_alert(self):
        self.assertEqual(self.add_alert(), "queued")
        self.add_alert(
            identifier="alert-002",
            msg_type="Update",
            references=[("civil.defesa@example.gov.br", "alert-001")],
            matches_region=False,
            message_text=None,
        )
        self.assertEqual(self.store.list_outbox(status="pending"), [])
        self.assertEqual(self.store.list_outbox(status="failed")[0]["identifier"], "alert-001")

    def test_pending_send_survives_restart_and_is_claimed_once(self):
        self.add_alert()
        first = self.store.claim_next()
        self.assertEqual(first["status"], "sending")
        self.assertEqual(first["attempts"], 1)
        self.assertIsNone(self.store.claim_next())
        self.store.mark_sent(first["id"])
        reopened = AlertStateStore(self.db_path)
        self.assertEqual(reopened.list_outbox(status="sent")[0]["attempts"], 1)

    def test_interrupted_send_becomes_uncertain_and_is_not_retried_automatically(self):
        self.add_alert()
        claimed = self.store.claim_next()
        self.assertEqual(self.store.recover_interrupted_sends(), 1)
        self.assertEqual(self.store.list_outbox(status="uncertain")[0]["id"], claimed["id"])
        self.assertIsNone(self.store.claim_next())

    def test_uncertain_send_requires_explicit_retry_decision(self):
        self.add_alert()
        claimed = self.store.claim_next()
        self.store.recover_interrupted_sends()
        self.store.resolve_uncertain(claimed["id"], resolution="retry")
        retried = self.store.claim_next()
        self.assertEqual(retried["id"], claimed["id"])
        self.assertEqual(retried["attempts"], 2)

    def test_transport_exception_after_dispatch_becomes_uncertain(self):
        self.add_alert()
        claimed = self.store.claim_next()
        self.store.mark_uncertain(claimed["id"], "timeout after dispatch")
        item = self.store.list_outbox(status="uncertain")[0]
        self.assertEqual(item["id"], claimed["id"])
        self.assertEqual(item["last_error"], "timeout after dispatch")
        self.assertIsNone(self.store.claim_next())

    def test_in_memory_database_is_rejected(self):
        with self.assertRaises(ValueError):
            AlertStateStore(":memory:")

    def test_retryable_transport_failure_returns_to_pending(self):
        self.add_alert()
        claimed = self.store.claim_next()
        self.store.mark_failed(claimed["id"], "connection refused", retryable=True)
        self.assertEqual(self.store.list_outbox(status="pending")[0]["id"], claimed["id"])

    def test_invalid_or_naive_timestamps_are_rejected(self):
        with self.assertRaises(ValueError):
            self.add_alert(sent="not-a-date")
        with self.assertRaises(ValueError):
            self.add_alert(sent="2026-10-22T11:00:00")

    def test_different_senders_can_use_same_identifier(self):
        self.assertEqual(self.add_alert(), "queued")
        self.assertEqual(
            self.add_alert(sender="another.sender@example.gov.br"),
            "queued",
        )
        self.assertEqual(len(self.store.list_outbox()), 2)

    def test_reference_with_mismatched_sent_timestamp_does_not_deactivate_alert(self):
        self.assertEqual(self.add_alert(), "queued")
        result = self.add_alert(
            identifier="update-mismatch",
            msg_type="Update",
            references=[(
                "civil.defesa@example.gov.br",
                "alert-001",
                "2026-10-22T10:59:00Z",
            )],
            matches_region=False,
            message_text=None,
        )
        self.assertEqual(result, "recorded")
        old = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(old["active"], 1)
        self.assertEqual(old["lifecycle_state"], "active")
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)

    def test_reprocessing_alert_after_expiry_refreshes_state_instead_of_conflict(self):
        self.assertEqual(self.add_alert(expires_at=EXPIRES), "queued")
        result = self.add_alert(
            expires_at=EXPIRES,
            is_current=False,
            matches_region=False,
            message_text=None,
            now=datetime(2026, 10, 22, 16, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(result, "expired")
        stored = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(stored["active"], 0)
        self.assertEqual(stored["lifecycle_state"], "expired")
        self.assertEqual(self.store.list_outbox(status="pending"), [])
        self.assertEqual(self.store.list_outbox(status="failed")[0]["identifier"], "alert-001")

    def test_future_effective_alert_queues_once_when_it_becomes_current(self):
        # First seen before its effective time: no current info block, so the
        # stored payload is sparse and nothing is queued.
        first = self.add_alert(
            payload={"headline": ""},
            matches_region=False,
            is_current=False,
            message_text=None,
            expires_at=EXPIRES,
        )
        self.assertEqual(first, "recorded")
        self.assertEqual(self.store.list_outbox(), [])
        stored = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(stored["lifecycle_state"], "inactive")

        # Effective time reached: same alert, payload filled in. It must be
        # queued exactly once, not dropped as recorded/conflict/duplicate.
        self.assertEqual(self.add_alert(expires_at=EXPIRES), "queued")
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)
        self.assertEqual(self.add_alert(expires_at=EXPIRES), "duplicate")
        self.assertEqual(
            self.add_alert(expires_at=EXPIRES, matches_region=False, message_text=None),
            "recorded",
        )
        self.assertEqual(self.add_alert(expires_at=EXPIRES), "recorded")
        self.assertEqual(len(self.store.list_outbox()), 1)

    def test_region_match_change_queues_previously_unmatched_alert_once(self):
        self.assertEqual(
            self.add_alert(matches_region=False, message_text=None),
            "recorded",
        )
        self.assertEqual(self.store.list_outbox(), [])
        self.assertEqual(self.add_alert(), "queued")
        self.assertEqual(self.add_alert(), "duplicate")
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)

    def test_cancel_arriving_before_alert_suppresses_late_alert(self):
        cancel = self.add_alert(
            identifier="cancel-001",
            sent="2026-10-22T11:30:00Z",
            msg_type="Cancel",
            references=[("civil.defesa@example.gov.br", "alert-001", SENT)],
            matches_region=False,
            message_text=None,
        )
        self.assertEqual(cancel, "cancelled")
        self.assertEqual(self.add_alert(), "cancelled")
        self.assertEqual(self.store.list_outbox(), [])
        stored = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(stored["active"], 0)
        self.assertEqual(stored["lifecycle_state"], "cancelled")
        self.assertEqual(self.add_alert(), "duplicate")
        self.assertEqual(self.store.list_outbox(), [])

    def test_update_arriving_before_alert_suppresses_late_alert(self):
        update = self.add_alert(
            identifier="alert-002",
            sent="2026-10-22T11:30:00Z",
            msg_type="Update",
            references=[("civil.defesa@example.gov.br", "alert-001", SENT)],
            message_text="ALERTA atualizado",
        )
        self.assertEqual(update, "queued")
        self.assertEqual(self.add_alert(), "recorded")
        stored = self.store.get_alert("civil.defesa@example.gov.br", "alert-001")
        self.assertEqual(stored["lifecycle_state"], "superseded")
        self.assertEqual(
            [item["action"] for item in self.store.list_outbox()], ["update"]
        )

    def test_cancel_with_mismatched_referenced_sent_does_not_suppress_late_alert(self):
        self.add_alert(
            identifier="cancel-001",
            sent="2026-10-22T11:30:00Z",
            msg_type="Cancel",
            references=[(
                "civil.defesa@example.gov.br",
                "alert-001",
                "2026-10-22T10:59:00Z",
            )],
            matches_region=False,
            message_text=None,
        )
        self.assertEqual(self.add_alert(), "queued")
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)

    def test_legacy_database_without_referenced_sent_is_migrated(self):
        self.add_alert(
            identifier="cancel-001",
            sent="2026-10-22T11:30:00Z",
            msg_type="Cancel",
            references=[("civil.defesa@example.gov.br", "alert-001", SENT)],
            matches_region=False,
            message_text=None,
        )
        # Simulate a database created before referenced_sent existed.
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "ALTER TABLE cap_references DROP COLUMN referenced_sent"
            )
        reopened = AlertStateStore(self.db_path)
        result = reopened.process_cap_alert(
            sender="civil.defesa@example.gov.br",
            identifier="alert-001",
            sent=SENT,
            msg_type="Alert",
            payload={"headline": "Alerta de teste"},
            matches_region=True,
            message_text="ALERTA: teste",
            now=NOW,
        )
        self.assertEqual(result, "cancelled")
        self.assertEqual(reopened.list_outbox(), [])


if __name__ == "__main__":
    unittest.main()
