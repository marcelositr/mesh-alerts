import tempfile
import unittest
from pathlib import Path

import yaml

from mesh_alerts.config import (
    ConfigError, load_config, municipality_map, municipality_ufs,
)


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

    def _load_yaml(self, payload):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.yaml"
        path.write_text(
            yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
        )
        return load_config(path)

    def test_unknown_key_inside_section_is_rejected_with_key_name(self):
        # A typo must fail loudly instead of silently using the default.
        for section, key in (
            ("servico", "timeout_http_segundo"),
            ("inmet", "canais"),
            ("fontes", "feed_caps"),
            ("regiao", "ufs"),
            ("meshtastic", "portas"),
        ):
            with self.subTest(section=section, key=key):
                with self.assertRaisesRegex(
                    ConfigError, f"Chaves desconhecidas em '{section}'.*{key}"
                ):
                    self._load_yaml({section: {key: 1}})

    def test_unknown_key_inside_municipality_is_rejected(self):
        with self.assertRaisesRegex(
            ConfigError, r"Chaves desconhecidas em 'municipios\[1\]'.*codigo"
        ):
            self._load_yaml({"municipios": [
                {"nome": "Cidade A", "codigo_ibge": "3503000", "codigo": "x"},
            ]})

    def test_timeout_and_attempt_ceilings_are_validated(self):
        for payload, key in (
            ({"servico": {"timeout_http_segundos": 301}},
             "servico.timeout_http_segundos"),
            ({"servico": {"tentativas_feed": 11}}, "servico.tentativas_feed"),
            ({"servico": {"tentativas_malha_ibge": 11}},
             "servico.tentativas_malha_ibge"),
            ({"inmet": {"timeout_segundos": 301}}, "inmet.timeout_segundos"),
        ):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ConfigError, key):
                    self._load_yaml(payload)
        # Boundary values stay valid.
        config = self._load_yaml({
            "servico": {"timeout_http_segundos": 300, "tentativas_feed": 10},
            "inmet": {"timeout_segundos": 300},
        })
        self.assertEqual(config["servico"]["timeout_http_segundos"], 300)

    def test_municipality_uf_defaults_to_region_and_multi_uf_is_kept(self):
        config = self._load_yaml({
            "regiao": {"uf": "SP"},
            "municipios": [
                {"nome": "Ituverava", "codigo_ibge": "3524105"},
                {"nome": "Uberaba", "codigo_ibge": "3170107", "uf": "mg"},
            ],
        })
        self.assertEqual(
            municipality_ufs(config), {"Ituverava": "SP", "Uberaba": "MG"}
        )
        with self.assertRaisesRegex(ConfigError, r"municipios\[1\]\.uf"):
            self._load_yaml({"municipios": [
                {"nome": "Cidade A", "codigo_ibge": "3503000", "uf": "SPO"},
            ]})

    def test_same_loader_feeds_cap_and_inmet_with_same_defaults(self):
        # Minimal config: the INMET path used to demand uf/horarios/
        # intervalos present; the unified loader supplies the same
        # defaults the CAP path sees.
        config = self._load_yaml({})
        self.assertEqual(config["inmet"]["canal"], 1)
        self.assertEqual(
            config["inmet"]["horarios"],
            {"06:00": "manha", "12:00": "tarde", "18:00": "noite"},
        )
        self.assertTrue(
            all(item["uf"] == "SP" for item in config["municipios"])
        )
        from mesh_alerts import inmet, inmet_cli

        self.assertIs(inmet.load_config, load_config)
        self.assertIs(inmet_cli.load_config, load_config)

    def test_inmet_schedule_replaces_default_instead_of_merging(self):
        config = self._load_yaml({"inmet": {"horarios": {"07:30": "manha"}}})
        self.assertEqual(config["inmet"]["horarios"], {"07:30": "manha"})

    def test_non_https_or_hostless_source_urls_are_rejected_by_key(self):
        for payload, key in (
            ({"fontes": {"feed_cap": "http://example.test/cap"}},
             "fontes.feed_cap"),
            ({"fontes": {"malhas_ibge": "https://"}},
             "fontes.malhas_ibge"),
            ({"inmet": {"previsao_url": "http://example.test/previsao"}},
             "inmet.previsao_url"),
        ):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ConfigError, key):
                    self._load_yaml(payload)

    def test_payload_retention_defaults_to_ninety_days(self):
        config = load_config("config.yaml")
        self.assertEqual(config["servico"]["retencao_payload_dias"], 90)
        with self.assertRaisesRegex(ConfigError, "retencao_payload_dias"):
            self._load_yaml({"servico": {"retencao_payload_dias": 0}})

    def test_repeated_loads_do_not_mutate_shared_defaults(self):
        first = self._load_yaml({"municipios": [
            {"nome": "Uberaba", "codigo_ibge": "3170107", "uf": "MG"},
        ]})
        self.assertEqual(first["municipios"][0]["uf"], "MG")
        second = self._load_yaml({})
        self.assertEqual(len(second["municipios"]), 6)
        self.assertTrue(
            all(item["uf"] == "SP" for item in second["municipios"])
        )


if __name__ == "__main__":
    unittest.main()
