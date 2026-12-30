#!/usr/bin/env python3
"""Serviço contínuo CAP para Meshtastic, configurado por config.yaml."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .cap import (
    NS, active_alert_entries, alert_key, info_is_current,
    intersecting_municipalities_in_info, parse_cap_datetime, references_to_records,
)
from .config import ConfigError, load_config, municipality_map, municipality_ufs
from .message_text import MAX_MESSAGE_BYTES, truncate_message
from .state import AlertStateStore
from .region import load_cap_feed, load_municipal_boundaries, load_municipal_boundaries_with_cache


LOG = logging.getLogger("mesh-alerts")

if TYPE_CHECKING:
    from shapely.geometry.base import BaseGeometry

    MunicipalBoundaries = dict[str, BaseGeometry]
    # (boundaries, loaded_at, warning_or_None)
    BoundaryLoader = Callable[
        [datetime], "tuple[MunicipalBoundaries, datetime, str | None]"
    ]


def _text(element: ET.Element, path: str, default: str = "") -> str:
    return element.findtext(path, default=default, namespaces=NS).strip()


def _current_info(alert: ET.Element, now: datetime) -> list[ET.Element]:
    return [info for info in alert.findall("c:info", NS) if info_is_current(info, now)[0]]


def _expiry_for_current_info(infos: list[ET.Element]) -> str | None:
    expiries = []
    for info in infos:
        raw = _text(info, "c:expires")
        if not raw:
            return None
        parsed = parse_cap_datetime(raw)
        if parsed is not None:
            expiries.append(parsed)
    return max(expiries).isoformat() if expiries else None


def _safe_filename(sender: str, identifier: str) -> str:
    digest = hashlib.sha256(f"{sender}\n{identifier}".encode("utf-8")).hexdigest()[:24]
    return f"{digest}.txt"


def _actionable_instruction(instruction: str, headline: str, description: str, limit: int) -> str | None:
    """Return concise, actionable instruction sentences absent from the alert text."""
    if not instruction:
        return None
    source = " ".join((headline, description)).casefold()
    sentences = re.split(r"(?<=[.!?])\s+|\n+", instruction.strip())
    actions = re.compile(
        r"\b(evite|evitar|não|nao|beba|busque|procure|mantenha|afaste|ligue|acione|"
        r"permaneça|permanece|siga|fique|retire|vá|va|saia|proteja|avoid|seek|call|"
        r"stay|follow|keep|do not)\b",
        re.IGNORECASE,
    )
    selected = []
    seen = set()
    for sentence in sentences:
        sentence = re.sub(r"https?://\S+", "", sentence).strip(" \t\r\n-•")
        sentence = re.sub(r"\s+", " ", sentence).strip()
        normalized = sentence.casefold().strip(" .;:")
        if len(sentence) < 20 or not actions.search(sentence) or not normalized:
            continue
        if normalized in source or normalized in seen:
            continue
        if any(term in normalized for term in (
            "saiba mais", "classificação do alerta", "classificacao do alerta",
            "significado das cores", "defesa civil estadual",
        )):
            continue
        seen.add(normalized)
        selected.append(sentence)
    if not selected:
        return None
    return truncate_message("Orientação: " + " ".join(selected), limit)


def _language_rank(info: ET.Element) -> int:
    """Rank an info block by language preference: pt-BR, then pt, then others."""
    language = _text(info, "c:language").casefold().replace("_", "-")
    if language == "pt-br":
        return 0
    if language.startswith("pt"):
        return 1
    return 2


def _select_info(
    infos_with_cities: list[tuple[ET.Element, list[str]]],
) -> tuple[ET.Element, list[str]]:
    """Deterministically pick one info block and only that block's cities.

    Blocks matching the monitored region win over blocks that do not; within
    the winning group pt-BR is preferred, then other Portuguese, then the
    original document order. Headline and cities therefore always come from
    the same block.
    """
    matching = [(index, info, cities) for index, (info, cities)
                in enumerate(infos_with_cities) if cities]
    pool = matching or [
        (index, info, cities)
        for index, (info, cities) in enumerate(infos_with_cities)
    ]
    _, info, cities = min(pool, key=lambda item: (_language_rank(item[1]), item[0]))
    return info, cities


def _make_messages(
    cities: list[str], info: ET.Element,
    limit: int = MAX_MESSAGE_BYTES,
    municipality_ufs: dict[str, str] | None = None,
) -> list[str]:
    """Build separate identity, headline, classification, and optional guidance messages.

    ``limit`` is a UTF-8 byte budget per packet, not a character count.
    ``info`` is the single selected CAP info block; ``cities`` must be the
    municipalities matched by that same block. Each city label carries
    that municipality's own UF (multi-UF regions), never a single region
    UF applied to every city.
    """
    headline = _text(info, "c:headline") or _text(info, "c:event") or "Alerta da Defesa Civil"
    severity, urgency, certainty = (
        _text(info, f"c:{field}") for field in ("severity", "urgency", "certainty")
    )
    description = _text(info, "c:description")
    instruction = _text(info, "c:instruction")

    # Remove only the redundant leading provider label; preserve the remaining headline.
    prefix = "Defesa Civil:"
    if headline.casefold().startswith(prefix.casefold()):
        headline = headline[len(prefix):].lstrip()

    ufs = municipality_ufs or {}
    labels = [
        f"{city.upper()}/{ufs[city].upper()}" if ufs.get(city) else city.upper()
        for city in cities
    ]
    messages = [
        truncate_message(f"MESH ALERTS | {', '.join(labels)}", limit),
        truncate_message(headline, limit),
    ]
    qualifiers = [value for value in (severity, urgency, certainty) if value and value.casefold() != "unknown"]
    if qualifiers:
        messages.append(truncate_message(" / ".join(qualifiers), limit))

    guidance = _actionable_instruction(instruction, headline, description, limit)
    if guidance:
        messages.append(guidance)
    return messages


def _write_text_file(
    output_dir: Path, sender: str, identifier: str, message: str, message_index: int = 1,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    base = Path(_safe_filename(sender, identifier))
    destination = output_dir / f"{base.stem}-{message_index:02d}{base.suffix}"
    temporary = destination.with_suffix(".txt.tmp")
    temporary.write_text(message + "\n", encoding="utf-8")
    temporary.replace(destination)


def _rejection_reason(exc: Exception) -> str:
    """Classify a per-alert failure for the cycle counters and log."""
    if isinstance(exc, json.JSONDecodeError):
        return "corrupt_payload"
    if isinstance(exc, sqlite3.Error):
        return "database_error"
    if isinstance(exc, ValueError):
        return "future_sent" if "future" in str(exc) else "invalid_alert"
    return "processing_error"


def _process_one_alert(
    entry: ET.Element, alert: ET.Element, key: tuple[str, str],
    store: AlertStateStore, boundaries: MunicipalBoundaries, now: datetime,
    destination: str, municipalities: dict[str, str], message_limit: int,
    municipality_ufs_map: dict[str, str],
    active_keys: set[tuple[str, str]],
) -> tuple[str, str | list[str] | None, str]:
    """Process a single CAP alert; the caller isolates failures per alert.

    Returns (result, message, scope).
    """
    sender, identifier = key
    msg_type = _text(alert, "c:msgType")
    # Only Public alerts may be retransmitted on the public mesh channel.
    # Private/Restricted (and missing/invalid scope, which CAP requires)
    # are still recorded for lifecycle/audit, but never enqueued.
    scope = _text(alert, "c:scope")
    is_public = scope == "Public"
    refs = references_to_records(_text(alert, "c:references"))
    infos = _current_info(alert, now)
    all_infos = alert.findall("c:info", NS)
    geographically_current = key in active_keys and bool(infos)
    selected: ET.Element | None = None
    cities: list[str] = []
    if infos and geographically_current:
        infos_with_cities = []
        for info in infos:
            matched, _ = intersecting_municipalities_in_info(
                info, boundaries, municipalities
            )
            infos_with_cities.append((info, sorted(matched)))
        selected, cities = _select_info(infos_with_cities)
    elif infos:
        selected, cities = _select_info([(info, []) for info in infos])
    matches_region = bool(cities)
    # A non-public alert is stored inactive so pending packets from an
    # earlier Public version are invalidated and a later Public version
    # can resurrect them through the inactive-transition path.
    is_current = geographically_current and is_public
    if selected is not None:
        raw_expires = _text(selected, "c:expires")
        parsed_expires = parse_cap_datetime(raw_expires) if raw_expires else None
        expires_at = parsed_expires.isoformat() if parsed_expires else None
    else:
        expires_at = _expiry_for_current_info(all_infos) if all_infos else None

    def selected_text(field: str) -> str:
        return _text(selected, f"c:{field}") if selected is not None else ""

    payload = {
        "title": _text(entry, "a:title") or selected_text("headline"),
        "headline": selected_text("headline"),
        "description": selected_text("description"),
        "instruction": selected_text("instruction"),
        "event": selected_text("event"),
        "severity": selected_text("severity"),
        "urgency": selected_text("urgency"),
        "certainty": selected_text("certainty"),
        "senderName": selected_text("senderName"),
        "onset": selected_text("onset"),
        "language": selected_text("language"),
        "scope": scope,
        "msgType": msg_type, "identifier": identifier,
        "cities": cities, "sent": _text(alert, "c:sent"), "expires": expires_at,
    }
    message: str | list[str] | None = None
    if msg_type in {"Alert", "Update"} and matches_region and is_public and selected is not None:
        message = _make_messages(cities, selected, message_limit, municipality_ufs_map)
    # CAP Cancel messages update internal lifecycle state and invalidate pending
    # notifications, but intentionally do not generate a Meshtastic broadcast.
    result = store.process_cap_alert(
        sender=sender, identifier=identifier, sent=_text(alert, "c:sent"),
        msg_type=msg_type, payload=payload, references=sorted(refs),
        expires_at=expires_at, matches_region=matches_region, is_current=is_current,
        message_text=message, destination=destination, now=now,
    )
    return result, message, scope


def process_feed(
    root: ET.Element, store: AlertStateStore, boundaries: MunicipalBoundaries,
    now: datetime, output_dir: Path, destination: str,
    municipalities: dict[str, str] | None = None,
    message_limit: int = MAX_MESSAGE_BYTES,
    municipality_ufs_map: dict[str, str] | None = None,
) -> dict[str, int]:
    """Process one feed cycle, isolating failures to the offending alert.

    A single invalid alert (future ``sent``, corrupt stored payload, ...)
    is counted in ``rejected`` plus a ``rejected_<reason>`` counter, logged,
    and skipped; the remaining alerts of the cycle still process. Entries
    that are not actionable CAP (status other than Actual, unsupported
    msgType) are counted in ``ignored`` instead of vanishing silently.
    """
    if municipalities is None:
        municipalities = municipality_map(load_config())
    counts = {
        "queued": 0, "recorded": 0, "duplicate": 0, "conflict": 0,
        "expired": 0, "rejected": 0, "ignored": 0, "non_public": 0,
    }

    def reject(reason: str, detail: str) -> None:
        counts["rejected"] += 1
        counts[f"rejected_{reason}"] = counts.get(f"rejected_{reason}", 0) + 1
        LOG.warning("Alerta CAP rejeitado (%s): %s", reason, detail)

    active_entries, _ = active_alert_entries(root, now)
    active_keys = {key for _, alert in active_entries if (key := alert_key(alert)) is not None}
    entries = []
    for entry in root.findall("a:entry", NS):
        alert = entry.find(".//c:alert", NS)
        if alert is None:
            reject("missing_alert", "entrada do feed sem elemento cap:alert")
            continue
        key = alert_key(alert)
        if key is None:
            reject("missing_identity", "alerta sem sender/identifier")
            continue
        sent = parse_cap_datetime(_text(alert, "c:sent"))
        if sent is None:
            reject("invalid_sent", f"{key[0]}/{key[1]} com sent inválido ou ausente")
            continue
        entries.append((sent, entry, alert, key))
    entries.sort(key=lambda item: item[0])
    for _, entry, alert, key in entries:
        sender, identifier = key
        msg_type = _text(alert, "c:msgType")
        if _text(alert, "c:status") != "Actual" or msg_type not in {"Alert", "Update", "Cancel"}:
            counts["ignored"] += 1
            continue
        try:
            result, message, scope = _process_one_alert(
                entry, alert, key, store, boundaries, now, destination,
                municipalities, message_limit, municipality_ufs_map or {},
                active_keys,
            )
        except Exception as exc:
            # One bad alert must not poison the cycle: record why it was
            # skipped and keep processing the following alerts.
            reject(_rejection_reason(exc), f"{sender}/{identifier}: {exc}")
            LOG.debug("Detalhe da rejeição de %s/%s", sender, identifier, exc_info=True)
            continue
        counts[result] = counts.get(result, 0) + 1
        if scope != "Public":
            counts["non_public"] += 1
            LOG.warning(
                "Alerta CAP %s/%s com scope %r registrado sem retransmissão",
                sender, identifier, scope or "(ausente)",
            )
        # Keep filesystem artifacts consistent with the accepted persistent state.
        # Conflicts and duplicates must not create or overwrite output files.
        try:
            if result == "queued" and isinstance(message, list):
                for index, part in enumerate(message, start=1):
                    _write_text_file(output_dir, sender, identifier, part, index)
            elif result == "queued" and message:
                _write_text_file(output_dir, sender, identifier, message)
        except OSError as exc:
            counts["output_errors"] = counts.get("output_errors", 0) + 1
            LOG.warning(
                "Alerta %s/%s enfileirado, mas falhou ao gravar o arquivo de saída: %s",
                sender, identifier, exc,
            )
    if counts["rejected"]:
        reasons = {
            key.removeprefix("rejected_"): value
            for key, value in sorted(counts.items())
            if key.startswith("rejected_")
        }
        LOG.warning(
            "Feed CAP: %s alerta(s) rejeitado(s) neste ciclo: %s",
            counts["rejected"], reasons,
        )
    return counts

MIN_MESSAGE_INTERVAL_SECONDS = 5
DEFAULT_MAX_MESSAGES_PER_CYCLE = 5


def dispatch_pending(
    store: AlertStateStore,
    host: str,
    port: int,
    channel_index: int,
    interval_seconds: int = MIN_MESSAGE_INTERVAL_SECONDS,
    *,
    max_messages_per_cycle: int = DEFAULT_MAX_MESSAGES_PER_CYCLE,
    sleep: Callable[[float], None] | None = None,
    interface_factory: Callable[..., Any] | None = None,
) -> int:
    """Send at most ``max_messages_per_cycle`` queued packets, in priority order.

    ``wantAck`` stays disabled on the public channel: ``sent`` in the outbox
    means the packet was accepted by the local Meshtastic node over TCP, not
    that any mesh peer received it. Packets beyond the per-cycle cap stay
    pending for the next cycle.
    """
    if interval_seconds < MIN_MESSAGE_INTERVAL_SECONDS:
        raise ValueError(
            f"interval_seconds deve ser de pelo menos {MIN_MESSAGE_INTERVAL_SECONDS} segundos"
        )
    if (
        isinstance(max_messages_per_cycle, bool)
        or not isinstance(max_messages_per_cycle, int)
        or max_messages_per_cycle < 1
    ):
        raise ValueError("max_messages_per_cycle deve ser um inteiro >= 1")
    if not store.list_outbox(status="pending", limit=1):
        return 0
    if interface_factory is None:
        from meshtastic.tcp_interface import TCPInterface
        interface_factory = TCPInterface
    sleep = sleep or time.sleep
    interface = None
    sent_count = 0
    try:
        interface = interface_factory(hostname=host, portNumber=port)
        while sent_count < max_messages_per_cycle:
            item = store.claim_next()
            if item is None:
                break
            try:
                interface.sendText(item["message_text"], destinationId=item["destination"],
                                   wantAck=False, channelIndex=channel_index)
                # sendText() queues the packet and returns before radio transmission.
                # Keep the interface alive so the final queued packet can drain too.
                sleep(interval_seconds)
            except Exception as exc:
                store.mark_uncertain(item["id"], str(exc))
                LOG.warning("Resultado incerto para o item %s via TCP: %s", item["id"], exc)
                break
            else:
                store.mark_sent(item["id"])
                sent_count += 1
    finally:
        if interface is not None:
            try:
                interface.close()
            except Exception:
                LOG.debug("Erro ao fechar interface TCP", exc_info=True)
    return sent_count


def outbox_status(
    store: AlertStateStore, now: datetime | None = None
) -> dict[str, Any]:
    """Pending/uncertain outbox items with age, for operator visibility."""
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    items = []
    counts = {"pending": 0, "uncertain": 0}
    for status in ("pending", "uncertain"):
        for item in store.list_outbox(status=status):
            counts[status] += 1
            age_seconds = None
            try:
                created = datetime.fromisoformat(item["created_at"])
                if created.tzinfo is not None:
                    age_seconds = max(
                        0, int((instant - created.astimezone(timezone.utc)).total_seconds())
                    )
            except (TypeError, ValueError):
                age_seconds = None
            items.append({
                "id": item["id"],
                "status": item["status"],
                "age_seconds": age_seconds,
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                "attempts": item["attempts"],
                "last_error": item["last_error"],
                "sender": item["sender"],
                "identifier": item["identifier"],
                "action": item["action"],
                "destination": item["destination"],
                "message_text": item["message_text"],
            })
    items.sort(key=lambda item: (item["status"] != "uncertain", -(item["age_seconds"] or 0), item["id"]))
    return {"counts": counts, "items": items}


def _log_outbox_summary(store: AlertStateStore) -> None:
    """Make pending/uncertain backlog visible in every cycle log."""
    status = outbox_status(store)
    counts = status["counts"]
    if counts["uncertain"]:
        oldest = max(
            (item["age_seconds"] or 0 for item in status["items"]
             if item["status"] == "uncertain"),
            default=0,
        )
        LOG.warning(
            "Fila de saída: %s pendente(s), %s incerto(s) (mais antigo há %ss); "
            "use --status e --resolve-uncertain",
            counts["pending"], counts["uncertain"], oldest,
        )
    elif counts["pending"]:
        LOG.info("Fila de saída: %s mensagem(ns) pendente(s) para o próximo ciclo",
                 counts["pending"])


class BoundaryManager:
    """IBGE municipal mesh with periodic background renewal.

    The initial load is synchronous (the service cannot classify alerts
    without a mesh, and may fall back to the validated cache). Renewals run
    in a daemon thread off the alert cycle's critical path; the new mesh is
    swapped in at the start of a later cycle, never mid-cycle. A failed
    renewal keeps the previous mesh, logs a visible warning, and retries
    after ``retry_interval`` instead of hammering the IBGE API each cycle.

    Loaders return ``(boundaries, loaded_at, warning_or_None)``; for a cache
    fallback ``loaded_at`` is the cache file's mtime, so an old cache is due
    for renewal immediately.
    """

    def __init__(
        self, *, initial_loader: BoundaryLoader, refresh_loader: BoundaryLoader,
        refresh_interval: timedelta = timedelta(days=30),
        retry_interval: timedelta = timedelta(days=1),
        thread_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._initial_loader = initial_loader
        self._refresh_loader = refresh_loader
        self._refresh_interval = refresh_interval
        self._retry_interval = retry_interval
        self._thread_factory = thread_factory or (
            lambda target: threading.Thread(
                target=target, name="ibge-boundary-refresh", daemon=True
            )
        )
        self.boundaries: MunicipalBoundaries | None = None
        self.loaded_at: datetime | None = None
        self.next_refresh_at: datetime | None = None
        self.last_error: str | None = None
        self._thread: Any = None
        self._pending: tuple[bool, Any] | None = None
        self._lock = threading.Lock()

    def _apply(
        self,
        result: tuple[MunicipalBoundaries, datetime, str | None],
        *,
        renewed: bool,
    ) -> None:
        boundaries, loaded_at, warning = result
        self.boundaries = boundaries
        self.loaded_at = loaded_at
        self.next_refresh_at = loaded_at + self._refresh_interval
        self.last_error = None
        if warning:
            LOG.warning("%s", warning)
        if renewed:
            LOG.info(
                "Malha municipal do IBGE renovada; próxima renovação em %s",
                self.next_refresh_at.date().isoformat(),
            )

    def current(self, now: datetime) -> MunicipalBoundaries:
        """Mesh for this cycle: initial load if needed, apply/start renewal."""
        if self.boundaries is None:
            self._apply(self._initial_loader(now), renewed=False)
            return self.boundaries
        self._apply_pending(now)
        if (
            self.next_refresh_at is not None
            and now >= self.next_refresh_at
            and not (self._thread is not None and self._thread.is_alive())
        ):
            self._thread = self._thread_factory(
                target=lambda: self._refresh_worker(now)
            )
            self._thread.start()
            LOG.info("Renovação da malha municipal do IBGE iniciada em segundo plano")
        return self.boundaries

    def _refresh_worker(self, now: datetime) -> None:
        try:
            result = self._refresh_loader(now)
        except Exception as exc:
            with self._lock:
                self._pending = (False, exc)
        else:
            with self._lock:
                self._pending = (True, result)

    def _apply_pending(self, now: datetime) -> None:
        with self._lock:
            pending, self._pending = self._pending, None
        if pending is None:
            return
        success, payload = pending
        if success:
            self._apply(payload, renewed=True)
            return
        self.last_error = str(payload)
        self.next_refresh_at = now + self._retry_interval
        age_days = (
            (now - self.loaded_at).total_seconds() / 86400
            if self.loaded_at is not None else -1
        )
        LOG.warning(
            "Falha ao renovar a malha municipal do IBGE (%s); mantendo a malha "
            "anterior (idade de %.1f dias), nova tentativa em %s",
            payload, age_days, self.next_refresh_at.date().isoformat(),
        )

    def status(self, now: datetime) -> dict[str, Any]:
        age_days = (
            round((now - self.loaded_at).total_seconds() / 86400, 2)
            if self.loaded_at is not None else None
        )
        return {
            "loaded_at": self.loaded_at.isoformat() if self.loaded_at else None,
            "age_days": age_days,
            "next_refresh_at": (
                self.next_refresh_at.isoformat() if self.next_refresh_at else None
            ),
            "refreshing": bool(self._thread is not None and self._thread.is_alive()),
            "last_error": self.last_error,
        }


def boundary_cache_status(
    cache_path: Path, *, max_age_days: int, refresh_days: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Age of the on-disk IBGE mesh cache, for ``--status`` visibility."""
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not cache_path.is_file():
        return {
            "path": str(cache_path), "exists": False, "age_days": None,
            "max_age_days": max_age_days, "stale": True, "refresh_due": True,
        }
    modified = datetime.fromtimestamp(cache_path.stat().st_mtime, tz=timezone.utc)
    age_days = max(0.0, (instant - modified).total_seconds() / 86400)
    return {
        "path": str(cache_path),
        "exists": True,
        "modified_at": modified.isoformat(),
        "age_days": round(age_days, 2),
        "max_age_days": max_age_days,
        "stale": age_days > max_age_days,
        "refresh_due": age_days >= refresh_days,
    }


