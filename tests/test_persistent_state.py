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
        # Simulate a database created before referenced_sent existed:
        # old shape and user_version=0 (pre-versioning).
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "ALTER TABLE cap_references DROP COLUMN referenced_sent"
            )
            connection.execute("PRAGMA user_version=0")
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

    def test_fresh_database_is_stamped_with_current_schema_version(self):
        from mesh_alerts.state import SCHEMA_VERSION

        with sqlite3.connect(self.db_path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, SCHEMA_VERSION)

    def test_old_format_database_migrates_without_losing_rows(self):
        # Build a pre-versioning database by hand: no referenced_sent, no
        # priority columns, user_version=0, with live rows in every table.
        legacy_path = Path(self.tempdir.name) / "legacy.sqlite3"
        with sqlite3.connect(legacy_path) as connection:
            connection.executescript(
                """
                CREATE TABLE cap_alerts (
                    sender TEXT NOT NULL, identifier TEXT NOT NULL,
                    sent TEXT NOT NULL, msg_type TEXT NOT NULL,
                    content_hash TEXT NOT NULL, payload_json TEXT NOT NULL,
                    expires_at TEXT, matches_region INTEGER NOT NULL,
                    active INTEGER NOT NULL, lifecycle_state TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY (sender, identifier)
                );
                CREATE TABLE cap_references (
                    alert_sender TEXT NOT NULL, alert_identifier TEXT NOT NULL,
                    referenced_sender TEXT NOT NULL,
                    referenced_identifier TEXT NOT NULL,
                    PRIMARY KEY (alert_sender, alert_identifier,
                                 referenced_sender, referenced_identifier)
                );
                CREATE TABLE outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_key TEXT NOT NULL UNIQUE, sender TEXT NOT NULL,
                    identifier TEXT NOT NULL, action TEXT NOT NULL,
                    destination TEXT NOT NULL, message_text TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    sent_at TEXT, last_error TEXT
                );
                """
            )
            connection.execute(
                "INSERT INTO cap_alerts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("civil.defesa@example.gov.br", "alert-001", SENT, "Alert",
                 "hash", '{"severity": "Severe", "urgency": "Immediate"}',
                 EXPIRES, 1, 1, "active", NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO cap_references VALUES (?,?,?,?)",
                ("civil.defesa@example.gov.br", "cancel-001",
                 "civil.defesa@example.gov.br", "alert-001"),
            )
            connection.execute(
                "INSERT INTO outbox (message_key, sender, identifier, action,"
                " destination, message_text, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                ("key-1", "civil.defesa@example.gov.br", "alert-001", "alert",
                 "^all", "ALERTA: teste", "pending",
                 NOW.isoformat(), NOW.isoformat()),
            )
            connection.commit()

        migrated = AlertStateStore(legacy_path)
        with sqlite3.connect(legacy_path) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0], 2
            )
            reference_columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(cap_references)"
                )
            }
            outbox_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(outbox)")
            }
        self.assertIn("referenced_sent", reference_columns)
        self.assertTrue(
            {"priority_severity", "priority_urgency"} <= outbox_columns
        )
        # Rows survive; priority is backfilled from the stored payload
        # (Severe=1, Immediate=0), not left as unknown.
        self.assertIsNotNone(
            migrated.get_alert("civil.defesa@example.gov.br", "alert-001")
        )
        pending = migrated.list_outbox(status="pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["priority_severity"], 1)
        self.assertEqual(pending[0]["priority_urgency"], 0)
        # Reopening is a no-op migration.
        AlertStateStore(legacy_path)

    def test_newer_schema_version_is_rejected_instead_of_corrupted(self):
        with sqlite3.connect(self.db_path) as connection:
            connection.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(ValueError, "newer"):
            AlertStateStore(self.db_path)

    def test_every_connection_uses_synchronous_full(self):
        # PRAGMA synchronous: 2 == FULL. Checked on a fresh per-operation
        # connection, not only the initialization one.
        connection = self.store._connect()
        try:
            value = connection.execute("PRAGMA synchronous").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(value, 2)

    def test_retention_purges_old_payloads_but_preserves_dedup(self):
        old = NOW - timedelta(days=120)
        self.assertEqual(
            self.add_alert(now=old, sent="2026-06-24T11:00:00Z",
                           expires_at="2026-06-24T11:30:00Z"),
            "expired",
        )
        # A finished outbox item and a pending one, both old.
        self.add_alert(identifier="alert-002", now=old,
                       sent="2026-06-24T11:00:00Z")
        claimed = self.store.claim_next()
        self.store.mark_sent(claimed["id"])
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "UPDATE outbox SET updated_at=? WHERE id=?",
                (old.isoformat(), claimed["id"]),
            )
            connection.execute(
                "UPDATE cap_alerts SET active=0 WHERE identifier='alert-002'"
            )
            connection.commit()

        purged = self.store.purge_expired_payloads(now=NOW)
        self.assertEqual(purged, {"cap_alerts": 2, "outbox": 1})

        alert = self.store.get_alert(
            "civil.defesa@example.gov.br", "alert-002"
        )
        self.assertEqual(alert["payload_json"], "{}")
        self.assertTrue(alert["content_hash"])
        sent = self.store.list_outbox(status="sent")
        self.assertEqual(sent[0]["message_text"], "")
        self.assertTrue(sent[0]["message_key"])
        # Dedup survives: reprocessing the old alert does not re-enqueue.
        self.assertEqual(
            self.add_alert(identifier="alert-002", now=NOW,
                           sent="2026-06-24T11:00:00Z"),
            "duplicate",
        )
        self.assertEqual(self.store.list_outbox(status="pending"), [])

    def test_retention_keeps_recent_and_unfinished_items(self):
        self.add_alert()
        purged = self.store.purge_expired_payloads(
            now=NOW + timedelta(days=30)
        )
        self.assertEqual(purged, {"cap_alerts": 0, "outbox": 0})
        pending = self.store.list_outbox(status="pending")
        self.assertEqual(pending[0]["message_text"], "ALERTA: teste")
        # Even past the retention window, a pending item is never purged.
        purged = self.store.purge_expired_payloads(
            now=NOW + timedelta(days=365)
        )
        self.assertEqual(purged["outbox"], 0)
        self.assertEqual(
            self.store.list_outbox(status="pending")[0]["message_text"],
            "ALERTA: teste",
        )

    def test_retention_days_is_configurable_and_validated(self):
        store = AlertStateStore(
            Path(self.tempdir.name) / "short.sqlite3", retention_days=7
        )
        self.assertEqual(store.retention_days, 7)
        with self.assertRaisesRegex(ValueError, "retention_days"):
            AlertStateStore(self.db_path, retention_days=0)

    def test_list_outbox_limit_and_offset_paginate(self):
        for index in range(5):
            self.add_alert(identifier=f"alert-{index:03d}",
                           message_text=f"msg {index}")
        page_one = self.store.list_outbox(limit=2)
        page_two = self.store.list_outbox(limit=2, offset=2)
        page_three = self.store.list_outbox(limit=2, offset=4)
        self.assertEqual(
            [item["identifier"] for item in page_one + page_two + page_three],
            [f"alert-{index:03d}" for index in range(5)],
        )
        self.assertEqual(
            len(self.store.list_outbox(status="pending", limit=1)), 1
        )
        with self.assertRaisesRegex(ValueError, "limit"):
            self.store.list_outbox(limit=0)
        with self.assertRaisesRegex(ValueError, "offset"):
            self.store.list_outbox(offset=-1)


if __name__ == "__main__":
    unittest.main()
