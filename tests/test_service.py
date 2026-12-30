import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from mesh_alerts.service import (
    BoundaryManager, _make_messages, _safe_filename, boundary_cache_status,
    dispatch_pending, main, outbox_status, process_feed,
)
from mesh_alerts.state import AlertStateStore


NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2">
  <entry>
    <title>Alerta regional de teste</title>
    <cap:alert>
      <cap:identifier>service-alert-001</cap:identifier>
      <cap:sender>civil.defesa@example.gov.br</cap:sender>
      <cap:sent>2026-10-22T11:00:00Z</cap:sent>
      <cap:status>Actual</cap:status>
      <cap:msgType>Alert</cap:msgType>
      <cap:scope>Public</cap:scope>
      <cap:info>
        <cap:headline>Defesa Civil: Chuva forte</cap:headline>
        <cap:event>CHUVA FORTE</cap:event>
        <cap:severity>Severe</cap:severity>
        <cap:urgency>Expected</cap:urgency>
        <cap:certainty>Likely</cap:certainty>
        <cap:senderName>Defesa Civil Estadual</cap:senderName>
        <cap:description>Possibilidade de alagamentos.</cap:description>
        <cap:instruction>Evite áreas alagadas.</cap:instruction>
        <cap:effective>2026-10-22T10:00:00Z</cap:effective>
        <cap:expires>2026-10-22T15:00:00Z</cap:expires>
      </cap:info>
    </cap:alert>
  </entry>
