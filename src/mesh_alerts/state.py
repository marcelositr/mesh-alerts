"""Durable SQLite state and outbox for the mesh-alerts service.

The store prevents duplicate enqueueing across restarts. A transport result that
was interrupted while sending is marked uncertain and is never retried silently.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence


# Schema migrations are versioned with PRAGMA user_version (audit
# 2026-12-30, finding M5): v1 is the original tables, v2 formalizes
# cap_references.referenced_sent (A2) and the outbox priority columns
# (M6) that previously arrived via ad-hoc column checks. Databases from
# before versioning report user_version=0 with the tables already present
# and migrate through the same steps without losing rows.
SCHEMA_VERSION = 2
DEFAULT_RETENTION_DAYS = 90

VALID_MESSAGE_TYPES = {"Alert", "Update", "Cancel"}
VALID_OUTBOX_STATES = {"pending", "sending", "sent", "uncertain", "failed"}

# Dispatch order: CAP severity first, then urgency, then age. Unknown or
# missing classification ranks last instead of jumping the queue.
SEVERITY_RANKS = {"extreme": 0, "severe": 1, "moderate": 2, "minor": 3}
URGENCY_RANKS = {"immediate": 0, "expected": 1, "future": 2, "past": 3}
UNKNOWN_RANK = 4


def _priority_ranks(payload: Any) -> tuple[int, int]:
    if not isinstance(payload, dict):
        return UNKNOWN_RANK, UNKNOWN_RANK
    severity = str(payload.get("severity") or "").strip().casefold()
    urgency = str(payload.get("urgency") or "").strip().casefold()
    return (
        SEVERITY_RANKS.get(severity, UNKNOWN_RANK),
        URGENCY_RANKS.get(urgency, UNKNOWN_RANK),
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_aware_datetime(value: str | None, field: str, *, optional: bool = False) -> datetime | None:
    if value is None or value == "":
        if optional:
            return None
        raise ValueError(f"{field} must be a timezone-aware ISO 8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"invalid {field} timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# Pending rows invalidated only because the alert was not yet current may be
# resurrected when it becomes current; transport failures may not.
_INVALIDATED_BEFORE_CURRENT_ERRORS = (
    "Alert expired or no longer current",
    "Alert expired or was superseded before dispatch",
)


def _queue_messages(
    connection: sqlite3.Connection,
    *,
    sender: str,
    identifier: str,
    action: str,
    messages: Sequence[str],
    destination: str,
    now_text: str,
    resurrect_invalidated: bool = False,
    severity_rank: int = UNKNOWN_RANK,
    urgency_rank: int = UNKNOWN_RANK,
) -> int:
    """Enqueue each packet at most once, keyed by sender/identifier/action/index."""
    queued = 0
    for index, message in enumerate(messages, start=1):
        if not isinstance(message, str) or not message.strip():
            continue
        # A CAP alert can enqueue several independently delivered Meshtastic
        # packets while preserving idempotency per packet.
        message_key = _digest(f"{sender}\n{identifier}\n{action}\n{index}")
        cursor = connection.execute(
            """INSERT OR IGNORE INTO outbox
               (message_key, sender, identifier, action, destination,
                message_text, status, created_at, updated_at,
                priority_severity, priority_urgency)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
            (message_key, sender, identifier, action, destination, message,
             now_text, now_text, severity_rank, urgency_rank),
        )
        if cursor.rowcount:
            queued += cursor.rowcount
        elif resurrect_invalidated:
            # One literal UPDATE per known invalidation error: the query text
            # never depends on data, only bound parameters do.
            for invalidated_error in _INVALIDATED_BEFORE_CURRENT_ERRORS:
                cursor = connection.execute(
                    """UPDATE outbox
                        SET status='pending', message_text=?, destination=?,
                            updated_at=?, last_error=NULL,
                            priority_severity=?, priority_urgency=?
                        WHERE message_key=? AND status='failed'
                          AND last_error=?""",
                    (message, destination, now_text, severity_rank, urgency_rank,
                     message_key, invalidated_error),
                )
                queued += cursor.rowcount
    return queued


