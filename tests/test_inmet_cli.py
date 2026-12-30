import unittest
from unittest.mock import Mock, patch

from mesh_alerts.inmet_cli import _slot_completed, _transport_tcp, main


class InmetCliChannelTests(unittest.TestCase):
    def run_with_transport(self, extra_args=()):
        interface = Mock()
        sender = Mock()
        with (
            patch("mesh_alerts.inmet_cli._transport_tcp", return_value=(interface, sender)) as transport,
            patch("mesh_alerts.inmet_cli.process_bulletin", return_value={"prepared": 0}) as process,
        ):
            result = main([
                "--period", "manha", "--send", "--tcp-host", "example.test", *extra_args
            ])
        return result, transport, process, interface

    def test_uses_configured_inmet_channel_without_radio_transmission(self):
        result, transport, process, interface = self.run_with_transport()

        self.assertEqual(result, 0)
        self.assertEqual(transport.call_args.args, ("example.test", 4403, 1, "^all"))
        self.assertFalse(process.call_args.kwargs["simulate"])
        interface.close.assert_called_once_with()

    def test_explicit_channel_index_overrides_configuration(self):
        result, transport, _process, _interface = self.run_with_transport(
            ("--channel-index", "4")
        )

        self.assertEqual(result, 0)
        self.assertEqual(transport.call_args.args, ("example.test", 4403, 4, "^all"))

    def test_invalid_channel_index_is_rejected_before_transport_creation(self):
        with patch("mesh_alerts.inmet_cli._transport_tcp") as transport:
            with self.assertRaises(SystemExit):
                main([
                    "--period", "manha", "--send", "--tcp-host", "example.test",
                    "--channel-index", "8",
                ])

        transport.assert_not_called()

    def test_simulation_does_not_create_transport(self):
        with (
            patch("mesh_alerts.inmet_cli._transport_tcp") as transport,
            patch("mesh_alerts.inmet_cli.process_bulletin", return_value={"prepared": 0}) as process,
        ):
            result = main(["--period", "manha"])

        self.assertEqual(result, 0)
        transport.assert_not_called()
        self.assertTrue(process.call_args.kwargs["simulate"])
        self.assertIsNone(process.call_args.kwargs["transport_sender"])

    def test_status_command_is_read_only_and_does_not_load_config_or_open_radio(self):
        records = [{
            "local_date": "2026-10-22",
            "period": "manha",
            "municipality_code": "3503000",
            "status": "failed",
            "updated_at": "2026-10-22T06:00:00-03:00",
            "detail": "transport unavailable",
        }]
        with (
            patch("mesh_alerts.inmet_cli.list_bulletin_status", return_value=records) as status,
            patch("mesh_alerts.inmet_cli.load_configuration") as load_config,
            patch("mesh_alerts.inmet_cli._transport_tcp") as transport,
            patch("builtins.print") as output,
        ):
            result = main(["--status", "--database", "state.sqlite3"])

        self.assertEqual(result, 0)
        status.assert_called_once_with("state.sqlite3")
        load_config.assert_not_called()
        transport.assert_not_called()
        self.assertIn('"failed"', output.call_args.args[0])
        self.assertIn("transport unavailable", output.call_args.args[0])

    def test_resolve_bulletin_cli_does_not_load_config_or_open_radio(self):
        resolved = {
            "local_date": "2026-10-22", "period": "manha",
            "municipality_code": "3503000", "resolution": "retry",
            "status": "retry",
        }
        with (
            patch("mesh_alerts.inmet_cli.resolve_bulletin", return_value=resolved) as resolve,
            patch("mesh_alerts.inmet_cli.load_configuration") as load_config,
            patch("mesh_alerts.inmet_cli._transport_tcp") as transport,
            patch("builtins.print") as output,
        ):
            result = main([
                "--database", "state.sqlite3",
                "--resolve-bulletin", "2026-10-22", "manha", "3503000",
                "--resolution", "retry",
            ])
        self.assertEqual(result, 0)
        resolve.assert_called_once_with(
            "state.sqlite3", "2026-10-22", "manha", "3503000", resolution="retry",
        )
        load_config.assert_not_called()
        transport.assert_not_called()
        self.assertIn('"retry"', output.call_args.args[0])

    def test_resolve_bulletin_requires_resolution(self):
        with self.assertRaises(SystemExit):
            main(["--resolve-bulletin", "2026-10-22", "manha", "3503000"])

    def test_slot_with_retryable_failure_is_not_completed(self):
        # The loop must keep the slot open for a retry inside the recovery
        # window instead of marking it done after a transient failure.
        self.assertFalse(_slot_completed({"unavailable": 2, "retryable": 2}))
        self.assertTrue(_slot_completed({"sent": 2, "retryable": 0}))
        self.assertTrue(_slot_completed({"prepared": 0}))


class ReconnectingTransportTests(unittest.TestCase):
    def test_node_dropping_and_returning_receives_the_message(self):
        created = []

        class FakeInterface:
            def __init__(self, fail):
                self.fail = fail
                self.messages = []
                self.closed = False

            def sendText(self, message, **kwargs):
                if self.fail:
                    raise OSError("node dropped")
                self.messages.append((message, kwargs))

            def close(self):
                self.closed = True

        def factory(**kwargs):
            interface = FakeInterface(fail=not created)
            created.append(interface)
            return interface

        delays = []
        sender, send = _transport_tcp(
            "radio.local", 4403, 1, "^all",
            interface_factory=factory, sleep=delays.append,
        )
        send("boletim")
        self.assertEqual(len(created), 2)
        self.assertTrue(created[0].closed)
        self.assertEqual(created[1].messages[0][0], "boletim")
        self.assertFalse(created[1].messages[0][1]["wantAck"])
        self.assertEqual(delays, [1])
        sender.close()
        self.assertTrue(created[1].closed)

    def test_node_down_at_first_connect_is_retried_with_backoff(self):
        attempts = []

        class FakeInterface:
            def sendText(self, message, **kwargs):
                attempts.append(message)

            def close(self):
                pass

        def factory(**kwargs):
            if not attempts:
                attempts.append("connect-failed")
                raise OSError("connection refused")
            return FakeInterface()

        delays = []
        _sender, send = _transport_tcp(
            "radio.local", 4403, 1, "^all",
            interface_factory=factory, sleep=delays.append,
        )
        send("boletim")
        self.assertEqual(attempts, ["connect-failed", "boletim"])
        self.assertEqual(delays, [1])

    def test_exhausted_attempts_raise_and_next_call_starts_fresh(self):
        state = {"down": True, "created": 0}

        class FakeInterface:
            def sendText(self, message, **kwargs):
                if state["down"]:
                    raise OSError("node down")

            def close(self):
                pass

        def factory(**kwargs):
            state["created"] += 1
            return FakeInterface()

        delays = []
        _sender, send = _transport_tcp(
            "radio.local", 4403, 1, "^all",
            interface_factory=factory, sleep=delays.append,
        )
        with self.assertRaisesRegex(OSError, "node down"):
            send("boletim")
        self.assertEqual(delays, [1, 2])
        state["down"] = False
        send("boletim")
        self.assertEqual(state["created"], 4)


if __name__ == "__main__":
    unittest.main()
