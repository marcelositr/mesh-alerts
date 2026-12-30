"""Run the INMET bulletin scheduler; radio transmission requires explicit --send."""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import ConfigError, load_config
from .inmet_scheduler import (
    process_bulletin, get_due_schedule_slot, list_bulletin_status, resolve_bulletin,
)

# Spacing between retries of a slot whose forecast preparation failed
# transiently. Well inside the default 30-minute recovery window, without
# hammering the INMET API on every loop iteration.
RETRY_INTERVAL_SECONDS = 300


def _slot_completed(counts: dict) -> bool:
    """A slot is done only when nothing failed transiently during preparation."""
    return not counts.get("retryable")


class _ReconnectingTcpSender:
    """TCP sender that reconnects with backoff instead of dying with the node.

    The interface is created lazily on first use (a node down at process
    start no longer kills ``--loop --send``) and recreated after a failure,
    with bounded attempts per message. A send that raises after the packet
    was queued locally could theoretically duplicate on retry; the bound
    keeps that risk small and explicit, and ``wantAck`` stays disabled, so
    success still only means accepted by the local node.
    """

    def __init__(
        self, host: str, port: int, channel: int, destination: str,
        *, interface_factory=None, sleep=time.sleep, max_attempts: int = 3,
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts deve ser >= 1")
        self._host = host
        self._port = port
        self._channel = channel
        self._destination = destination
        self._interface_factory = interface_factory
        self._sleep = sleep
        self._max_attempts = max_attempts
        self._interface = None

    def _connect(self):
        if self._interface is None:
            factory = self._interface_factory
            if factory is None:
                try:
                    from meshtastic.tcp_interface import TCPInterface
                except ImportError as exc:
                    raise SystemExit(
                        "Para transmitir via TCP, instale o pacote meshtastic "
                        "no ambiente virtual."
                    ) from exc
                factory = TCPInterface
            self._interface = factory(hostname=self._host, portNumber=self._port)
        return self._interface

    def _reset(self) -> None:
        interface, self._interface = self._interface, None
        if interface is not None:
            try:
                interface.close()
            except Exception:
                logging.getLogger(__name__).debug(
                    "Falha ao fechar TCPInterface", exc_info=True
                )

    def __call__(self, message: str) -> None:
        last_error: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                self._connect().sendText(
                    message, destinationId=self._destination,
                    wantAck=False, channelIndex=self._channel,
                )
                return
            except SystemExit:
                raise
            except Exception as exc:
                last_error = exc
                self._reset()
                if attempt < self._max_attempts:
                    delay = 2 ** (attempt - 1)
                    logging.getLogger(__name__).warning(
                        "Falha no transporte TCP (tentativa %s/%s): %s; "
                        "reconectando em %ss",
                        attempt, self._max_attempts, exc, delay,
                    )
                    self._sleep(delay)
        assert last_error is not None
        raise last_error

    def close(self) -> None:
        self._reset()


def _transport_tcp(host: str, port: int, channel: int, destination: str, **kwargs):
    """Create a reconnecting TCP sender; reachable only with --send."""
    sender = _ReconnectingTcpSender(host, port, channel, destination, **kwargs)
    return sender, sender

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Agenda boletins de previsão do INMET para os municípios configurados."
    )
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--database", default="data/inmet-bulletins.sqlite3")
    parser.add_argument(
        "--status", action="store_true",
        help="lista registros persistidos para reconciliação manual; não transmite",
    )
    parser.add_argument(
        "--resolve-bulletin", nargs=3,
        metavar=("DATA", "PERIODO", "CODIGO_IBGE"),
        help="resolve boletim failed/reserved (DATA AAAA-MM-DD, PERIODO "
             "manha|tarde|noite) e encerra; exige --resolution, não transmite",
    )
    parser.add_argument(
        "--resolution", choices=("sent", "retry"),
        help="sent: entrega confirmada pelo operador; retry: libera nova tentativa",
    )
    parser.add_argument(
        "--send", action="store_true",
        help="habilita envio real; sem esta opção, apenas simula",
    )
    parser.add_argument(
        "--tcp-host", help="host do dispositivo Meshtastic TCP (obrigatório com --send)"
    )
    parser.add_argument("--tcp-port", type=int, default=4403)
    parser.add_argument("--channel-index", type=int, default=None)
    parser.add_argument("--destination", default="^all")
    parser.add_argument(
        "--period", choices=("manha", "tarde", "noite"),
        help="simula/executa manualmente um período de hoje",
    )
    parser.add_argument("--loop", action="store_true", help="verifica horários continuamente")
    parser.add_argument(
        "--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.tcp_port <= 65535:
        parser.error("--tcp-port deve estar entre 1 e 65535")
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.period and args.loop:
        parser.error("--period é para execução pontual; remova --loop")
    if args.resolution and not args.resolve_bulletin:
        parser.error("--resolution só pode ser usado com --resolve-bulletin")
    if args.resolve_bulletin:
        if not args.resolution:
            parser.error("--resolution sent|retry é obrigatório com --resolve-bulletin")
        if args.send or args.period or args.loop or args.status:
            parser.error(
                "--resolve-bulletin não pode ser combinado com --send, --period, "
                "--loop ou --status"
            )
        local_date, period, municipality_code = args.resolve_bulletin
        try:
            resolved = resolve_bulletin(
                args.database, local_date, period, municipality_code,
                resolution=args.resolution,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(resolved, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        if args.send or args.period or args.loop:
            parser.error("--status não pode ser combinado com --send, --period ou --loop")
        print(json.dumps(
            list_bulletin_status(args.database),
            ensure_ascii=False,
            indent=2,
        ))
        return 0

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        raise SystemExit(f"Configuração inválida: {exc}") from exc
    channel_index = args.channel_index if args.channel_index is not None else config["inmet"]["canal"]
    if not 0 <= channel_index <= 7:
        parser.error("--channel-index/inmet.canal deve estar entre 0 e 7")
    interface = None
    sender = None
    if args.send:
        if not args.tcp_host:
            parser.error("--tcp-host é obrigatório com --send")
        interface, sender = _transport_tcp(
            args.tcp_host, args.tcp_port, channel_index, args.destination
        )

    timezone = ZoneInfo(config["inmet"].get("fuso_horario", "America/Sao_Paulo"))
    last_slot = None
    retry_slot = None
    retry_not_before = None
    try:
        while True:
            now = datetime.now(timezone)
            scheduled = None if args.period else get_due_schedule_slot(config, now)
            period = args.period or (scheduled[1] if scheduled else None)
            slot = (now.date().isoformat(), scheduled[0] if scheduled else "manual", period)
            waiting_retry = (
                slot == retry_slot
                and retry_not_before is not None
                and now < retry_not_before
            )
            if period and slot != last_slot and not waiting_retry:
                logging.getLogger(__name__).info(
                    "%s boletim INMET para %s municípios",
                    "Transmitindo" if args.send else "Simulando",
                    len(config["municipios"]),
                )
                counts = process_bulletin(
                    config,
                    args.database,
                    period,
                    now=now,
                    transport_sender=sender,
                    simulate=not args.send,
                )
                logging.getLogger(__name__).info("Resultado do ciclo: %s", counts)
                if _slot_completed(counts):
                    last_slot = slot
                    retry_slot = None
                    retry_not_before = None
                else:
                    # Transient preparation failure: keep the slot open and
                    # retry inside the recovery window instead of giving up
                    # until the next scheduled period. Municipalities already
                    # sent are deduplicated by the scheduler.
                    retry_slot = slot
                    retry_not_before = now + timedelta(seconds=RETRY_INTERVAL_SECONDS)
                    logging.getLogger(__name__).warning(
                        "Boletim incompleto; nova tentativa em %s segundos",
                        RETRY_INTERVAL_SECONDS,
                    )
            if not args.loop:
                return 0
            time.sleep(10)
    finally:
        if interface is not None:
            try:
                interface.close()
            except Exception:
                logging.getLogger(__name__).debug("Falha ao fechar TCPInterface", exc_info=True)


if __name__ == "__main__":
    raise SystemExit(main())
