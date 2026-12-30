"""Run the INMET bulletin scheduler; radio transmission requires explicit --send."""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .inmet_config import load_configuration
from .inmet_scheduler import process_bulletin, get_due_schedule_slot, list_bulletin_status

# Spacing between retries of a slot whose forecast preparation failed
# transiently. Well inside the default 30-minute recovery window, without
# hammering the INMET API on every loop iteration.
RETRY_INTERVAL_SECONDS = 300


def _slot_completed(counts: dict) -> bool:
    """A slot is done only when nothing failed transiently during preparation."""
    return not counts.get("retryable")


def _transport_tcp(host: str, port: int, channel: int, destination: str):
    """Create a lazy TCP sender; this path is reachable only with --send."""
    try:
        from meshtastic.tcp_interface import TCPInterface
    except ImportError as exc:
        raise SystemExit(
            "Para transmitir via TCP, instale o pacote meshtastic no ambiente virtual."
        ) from exc

    interface = TCPInterface(hostname=host, portNumber=port)

    def send(message: str) -> None:
        interface.sendText(
            message, destinationId=destination, wantAck=False, channelIndex=channel
        )

    return interface, send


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
    if args.status:
        if args.send or args.period or args.loop:
            parser.error("--status não pode ser combinado com --send, --period ou --loop")
        print(json.dumps(
            list_bulletin_status(args.database),
            ensure_ascii=False,
            indent=2,
        ))
        return 0

    config = load_configuration(args.config)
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