def _suppression(
    connection: sqlite3.Connection, sender: str, identifier: str, sent_dt: datetime
) -> str | None:
    """Return 'Cancel'/'Update' if a later message already references this alert.

    A Cancel/Update can arrive before the Alert it references (truncated or
    reordered feeds). The referenced ``sent`` must match exactly when the
    reference carried one; legacy rows without it match by identity, which is
    how they were validated when stored.
    """
    rows = connection.execute(
        """SELECT referencer.msg_type, referencer.sent
           FROM cap_references AS refs
           JOIN cap_alerts AS referencer
             ON referencer.sender = refs.alert_sender
            AND referencer.identifier = refs.alert_identifier
           WHERE refs.referenced_sender = ?
             AND refs.referenced_identifier = ?
             AND referencer.msg_type IN ('Update', 'Cancel')
             AND NOT (referencer.sender = ? AND referencer.identifier = ?)
             AND (refs.referenced_sent IS NULL OR refs.referenced_sent = ?)""",
        (sender, identifier, sender, identifier, sent_dt.isoformat()),
    ).fetchall()
    found: str | None = None
    for msg_type, referencer_sent in rows:
        if _parse_aware_datetime(referencer_sent, "stored sent") <= sent_dt:
            continue
        if msg_type == "Cancel":
            return "Cancel"
        found = "Update"
    return found


