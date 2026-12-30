"""Persistent INMET bulletin scheduling with transmission disabled by default.

Delivery state is claimed atomically before preparation/transport so two
schedulers sharing one database cannot duplicate a bulletin. Transport
failures are retryable up to a bounded number of attempts (status
``unavailable`` while attempts remain, then ``failed`` for operator
resolution); a crash after claiming leaves ``reserved`` for review.
"""

from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .inmet import (
    ForecastUnavailableError,
    get_local_date,
    build_municipal_bulletin,
)

LOG = logging.getLogger(__name__)
# Bounded transport retries: a node that drops once must not lose the
# bulletin, but a dead node must not be retried forever.
MAX_TRANSPORT_ATTEMPTS = 3
Transport = Callable[[str], None]
MessageBuilder = Callable[[dict[str, Any], str, datetime], str]


def _connect(database: str | Path) -> sqlite3.Connection:
    path = Path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.execute("PRAGMA busy_timeout=30000")
    # Same durability as the CAP store, on every connection (M5).
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS inmet_bulletins (
            local_date TEXT NOT NULL,
            period TEXT NOT NULL,
            municipality_code TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('reserved', 'sent', 'failed', 'unavailable')),
            updated_at TEXT NOT NULL,
            detail TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (local_date, period, municipality_code)
        )"""
    )
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(inmet_bulletins)")
    }
    if "attempts" not in columns:
        connection.execute(
            "ALTER TABLE inmet_bulletins "
            "ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
        )
    # Formal schema version (M5): v1 is the table above including attempts.
    if connection.execute("PRAGMA user_version").fetchone()[0] < 1:
        connection.execute("PRAGMA user_version=1")
    connection.commit()
    return connection

def list_bulletin_status(
    database: str | Path,
    *,
    local_date: str | None = None,
) -> list[dict[str, Any]]:
    """Return persisted delivery records for operator reconciliation; never sends."""
    connection = _connect(database)
    try:
        if local_date is None:
            rows = connection.execute(
                """SELECT local_date, period, municipality_code, status, updated_at, detail, attempts
                   FROM inmet_bulletins
                   ORDER BY local_date DESC, period, municipality_code"""
            ).fetchall()
        else:
            rows = connection.execute(
                """SELECT local_date, period, municipality_code, status, updated_at, detail, attempts
                   FROM inmet_bulletins WHERE local_date=?
                   ORDER BY period, municipality_code""",
                (local_date,),
            ).fetchall()
        return [
            {
                "local_date": row[0],
                "period": row[1],
                "municipality_code": row[2],
                "status": row[3],
                "updated_at": row[4],
                "detail": row[5],
                "attempts": row[6],
            }
            for row in rows
        ]
    finally:
        connection.close()


def get_due_schedule_slot(
    config: dict[str, Any], now: datetime | None = None
) -> tuple[str, str] | None:
    """Return the latest scheduled slot within the configured recovery window."""
    inmet = config["inmet"]
    timezone = ZoneInfo(inmet.get("fuso_horario", "America/Sao_Paulo"))
    instant = now or datetime.now(timezone)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone)
    local = instant.astimezone(timezone)
    recovery_minutes = int(inmet.get("janela_recuperacao_minutos", 30))
    current_minute = local.hour * 60 + local.minute
    due = []
    for scheduled_time, period in inmet.get("horarios", {}).items():
        hour, minute = (int(part) for part in scheduled_time.split(":"))
        scheduled_minute = hour * 60 + minute
        elapsed = current_minute - scheduled_minute
        if 0 <= elapsed <= recovery_minutes:
            due.append((scheduled_minute, scheduled_time, period))
    if not due:
        return None
    _, scheduled_time, period = max(due)
    return scheduled_time, period


def get_due_period(config: dict[str, Any], now: datetime | None = None) -> str | None:
    """Return the due period, including the recovery window after restart."""
    slot = get_due_schedule_slot(config, now)
    return slot[1] if slot else None


def process_bulletin(
    config: dict[str, Any],
    database: str | Path,
    period: str,
    *,
    now: datetime | None = None,
    transport_sender: Transport | None = None,
    simulate: bool = True,
    message_builder: MessageBuilder | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Process one period for all municipalities with persistent deduplication.

    Simulation builds and logs messages without invoking transport or reserving
    deliveries. Real delivery requires a transport sender and ``simulate=False``.
    """
    inmet = config["inmet"]
    timezone = ZoneInfo(inmet.get("fuso_horario", "America/Sao_Paulo"))
    instant = now or datetime.now(timezone)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone)
    instant = instant.astimezone(timezone)
    local_date = get_local_date(config, instant).isoformat()
    if period not in {"manha", "tarde", "noite"}:
        raise ValueError(f"Período INMET inválido: {period!r}.")
    if not simulate and transport_sender is None:
        raise ValueError("Transporte de envio obrigatório quando simular=False.")

    builder = message_builder or (
        lambda municipality, period, when: build_municipal_bulletin(
            municipality, period, config=config, now=when
        )
    )
    # "retryable" counts failures that may succeed on a later attempt inside
    # the recovery window: preparation failures (forecast unavailable or API
    # error, nothing persisted as sent) and transport failures with attempts
    # remaining. Exhausted transport failures become 'failed' for the
    # operator resolution command.
    counts = {
        "prepared": 0, "sent": 0, "duplicate": 0,
        "unavailable": 0, "failed": 0, "retryable": 0,
    }
    connection = _connect(database)
    try:
        municipalities = config["municipios"]
        municipality_processed = False
        last_delivery_time = None
        message_interval = int(inmet.get("intervalo_entre_mensagens_segundos", 5))
        for municipality in municipalities:
            code = str(municipality["codigo_ibge"])
            exists = connection.execute(
                "SELECT status, updated_at, attempts, detail FROM inmet_bulletins "
                "WHERE local_date=? AND period=? AND municipality_code=?",
                (local_date, period, code),
            ).fetchone()
            retryable_existing = bool(
                exists
                and exists[0] == "unavailable"
                and int(exists[2] or 0) < MAX_TRANSPORT_ATTEMPTS
            )
            if exists and not retryable_existing:
                # Recover the previous delivery timestamp so a restarted process
                # waits only the remaining interval, not a fresh full interval.
                if exists[0] in {"reserved", "sent", "failed", "unavailable"}:
                    try:
                        candidate = datetime.fromisoformat(exists[1])
                        if last_delivery_time is None or candidate > last_delivery_time:
                            last_delivery_time = candidate
                    except (TypeError, ValueError):
                        pass
                counts["duplicate"] += 1
                municipality_processed = True
                continue

            if not simulate:
                delay = int(inmet.get("intervalo_entre_municipios_segundos", 30))
                if last_delivery_time is None:
                    last_delivery = connection.execute(
                        "SELECT updated_at FROM inmet_bulletins "
                        "WHERE local_date=? AND period=? "
                        "AND status IN ('reserved', 'sent', 'failed', 'unavailable') "
                        "ORDER BY updated_at DESC LIMIT 1",
                        (local_date, period),
                    ).fetchone()
                    if last_delivery:
                        try:
                            last_delivery_time = datetime.fromisoformat(last_delivery[0])
                        except (TypeError, ValueError):
                            last_delivery_time = None
                if last_delivery_time is not None:
                    elapsed = (instant - last_delivery_time).total_seconds()
                    remaining = max(0.0, delay - max(0.0, elapsed))
                else:
                    remaining = float(delay) if municipality_processed else 0.0
                if remaining > 0:
                    sleep(remaining)
                    instant += timedelta(seconds=remaining)

            municipality_processed = True

            # Atomic claim before preparation/transport: INSERT ... ON
            # CONFLICT DO NOTHING (or a conditional UPDATE for a retryable
            # row) closes the check-then-insert race between two schedulers
            # sharing this database. The reservation token in ``detail``
            # ensures only the claiming process finalizes the row.
            claim_token = f"reserva:{uuid.uuid4().hex}"
            claimed_attempts = int(exists[2] or 0) if retryable_existing else 0
            previous_detail = exists[3] if retryable_existing else None
            if not simulate:
                if retryable_existing:
                    cursor = connection.execute(
                        "UPDATE inmet_bulletins "
                        "SET status='reserved', updated_at=?, detail=? "
                        "WHERE local_date=? AND period=? AND municipality_code=? "
                        "AND status='unavailable' AND attempts<?",
                        (instant.isoformat(), claim_token, local_date, period,
                         code, MAX_TRANSPORT_ATTEMPTS),
                    )
                else:
                    cursor = connection.execute(
                        "INSERT INTO inmet_bulletins "
                        "(local_date, period, municipality_code, status, "
                        " updated_at, detail, attempts) "
                        "VALUES (?, ?, ?, 'reserved', ?, ?, 0) "
                        "ON CONFLICT(local_date, period, municipality_code) "
                        "DO NOTHING",
                        (local_date, period, code, instant.isoformat(), claim_token),
                    )
                connection.commit()
                if cursor.rowcount != 1:
                    counts["duplicate"] += 1
                    continue

            def release_claim() -> None:
                """Undo the claim after a preparation failure, keeping retries."""
                if simulate:
                    return
                if retryable_existing:
                    connection.execute(
                        "UPDATE inmet_bulletins "
                        "SET status='unavailable', detail=? "
                        "WHERE local_date=? AND period=? AND municipality_code=? "
                        "AND detail=?",
                        (previous_detail, local_date, period, code, claim_token),
                    )
                else:
                    connection.execute(
                        "DELETE FROM inmet_bulletins "
                        "WHERE local_date=? AND period=? AND municipality_code=? "
                        "AND detail=?",
                        (local_date, period, code, claim_token),
                    )
                connection.commit()

            try:
                message = builder(municipality, period, instant)
            except ForecastUnavailableError as exc:
                release_claim()
                LOG.warning("Previsão indisponível para %s: %s", municipality["nome"], exc)
                counts["unavailable"] += 1
                counts["retryable"] += 1
                continue
            except Exception:
                release_claim()
                LOG.exception("Falha ao preparar previsão de %s", municipality["nome"])
                counts["failed"] += 1
                counts["retryable"] += 1
                continue

            counts["prepared"] += 1
            if simulate:
                LOG.info("SIMULAÇÃO: %s", message.replace("\n", " | "))
                continue

            delivery_time = instant
            attempts = claimed_attempts + 1
            try:
                transport_sender(message)
                # The Meshtastic client queues packets asynchronously. Wait before
                # returning control so the final bulletin also has time to drain.
                if message_interval > 0:
                    sleep(float(message_interval))
                    instant += timedelta(seconds=message_interval)
            except Exception as exc:
                exhausted = attempts >= MAX_TRANSPORT_ATTEMPTS
                status = "failed" if exhausted else "unavailable"
                LOG.warning(
                    "Envio falhou para %s (tentativa %s/%s): %s%s",
                    municipality["nome"], attempts, MAX_TRANSPORT_ATTEMPTS, exc,
                    "; sem novas tentativas automáticas" if exhausted
                    else "; nova tentativa dentro da janela",
                )
                connection.execute(
                    "UPDATE inmet_bulletins "
                    "SET status=?, attempts=?, updated_at=?, detail=? "
                    "WHERE local_date=? AND period=? AND municipality_code=? "
                    "AND detail=?",
                    (status, attempts, datetime.now(timezone).isoformat(),
                     str(exc)[:500], local_date, period, code, claim_token),
                )
                connection.commit()
                counts["failed"] += 1
                if not exhausted:
                    counts["retryable"] += 1
                last_delivery_time = delivery_time
            else:
                connection.execute(
                    "UPDATE inmet_bulletins "
                    "SET status='sent', attempts=?, updated_at=?, detail=NULL "
                    "WHERE local_date=? AND period=? AND municipality_code=? "
                    "AND detail=?",
                    (attempts, datetime.now(timezone).isoformat(),
                     local_date, period, code, claim_token),
                )
                connection.commit()
                counts["sent"] += 1
                last_delivery_time = delivery_time
    finally:
        connection.close()
    return counts


