import contextlib
import io
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import asyncssh

import cli
from backend.daemon import QemuBootDaemon, SSH_DIAGNOSTICS


PASSWORD = "test-password-not-for-logs"


class FakeSession:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, object]] = []

    async def emit(self, source: str, event_type: str, data: object) -> None:
        self.events.append((source, event_type, data))


class FakeConnection:
    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str, check: bool = False) -> SimpleNamespace:
        assert not check
        self.commands.append(command)
        return SimpleNamespace(exit_status=0, stdout="ok\n", stderr="")


class FakeConnectionContext:
    def __init__(
        self,
        connection: FakeConnection | None = None,
        error: Exception | None = None,
    ) -> None:
        self.connection = connection
        self.error = error
        self.exit_args: tuple[object, ...] | None = None

    async def __aenter__(self) -> FakeConnection:
        if self.error:
            raise self.error
        assert self.connection is not None
        return self.connection

    async def __aexit__(self, *_exc: object) -> bool:
        self.exit_args = _exc
        return False


class SSHDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def test_password_is_used_but_not_recorded(self) -> None:
        daemon = object.__new__(QemuBootDaemon)
        daemon.session = FakeSession()
        connection = FakeConnection()
        def connect(host: str, **kwargs: object) -> FakeConnectionContext:
            self.assertEqual(host, "localhost")
            self.assertEqual(kwargs["username"], "kuba")
            return FakeConnectionContext(connection)

        with patch("backend.daemon.asyncssh.connect", side_effect=connect) as mock_connect:
            result = await daemon.execute_ssh_diagnostics(
                "localhost", 2222, "kuba", PASSWORD, list(SSH_DIAGNOSTICS)
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(connection.commands, list(SSH_DIAGNOSTICS.values()))
        self.assertEqual(mock_connect.call_args.kwargs["password"], PASSWORD)
        self.assertNotIn(PASSWORD, json.dumps(result))
        self.assertNotIn(PASSWORD, json.dumps(daemon.session.events))

    async def test_authentication_failure_is_returned(self) -> None:
        daemon = object.__new__(QemuBootDaemon)
        daemon.session = FakeSession()
        denied = FakeConnectionContext(
            error=asyncssh.PermissionDenied("Permission denied")
        )

        with patch("backend.daemon.asyncssh.connect", return_value=denied):
            result = await daemon.execute_ssh_diagnostics(
                "localhost", 2222, "kuba", PASSWORD, ["time"]
            )

        self.assertEqual(result["status"], "error")
        self.assertIn("Permission denied", result["message"])
        self.assertNotIn(PASSWORD, json.dumps(daemon.session.events))

    async def test_cli_prompts_and_does_not_print_password(self) -> None:
        requests: list[dict] = []

        async def send_command(payload: dict) -> dict:
            requests.append(payload)
            return {
                "type": "response",
                "cmd": "ssh",
                "result": {"status": "ok", "results": []},
            }

        output = io.StringIO()
        with (
            patch.object(
                sys,
                "argv",
                ["cli.py", "ssh", "--user", "kuba", "--diagnostic", "time"],
            ),
            patch("cli.getpass.getpass", return_value=PASSWORD) as prompt,
            patch("cli.send_command", side_effect=send_command),
            contextlib.redirect_stdout(output),
        ):
            await cli.main()

        prompt.assert_called_once_with("SSH password for kuba@localhost: ")
        self.assertEqual(requests[0]["password"], PASSWORD)
        self.assertNotIn(PASSWORD, output.getvalue())


if __name__ == "__main__":
    unittest.main()