class AlertStateStore:
    """SQLite-backed CAP lifecycle state and persistent outbound queue.

    Use one store per service instance. SQLite transactions serialize concurrent
    writers. The database should live on a local persistent filesystem, not in
    a temporary directory or a network filesystem.
    """

    def __init__(
        self,
        database_path: str | Path,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ):
        if str(database_path) == ":memory:":
            raise ValueError("database_path must be a persistent file path; per-operation connections cannot share :memory:")
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days < 1
        ):
            raise ValueError("retention_days must be an integer >= 1")
        self.retention_days = retention_days
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._database = str(self.database_path)
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._migrate(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.close()

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """Apply schema migrations up to SCHEMA_VERSION, in order."""
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(
                f"database schema version {version} is newer than this "
                f"mesh-alerts understands ({SCHEMA_VERSION}); upgrade the service"
            )
        if version < 1:
            for statement in (
                """
                CREATE TABLE IF NOT EXISTS cap_alerts (
                    sender TEXT NOT NULL,
                    identifier TEXT NOT NULL,
                    sent TEXT NOT NULL,
                    msg_type TEXT NOT NULL CHECK (msg_type IN ('Alert','Update','Cancel')),
                    content_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expires_at TEXT,
                    matches_region INTEGER NOT NULL CHECK (matches_region IN (0,1)),
                    active INTEGER NOT NULL CHECK (active IN (0,1)),
                    lifecycle_state TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY (sender, identifier)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS cap_references (
                    alert_sender TEXT NOT NULL,
                    alert_identifier TEXT NOT NULL,
                    referenced_sender TEXT NOT NULL,
                    referenced_identifier TEXT NOT NULL,
                    PRIMARY KEY (
                        alert_sender, alert_identifier,
                        referenced_sender, referenced_identifier
                    )
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_key TEXT NOT NULL UNIQUE,
                    sender TEXT NOT NULL,
                    identifier TEXT NOT NULL,
                    action TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    message_text TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('pending','sending','sent','uncertain','failed')
                    ),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT,
                    last_error TEXT
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_outbox_pending "
                "ON outbox(status, created_at, id)",
                "CREATE INDEX IF NOT EXISTS idx_alerts_active "
                "ON cap_alerts(active, expires_at)",
            ):
                connection.execute(statement)
            connection.execute("PRAGMA user_version=1")
            version = 1
        if version < 2:
            # referenced_sent: a Cancel/Update seen before its Alert is
            # matched by the exact referenced sent timestamp (A2).
            reference_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(cap_references)")
            }
            if "referenced_sent" not in reference_columns:
                connection.execute(
                    "ALTER TABLE cap_references ADD COLUMN referenced_sent TEXT"
                )
            # Dispatch priority columns (M6); backfill from the stored CAP
            # payload so an upgrade does not reorder the existing queue as
            # all-unknown. A corrupt payload keeps the unknown rank.
            outbox_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(outbox)")
            }
            added_priority = False
            for column in ("priority_severity", "priority_urgency"):
                if column not in outbox_columns:
                    connection.execute(
                        f"ALTER TABLE outbox ADD COLUMN {column} "
                        "INTEGER NOT NULL DEFAULT 4"
                    )
                    added_priority = True
            if added_priority:
                rows = connection.execute(
                    """SELECT outbox.id, cap_alerts.payload_json
                       FROM outbox
                       JOIN cap_alerts
                         ON cap_alerts.sender = outbox.sender
                        AND cap_alerts.identifier = outbox.identifier"""
                ).fetchall()
                for outbox_id, payload_json in rows:
                    try:
                        severity_rank, urgency_rank = _priority_ranks(
                            json.loads(payload_json)
                        )
                    except (TypeError, ValueError):
                        continue
                    connection.execute(
                        "UPDATE outbox SET priority_severity=?, priority_urgency=? "
                        "WHERE id=?",
                        (severity_rank, urgency_rank, outbox_id),
                    )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_dispatch "
                "ON outbox(status, priority_severity, priority_urgency, created_at, id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_cap_alerts_received "
                "ON cap_alerts(received_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_updated "
                "ON outbox(updated_at)"
            )
            connection.execute("PRAGMA user_version=2")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._database,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        # Durability promise holds for every connection, not only the
        # initialization one (M5): synchronous is per-connection in SQLite.
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def process_cap_alert(
        self,
        *,
        sender: str,
        identifier: str,
        sent: str,
        msg_type: str,
        payload: dict[str, Any],
        references: Sequence[tuple[str, str] | tuple[str, str, str | datetime]] = (),
        expires_at: str | None = None,
        matches_region: bool,
        is_current: bool = True,
        message_text: str | Sequence[str] | None = None,
        destination: str = "^all",
        now: datetime | None = None,
    ) -> str:
        """Persist one CAP message and enqueue its notification at most once.

        Returns one of: 'queued', 'recorded', 'duplicate', 'conflict',
        'cancelled', or 'expired'. Timestamped reference triples are checked
        against the stored message's sent time before changing lifecycle state.
        """
        sender = sender.strip()
        identifier = identifier.strip()
        if not sender or not identifier:
            raise ValueError("sender and identifier are required")
        if msg_type not in VALID_MESSAGE_TYPES:
            raise ValueError(f"unsupported CAP msgType: {msg_type!r}")
        sent_dt = _parse_aware_datetime(sent, "sent")
        expires_dt = _parse_aware_datetime(expires_at, "expires", optional=True)
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if sent_dt > now_dt:
            raise ValueError("CAP sent timestamp is in the future")
        now_text = now_dt.isoformat()
        normalized_references: list[tuple[str, str, datetime | None]] = []
        for reference in references:
            if len(reference) == 2:
                ref_sender, ref_identifier = reference
                ref_sent = None
            elif len(reference) == 3:
                ref_sender, ref_identifier, raw_ref_sent = reference
                ref_sent = (
                    _parse_aware_datetime(raw_ref_sent, "reference sent")
                    if isinstance(raw_ref_sent, str)
                    else raw_ref_sent
                )
                if ref_sent is not None and ref_sent.tzinfo is None:
                    raise ValueError("reference sent timestamp must include a timezone")
                if ref_sent is not None:
                    ref_sent = ref_sent.astimezone(timezone.utc)
            else:
                raise ValueError("CAP references must contain sender, identifier, and optional sent timestamp")
            ref_sender = ref_sender.strip()
            ref_identifier = ref_identifier.strip()
            if not ref_sender or not ref_identifier:
                raise ValueError("CAP references require sender and identifier")
            normalized_references.append((ref_sender, ref_identifier, ref_sent))

        payload_json = _json_dump(payload)
        canonical = _json_dump({
            "sender": sender,
            "identifier": identifier,
            "sent": sent_dt.isoformat(),
            "msg_type": msg_type,
            "payload": payload,
            "references": sorted(
                (
                    sender,
                    identifier,
                    sent.isoformat() if sent else None,
                )
                for sender, identifier, sent in normalized_references
            ),
            "expires_at": expires_dt.isoformat() if expires_dt else None,
            "matches_region": bool(matches_region),
            "is_current": bool(is_current),
        })
        content_hash = _digest(canonical)
        is_expired = expires_dt is not None and expires_dt <= now_dt
        messages = (
            [message_text] if isinstance(message_text, str)
            else list(message_text or ())
        )
        severity_rank, urgency_rank = _priority_ranks(payload)

        with self._transaction() as connection:
            existing = connection.execute(
                """SELECT content_hash, sent, msg_type, payload_json, expires_at,
                          matches_region, active, lifecycle_state
                   FROM cap_alerts WHERE sender=? AND identifier=?""",
                (sender, identifier),
            ).fetchone()
            if existing:
                suppression = (
                    _suppression(connection, sender, identifier, sent_dt)
                    if msg_type == "Alert" else None
                )
                if existing["content_hash"] == content_hash:
                    # Identical reprocessing is a duplicate, unless the first
                    # pass recorded the alert without a message to enqueue.
                    if (
                        msg_type in ("Alert", "Update")
                        and existing["active"]
                        and bool(matches_region)
                        and not is_expired
                        and suppression is None
                        and messages
                    ):
                        queued = _queue_messages(
                            connection, sender=sender, identifier=identifier,
                            action=msg_type.lower(), messages=messages,
                            destination=destination, now_text=now_text,
                            severity_rank=severity_rank, urgency_rank=urgency_rank,
                        )
                        if queued:
                            return "queued"
                    return "duplicate"

                # Region membership and currentness are derived from configuration
                # and wall-clock time, not immutable CAP content. Refresh those
                # fields for an unchanged Alert instead of treating it as a conflict.
                # An alert first seen before its effective time is stored inactive
                # with a sparse payload (no current info block yet); when it
                # becomes current the payload fills in, which is the same source
                # alert transitioning, not a conflict.
                stored_payload = json.loads(existing["payload_json"])
                comparable_stored_payload = dict(stored_payload)
                comparable_new_payload = dict(payload)
                comparable_stored_payload.pop("cities", None)
                comparable_new_payload.pop("cities", None)
                # Scope is a dissemination decision, not alert content: the
                # same alert flipping Public<->Private/Restricted is a
                # transition of the same source alert (pending packets are
                # invalidated or resurrected below), not a conflict.
                comparable_stored_payload.pop("scope", None)
                comparable_new_payload.pop("scope", None)
                stored_references = {
                    (row[0], row[1])
                    for row in connection.execute(
                        """SELECT referenced_sender, referenced_identifier
                           FROM cap_references
                           WHERE alert_sender=? AND alert_identifier=?""",
                        (sender, identifier),
                    )
                }
                same_source_alert = (
                    msg_type in ("Alert", "Update")
                    and existing["msg_type"] == msg_type
                    and stored_references == {
                        (ref_sender, ref_identifier)
                        for ref_sender, ref_identifier, _ in normalized_references
                    }
                    and existing["sent"] == sent_dt.isoformat()
                    and (
                        existing["expires_at"] == (expires_dt.isoformat() if expires_dt else None)
                        # First seen while inactive, expiry came from another
                        # info block; the selected block's expiry takes over
                        # when the alert becomes current.
                        or existing["lifecycle_state"] == "inactive"
                    )
                    and (
                        comparable_stored_payload == comparable_new_payload
                        or existing["lifecycle_state"] == "inactive"
                    )
                )
                if not same_source_alert:
                    return "conflict"

                was_inactive = existing["lifecycle_state"] == "inactive"
                active = (
                    not is_expired and bool(is_current) and suppression is None
                )
                lifecycle_state = (
                    "expired" if is_expired else
                    "cancelled" if suppression == "Cancel" else
                    "superseded" if suppression == "Update" else
                    "active" if active else "inactive"
                )
                connection.execute(
                    """UPDATE cap_alerts
                       SET content_hash=?, payload_json=?, expires_at=?,
                           matches_region=?, active=?, lifecycle_state=?, received_at=?
                       WHERE sender=? AND identifier=?""",
                    (
                        content_hash, payload_json,
                        expires_dt.isoformat() if expires_dt else None,
                        int(bool(matches_region)), int(active), lifecycle_state, now_text,
                        sender, identifier,
                    ),
                )
                if not active:
                    connection.execute(
                        """UPDATE outbox
                           SET status='failed', updated_at=?,
                               last_error='Alert expired or no longer current'
                           WHERE sender=? AND identifier=? AND status='pending'
                             AND action IN ('alert', 'update')""",
                        (now_text, sender, identifier),
                    )
                    if is_expired:
                        return "expired"
                    return "cancelled" if suppression == "Cancel" else "recorded"
                # Transition into current/region-matching state (effective time
                # reached or configuration changed) enqueues exactly once: the
                # deterministic message keys make reprocessing a no-op.
                if bool(matches_region) and messages:
                    queued = _queue_messages(
                        connection, sender=sender, identifier=identifier,
                        action=msg_type.lower(), messages=messages,
                        destination=destination, now_text=now_text,
                        resurrect_invalidated=was_inactive,
                        severity_rank=severity_rank, urgency_rank=urgency_rank,
                    )
                    if queued:
                        return "queued"
                return "recorded"

            affected_local_alert = False
            if msg_type in ("Update", "Cancel"):
                for ref_sender, ref_identifier, ref_sent in normalized_references:
                    previous = connection.execute(
                        """SELECT sent, matches_region
                           FROM cap_alerts WHERE sender=? AND identifier=?""",
                        (ref_sender, ref_identifier),
                    ).fetchone()
                    # A timestamped reference must identify the exact stored CAP
                    # message, not merely reuse its sender/identifier pair.
                    if previous and ref_sent is not None:
                        previous_sent = _parse_aware_datetime(previous["sent"], "stored sent")
                        if previous_sent != ref_sent:
                            continue
                    if previous and previous["matches_region"]:
                        affected_local_alert = True
                    if previous:
                        connection.execute(
                            """UPDATE cap_alerts
                               SET active=0, lifecycle_state=?
                               WHERE sender=? AND identifier=?""",
                            (
                                "cancelled" if msg_type == "Cancel" else "superseded",
                                ref_sender,
                                ref_identifier,
                            ),
                        )
                        # Do not leave an older notification queued after a referenced
                        # alert is superseded or cancelled.
                        connection.execute(
                            """UPDATE outbox
                               SET status='failed', updated_at=?,
                                   last_error='Alert superseded or cancelled before dispatch'
                               WHERE sender=? AND identifier=?
                                 AND action IN ('alert', 'update')
                                 AND status='pending'""",
                            (now_text, ref_sender, ref_identifier),
                        )

            # A Cancel/Update may have been recorded before this Alert ever
            # appeared; it must not be queued now that it finally shows up.
            suppression = (
                _suppression(connection, sender, identifier, sent_dt)
                if msg_type == "Alert" else None
            )
            active = (
                not is_expired and msg_type != "Cancel"
                and bool(is_current) and suppression is None
            )
            lifecycle_state = (
                "expired" if is_expired else
                "cancelled" if msg_type == "Cancel" or suppression == "Cancel" else
                "superseded" if suppression == "Update" else
                "active" if active else "inactive"
            )
            connection.execute(
                """INSERT INTO cap_alerts
                   (sender, identifier, sent, msg_type, content_hash, payload_json,
                    expires_at, matches_region, active, lifecycle_state, received_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    sender, identifier, sent_dt.isoformat(), msg_type, content_hash,
                    payload_json, expires_dt.isoformat() if expires_dt else None,
                    int(bool(matches_region)), int(active), lifecycle_state, now_text,
                ),
            )
            for ref_sender, ref_identifier, ref_sent in normalized_references:
                if ref_sent is not None:
                    previous = connection.execute(
                        "SELECT sent FROM cap_alerts WHERE sender=? AND identifier=?",
                        (ref_sender, ref_identifier),
                    ).fetchone()
                    if previous and _parse_aware_datetime(previous["sent"], "stored sent") != ref_sent:
                        continue
                connection.execute(
                    """INSERT INTO cap_references
                       (alert_sender, alert_identifier, referenced_sender,
                        referenced_identifier, referenced_sent)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        sender, identifier, ref_sender, ref_identifier,
                        ref_sent.isoformat() if ref_sent else None,
                    ),
                )

            if is_expired:
                return "expired"
            if suppression is not None:
                return "cancelled" if suppression == "Cancel" else "recorded"

            # Alert/Update only queue while current: a future-effective alert
            # is recorded inactive and queued by the transition branch when
            # it becomes current, instead of being invalidated before dispatch.
            should_queue = (
                bool(messages)
                and (
                    (msg_type in ("Alert", "Update") and bool(matches_region) and active)
                    or (msg_type == "Cancel" and affected_local_alert)
                )
            )
            if should_queue:
                queued = _queue_messages(
                    connection, sender=sender, identifier=identifier,
                    action=msg_type.lower(), messages=messages,
                    destination=destination, now_text=now_text,
                    severity_rank=severity_rank, urgency_rank=urgency_rank,
                )
                return "queued" if queued else "recorded"
            return "cancelled" if msg_type == "Cancel" else "recorded"

    def invalidate_stale_pending(self, *, now: datetime | None = None) -> int:
        """Prevent queued Alert/Update messages from being sent after expiry or supersession."""
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE outbox
                   SET status='failed', updated_at=?,
                       last_error='Alert expired or was superseded before dispatch'
                   WHERE status='pending'
                     AND action IN ('alert', 'update')
                     AND EXISTS (
                         SELECT 1 FROM cap_alerts
                         WHERE cap_alerts.sender=outbox.sender
                           AND cap_alerts.identifier=outbox.identifier
                           AND (
                               cap_alerts.active=0
                               OR (cap_alerts.expires_at IS NOT NULL
                                   AND cap_alerts.expires_at <= ?)
                           )
                     )""",
                (now_dt.isoformat(), now_dt.isoformat()),
            )
            return cursor.rowcount

    def claim_next(self) -> dict[str, Any] | None:
        """Atomically claim the next pending message for a transport attempt.

        Order is severity, then urgency, then age (created_at, id), so an
        Extreme/Immediate alert does not wait behind older Minor packets.
        """
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT * FROM outbox WHERE status='pending'
                   ORDER BY priority_severity, priority_urgency, created_at, id
                   LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            changed = connection.execute(
                """UPDATE outbox SET status='sending', attempts=attempts+1, updated_at=?
                   WHERE id=? AND status='pending'""",
                (_utc_now(), row["id"]),
            ).rowcount
            if changed != 1:
                return None
            result = dict(row)
            result["status"] = "sending"
            result["attempts"] += 1
            return result

    def mark_sent(self, outbox_id: int) -> None:
        with self._transaction() as connection:
            changed = connection.execute(
                """UPDATE outbox SET status='sent', sent_at=?, updated_at=?, last_error=NULL
                   WHERE id=? AND status='sending'""",
                (_utc_now(), _utc_now(), outbox_id),
            ).rowcount
            if changed != 1:
                raise ValueError("outbox item is not in sending state")

    def mark_failed(self, outbox_id: int, error: str, *, retryable: bool) -> None:
        status = "pending" if retryable else "failed"
        with self._transaction() as connection:
            changed = connection.execute(
                """UPDATE outbox SET status=?, last_error=?, updated_at=?
                   WHERE id=? AND status='sending'""",
                (status, str(error)[:2000], _utc_now(), outbox_id),
            ).rowcount
            if changed != 1:
                raise ValueError("outbox item is not in sending state")

    def mark_uncertain(self, outbox_id: int, error: str) -> None:
        """Record that a transport attempt raised after dispatch began.

        The remote outcome cannot be inferred from an exception, so the item
        requires explicit operator resolution rather than an automatic retry.
        """
        with self._transaction() as connection:
            changed = connection.execute(
                """UPDATE outbox SET status='uncertain', last_error=?, updated_at=?
                   WHERE id=? AND status='sending'""",
                (str(error)[:2000], _utc_now(), outbox_id),
            ).rowcount
            if changed != 1:
                raise ValueError("outbox item is not in sending state")

    def recover_interrupted_sends(self) -> int:
        """Mark interrupted sends uncertain; do not silently resend them."""
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE outbox SET status='uncertain', updated_at=?,
                       last_error='Process ended before transport result was recorded'
                   WHERE status='sending'""",
                (_utc_now(),),
            )
            return cursor.rowcount

    def resolve_uncertain(self, outbox_id: int, *, resolution: str) -> None:
        """Resolve an uncertain send explicitly: 'sent' or 'retry'."""
        if resolution not in {"sent", "retry"}:
            raise ValueError("resolution must be 'sent' or 'retry'")
        status = "sent" if resolution == "sent" else "pending"
        with self._transaction() as connection:
            changed = connection.execute(
                """UPDATE outbox SET status=?, sent_at=?, updated_at=?, last_error=NULL
                   WHERE id=? AND status='uncertain'""",
                (status, _utc_now() if status == "sent" else None, _utc_now(), outbox_id),
            ).rowcount
            if changed != 1:
                raise ValueError("outbox item is not in uncertain state")

    def list_outbox(
        self,
        *,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Outbox rows in id order, optionally filtered and paginated.

        ``limit=None`` returns every matching row (operator status);
        callers that only probe existence pass ``limit=1`` instead of
        loading the whole table.
        """
        if status is not None and status not in VALID_OUTBOX_STATES:
            raise ValueError(f"invalid outbox status: {status!r}")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
        ):
            raise ValueError("limit must be an integer >= 1 or None")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be an integer >= 0")
        # Literal query per shape: SQL text never depends on data.
        with self._connection() as connection:
            if status and limit is not None:
                rows = connection.execute(
                    "SELECT * FROM outbox WHERE status=? ORDER BY id "
                    "LIMIT ? OFFSET ?",
                    (status, limit, offset),
                ).fetchall()
            elif status:
                rows = connection.execute(
                    "SELECT * FROM outbox WHERE status=? ORDER BY id "
                    "LIMIT -1 OFFSET ?",
                    (status, offset),
                ).fetchall()
            elif limit is not None:
                rows = connection.execute(
                    "SELECT * FROM outbox ORDER BY id LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM outbox ORDER BY id LIMIT -1 OFFSET ?",
                    (offset,),
                ).fetchall()
            return [dict(row) for row in rows]

    def purge_expired_payloads(
        self, *, now: datetime | None = None
    ) -> dict[str, int]:
        """Drop old payloads while preserving every deduplication key.

        ``cap_alerts`` rows keep sender/identifier/sent/content_hash, so a
        retransmitted old alert is still recognized as a duplicate; only
        the stored JSON payload of inactive alerts is cleared. ``outbox``
        rows keep message_key/status, so a packet is never re-enqueued;
        only the text of finished (sent/failed) items is cleared.
        Pending/sending/uncertain items are never touched: they may still
        be delivered or await an operator decision.
        """
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff = (now_dt - timedelta(days=self.retention_days)).isoformat()
        with self._transaction() as connection:
            alerts = connection.execute(
                """UPDATE cap_alerts SET payload_json='{}'
                   WHERE received_at < ? AND active=0 AND payload_json <> '{}'""",
                (cutoff,),
            ).rowcount
            outbox = connection.execute(
                """UPDATE outbox SET message_text=''
                   WHERE updated_at < ? AND status IN ('sent', 'failed')
                     AND message_text <> ''""",
                (cutoff,),
            ).rowcount
        return {"cap_alerts": alerts, "outbox": outbox}

    def get_alert(self, sender: str, identifier: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM cap_alerts WHERE sender=? AND identifier=?",
                (sender, identifier),
            ).fetchone()
            return dict(row) if row else None

    def close(self) -> None:
        """Compatibility method; connections are opened per operation."""
        return None
