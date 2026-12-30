#!/usr/bin/env python3
"""Valida alertas CAP contra os municípios definidos em config.yaml.

Internal names are English; operator-facing messages stay in Portuguese.
This module is the single implementation for downloading the CAP feed and
the IBGE municipal mesh (the former duplicate ``boundaries.py`` was removed
in the 2026-12-30 audit, finding M3).
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as XmlTree
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as ET
from shapely.geometry import Polygon, shape
from shapely.geometry.base import BaseGeometry
from shapely.validation import explain_validity

from .cap import (
    NS,
    active_alert_entries,
    info_is_current,
    intersecting_municipalities,
    polygon_from_cap,
)
from . import __version__
from .config import ConfigError, load_config, municipality_map
from .http_utils import open_http_url, validate_http_url

# The national IDAP feed can exceed 16 MiB even when gzip is requested.
# Keep the network body bounded and aligned with the decompression ceiling.
# A cached IBGE mesh older than this is not trusted as fallback: municipal
# boundaries change rarely, but a year-old mesh silently misclassifies
# alerts. The continuous service renews the mesh every 30 days by default.
MAX_BOUNDARY_CACHE_AGE_DAYS = 90
MAX_HTTP_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_LOCAL_FILE_BYTES = 16 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024

MunicipalityNames = dict[str, str]
MunicipalBoundaries = dict[str, BaseGeometry]


def _read_file_limited(path: str | Path, max_bytes: int | None = None) -> bytes:
    """Read a local input file with the current configured byte limit."""
    if max_bytes is None:
        max_bytes = MAX_LOCAL_FILE_BYTES
    with Path(path).open("rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Arquivo {path} excede o limite de {max_bytes} bytes")
    return data


def _decompress_gzip_limited(data: bytes) -> bytes:
    """Decompress gzip input without allowing unbounded expansion."""
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        result = stream.read(MAX_DECOMPRESSED_BYTES + 1)
    if len(result) > MAX_DECOMPRESSED_BYTES:
        raise ValueError(
            f"Conteúdo gzip excede o limite de {MAX_DECOMPRESSED_BYTES} bytes"
        )
    return result


def _default_municipalities() -> MunicipalityNames:
    """Load defaults only when a caller actually needs them."""
    return municipality_map(load_config())


def download_with_retries(
    request: urllib.request.Request,
    description: str,
    attempts: int = 3,
    timeout: float = 25,
) -> bytes:
    """Download an external resource with retries for transient failures."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with open_http_url(request, timeout=timeout) as response:
                data = response.read(MAX_HTTP_RESPONSE_BYTES + 1)
                if len(data) > MAX_HTTP_RESPONSE_BYTES:
                    raise ValueError(
                        f"Resposta de {description} excede o limite de "
                        f"{MAX_HTTP_RESPONSE_BYTES} bytes"
                    )
                return data
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt == attempts:
                break
            delay = 2 ** attempt
            print(
                f"Aviso: falha ao consultar {description} "
                f"(tentativa {attempt}/{attempts}): {exc}; nova tentativa em {delay}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError(
        f"não foi possível consultar {description} após {attempts} tentativas: {last_error}"
    ) from last_error


def municipal_boundaries_from_geojson(
    geojson: dict[str, Any],
    municipalities: MunicipalityNames | None = None,
) -> MunicipalBoundaries:
    """Extract and validate the configured municipal boundaries from GeoJSON."""
    municipalities = municipalities or _default_municipalities()
    if not isinstance(geojson, dict) or geojson.get("type") != "FeatureCollection":
        raise RuntimeError("Resposta do IBGE não é um GeoJSON FeatureCollection")
    features = geojson.get("features")
    if not isinstance(features, list):
        raise RuntimeError("GeoJSON do IBGE não contém uma lista de features")
    boundaries: MunicipalBoundaries = {}
    for feature in features:
        if not isinstance(feature, dict):
            continue
        properties = feature.get("properties") or {}
        if not isinstance(properties, dict):
            continue
        code = str(properties.get("codarea", properties.get("CD_MUN", properties.get("id", ""))))
        if code not in municipalities:
            continue
        geometry_data = feature.get("geometry")
        if not geometry_data:
            raise RuntimeError(f"Geometria ausente para {municipalities[code]}")
        try:
            geometry = shape(geometry_data)
        except Exception as exc:
            raise RuntimeError(f"Geometria inválida para {municipalities[code]}") from exc
        if geometry.is_empty or not geometry.is_valid:
            raise RuntimeError(f"Geometria vazia ou inválida para {municipalities[code]}")
        boundaries[code] = geometry
    if len(boundaries) != len(municipalities):
        missing = [name for code, name in municipalities.items() if code not in boundaries]
        raise RuntimeError(
            f"Malha municipal incompleta ({len(boundaries)}/{len(municipalities)}). "
            f"Municípios não identificados: {', '.join(missing)}"
        )
    return boundaries