</feed>
"""


def _alert_entry(identifier, sent, headline="Chuva forte", extra_alert="", infos=None, scope="Public"):
    if infos is None:
        infos = f"""
      <cap:info>
        <cap:headline>{headline}</cap:headline>
        <cap:event>CHUVA FORTE</cap:event>
        <cap:severity>Severe</cap:severity>
        <cap:urgency>Expected</cap:urgency>
        <cap:certainty>Likely</cap:certainty>
        <cap:description>Possibilidade de alagamentos.</cap:description>
        <cap:instruction>Evite áreas alagadas.</cap:instruction>
        <cap:effective>2026-10-22T10:00:00Z</cap:effective>
        <cap:expires>2026-10-22T15:00:00Z</cap:expires>
      </cap:info>"""
    return f"""
  <entry>
    <title>{headline}</title>
    <cap:alert>
      <cap:identifier>{identifier}</cap:identifier>
      <cap:sender>civil.defesa@example.gov.br</cap:sender>
      <cap:sent>{sent}</cap:sent>
      <cap:status>Actual</cap:status>
      <cap:msgType>Alert</cap:msgType>
      {f"<cap:scope>{scope}</cap:scope>" if scope else ""}{extra_alert}{infos}
    </cap:alert>
  </entry>"""


def _feed(*entries):
    return ET.fromstring(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2">'
        + "".join(entries)
        + "</feed>"
    )


class MeshAlertsServiceTests(unittest.TestCase):
    def test_dispatch_paces_each_packet_and_keeps_interface_open_for_final_packet(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            result = store.process_cap_alert(
                sender="civil.defesa@example.gov.br",
                identifier="dispatch-test",
                sent="2026-10-22T11:00:00Z",
                msg_type="Alert",
                payload={"headline": "Teste"},
                matches_region=True,
                message_text=["primeira", "segunda"],
                now=NOW,
            )
            self.assertEqual(result, "queued")

            class FakeInterface:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.messages = []
                    self.closed = False

                def sendText(self, message, **kwargs):
                    self.messages.append((message, kwargs))

                def close(self):
                    self.closed = True

            instances = []
            def factory(**kwargs):
                instance = FakeInterface(**kwargs)
                instances.append(instance)
                return instance

            delays = []
            sent = dispatch_pending(
                store, "radio.local", 4403, 2,
                interval_seconds=5,
                sleep=delays.append,
                interface_factory=factory,
            )

            self.assertEqual(sent, 2)
            self.assertEqual([item[0] for item in instances[0].messages], ["primeira", "segunda"])
            self.assertTrue(instances[0].closed)
            self.assertEqual(delays, [5, 5])
            self.assertEqual(len(store.list_outbox(status="sent")), 2)

    def _queue_alert(self, store, identifier, messages, severity="Severe",
                     urgency="Expected"):
        result = store.process_cap_alert(
            sender="civil.defesa@example.gov.br",
            identifier=identifier,
            sent="2026-10-22T11:00:00Z",
            msg_type="Alert",
            payload={"headline": identifier, "severity": severity,
                     "urgency": urgency},
            matches_region=True,
            message_text=messages,
            now=NOW,
        )
        self.assertEqual(result, "queued")

    @staticmethod
    def _fake_interface_factory(sent_messages):
        class FakeInterface:
            def sendText(self, message, **kwargs):
                sent_messages.append((message, kwargs))

            def close(self):
                pass

        return lambda **kwargs: FakeInterface()

    def test_dispatch_caps_messages_per_cycle_default_five(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            self._queue_alert(store, "cap-1", [f"msg-{i}" for i in range(7)])
            sent_messages = []
            factory = self._fake_interface_factory(sent_messages)
            first = dispatch_pending(
                store, "radio.local", 4403, 2,
                sleep=lambda _: None, interface_factory=factory,
            )
            self.assertEqual(first, 5)
            self.assertEqual(len(store.list_outbox(status="pending")), 2)
            second = dispatch_pending(
                store, "radio.local", 4403, 2, max_messages_per_cycle=2,
                sleep=lambda _: None, interface_factory=factory,
            )
            self.assertEqual(second, 2)
            self.assertEqual(store.list_outbox(status="pending"), [])
            # wantAck stays off: sent means accepted by the local node.
            self.assertTrue(all(
                kwargs["wantAck"] is False for _, kwargs in sent_messages
            ))

    def test_dispatch_sends_severe_before_older_minor(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            self._queue_alert(store, "minor-1", ["minor"], severity="Minor",
                              urgency="Immediate")
            self._queue_alert(store, "extreme-1", ["extreme"],
                              severity="Extreme", urgency="Future")
            sent_messages = []
            dispatch_pending(
                store, "radio.local", 4403, 2,
                sleep=lambda _: None,
                interface_factory=self._fake_interface_factory(sent_messages),
            )
            self.assertEqual(
                [message for message, _ in sent_messages], ["extreme", "minor"]
            )

    def test_dispatch_rejects_interval_below_five_seconds(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            self._queue_alert(store, "floor-1", ["msg"])
            with self.assertRaisesRegex(ValueError, "pelo menos 5"):
                dispatch_pending(
                    store, "radio.local", 4403, 2, interval_seconds=0,
                    sleep=lambda _: None,
                    interface_factory=self._fake_interface_factory([]),
                )

    def test_outbox_status_lists_pending_and_uncertain_with_age(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            self._queue_alert(store, "status-1", ["primeira", "segunda"])
            claimed = store.claim_next()
            store.mark_uncertain(claimed["id"], "queda de conexão")
            status = outbox_status(store, now=NOW + timedelta(hours=1))
            self.assertEqual(status["counts"], {"pending": 1, "uncertain": 1})
            by_status = {item["status"]: item for item in status["items"]}
            self.assertEqual(by_status["uncertain"]["age_seconds"], 3600)
            self.assertEqual(by_status["pending"]["age_seconds"], 3600)
            self.assertEqual(
                by_status["uncertain"]["last_error"], "queda de conexão"
            )
            # Uncertain items come first for the operator.
            self.assertEqual(status["items"][0]["status"], "uncertain")

    def test_status_cli_prints_queue_without_transmitting(self):
        import contextlib
        import io
        import json

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            store = AlertStateStore(database)
            self._queue_alert(store, "cli-status-1", ["msg"])
            config_path = Path(directory) / "config.yaml"
            config_path.write_text("{}\n", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = main([
                    "--config", str(config_path),
                    "--database", str(database),
                    "--status",
                ])
            self.assertEqual(result, 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["counts"]["pending"], 1)
            self.assertEqual(payload["items"][0]["identifier"], "cli-status-1")
            self.assertIsNotNone(payload["items"][0]["age_seconds"])
            self.assertEqual(payload["boundaries_cache"]["max_age_days"], 90)
            self.assertFalse(payload["boundaries_cache"]["exists"])

    def test_filename_does_not_expose_untrusted_cap_identifier(self):
        name = _safe_filename("../../unexpected/path", "id/with/slashes")
        self.assertTrue(name.endswith(".txt"))
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)

    def test_cancel_updates_state_without_broadcasting_cancel_message(self):
        cancel_feed = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2">
  <entry>
    <title>Cancelamento do alerta regional de teste</title>
    <cap:alert>
      <cap:identifier>service-cancel-001</cap:identifier>
      <cap:sender>civil.defesa@example.gov.br</cap:sender>
      <cap:sent>2026-10-22T12:00:00Z</cap:sent>
      <cap:status>Actual</cap:status>
      <cap:msgType>Cancel</cap:msgType>
      <cap:scope>Public</cap:scope>
      <cap:references>civil.defesa@example.gov.br,service-alert-001,2026-10-22T11:00:00Z</cap:references>
    </cap:alert>
  </entry>
</feed>
"""
        with tempfile.TemporaryDirectory() as directory:
            alert_root = ET.fromstring(FEED)
            cancel_root = ET.fromstring(cancel_feed)
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            output_dir = Path(directory) / "output"
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ):
                alert_counts = process_feed(
                    alert_root, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"}
                )
                cancel_counts = process_feed(
                    cancel_root, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"}
                )

            self.assertEqual(alert_counts["queued"], 1)
            self.assertEqual(cancel_counts["cancelled"], 1)
            previous = store.get_alert("civil.defesa@example.gov.br", "service-alert-001")
            cancellation = store.get_alert("civil.defesa@example.gov.br", "service-cancel-001")
            self.assertEqual(previous["lifecycle_state"], "cancelled")
            self.assertEqual(cancellation["lifecycle_state"], "cancelled")
            outbox = store.list_outbox()
            self.assertEqual(len(outbox), 4)
            self.assertTrue(all(item["action"] == "alert" for item in outbox))
            self.assertTrue(all(item["status"] == "failed" for item in outbox))
            self.assertEqual(len(list(output_dir.glob("*.txt"))), 4)
            self.assertFalse(any("CANCELADO" in path.read_text(encoding="utf-8") for path in output_dir.glob("*.txt")))

    def test_conflicting_alert_does_not_overwrite_existing_text_files(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            output_dir = Path(directory) / "output"
            original = ET.fromstring(FEED)
            changed_feed = FEED.replace("Chuva forte", "Conteúdo divergente")
            changed = ET.fromstring(changed_feed)
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ):
                first = process_feed(
                    original, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"}
                )
                before = {
                    path.name: path.read_text(encoding="utf-8")
                    for path in output_dir.glob("*.txt")
                }
                second = process_feed(
                    changed, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"}
                )

            after = {
                path.name: path.read_text(encoding="utf-8")
                for path in output_dir.glob("*.txt")
            }
            self.assertEqual(first["queued"], 1)
            self.assertEqual(second["conflict"], 1)
            self.assertEqual(after, before)
            self.assertEqual(len(store.list_outbox()), 4)

    def test_reprocessing_feed_does_not_enqueue_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = ET.fromstring(FEED)
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            output_dir = Path(directory) / "output"
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ):
                first = process_feed(root, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"})
                second = process_feed(root, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"})

            self.assertEqual(first["queued"], 1)
            self.assertEqual(second["duplicate"], 1)
            queued = store.list_outbox()
            self.assertEqual(len(queued), 4)
            self.assertEqual(
                [item["message_text"] for item in queued],
                [
                    "MESH ALERTS | ITUVERAVA/SP",
                    "Chuva forte",
                    "Severe / Expected / Likely",
                    "Orientação: Evite áreas alagadas.",
                ],
            )
            txt_files = sorted(output_dir.glob("*.txt"))
            self.assertEqual(len(txt_files), 4)
            self.assertEqual(
                [path.read_text(encoding="utf-8").strip() for path in txt_files],
                [item["message_text"] for item in queued],
            )
            self.assertNotIn("Defesa Civil:", "\n".join(item["message_text"] for item in queued))
            payload = store.get_alert("civil.defesa@example.gov.br", "service-alert-001")
            import json
            saved_payload = json.loads(payload["payload_json"])
            self.assertEqual(saved_payload["severity"], "Severe")
            self.assertEqual(saved_payload["urgency"], "Expected")
            self.assertEqual(saved_payload["certainty"], "Likely")
            self.assertEqual(saved_payload["senderName"], "Defesa Civil Estadual")

    def test_future_sent_alert_is_rejected_without_poisoning_the_cycle(self):
        root = _feed(
            _alert_entry("valid-1", "2026-10-22T11:00:00Z"),
            _alert_entry("future-1", "2026-10-22T13:00:00Z"),
            _alert_entry("valid-2", "2026-10-22T11:30:00Z"),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ), self.assertLogs("mesh-alerts", level="WARNING") as logs:
                counts = process_feed(
                    root, store, {}, NOW, Path(directory) / "output", "^all",
                    municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"},
                )
            self.assertEqual(counts["queued"], 2)
            self.assertEqual(counts["rejected"], 1)
            self.assertEqual(counts["rejected_future_sent"], 1)
            queued_ids = {item["identifier"] for item in store.list_outbox()}
            self.assertEqual(queued_ids, {"valid-1", "valid-2"})
            self.assertTrue(any("future_sent" in line for line in logs.output))

    def test_corrupt_stored_payload_does_not_abort_following_alerts(self):
        root = _feed(
            _alert_entry("valid-1", "2026-10-22T10:30:00Z"),
            _alert_entry("corrupt-1", "2026-10-22T11:00:00Z", headline="Texto novo"),
            _alert_entry("valid-2", "2026-10-22T11:30:00Z"),
        )
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            store = AlertStateStore(database)
            store.process_cap_alert(
                sender="civil.defesa@example.gov.br",
                identifier="corrupt-1",
                sent="2026-10-22T11:00:00Z",
                msg_type="Alert",
                payload={"headline": "Texto original"},
                matches_region=True,
                now=NOW,
            )
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "UPDATE cap_alerts SET payload_json='{corrompido' "
                    "WHERE identifier='corrupt-1'"
                )
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ):
                counts = process_feed(
                    root, store, {}, NOW, Path(directory) / "output", "^all",
                    municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"},
                )
            self.assertEqual(counts["queued"], 2)
            self.assertEqual(counts["rejected"], 1)
            self.assertEqual(counts["rejected_corrupt_payload"], 1)
            queued_ids = {item["identifier"] for item in store.list_outbox()}
            self.assertEqual(queued_ids, {"valid-1", "valid-2"})

    def test_entry_without_identity_is_counted_and_valid_alert_still_queues(self):
        broken = _alert_entry("", "2026-10-22T11:00:00Z")
        root = _feed(broken, _alert_entry("valid-1", "2026-10-22T11:30:00Z"))
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ):
                counts = process_feed(
                    root, store, {}, NOW, Path(directory) / "output", "^all",
                    municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"},
                )
            self.assertEqual(counts["queued"], 1)
            self.assertEqual(counts["rejected_missing_identity"], 1)

    def test_non_public_scope_is_recorded_but_never_enqueued(self):
        for scope in ("Private", "Restricted", None):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as directory:
                root = _feed(_alert_entry(
                    "scoped-1", "2026-10-22T11:00:00Z", scope=scope,
                ))
                store = AlertStateStore(Path(directory) / "state.sqlite3")
                with patch(
                    "mesh_alerts.service.intersecting_municipalities_in_info",
                    return_value=({"Ituverava"}, 0),
                ):
                    counts = process_feed(
                        root, store, {}, NOW, Path(directory) / "output", "^all",
                        municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"},
                    )
                self.assertEqual(counts["queued"], 0)
                self.assertEqual(counts["non_public"], 1)
                self.assertEqual(store.list_outbox(), [])
                recorded = store.get_alert(
                    "civil.defesa@example.gov.br", "scoped-1"
                )
                self.assertIsNotNone(recorded)
                import json
                self.assertEqual(
                    json.loads(recorded["payload_json"])["scope"], scope or ""
                )

    def test_scope_flip_to_private_invalidates_pending_and_back_resurrects(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AlertStateStore(Path(directory) / "state.sqlite3")
            output_dir = Path(directory) / "output"
            with patch(
                "mesh_alerts.service.intersecting_municipalities_in_info",
                return_value=({"Ituverava"}, 0),
            ):
                public = _feed(_alert_entry("flip-1", "2026-10-22T11:00:00Z"))
                private = _feed(_alert_entry(
                    "flip-1", "2026-10-22T11:00:00Z", scope="Private",
                ))
                first = process_feed(public, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"})
                second = process_feed(private, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"})
                pending_after_private = store.list_outbox(status="pending")
                third = process_feed(public, store, {}, NOW, output_dir, "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"})
            self.assertEqual(first["queued"], 1)
            self.assertEqual(second["non_public"], 1)
            self.assertEqual(pending_after_private, [])
            self.assertEqual(third["queued"], 1)
            self.assertEqual(len(store.list_outbox(status="pending")), 4)

    def _multi_info_feed(self, infos):
        return _feed(_alert_entry(
            "multi-1", "2026-10-22T11:00:00Z", infos="".join(infos),
        ))

    @staticmethod
    def _info_xml(language, headline):
        return f"""
      <cap:info>
        <cap:language>{language}</cap:language>
        <cap:headline>{headline}</cap:headline>
        <cap:event>CHUVA</cap:event>
        <cap:severity>Severe</cap:severity>
        <cap:urgency>Expected</cap:urgency>
        <cap:certainty>Likely</cap:certainty>
        <cap:description>Descricao {headline}.</cap:description>
        <cap:effective>2026-10-22T10:00:00Z</cap:effective>
        <cap:expires>2026-10-22T15:00:00Z</cap:expires>
      </cap:info>"""

    def _process_multi_info(self, infos, cities_by_headline):
        def fake_match(info, boundaries, municipalities):
            headline = info.findtext(
                "c:headline",
                namespaces={"c": "urn:oasis:names:tc:emergency:cap:1.2"},
            )
            return set(cities_by_headline.get(headline, set())), 0

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = AlertStateStore(Path(directory.name) / "state.sqlite3")
        with patch(
            "mesh_alerts.service.intersecting_municipalities_in_info",
            side_effect=fake_match,
        ):
            counts = process_feed(
                self._multi_info_feed(infos), store, {}, NOW,
                Path(directory.name) / "output", "^all", municipality_ufs_map={"Ituverava": "SP", "Guará": "SP"},
            )
        return counts, store

    def test_multi_info_prefers_region_match_and_pt_br_without_mixing_blocks(self):
        infos = [
            self._info_xml("en-US", "Heavy rain elsewhere"),
            self._info_xml("pt-BR", "Chuva forte em outra cidade"),
            self._info_xml("pt-BR", "Chuva forte na regiao"),
        ]
        counts, store = self._process_multi_info(infos, {
            "Heavy rain elsewhere": {"Cidade Longe"},
            "Chuva forte em outra cidade": set(),
            "Chuva forte na regiao": {"Ituverava"},
        })
        self.assertEqual(counts["queued"], 1)
        messages = [item["message_text"] for item in store.list_outbox()]
        self.assertIn("MESH ALERTS | ITUVERAVA/SP", messages)
        self.assertIn("Chuva forte na regiao", messages)
        self.assertNotIn("Heavy rain elsewhere", messages)
        self.assertFalse(any("CIDADE LONGE" in message for message in messages))
        import json
        payload = json.loads(store.get_alert(
            "civil.defesa@example.gov.br", "multi-1"
        )["payload_json"])
        self.assertEqual(payload["cities"], ["Ituverava"])
        self.assertEqual(payload["language"], "pt-BR")
        self.assertEqual(payload["headline"], "Chuva forte na regiao")

    def test_multi_language_same_region_prefers_pt_br_over_first_block(self):
        infos = [
            self._info_xml("en-US", "Heavy rain"),
            self._info_xml("pt-BR", "Chuva forte"),
        ]
        counts, store = self._process_multi_info(infos, {
            "Heavy rain": {"Ituverava"},
            "Chuva forte": {"Ituverava"},
        })
        self.assertEqual(counts["queued"], 1)
        messages = [item["message_text"] for item in store.list_outbox()]
        self.assertIn("Chuva forte", messages)
        self.assertNotIn("Heavy rain", messages)

    def test_without_pt_br_first_matching_block_wins_deterministically(self):
        infos = [
            self._info_xml("es", "Lluvia fuerte"),
            self._info_xml("en-US", "Heavy rain"),
        ]
        counts, store = self._process_multi_info(infos, {
            "Lluvia fuerte": {"Guará"},
            "Heavy rain": {"Ituverava"},
        })
        self.assertEqual(counts["queued"], 1)
        messages = [item["message_text"] for item in store.list_outbox()]
        self.assertIn("Lluvia fuerte", messages)
        self.assertIn("MESH ALERTS | GUARÁ/SP", messages)

    def test_accented_messages_respect_byte_budget_not_character_count(self):
        headline = (
            "Atenção: inundação e deslizamento em áreas de encosta após chuva "
            "intensa durante a madrugada em toda a região metropolitana. "
        ) * 4
        info = ET.fromstring(
            '<info xmlns="urn:oasis:names:tc:emergency:cap:1.2">'
            f"<headline>{headline}</headline>"
            "<event>INUNDAÇÃO</event><severity>Severe</severity>"
            "<urgency>Immediate</urgency><certainty>Observed</certainty>"
            "<description>Áreas ribeirinhas alagadas.</description>"
            "<instruction>Evite áreas alagadas e não atravesse pontes submersas "
            "durante a cheia dos rios da região.</instruction>"
            "</info>"
        )
        messages = _make_messages(["Ituverava", "Guará"], info, municipality_ufs={"Ituverava": "SP", "Guará": "SP"})
        self.assertGreaterEqual(len(messages), 3)
        for message in messages:
            self.assertLessEqual(len(message.encode("utf-8")), 220, message)

    def test_city_labels_use_each_municipality_own_uf(self):
        # Multi-UF region: the label must not stamp the region UF on a
        # city from another state; a city without a known UF gets none.
        info = ET.fromstring(
            '<info xmlns="urn:oasis:names:tc:emergency:cap:1.2">'
            "<headline>Chuva forte</headline><event>CHUVA</event>"
            "<severity>Severe</severity><urgency>Expected</urgency>"
            "<certainty>Likely</certainty></info>"
        )
        messages = _make_messages(
            ["Ituverava", "Uberaba", "Cidade Sem UF"],
            info,
            municipality_ufs={"Ituverava": "SP", "Uberaba": "MG"},
        )
        self.assertEqual(
            messages[0],
            "MESH ALERTS | ITUVERAVA/SP, UBERABA/MG, CIDADE SEM UF",
        )


class BoundaryManagerTests(unittest.TestCase):
    class FakeThread:
        instances = []

        def __init__(self, target):
            self.target = target
            self.started = False
            self.alive = False
            type(self).instances.append(self)

        def start(self):
            self.started = True
            self.alive = True

        def is_alive(self):
            return self.alive

        def run(self):
            self.target()
            self.alive = False

    def setUp(self):
        self.FakeThread.instances = []

    def _manager(self, initial, refresh):
        return BoundaryManager(
            initial_loader=lambda now: initial,
            refresh_loader=refresh,
            refresh_interval=timedelta(days=30),
            retry_interval=timedelta(days=1),
            thread_factory=lambda target: self.FakeThread(target),
        )

    def test_due_renewal_runs_in_background_and_swaps_next_cycle(self):
        old_mesh = {"3503000": "old"}
        new_mesh = {"3503000": "new"}
        manager = self._manager(
            (old_mesh, NOW - timedelta(days=31), None),
            lambda now: (new_mesh, now, None),
        )
        # First cycle: initial (old) mesh, no renewal thread yet.
        self.assertIs(manager.current(NOW), old_mesh)
        self.assertEqual(self.FakeThread.instances, [])
        # Renewal is due: thread starts, cycle still uses the old mesh.
        self.assertIs(manager.current(NOW + timedelta(minutes=1)), old_mesh)
        self.assertEqual(len(self.FakeThread.instances), 1)
        self.assertTrue(self.FakeThread.instances[0].started)
        # While it runs, no second thread is spawned.
        manager.current(NOW + timedelta(minutes=2))
        self.assertEqual(len(self.FakeThread.instances), 1)
        self.FakeThread.instances[0].run()
        # Next cycle swaps in the renewed mesh and reschedules +30 days.
        later = NOW + timedelta(minutes=3)
        self.assertIs(manager.current(later), new_mesh)
        self.assertEqual(manager.next_refresh_at, NOW + timedelta(minutes=1, days=30))
        self.assertIsNone(manager.last_error)

    def test_failed_renewal_keeps_previous_mesh_with_visible_warning(self):
        old_mesh = {"3503000": "old"}

        def broken_refresh(now):
            raise RuntimeError("IBGE fora do ar")

        manager = self._manager(
            (old_mesh, NOW - timedelta(days=31), None), broken_refresh,
        )
        manager.current(NOW)
        manager.current(NOW + timedelta(minutes=1))
        self.FakeThread.instances[0].run()
        with self.assertLogs("mesh-alerts", level="WARNING") as logs:
            current = manager.current(NOW + timedelta(minutes=2))
        self.assertIs(current, old_mesh)
        self.assertEqual(manager.last_error, "IBGE fora do ar")
        self.assertTrue(any("mantendo a malha anterior" in line
                            for line in logs.output))
        # Retry is scheduled a day out, not on the next cycle.
        self.assertEqual(
            manager.next_refresh_at, NOW + timedelta(days=1, minutes=2)
        )
        manager.current(NOW + timedelta(hours=1))
        self.assertEqual(len(self.FakeThread.instances), 1)

    def test_fresh_mesh_is_not_renewed_before_interval(self):
        manager = self._manager(
            ({"a": 1}, NOW, None),
            lambda now: self.fail("refresh must not run"),
        )
        manager.current(NOW)
        manager.current(NOW + timedelta(days=29))
        self.assertEqual(self.FakeThread.instances, [])
        status = manager.status(NOW + timedelta(days=29))
        self.assertEqual(status["age_days"], 29.0)
        self.assertFalse(status["refreshing"])

    def test_boundary_cache_status_reports_age_and_staleness(self):
        import os
        import time as time_module

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "ibge.geojson"
            cache.write_text("{}", encoding="utf-8")
            old = time_module.time() - 100 * 24 * 60 * 60
            os.utime(cache, (old, old))
            status = boundary_cache_status(
                cache, max_age_days=90, refresh_days=30,
            )
            self.assertTrue(status["exists"])
            self.assertGreater(status["age_days"], 99)
            self.assertTrue(status["stale"])
            self.assertTrue(status["refresh_due"])
            missing = boundary_cache_status(
                Path(directory) / "nope.geojson",
                max_age_days=90, refresh_days=30,
            )
            self.assertFalse(missing["exists"])
            self.assertTrue(missing["stale"])


if __name__ == "__main__":
    unittest.main()
