import tempfile
import unittest
from pathlib import Path

import yaml

from mesh_alerts.config import ConfigError, load_config, municipality_map


class ConfigurationTests(unittest.TestCase):
    def test_repository_config_loads_with_six_current_municipalities(self):
        config = load_config("config.yaml")
        municipalities = municipality_map(config)
        self.assertEqual(len(municipalities), 6)
        self.assertEqual(municipalities["3524105"], "Ituverava")
        self.assertEqual(config["meshtastic"]["porta"], 4403)
        self.assertEqual(config["meshtastic"]["canal"], 2)
        self.assertEqual(config["inmet"]["canal"], 1)
        self.assertEqual(config["servico"]["intervalo_entre_mensagens_segundos"], 5)

    def test_missing_file_has_actionable_error(self):
        with self.assertRaisesRegex(ConfigError, "não encontrado"):
            load_config("definitely-not-a-real-config.yaml")

    def test_invalid_yaml_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("- item\n- item2\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "raiz"):
                load_config(path)

    def test_duplicate_municipality_code_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({
                "municipios": [
                    {"nome": "Cidade A", "codigo_ibge": "3503000"},
                    {"nome": "Cidade B", "codigo_ibge": "3503000"},
                ]
            }, allow_unicode=True), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "duplicado"):
                load_config(path)

    def test_invalid_interval_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({
                "servico": {"intervalo_segundos": 1}
            }), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, ">= 10"):
                load_config(path)

    def test_message_interval_below_five_seconds_is_rejected(self):
        for section in ("servico", "inmet"):
            for value in (0, 4):
                with self.subTest(section=section, value=value), \
                        tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "config.yaml"
                    path.write_text(yaml.safe_dump({
                        section: {"intervalo_entre_mensagens_segundos": value}
                    }), encoding="utf-8")
                    with self.assertRaisesRegex(
                        ConfigError, f"{section}.intervalo_entre_mensagens_segundos"
                    ):
                        load_config(path)

    def test_max_messages_per_cycle_defaults_to_five_and_must_be_positive(self):
        config = load_config("config.yaml")
        self.assertEqual(config["servico"]["max_mensagens_por_ciclo"], 5)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({
                "servico": {"max_mensagens_por_ciclo": 0}
            }), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "max_mensagens_por_ciclo"):
                load_config(path)

    def test_boundary_renewal_and_cache_age_defaults_and_validation(self):
        config = load_config("config.yaml")
        self.assertEqual(config["servico"]["renovacao_malha_ibge_dias"], 30)
        self.assertEqual(config["servico"]["idade_maxima_cache_malha_dias"], 90)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({
                "servico": {
                    "renovacao_malha_ibge_dias": 30,
                    "idade_maxima_cache_malha_dias": 10,
                }
            }), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "idade_maxima_cache_malha_dias"):
                load_config(path)

    def test_negative_cap_message_interval_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({
                "servico": {"intervalo_entre_mensagens_segundos": -1}
            }), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "servico.intervalo_entre_mensagens_segundos"):
                load_config(path)

    def test_meshtastic_channel_outside_supported_range_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                yaml.safe_dump({"meshtastic": {"canal": 8}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "meshtastic.canal"):
                load_config(path)

    def test_inmet_channel_outside_supported_range_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({"inmet": {"canal": 8}}), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "inmet.canal"):
                load_config(path)

    def test_invalid_inmet_timezone_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                yaml.safe_dump({"inmet": {"fuso_horario": "Mars/Phobos"}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "Fuso horário inválido"):
                load_config(path)

    def test_invalid_inmet_schedule_period_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                yaml.safe_dump({"inmet": {"horarios": {"06:00": "madrugada"}}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "Período inválido"):
                load_config(path)

    def test_invalid_inmet_timeout_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                yaml.safe_dump({"inmet": {"timeout_segundos": 0}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "inmet.timeout_segundos"):
                load_config(path)

    def test_unknown_section_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("misterio: true\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "desconhecidas"):
                load_config(path)

    def test_non_mapping_configuration_section_has_actionable_error(self):
        for section in ("regiao", "meshtastic", "servico", "fontes", "inmet"):
            with self.subTest(section=section), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(yaml.safe_dump({section: ["valor inválido"]}), encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, section):
                    load_config(path)


if __name__ == "__main__":
    unittest.main()
