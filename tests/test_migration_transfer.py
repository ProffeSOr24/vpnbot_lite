"""Loopback HTTPS integration. Neither Docker nor an external host is used."""
import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import migration_transfer as transport


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "private"
        self.ip = "127.0.0.1"
        self.receiver = transport.Receiver(self.root, self.state, ip=self.ip)
        self.code = self.receiver.code
        self.server = transport.make_server(self.receiver, host=self.ip, port=0)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .025})
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()

    def pair(self, code):
        return transport.pair(self.ip, code, port=self.port)

    def test_pinning_pair_replay_and_transfer(self):
        pin, secret = self.code.split(".")
        different_pin = ("0" if pin[0] != "0" else "1") + pin[1:]
        with self.assertRaises(transport.MigrationError):
            self.pair(different_pin + "." + secret)
        session = self.pair(self.code)
        with self.assertRaises(transport.MigrationError):
            self.pair(self.code)
        with self.assertRaises(transport.MigrationError):
            transport.control(self.ip, self.code, "status", port=self.port)
        state_text = self.receiver.record.read_text()
        self.assertNotIn(secret, state_text)
        self.assertNotIn(session.split(".")[1], state_text)
        self.assertEqual(self.state.stat().st_mode & 0o077, 0)
        self.assertEqual(self.receiver.record.stat().st_mode & 0o077, 0)
        staged = self.root / "valid"
        staged.write_bytes(b"synthetic bundle with no production secrets")
        with patch.object(transport, "target_action", return_value={"state": "ready"}) as host:
            answer = transport.upload(self.ip, session, staged, "stage", port=self.port)
            self.assertEqual(answer["state"], "ready")
            host.assert_called_once_with(self.root, self.state, "stage", ip=self.ip)
            self.assertEqual((self.state / "stage.tar.gz").read_bytes(), staged.read_bytes())
        # Preserve the last confirmed archive both when transmission ends early
        # and when complete replacement data fails validation.
        with self.assertRaises(ValueError):
            self.receiver.receive(io.BytesIO(b"short"), 100, "stage")
        altered = self.root / "invalid"
        altered.write_bytes(b"invalid")
        with patch.object(transport, "target_action", side_effect=ValueError("synthetic-secret")):
            with self.assertRaises(transport.MigrationError) as err:
                transport.upload(self.ip, session, altered, "stage", port=self.port)
        self.assertNotIn("synthetic-secret", str(err.exception))
        self.assertEqual((self.state / "stage.tar.gz").read_bytes(), staged.read_bytes())

    def test_expired_code_and_expired_session(self):
        with patch.object(transport.time, "time", return_value=time.time() + transport.PAIR_TTL + 1):
            with self.assertRaises(transport.MigrationError):
                self.pair(self.code)
        session = self.pair(self.code)
        with patch.object(transport.time, "time", return_value=time.time() + transport.SESSION_TTL + 1):
            with self.assertRaises(transport.MigrationError):
                transport.control(self.ip, session, "status", port=self.port)
