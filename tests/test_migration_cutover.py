"""Simulate network acknowledgement loss at the point where both VPS could claim the domain."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import migration_host as host


class CutoverTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.state = self.root / "private"
        self.root.joinpath(".env").write_text("ADMIN_IDS=42,43\n")
        host.source_status(self.root, self.state, {"id": "test", "admin": 42, "ip": "8.8.8.8",
                           "old_ip": "1.1.1.1", "credential": "test-secret"}, "ready")
        self.request = {"action": "activate", "admin": 42, "id": "test"}

    def mock(self, name, **kwargs):
        p = patch.object(host, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_lost_activation_ack_requires_target_stop_before_restart(self):
        self.mock("old_address", return_value="1.1.1.1")
        self.mock("compose_stop")
        start = self.mock("compose_up")
        dns = self.mock("switch_dns")
        self.mock("notify_admins")
        with patch.object(host.migration_bundle, "create"), \
             patch.object(host.migration_transfer, "upload", return_value={"state": "final"}), \
             patch.object(host.migration_transfer, "control", side_effect=[
                 TimeoutError(), TimeoutError(), {"state": "inactive"}]):
            with self.assertRaises(TimeoutError):
                host.source_action(self.root, self.state, self.request)
            self.assertEqual(host.read(self.state / "source.json")["state"], "uncertain")
            with self.assertRaises(TimeoutError):
                host.recover(self.root, self.state)
            start.assert_not_called()
            dns.assert_not_called()
            host.recover(self.root, self.state)
            dns.assert_called_once_with(self.root, "1.1.1.1")
            start.assert_called_once_with(self.root)
        self.assertNotIn("test-secret", self.root.joinpath("data/migration.status").read_text())

    def test_bad_final_copy_resumes_source_without_touching_dns(self):
        self.mock("old_address", return_value="1.1.1.1")
        self.mock("compose_stop")
        start = self.mock("compose_up")
        dns = self.mock("switch_dns")
        self.mock("notify_admins")
        with patch.object(host.migration_bundle, "create", side_effect=ValueError("snapshot failed")):
            with self.assertRaises(ValueError):
                host.source_action(self.root, self.state, self.request)
        start.assert_called_once()
        dns.assert_not_called()
        self.assertEqual(host.read(self.state / "source.json")["state"], "restored")


class LocalTransferCycle(unittest.TestCase):
    def test_prepare_final_activate_and_recover(self):
        import socket
        import os
        import shutil
        import subprocess
        import sys
        import threading
        from app import config
        from app.db import DB
        from app.service import Service
        from scripts import migration_transfer as transport

        root = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as work:
            source, target, private, receiver_state = (Path(work) / x for x in ("src", "dst", "source-state", "receiver"))
            source.mkdir()
            target.mkdir()
            shutil.copy(root / "VERSION", source)
            shutil.copy(root / "Caddyfile", source)
            (source / ".env").write_text("ADMIN_IDS=42,43\nBOT_TOKEN=1234:test\nDDNS_DOMAIN=demo.duckdns.org\n"
                                         "SERVER_HOST=demo.duckdns.org\nDDNS_TOKEN=fixture\nDDNS_IP=1.1.1.1\n")
            with patch.object(config, "DATA_DIR", source / "data"), patch.object(config, "BIN_DIR", source / "bin"):
                service = Service()
                service.init_settings()
            self.addCleanup(service.db.close)
            service.db.add_user("first")
            service.db.ensure_awg(config.AWG_SUBNET)
            receiver = transport.Receiver(target, receiver_state)
            server = transport.make_server(receiver, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            connect = socket.create_connection

            def local_connection(address, *args, **kwargs):
                if address[0] == "8.8.8.8":
                    address = ("127.0.0.1", server.server_port)
                return connect(address, *args, **kwargs)

            def preview(project, state, staged):
                env = {**os.environ, **host.envfile(staged), "DATA_DIR": str(staged / "data")}
                subprocess.run([sys.executable, root / "scripts/migration_preview.py"], env=env, check=True,
                               stdout=subprocess.PIPE)

            with patch.object(socket, "create_connection", local_connection), \
                 patch.object(host, "validate_stage", preview), patch.object(host, "run") as commands, \
                 patch.object(host, "old_address", return_value="1.1.1.1"), patch.object(host, "notify_admins"), \
                 patch.object(host, "switch_dns") as dns:
                host.source_action(source, private, {"action": "stage", "ip": "8.8.8.8",
                                                    "code": receiver.code, "admin": 42})
                stage = host.read(private / "source.json")
                self.assertEqual(stage["preview"]["admin_ids"], [42, 43])
                self.assertFalse((target / ".env").exists())
                uid = service.db.add_user("new")
                service.db.ensure_awg(config.AWG_SUBNET)
                host.source_action(source, private, {"action": "activate", "id": stage["id"], "admin": 42})
                self.assertEqual(host.read(private / "source.json")["state"], "active")
                restored = DB(target / "data/vpnbot.db")
                try:
                    self.assertEqual(dict(restored.user(uid)), dict(service.db.user(uid)))
                finally:
                    restored.close()
                self.assertEqual(host.envfile(target)["DDNS_IP"], "8.8.8.8")
                commands.assert_any_call(source, "docker", "compose", "stop", "--timeout", "30")
                host.recover(source, private)
                self.assertEqual(host.read(receiver_state / "target.json")["state"], "inactive")
                self.assertEqual(dns.call_args_list[-1].args, (source, "1.1.1.1"))
