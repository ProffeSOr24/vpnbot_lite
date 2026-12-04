"""Exercise the shipped recovery command in a disposable Git clone with a stand-in Docker CLI."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASE = "003d4b68d23584ce6f31f01302a01613dcd3a20f"


class BaselineRollbackTest(unittest.TestCase):
    def test_rollback_to_1383_preserves_user_files(self):
        with tempfile.TemporaryDirectory() as work:
            checkout = Path(work) / "project"
            subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(checkout)], check=True)
            shutil.copyfile(ROOT / "vpn.sh", checkout / "vpn.sh")
            fake = Path(work) / "bin"
            fake.mkdir()
            for name, body in {
                "id": "echo 0",
                "docker": 'echo "$*" >> "$CALLS"\ncase "$1" in run) echo 1.38.3;; esac',
            }.items():
                command = fake / name
                command.write_text("#!/bin/sh\n" + body + "\n")
                command.chmod(0o755)
            calls = Path(work) / "docker.log"
            env = dict(os.environ, PATH=str(fake) + ":" + os.defpath, CALLS=str(calls))
            data = checkout / "data"
            data.mkdir()
            (data / "vpnbot.db").write_bytes(b"fixture")
            (checkout / ".env").write_text("ADMIN_IDS=123,456\n")
            for action in ("migration-save-baseline", "rollback"):
                subprocess.run(["bash", "vpn.sh", action], cwd=checkout, env=env, check=True,
                               stdout=subprocess.PIPE)
                if action == "migration-save-baseline":
                    self.assertEqual((data / "rollback.info").read_text().split(), [BASE, "1.38.3"])
            self.assertEqual((checkout / "VERSION").read_text().strip(), "1.38.3")
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True)
            self.assertEqual(head.strip(), BASE)
            self.assertIn("compose up -d --force-recreate", calls.read_text())
            self.assertEqual((data / "vpnbot.db").read_bytes(), b"fixture")
            self.assertEqual((checkout / ".env").read_text(), "ADMIN_IDS=123,456\n")
