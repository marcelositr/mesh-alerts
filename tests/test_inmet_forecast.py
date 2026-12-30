import tempfile
import unittest
from unittest.mock import patch
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from mesh_alerts.inmet_config import load_configuration
from mesh_alerts.inmet import (
    ForecastUnavailableError,
    fetch_forecast,
    get_local_date,
    format_bulletin_message,
    select_forecast_period,
)


class InmetForecastTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 10, 22)
        self.municipality = {
            "codigo_ibge": "3524105",
            "nome": "Ituverava",
            "uf": "SP",
        }
        self.forecast = {
            "resumo": "Muitas nuvens com possibilidade de chuva isolada",
            "temp_max": 32,
            "temp_min": 20,
            "umidade_max": 85,
            "umidade_min": 50,
            "int_vento": "Fracos",
            "cod_icone": "36",
            "cod_temp_max_tende_icone": "86",
        }
        self.data = {
            "3524105": {
                "22/10/2026": {
                    "manha": self.forecast,
                    "tarde": self.forecast,
                    "noite": self.forecast,
                },
                "23/10/2026": {"manha": {"resumo": "PREVISÃO FUTURA"}},
            }
        }

    def test_fetch_forecast_rejects_oversized_http_response(self):
        config = {
            "inmet": {
                "previsao_url": "https://example.test/api",
                "timeout_segundos": 1,
            }
        }
        with patch("mesh_alerts.inmet.MAX_HTTP_RESPONSE_BYTES", 10):
            with patch("mesh_alerts.inmet.open_http_url") as open_url:
                response = open_url.return_value.__enter__.return_value
                response.read.return_value = b"x" * 11
                with self.assertRaisesRegex(ValueError, "excede o limite"):
                    fetch_forecast("3524105", config)
                response.read.assert_called_once_with(11)

    def test_selects_requested_period_from_today_only(self):
        selected = select_forecast_period(
            self.data, "3524105", "manha", self.today
        )
        self.assertIs(selected, self.forecast)

    def test_missing_today_raises_instead_of_using_future_forecast(self):
        with self.assertRaisesRegex(ForecastUnavailableError, "hoje"):
            select_forecast_period(
                self.data, "3524105", "manha", date(2026, 10, 24)
            )

    def test_missing_period_does_not_use_another_period_or_future(self):
        with self.assertRaises(ForecastUnavailableError):
            select_forecast_period(
                self.data, "3524105", "tarde", date(2026, 10, 23)
            )

    def test_compact_message_is_one_line_and_uses_max_then_min(self):
        message = format_bulletin_message(self.municipality, "manha", self.forecast)
        self.assertEqual(
            message,
            "ITUVERAVA/SP • MANHÃ | Muitas nuvens com possibilidade de chuva isolada | 32/20°C | U85/50% | Vento fraco",
        )
        self.assertEqual(len(message.splitlines()), 1)
        self.assertNotIn("cod_icone", message)
        self.assertNotIn("tendência", message.lower())

    def test_long_accented_summary_respects_byte_budget(self):
        forecast = dict(self.forecast)
        forecast["resumo"] = (
            "Atenção para pancadas de chuva forte com raios e rajadas de vento "
            "em toda a região durante a manhã e o início da tarde, com risco "
            "de alagamentos em áreas baixas e transbordamento de córregos. "
        ) * 3
        message = format_bulletin_message(self.municipality, "manha", forecast)
        self.assertLessEqual(len(message.encode("utf-8")), 220)
        self.assertTrue(message.startswith("ITUVERAVA/SP • MANHÃ | Atenção"))

    def test_optional_fields_are_omitted_not_rendered_as_none(self):
        message = format_bulletin_message(
            self.municipality,
            "noite",
            {"resumo": "Céu claro", "int_vento": ""},
        )
        self.assertEqual(message, "ITUVERAVA/SP • NOITE | Céu claro")

    def test_local_date_uses_configured_brazil_timezone(self):
        config = load_configuration()
        utc_time = datetime(2026, 10, 23, 1, 30, tzinfo=timezone.utc)
        self.assertEqual(get_local_date(config, utc_time), date(2026, 10, 22))

    def test_config_has_six_unique_municipalities_and_expected_schedule(self):
        config = load_configuration()
        self.assertEqual(len(config["municipios"]), 6)
        self.assertEqual(
            config["inmet"]["horarios"],
            {"06:00": "manha", "12:00": "tarde", "18:00": "noite"},
        )
        self.assertEqual(config["inmet"]["canal"], 1)
        self.assertEqual(config["inmet"]["intervalo_entre_mensagens_segundos"], 5)
        self.assertEqual(config["inmet"]["intervalo_entre_municipios_segundos"], 30)

    def test_config_rejects_message_interval_below_five_seconds(self):
        config = load_configuration()
        config["inmet"]["intervalo_entre_mensagens_segundos"] = 0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.yaml"
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "intervalo_entre_mensagens_segundos"
            ):
                load_configuration(path)

    def test_config_rejects_invalid_channel_index(self):
        config = load_configuration()
        config["inmet"]["canal"] = 8
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.yaml"
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "inmet.canal"):
                load_configuration(path)

    def test_config_rejects_invalid_schedule(self):
        config = load_configuration()
        config["inmet"]["horarios"]["13:00"] = "proxima-semana"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.yaml"
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Período INMET inválido"):
                load_configuration(path)


    def test_config_rejects_out_of_range_schedule_times(self):
        for invalid_time in ("24:00", "12:60", "29:85", "6:00"):
            config = load_configuration()
            config["inmet"]["horarios"][invalid_time] = "manha"
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "invalid.yaml"
                path.write_text(
                    yaml.safe_dump(config, allow_unicode=True),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Horário inválido"):
                    load_configuration(path)


if __name__ == "__main__":
    unittest.main()
