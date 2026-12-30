import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from mesh_alerts.inmet import ForecastUnavailableError
from mesh_alerts.inmet_scheduler import (
    process_bulletin,
    get_due_schedule_slot,
    get_due_period,
    list_bulletin_status,
)


class InmetSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "state" / "test.sqlite3"
        self.config = {
            "inmet": {
                "fuso_horario": "America/Sao_Paulo",
                "horarios": {
                    "06:00": "manha",
                    "12:00": "tarde",
                    "18:00": "noite",
                },
                "intervalo_entre_mensagens_segundos": 3,
                "intervalo_entre_municipios_segundos": 30,
                "janela_recuperacao_minutos": 30,
            },
            "municipios": [
                {"nome": "Cidade A", "codigo_ibge": "3503000", "uf": "SP"},
                {"nome": "Cidade B", "codigo_ibge": "3508207", "uf": "SP"},
            ],
        }
        self.now = datetime(2026, 10, 22, 6, 0, tzinfo=ZoneInfo("America/Sao_Paulo"))

    def tearDown(self):
        self.temp.cleanup()

    def builder(self, municipality, period, now):
        return f'{municipality["nome"]} {period} {now:%Y-%m-%d}'

    def test_schedule_recovers_only_inside_configured_window(self):
        self.assertEqual(get_due_period(self.config, self.now), "manha")
        self.assertEqual(
            get_due_schedule_slot(self.config, self.now.replace(minute=1)),
            ("06:00", "manha"),
        )
        self.assertIsNone(get_due_period(self.config, self.now.replace(minute=31)))

    def test_simulation_never_calls_transport_or_persists_delivery(self):
        calls = []
        result = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=calls.append,
            simulate=True,
            message_builder=self.builder,
            sleep=lambda _: self.fail("simulation must not sleep"),
        )
        self.assertEqual(result["prepared"], 2)
        self.assertEqual(calls, [])
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute("SELECT COUNT(*) FROM inmet_bulletins").fetchone()[0]
        self.assertEqual(rows, 0)

    def test_successful_bulletin_is_persisted_and_duplicate_run_sends_nothing(self):
        calls, delays = [], []
        first = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=calls.append,
            simulate=False,
            message_builder=self.builder,
            sleep=delays.append,
        )
        second = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=calls.append,
            simulate=False,
            message_builder=self.builder,
            sleep=delays.append,
        )
        self.assertEqual(first["sent"], 2)
        self.assertEqual(second["duplicate"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(delays, [3, 27, 3])

    def test_restart_waits_remaining_interval_after_previous_city_delivery(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        previous_delivery = (self.now - timedelta(seconds=5)).isoformat()
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "CREATE TABLE inmet_bulletins ("
                "local_date TEXT, period TEXT, municipality_code TEXT, status TEXT, "
                "updated_at TEXT, detail TEXT, "
                "PRIMARY KEY(local_date, period, municipality_code))"
            )
            connection.execute(
                "INSERT INTO inmet_bulletins VALUES (?, ?, ?, ?, ?, NULL)",
                ("2026-10-22", "manha", "3503000", "sent", previous_delivery),
            )
        delays = []
        result = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=lambda _: None,
            simulate=False,
            message_builder=self.builder,
            sleep=delays.append,
        )
        self.assertEqual(result["duplicate"], 1)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(delays, [25, 3])

    def test_restart_paces_each_new_city_after_the_previous_delivery(self):
        self.config["municipios"].append(
            {"nome": "Cidade C", "codigo_ibge": "3517703", "uf": "SP"}
        )
        self.database.parent.mkdir(parents=True, exist_ok=True)
        previous_delivery = (self.now - timedelta(seconds=5)).isoformat()
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "CREATE TABLE inmet_bulletins ("
                "local_date TEXT, period TEXT, municipality_code TEXT, status TEXT, "
                "updated_at TEXT, detail TEXT, "
                "PRIMARY KEY(local_date, period, municipality_code))"
            )
            connection.execute(
                "INSERT INTO inmet_bulletins VALUES (?, ?, ?, ?, ?, NULL)",
                ("2026-10-22", "manha", "3503000", "sent", previous_delivery),
            )
        delays = []
        result = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=lambda _: None,
            simulate=False,
            message_builder=self.builder,
            sleep=delays.append,
        )
        self.assertEqual(result["duplicate"], 1)
        self.assertEqual(result["sent"], 2)
        self.assertEqual(delays, [25, 3, 27, 3])

    def test_unavailable_forecast_does_not_skip_city_pacing(self):
        delays = []

        def builder(municipality, period, now):
            if municipality["codigo_ibge"] == "3503000":
                raise ForecastUnavailableError("forecast not published")
            return self.builder(municipality, period, now)

        result = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=lambda _: None,
            simulate=False,
            message_builder=builder,
            sleep=delays.append,
        )
        self.assertEqual(result["unavailable"], 1)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(delays, [30, 3])

    def test_failed_transport_is_not_retried_automatically(self):
        calls = []

        def broken(message):
            calls.append(message)
            raise OSError("transport unavailable")

        first = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=broken,
            simulate=False,
            message_builder=self.builder,
            sleep=lambda _: None,
        )
        second = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=calls.append,
            simulate=False,
            message_builder=self.builder,
            sleep=lambda _: None,
        )
        self.assertEqual(first["failed"], 2)
        self.assertEqual(second["duplicate"], 2)
        self.assertEqual(len(calls), 2)

    def test_status_listing_exposes_failed_delivery_for_manual_reconciliation(self):
        def broken(_message):
            raise OSError("transport unavailable")

        process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=broken,
            simulate=False,
            message_builder=self.builder,
            sleep=lambda _: None,
        )
        rows = list_bulletin_status(self.database, local_date="2026-10-22")
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["status"] for row in rows}, {"failed"})
        self.assertTrue(all(row["detail"] == "transport unavailable" for row in rows))
        self.assertEqual(list_bulletin_status(self.database, local_date="2026-10-21"), [])

    def test_unavailable_forecast_is_retryable_and_retry_sends_exactly_once(self):
        calls = []
        api_down = True

        def flaky_builder(municipality, period, now):
            if api_down:
                raise ForecastUnavailableError("forecast not published yet")
            return self.builder(municipality, period, now)

        first = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=calls.append,
            simulate=False,
            message_builder=flaky_builder,
            sleep=lambda _: None,
        )
        self.assertEqual(first["unavailable"], 2)
        self.assertEqual(first["retryable"], 2)
        self.assertEqual(first["sent"], 0)
        self.assertEqual(calls, [])

        # Retry inside the recovery window: the bulletin goes out once.
        api_down = False
        second = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now + timedelta(minutes=5),
            transport_sender=calls.append,
            simulate=False,
            message_builder=flaky_builder,
            sleep=lambda _: None,
        )
        self.assertEqual(second["sent"], 2)
        self.assertEqual(second["retryable"], 0)
        self.assertEqual(len(calls), 2)

        third = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now + timedelta(minutes=10),
            transport_sender=calls.append,
            simulate=False,
            message_builder=flaky_builder,
            sleep=lambda _: None,
        )
        self.assertEqual(third["duplicate"], 2)
        self.assertEqual(len(calls), 2)

    def test_preparation_error_is_retryable_but_transport_failure_is_not(self):
        def broken_builder(municipality, period, now):
            raise OSError("network unreachable")

        result = process_bulletin(
            self.config,
            self.database,
            "manha",
            now=self.now,
            transport_sender=lambda _: None,
            simulate=False,
            message_builder=broken_builder,
            sleep=lambda _: None,
        )
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["retryable"], 2)


if __name__ == "__main__":
    unittest.main()