def load_cap_feed(
    path: str | Path | None = None,
    feed_url: str | None = None,
    timeout: float = 25,
    attempts: int = 3,
) -> XmlTree.Element:
    """Load the CAP feed from a local file or the configured HTTPS source."""
    if path:
        data = _read_file_limited(path)
    else:
        selected_feed_url = feed_url or load_config()["fontes"]["feed_cap"]
        validate_http_url(selected_feed_url)
        request = urllib.request.Request(
            selected_feed_url,
            headers={
                "User-Agent": f"mesh-alerts/{__version__}",
                "Accept-Encoding": "gzip",
            },
        )
        data = download_with_retries(
            request, "feed CAP", attempts=attempts, timeout=timeout
        )
    if data[:2] == bytes((0x1F, 0x8B)):
        data = _decompress_gzip_limited(data)
    return ET.fromstring(data)


def load_municipal_boundaries(
    municipalities: MunicipalityNames,
    base_url: str,
    timeout: float = 12,
    attempts: int = 2,
    cache_path: str | Path | None = None,
) -> MunicipalBoundaries:
    """Download the IBGE municipal mesh, optionally refreshing the local cache."""
    base_url = base_url.rstrip("/")
    validate_http_url(base_url)
    features: list[Any] = []

    if base_url.endswith("/municipios"):
        state_codes = sorted({code[:2] for code in municipalities})
        state_base_url = base_url[: -len("/municipios")] + "/estados"
        for state_code in state_codes:
            url = (
                f"{state_base_url}/{state_code}"
                "?intrarregiao=municipio"
                "&formato=application/vnd.geo+json"
                "&qualidade=minima"
            )
            request = urllib.request.Request(
                url, headers={"User-Agent": f"mesh-alerts/{__version__}"}
            )
            data = download_with_retries(
                request,
                f"malhas municipais da UF {state_code}",
                attempts=attempts,
                timeout=timeout,
            )
            if data[:2] == bytes((0x1F, 0x8B)):
                data = _decompress_gzip_limited(data)
            geojson = json.loads(data.decode("utf-8"))
            if not isinstance(geojson, dict) or geojson.get("type") != "FeatureCollection":
                raise RuntimeError(
                    f"Resposta do IBGE não é GeoJSON FeatureCollection para a UF {state_code}"
                )
            state_features = geojson.get("features")
            if not isinstance(state_features, list):
                raise RuntimeError(
                    f"GeoJSON sem lista de features para a UF {state_code}"
                )
            features.extend(state_features)
    else:
        for code, name in municipalities.items():
            url = f"{base_url}/{code}?formato=application/vnd.geo+json&qualidade=minima"
            request = urllib.request.Request(
                url, headers={"User-Agent": f"mesh-alerts/{__version__}"}
            )
            data = download_with_retries(
                request,
                f"malha municipal de {name}",
                attempts=attempts,
                timeout=timeout,
            )
            if data[:2] == bytes((0x1F, 0x8B)):
                data = _decompress_gzip_limited(data)
            geojson = json.loads(data.decode("utf-8"))
            if not isinstance(geojson, dict):
                raise RuntimeError(f"Resposta GeoJSON inválida para {name}")
            if geojson.get("type") == "FeatureCollection":
                municipal_features = geojson.get("features")
                if not isinstance(municipal_features, list):
                    raise RuntimeError(f"GeoJSON sem lista de features para {name}")
                features.extend(municipal_features)
            elif geojson.get("type") == "Feature":
                features.append(geojson)
            else:
                raise RuntimeError(f"Resposta do IBGE não é GeoJSON para {name}")

    geojson = {"type": "FeatureCollection", "features": features}
    boundaries = municipal_boundaries_from_geojson(geojson, municipalities)

    if cache_path is not None:
        selected_features = []
        for feature in features:
            if not isinstance(feature, dict):
                continue
            properties = feature.get("properties") or {}
            if not isinstance(properties, dict):
                continue
            code = str(
                properties.get("codarea", properties.get("CD_MUN", properties.get("id", "")))
            )
            if code in municipalities:
                selected_features.append(feature)
        cache_geojson = {"type": "FeatureCollection", "features": selected_features}
        cache_file = Path(cache_path)
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            temporary_file = cache_file.with_suffix(cache_file.suffix + ".tmp")
            temporary_file.write_text(
                json.dumps(cache_geojson, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            temporary_file.replace(cache_file)
        except OSError as exc:
            print(
                f"Aviso: não foi possível atualizar o cache da malha municipal "
                f"{cache_file}: {exc}",
                file=sys.stderr,
            )

    return boundaries


def load_municipal_boundaries_from_file(
    path: str | Path, municipalities: MunicipalityNames
) -> MunicipalBoundaries:
    """Load and validate the municipal mesh from a local GeoJSON file."""
    try:
        geojson = json.loads(_read_file_limited(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(
            f"não foi possível ler a malha municipal local {path}: {exc}"
        ) from exc
    return municipal_boundaries_from_geojson(geojson, municipalities)


def load_municipal_boundaries_with_cache(
    municipalities: MunicipalityNames,
    base_url: str,
    cache_path: str | Path,
    timeout: float = 12,
    attempts: int = 2,
    max_cache_age_days: int = MAX_BOUNDARY_CACHE_AGE_DAYS,
) -> tuple[MunicipalBoundaries, bool, str | None]:
    """Load current IBGE boundaries, falling back to a validated local cache.

    The fallback cache is only used while younger than
    ``max_cache_age_days`` (default 90 days); older than that, failing loud
    beats classifying alerts against a stale mesh.
    """
    if max_cache_age_days < 1:
        raise ValueError("max_cache_age_days deve ser >= 1")
    try:
        boundaries = load_municipal_boundaries(
            municipalities,
            base_url,
            timeout=timeout,
            attempts=attempts,
            cache_path=cache_path,
        )
        return boundaries, False, None
    except Exception as live_error:
        cache_file = Path(cache_path)
        if not cache_file.is_file():
            raise
        cache_age_seconds = max(0.0, time.time() - cache_file.stat().st_mtime)
        max_cache_age_seconds = max_cache_age_days * 24 * 60 * 60
        if cache_age_seconds > max_cache_age_seconds:
            raise RuntimeError(
                f"IBGE indisponível ({live_error}) e cache municipal excede "
                f"a idade máxima de {max_cache_age_days} dias: {cache_file}"
            ) from live_error
        try:
            boundaries = load_municipal_boundaries_from_file(cache_file, municipalities)
        except Exception as cache_error:
            raise RuntimeError(
                f"IBGE indisponível ({live_error}) e cache municipal inválido "
                f"({cache_file}: {cache_error})"
            ) from live_error
        return boundaries, True, str(live_error)


def invalid_polygon_warnings(
    alert: XmlTree.Element, now: datetime | None = None
) -> list[str]:
    """Operator warnings (Portuguese) about malformed CAP polygons."""
    warnings: list[str] = []
    number = 0
    for info in alert.findall("c:info", NS):
        if now is not None and not info_is_current(info, now)[0]:
            continue
        for node in info.findall(".//c:polygon", NS):
            number += 1
            coordinates: list[tuple[float, float]] = []
            try:
                pairs = (node.text or "").split()
                if len(pairs) < 3:
                    raise ValueError("menos de três pares de coordenadas")
                for pair in pairs:
                    parts = pair.split(",")
                    if len(parts) != 2:
                        raise ValueError("par de coordenadas inválido")
                    latitude, longitude = (float(part) for part in parts)
                    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                        raise ValueError("coordenada fora dos limites WGS84")
                    coordinates.append((longitude, latitude))
                if coordinates[0] != coordinates[-1]:
                    coordinates.append(coordinates[0])
                    warnings.append(
                        f"polígono CAP #{number}: anel não fechado; "
                        "fechamento automático aplicado"
                    )
                original = Polygon(coordinates)
            except (ValueError, TypeError) as exc:
                warnings.append(
                    f"polígono CAP #{number} não interpretável ({exc}); geometria ignorada"
                )
                continue
            if not original.is_valid:
                repaired = polygon_from_cap(node.text or "")
                if repaired is None:
                    warnings.append(
                        f"polígono CAP #{number} inválido ({explain_validity(original)}); "
                        "reparo falhou e geometria foi ignorada"
                    )
                else:
                    warnings.append(
                        f"polígono CAP #{number} inválido ({explain_validity(original)}); "
                        "geometria reparada com make_valid"
                    )
            elif original.is_empty or original.area == 0:
                warnings.append(f"polígono CAP #{number} degenerado; geometria ignorada")
    return warnings


def geographic_metadata_warnings(
    alert: XmlTree.Element, municipalities: MunicipalityNames | None = None
) -> list[str]:
    """Operator warnings (Portuguese) about CAP geocodes outside the region."""
    municipalities = municipalities or municipality_map(load_config())
    monitored_state_codes = {code[:2] for code in municipalities}
    warnings: list[str] = []
    for area in alert.findall(".//c:area", NS):
        area_description = area.findtext(
            "c:areaDesc", default="", namespaces=NS
        ).strip()
        codes: list[str] = []
        for geocode in area.findall("c:geocode", NS):
            value_name = geocode.findtext("c:valueName", default="", namespaces=NS).strip()
            value = geocode.findtext("c:value", default="", namespaces=NS).strip()
            if value_name.upper() == "IBGE" and value.isdigit() and len(value) >= 2:
                codes.append(value)
        encoded_state_codes = {code[:2] for code in codes}
        if codes and encoded_state_codes.isdisjoint(monitored_state_codes):
            warnings.append(
                f"metadados administrativos: areaDesc={area_description or 'não informado'}; "
                f"códigos IBGE={', '.join(codes)} apontam para UFs fora do conjunto "
                f"monitorado ({', '.join(sorted(monitored_state_codes))}); isso não invalida "
                "a interseção geométrica com municípios vizinhos"
            )
    return warnings


def main(argv: list[str] | None = None) -> None:
    """CLI: cross-check CAP alerts against the configured municipalities."""
    parser = argparse.ArgumentParser(
        description="Cruza alertas CAP com os municípios configurados."
    )
    parser.add_argument("--config", default="config.yaml", help="arquivo YAML de configuração")
    parser.add_argument(
        "--feed",
        help="caminho para um XML CAP local; sem esta opção, consulta a fonte configurada",
    )
    parser.add_argument(
        "--boundaries",
        help="caminho para um GeoJSON municipal local; sem esta opção, consulta o IBGE",
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        raise SystemExit(f"Configuração inválida: {exc}") from exc
    municipalities = municipality_map(config)
    sources, service = config["fontes"], config["servico"]
    try:
        root = load_cap_feed(
            args.feed,
            sources["feed_cap"],
            timeout=service["timeout_http_segundos"],
            attempts=service["tentativas_feed"],
        )
    except (ET.ParseError, OSError, ValueError, RuntimeError) as exc:
        source = args.feed if args.feed else sources["feed_cap"]
        raise SystemExit(f"Não foi possível carregar o feed CAP ({source}): {exc}") from exc
    try:
        if args.boundaries:
            boundaries = load_municipal_boundaries_from_file(args.boundaries, municipalities)
        else:
            boundaries = load_municipal_boundaries(
                municipalities,
                sources["malhas_ibge"],
                timeout=service["timeout_http_segundos"],
                attempts=service["tentativas_malha_ibge"],
            )
    except Exception as exc:
        source = f"arquivo local {args.boundaries}" if args.boundaries else "IBGE"
        raise SystemExit(f"Falha ao carregar limites municipais ({source}): {exc}") from exc

    now = datetime.now(timezone.utc)
    entries = root.findall("a:entry", NS)
    alerts, expired_count = active_alert_entries(root, now)
    matches: dict[str, tuple[str, list[str]]] = {}
    metadata_warnings_by_alert: dict[str, list[str]] = {}
    geometry_diagnostics: list[tuple[str, str, str]] = []
    circles = alerts_with_problematic_geometry = total_problematic_geometries = 0
    for entry, alert in alerts:
        identifier = alert.findtext("c:identifier", default="sem-id", namespaces=NS)
        title = entry.findtext("a:title", default="Sem título", namespaces=NS)
        geometry_warnings = invalid_polygon_warnings(alert, now)
        if geometry_warnings:
            alerts_with_problematic_geometry += 1
            total_problematic_geometries += len(geometry_warnings)
            geometry_diagnostics.extend(
                (title, identifier, warning) for warning in geometry_warnings
            )
        cities, _, alert_circles = intersecting_municipalities(
            alert, boundaries, municipalities, now
        )
        circles += alert_circles
        if cities:
            matches[identifier] = (title, sorted(cities))
            metadata_warnings = geographic_metadata_warnings(alert, municipalities)
            if metadata_warnings:
                metadata_warnings_by_alert[identifier] = metadata_warnings

    print(f"Entradas no feed: {len(entries)}")
    print(f"Alertas vigentes examinados: {len(alerts)}")
    print(f"Alertas vigentes com interseção territorial: {len(matches)}")
    print(
        "Diagnóstico CAP: "
        f"{total_problematic_geometries} geometrias poligonais com problemas "
        f"em {alerts_with_problematic_geometry} alertas vigentes; "
        "até 20 detalhes são exibidos abaixo"
    )
    for title, identifier, warning in geometry_diagnostics[:20]:
        print(f"  GEOMETRIA: {title} [{identifier}]: {warning}")
    if len(geometry_diagnostics) > 20:
        print(
            f"  ... {len(geometry_diagnostics) - 20} diagnóstico(s) adicional(is) omitido(s)"
        )
    for identifier, (title, cities) in sorted(matches.items()):
        print(f"- {title} [{identifier}]: {', '.join(cities)}")
        for warning in metadata_warnings_by_alert.get(identifier, []):
            print(f"  NOTA DE METADADOS: {warning}")
    print(f"Blocos de informação expirados ignorados: {expired_count}")
    print(f"Áreas circulares CAP analisadas: {circles}")
    print(
        "Nota: círculos são aproximados por polígonos geodésicos; "
        "limites municipais vêm do IBGE."
    )


if __name__ == "__main__":
    main()