def main(argv: list[str] | None = None) -> int:
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config", default="config.yaml")
    pre_args, _ = pre_parser.parse_known_args(argv)
    try:
        config = load_config(pre_args.config)
    except ConfigError as exc:
        raise SystemExit(f"Configuração inválida: {exc}") from exc

    meshtastic = config["meshtastic"]
    service = config["servico"]
    sources = config["fontes"]
    parser = argparse.ArgumentParser(description="Serviço contínuo CAP para Meshtastic via TCP.")
    parser.add_argument("--config", default="config.yaml", help="arquivo YAML de configuração")
    parser.add_argument("--tcp-host", default=None, help="sobrescreve meshtastic.host")
    parser.add_argument("--tcp-port", type=int, default=None, help="sobrescreve meshtastic.porta")
    parser.add_argument("--channel-index", type=int, default=None, help="sobrescreve meshtastic.canal")
    parser.add_argument("--destination", default=None, help="sobrescreve meshtastic.destino")
    parser.add_argument("--database", default=None, help="sobrescreve servico.banco")
    parser.add_argument("--output-dir", default=None, help="sobrescreve servico.diretorio_txt")
    parser.add_argument("--interval", type=int, default=None, help="sobrescreve servico.intervalo_segundos")
    parser.add_argument("--once", action="store_true", help="executa um ciclo e encerra")
    parser.add_argument("--status", action="store_true",
                        help="lista pendentes/incertos da fila com idade e encerra; não transmite")
    parser.add_argument("--resolve-uncertain", type=int, help="ID de envio incerto a resolver e encerrar")
    parser.add_argument("--resolution", choices=("sent", "retry"), help="resultado confirmado ou decisão de tentar novamente")
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default=None)
    args = parser.parse_args(argv)

    host = args.tcp_host or os.environ.get("MESH_ALERTS_TCP_HOST") or meshtastic["host"]
    port = args.tcp_port if args.tcp_port is not None else int(os.environ.get("MESH_ALERTS_TCP_PORT", meshtastic["porta"]))
    channel = args.channel_index if args.channel_index is not None else int(os.environ.get("MESH_ALERTS_CHANNEL_INDEX", meshtastic["canal"]))
    destination = args.destination or os.environ.get("MESH_ALERTS_DESTINATION") or meshtastic["destino"]
    database = args.database or os.environ.get("MESH_ALERTS_DATABASE") or service["banco"]
    output_dir = args.output_dir or os.environ.get("MESH_ALERTS_OUTPUT_DIR") or service["diretorio_txt"]
    interval = args.interval if args.interval is not None else int(os.environ.get("MESH_ALERTS_INTERVAL", service["intervalo_segundos"]))
    log_level = args.log_level or service["nivel_log"]
    if not 1 <= port <= 65535:
        parser.error("porta TCP deve estar entre 1 e 65535")
    if not 0 <= channel <= 7:
        parser.error("índice do canal deve estar entre 0 e 7")
    if interval < 10:
        parser.error("--interval/servico.intervalo_segundos deve ser de pelo menos 10 segundos")
    if args.status and (args.once or args.resolve_uncertain is not None):
        parser.error("--status não pode ser combinado com --once ou --resolve-uncertain")
    if args.resolve_uncertain is None and not args.status and not host:
        parser.error("meshtastic.host é obrigatório para executar o serviço")
    if args.resolve_uncertain is not None and not args.resolution:
        parser.error("--resolution sent|retry é obrigatório com --resolve-uncertain")
    logging.basicConfig(level=getattr(logging, log_level), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    store = AlertStateStore(
        database, retention_days=service["retencao_payload_dias"]
    )
    boundary_cache = Path(database).parent / "ibge-municipal-boundaries.geojson"
    if args.status:
        payload = outbox_status(store)
        payload["boundaries_cache"] = boundary_cache_status(
            boundary_cache,
            max_age_days=service["idade_maxima_cache_malha_dias"],
            refresh_days=service["renovacao_malha_ibge_dias"],
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.resolve_uncertain is not None:
        store.resolve_uncertain(args.resolve_uncertain, resolution=args.resolution)
        LOG.info("Envio incerto %s resolvido como %s", args.resolve_uncertain, args.resolution)
        return 0
    recovered = store.recover_interrupted_sends()
    if recovered:
        LOG.warning("%s envio(s) interrompido(s) marcado(s) como incerto(s); não serão repetidos automaticamente", recovered)

    municipalities = municipality_map(config)

    def initial_boundary_loader(
        now: datetime,
    ) -> tuple[MunicipalBoundaries, datetime, str | None]:
        boundaries, used_cache, cache_reason = load_municipal_boundaries_with_cache(
            municipalities,
            sources["malhas_ibge"],
            boundary_cache,
            timeout=service["timeout_http_segundos"],
            attempts=service["tentativas_malha_ibge"],
            max_cache_age_days=service["idade_maxima_cache_malha_dias"],
        )
        if used_cache:
            loaded_at = datetime.fromtimestamp(
                boundary_cache.stat().st_mtime, tz=timezone.utc
            )
            warning = (
                f"API do IBGE indisponível ({cache_reason}); usando cache "
                f"municipal validado em {boundary_cache} "
                f"(idade de {(now - loaded_at).days} dias)"
            )
            return boundaries, loaded_at, warning
        return boundaries, now, None

    def refresh_boundary_loader(
        now: datetime,
    ) -> tuple[MunicipalBoundaries, datetime, str | None]:
        boundaries = load_municipal_boundaries(
            municipalities,
            sources["malhas_ibge"],
            timeout=service["timeout_http_segundos"],
            attempts=service["tentativas_malha_ibge"],
            cache_path=boundary_cache,
        )
        return boundaries, datetime.now(timezone.utc), None

    boundary_manager = BoundaryManager(
        initial_loader=initial_boundary_loader,
        refresh_loader=refresh_boundary_loader,
        refresh_interval=timedelta(days=service["renovacao_malha_ibge_dias"]),
    )
    output_path = Path(output_dir)
    last_payload_purge: datetime | None = None
    try:
        while True:
            now = datetime.now(timezone.utc)
            # Retention (M5): purge old payloads at startup and then daily,
            # off the alert path; dedup keys are preserved by the store.
            if (
                last_payload_purge is None
                or now - last_payload_purge >= timedelta(days=1)
            ):
                last_payload_purge = now
                try:
                    purged = store.purge_expired_payloads(now=now)
                    if purged["cap_alerts"] or purged["outbox"]:
                        LOG.info(
                            "Retenção de %s dias: payloads antigos removidos: %s",
                            service["retencao_payload_dias"], purged,
                        )
                except Exception:
                    LOG.exception("Falha na retenção de payloads antigos")
            try:
                boundaries = boundary_manager.current(now)
                root = load_cap_feed(
                    None, sources["feed_cap"], service["timeout_http_segundos"],
                    service["tentativas_feed"],
                )
                counts = process_feed(
                    root, store, boundaries, now, output_path, destination,
                    municipalities, service["limite_mensagem_caracteres"],
                    municipality_ufs(config),
                )
                LOG.info("Feed CAP processado: %s", counts)
            except Exception:
                LOG.exception("Falha ao consultar/processar o feed CAP; estado persistido preservado")
            try:
                invalidated = store.invalidate_stale_pending(now=datetime.now(timezone.utc))
                if invalidated:
                    LOG.info("%s mensagem(ns) pendente(s) invalidada(s) por expiração/substituição", invalidated)
                sent_count = dispatch_pending(
                    store, host, port, channel,
                    interval_seconds=service["intervalo_entre_mensagens_segundos"],
                    max_messages_per_cycle=service["max_mensagens_por_ciclo"],
                )
                if sent_count:
                    # sent = aceito pelo nó local via TCP (wantAck desligado);
                    # não é confirmação de recebimento na malha.
                    LOG.info("%s mensagem(ns) aceita(s) pelo nó local", sent_count)
                _log_outbox_summary(store)
            except Exception:
                LOG.exception("Falha na conexão Meshtastic TCP; pendências permanecem no banco")
            if args.once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        LOG.info("Encerramento solicitado; estado persistido em %s", database)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
