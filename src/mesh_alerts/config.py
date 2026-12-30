"""Carregamento e validação da configuração pública do mesh-alerts.

Single loader/schema for both the CAP service and the INMET bulletin
paths (audit 2026-12-30, finding M4): same defaults, same validation,
same error messages pointing at the offending key. Unknown keys inside
a section are rejected instead of silently falling back to a default.
Operator-facing messages and YAML keys stay in Portuguese.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from urllib.parse import urlparse
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

DEFAULT_CONFIG_PATH = Path("config.yaml")
LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}
DEFAULTS: dict[str, Any] = {
    "regiao": {"nome": "Região de Ituverava", "estado": "São Paulo", "uf": "SP"},
    "municipios": [
        {"nome": "Aramina", "codigo_ibge": "3503000", "uf": "SP"},
        {"nome": "Buritizal", "codigo_ibge": "3508207", "uf": "SP"},
        {"nome": "Guará", "codigo_ibge": "3517703", "uf": "SP"},
        {"nome": "Igarapava", "codigo_ibge": "3520103", "uf": "SP"},
        {"nome": "Ituverava", "codigo_ibge": "3524105", "uf": "SP"},
        {"nome": "Miguelópolis", "codigo_ibge": "3529708", "uf": "SP"},
    ],
    "meshtastic": {"host": "meshtastic-node.local", "porta": 4403, "canal": 2, "destino": "^all"},
    "servico": {
        "intervalo_segundos": 60,
        "banco": "data/mesh-alerts.sqlite3",
        "diretorio_txt": "output",
        "nivel_log": "INFO",
        "timeout_http_segundos": 25,
        "tentativas_feed": 3,
        "tentativas_malha_ibge": 2,
        "limite_mensagem_caracteres": 220,
        "intervalo_entre_mensagens_segundos": 5,
        "max_mensagens_por_ciclo": 5,
        "renovacao_malha_ibge_dias": 30,
        "idade_maxima_cache_malha_dias": 90,
        "retencao_payload_dias": 90,
    },
    "fontes": {
        "feed_cap": "https://idapfile.mdr.gov.br/idap/api/rss/cap",
        "malhas_ibge": "https://servicodados.ibge.gov.br/api/v3/malhas/municipios",
    },
    "inmet": {
        "canal": 1,
        "previsao_url": "https://apiprevmet3.inmet.gov.br/previsao",
        "fuso_horario": "America/Sao_Paulo",
        "timeout_segundos": 30,
        "janela_recuperacao_minutos": 30,
        "horarios": {"06:00": "manha", "12:00": "tarde", "18:00": "noite"},
        "intervalo_entre_mensagens_segundos": 5,
        "intervalo_entre_municipios_segundos": 30,
    },
}


class ConfigError(ValueError):
    """Erro compreensível de configuração fornecida pelo operador."""


# Keys accepted inside each ``municipios`` item; anything else is a typo
# that must fail loudly instead of being ignored.
MUNICIPALITY_KEYS = {"nome", "codigo_ibge", "uf"}

# Ceilings for timeouts/retries: a typo must not hang a cycle for hours or
# hammer a public API. Values are generous multiples of the defaults.
MAX_TIMEOUT_SECONDS = 300
MAX_ATTEMPTS = 10


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    # Deep copy so validating one load never mutates the shared DEFAULTS.
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{label}' deve ser um texto não vazio.")
    return value.strip()


def _positive_int(value: Any, label: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"'{label}' deve ser um número inteiro >= {minimum}.")
    return value


def _bounded_int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ConfigError(
            f"'{label}' deve ser um número inteiro entre {minimum} e {maximum}."
        )
    return value


def _https_url(value: Any, label: str) -> str:
    url = _required_text(value, label)
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ConfigError(f"'{label}' deve ser uma URL HTTPS válida.")
    return url


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load YAML, merge safe defaults, and validate operator-facing values."""
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8") as stream:
            raw = yaml.safe_load(stream)
    except FileNotFoundError as exc:
        raise ConfigError(f"Arquivo de configuração não encontrado: {config_path}") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Não foi possível ler '{config_path}': {exc}") from exc

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("A raiz de config.yaml deve ser um objeto YAML.")
    unknown_sections = set(raw) - set(DEFAULTS)
    if unknown_sections:
        raise ConfigError("Seções desconhecidas em config.yaml: " + ", ".join(sorted(unknown_sections)))
    for section in ("regiao", "meshtastic", "servico", "fontes", "inmet"):
        if section in raw and not isinstance(raw[section], dict):
            raise ConfigError(f"'{section}' deve ser uma seção de configuração (objeto YAML).")
        if section in raw:
            unknown_keys = set(raw[section]) - set(DEFAULTS[section])
            if unknown_keys:
                raise ConfigError(
                    f"Chaves desconhecidas em '{section}' de config.yaml: "
                    + ", ".join(sorted(str(key) for key in unknown_keys))
                    + ". Confira a grafia; chave desconhecida não usa valor padrão."
                )

    config = _merge(DEFAULTS, raw)
    # ``inmet.horarios`` is a schedule map, not a section to merge key by
    # key: an operator schedule replaces the default one wholesale.
    if isinstance(raw.get("inmet"), dict) and "horarios" in raw["inmet"]:
        config["inmet"]["horarios"] = copy.deepcopy(raw["inmet"]["horarios"])
    region = config["regiao"]
    for key in ("nome", "estado", "uf"):
        region[key] = _required_text(region.get(key), f"regiao.{key}")
    if not re.fullmatch(r"[A-Za-z]{2}", region["uf"]):
        raise ConfigError("'regiao.uf' deve conter a sigla de duas letras, por exemplo SP.")
    region["uf"] = region["uf"].upper()

    municipalities = config["municipios"]
    if not isinstance(municipalities, list) or not municipalities:
        raise ConfigError("'municipios' deve conter ao menos um município.")
    names, codes = set(), set()
    for index, municipality in enumerate(municipalities, start=1):
        label = f"municipios[{index}]"
        if not isinstance(municipality, dict):
            raise ConfigError(f"'{label}' deve conter nome e codigo_ibge.")
        unknown_keys = set(municipality) - MUNICIPALITY_KEYS
        if unknown_keys:
            raise ConfigError(
                f"Chaves desconhecidas em '{label}' de config.yaml: "
                + ", ".join(sorted(str(key) for key in unknown_keys))
                + ". Confira a grafia; chave desconhecida não usa valor padrão."
            )
        name = _required_text(municipality.get("nome"), f"{label}.nome")
        code = municipality.get("codigo_ibge")
        if isinstance(code, int):
            code = str(code)
        if not isinstance(code, str) or not re.fullmatch(r"\d{7}", code):
            raise ConfigError(f"'{label}.codigo_ibge' deve ser um código IBGE de sete dígitos em texto.")
        normalized = name.casefold()
        if normalized in names:
            raise ConfigError(f"Município duplicado: {name}.")
        if code in codes:
            raise ConfigError(f"Código IBGE duplicado: {code}.")
        # ``uf`` is per municipality (multi-UF regions); when omitted it
        # inherits the region UF, so older CAP-only configs stay valid and
        # the INMET path sees the same value instead of demanding the key.
        municipality_uf = municipality.get("uf", region["uf"])
        if not isinstance(municipality_uf, str) or not re.fullmatch(
            r"[A-Za-z]{2}", municipality_uf.strip()
        ):
            raise ConfigError(
                f"'{label}.uf' deve conter a sigla de duas letras, por exemplo SP."
            )
        names.add(normalized)
        codes.add(code)
        municipality["nome"], municipality["codigo_ibge"] = name, code
        municipality["uf"] = municipality_uf.strip().upper()

    meshtastic = config["meshtastic"]
    meshtastic["host"] = _required_text(meshtastic.get("host"), "meshtastic.host")
    meshtastic["destino"] = _required_text(meshtastic.get("destino"), "meshtastic.destino")
    meshtastic["porta"] = _positive_int(meshtastic.get("porta"), "meshtastic.porta")
    if meshtastic["porta"] > 65535:
        raise ConfigError("'meshtastic.porta' deve estar entre 1 e 65535.")
    meshtastic["canal"] = _positive_int(meshtastic.get("canal"), "meshtastic.canal", 0)
    if meshtastic["canal"] > 7:
        raise ConfigError("'meshtastic.canal' deve estar entre 0 e 7.")

    service = config["servico"]
    service["intervalo_segundos"] = _positive_int(service.get("intervalo_segundos"), "servico.intervalo_segundos", 10)
    # Floor of 5s: flooding the LoRa mesh must not be one typo away.
    service["intervalo_entre_mensagens_segundos"] = _positive_int(
        service.get("intervalo_entre_mensagens_segundos"),
        "servico.intervalo_entre_mensagens_segundos",
        minimum=5,
    )
    service["max_mensagens_por_ciclo"] = _positive_int(
        service.get("max_mensagens_por_ciclo"),
        "servico.max_mensagens_por_ciclo",
    )
    service["timeout_http_segundos"] = _bounded_int(
        service.get("timeout_http_segundos"),
        "servico.timeout_http_segundos",
        1,
        MAX_TIMEOUT_SECONDS,
    )
    for key in ("tentativas_feed", "tentativas_malha_ibge"):
        service[key] = _bounded_int(
            service.get(key), f"servico.{key}", 1, MAX_ATTEMPTS
        )
    service["retencao_payload_dias"] = _bounded_int(
        service.get("retencao_payload_dias"),
        "servico.retencao_payload_dias",
        1,
        3650,
    )
    service["renovacao_malha_ibge_dias"] = _positive_int(
        service.get("renovacao_malha_ibge_dias"),
        "servico.renovacao_malha_ibge_dias",
    )
    service["idade_maxima_cache_malha_dias"] = _positive_int(
        service.get("idade_maxima_cache_malha_dias"),
        "servico.idade_maxima_cache_malha_dias",
    )
    if service["idade_maxima_cache_malha_dias"] < service["renovacao_malha_ibge_dias"]:
        raise ConfigError(
            "'servico.idade_maxima_cache_malha_dias' deve ser maior ou igual a "
            "'servico.renovacao_malha_ibge_dias'."
        )
    service["limite_mensagem_caracteres"] = _positive_int(
        service.get("limite_mensagem_caracteres"), "servico.limite_mensagem_caracteres", 50
    )
    # Historical key name; the budget is UTF-8 bytes per Meshtastic packet.
    if service["limite_mensagem_caracteres"] > 220:
        raise ConfigError("'servico.limite_mensagem_caracteres' deve ser no máximo 220 bytes.")
    if service.get("nivel_log") not in LOG_LEVELS:
        raise ConfigError("'servico.nivel_log' deve ser DEBUG, INFO, WARNING ou ERROR.")
    for key in ("banco", "diretorio_txt"):
        service[key] = _required_text(service.get(key), f"servico.{key}")

    sources = config["fontes"]
    for key in ("feed_cap", "malhas_ibge"):
        sources[key] = _https_url(sources.get(key), f"fontes.{key}")

    inmet = config["inmet"]
    if not isinstance(inmet, dict):
        raise ConfigError("'inmet' deve ser uma seção de configuração.")

    inmet["canal"] = _positive_int(inmet.get("canal"), "inmet.canal", 0)
    if inmet["canal"] > 7:
        raise ConfigError("'inmet.canal' deve estar entre 0 e 7.")

    inmet["previsao_url"] = _https_url(
        inmet.get("previsao_url"), "inmet.previsao_url"
    )

    timezone_name = _required_text(inmet.get("fuso_horario"), "inmet.fuso_horario")
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Fuso horário inválido em 'inmet.fuso_horario': {timezone_name}") from exc
    inmet["fuso_horario"] = timezone_name

    inmet["timeout_segundos"] = _bounded_int(
        inmet.get("timeout_segundos"),
        "inmet.timeout_segundos",
        1,
        MAX_TIMEOUT_SECONDS,
    )
    for key in (
        "janela_recuperacao_minutos",
        "intervalo_entre_municipios_segundos",
    ):
        inmet[key] = _positive_int(
            inmet.get(key), f"inmet.{key}", minimum=0
        )
    inmet["intervalo_entre_mensagens_segundos"] = _positive_int(
        inmet.get("intervalo_entre_mensagens_segundos"),
        "inmet.intervalo_entre_mensagens_segundos",
        minimum=5,
    )

    schedule = inmet.get("horarios")
    if not isinstance(schedule, dict) or not schedule:
        raise ConfigError("'inmet.horarios' deve conter ao menos um horário.")
    valid_periods = {"manha", "tarde", "noite"}
    for scheduled_time, period in schedule.items():
        if not isinstance(scheduled_time, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", scheduled_time
        ):
            raise ConfigError(
                f"Horário inválido em 'inmet.horarios': {scheduled_time!r}; use HH:MM."
            )
        if period not in valid_periods:
            raise ConfigError(
                f"Período inválido em 'inmet.horarios' para {scheduled_time}: {period!r}."
            )

    return config


def municipality_map(config: dict[str, Any]) -> dict[str, str]:
    """Return {IBGE code: municipality name} for geometry matching."""
    return {item["codigo_ibge"]: item["nome"] for item in config["municipios"]}


def municipality_ufs(config: dict[str, Any]) -> dict[str, str]:
    """Return {municipality name: UF} so labels use each city's own UF."""
    return {item["nome"]: item["uf"] for item in config["municipios"]}