def resolve_bulletin(
    database: str | Path,
    local_date: str,
    period: str,
    municipality_code: str,
    *,
    resolution: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """Resolve a failed/reserved/unavailable bulletin without editing the DB by hand.

    Equivalent of the CAP ``--resolve-uncertain``: ``sent`` records that the
    operator confirmed delivery; ``retry`` removes the reservation so the
    next scheduler run for that slot may send it again. ``sent`` here also
    only means accepted by the local node (wantAck is disabled).
    """
    if resolution not in {"sent", "retry"}:
        raise ValueError("resolution deve ser 'sent' ou 'retry'.")
    if period not in {"manha", "tarde", "noite"}:
        raise ValueError(f"Período INMET inválido: {period!r}.")
    try:
        date.fromisoformat(local_date)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Data local inválida: {local_date!r}; use AAAA-MM-DD.") from exc
    code = str(municipality_code).strip()
    if not code.isdigit() or len(code) != 7:
        raise ValueError(f"Código IBGE inválido: {municipality_code!r}.")
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    connection = _connect(database)
    try:
        row = connection.execute(
            "SELECT status FROM inmet_bulletins "
            "WHERE local_date=? AND period=? AND municipality_code=?",
            (local_date, period, code),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"Boletim INMET não encontrado: {local_date} {period} {code}."
            )
        if row[0] not in {"failed", "reserved", "unavailable"}:
            raise ValueError(
                f"Boletim INMET {local_date} {period} {code} está '{row[0]}'; "
                "só 'failed'/'reserved'/'unavailable' podem ser resolvidos."
            )
        if resolution == "sent":
            connection.execute(
                "UPDATE inmet_bulletins SET status='sent', updated_at=?, detail=NULL "
                "WHERE local_date=? AND period=? AND municipality_code=?",
                (instant.isoformat(), local_date, period, code),
            )
            final_status = "sent"
        else:
            connection.execute(
                "DELETE FROM inmet_bulletins "
                "WHERE local_date=? AND period=? AND municipality_code=?",
                (local_date, period, code),
            )
            final_status = "retry"
        connection.commit()
    finally:
        connection.close()
    return {
        "local_date": local_date,
        "period": period,
        "municipality_code": code,
        "resolution": resolution,
        "status": final_status,
    }
