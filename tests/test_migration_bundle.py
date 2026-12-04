"""Offline recovery checks using a real SQLite database, real keys and a synthetic deployment."""
import io
import os
import shutil
import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config
from app.db import DB
from app.service import Service
from scripts import migration_bundle as bundle

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456789:THIS_IS_A_SYNTHETIC_TEST_TOKEN_ONLY"
OLD_IP = "192.0.2.10"
NEW_IP = "198.51.100.20"
ADMINS = "100001,100002"


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.project = self.work / "source"
        self.project.mkdir()
        for filename in ("Caddyfile", "VERSION"):
            shutil.copyfile(ROOT / filename, self.project / filename)
        (self.project / "site").mkdir()
        (self.project / "site/index.html").write_text("<p>test</p>")
        self.env = (f"BOT_TOKEN={TOKEN}\nADMIN_IDS={ADMINS}\n"
                    f"DDNS_IP={OLD_IP}\nDDNS_DOMAIN=fixture.duckdns.org\n"
                    "DDNS_TOKEN=fixture-token\nSERVER_HOST=fixture.duckdns.org\n"
                    "SUB_DOMAIN=fixture.duckdns.org\nSUB_URL=https://fixture.duckdns.org:2097\n")
        (self.project / ".env").write_text(self.env)
        data = self.project / "data"
        with patch.object(config, "DATA_DIR", data), patch.object(config, "BIN_DIR", data / "bin"):
            self.service = Service()
            self.service.init_settings()
        self.db = self.service.db
        self.addCleanup(self.db.close)
        self.first = self.db.add_user("first")
        self.imported = self.db.add_user("imported")
        self.db.ensure_awg(config.AWG_SUBNET)
        self.db.update_user(self.imported, awg_private=None)
        self.archive = self.work / "stage.tgz"

    def test_stage_and_final_keep_identity_and_admins(self):
        staged_info = bundle.create(self.project, self.archive)
        # Keep SQLite open: this source also has committed data in its WAL.
        new_uid = self.db.add_user("created_after_stage")
        self.db.ensure_awg(config.AWG_SUBNET)
        final = self.work / "final.tgz"
        bundle.create(self.project, final)
        for label, src, present in (("stage", self.archive, False), ("final", final, True)):
            with self.subTest(snapshot=label):
                out = self.work / label
                summary = bundle.extract(src, out, NEW_IP)
                contents = (out / ".env").read_text().splitlines()
                self.assertIn(f"BOT_TOKEN={TOKEN}", contents)
                self.assertIn(f"ADMIN_IDS={ADMINS}", contents)
                self.assertIn(f"DDNS_IP={NEW_IP}", contents)
                self.assertNotIn(TOKEN, str(summary) + str(staged_info))
                self.assertNotIn("fixture-token", str(summary) + str(staged_info))
                self.assertEqual(os.stat(out / ".env").st_mode & 0o077, 0)
                recovered = DB(out / "data/vpnbot.db")
                try:
                    self.assertEqual(bool(recovered.user(new_uid)), present)
                    for key in ("reality_private", "reality_public", "reality_sid", "awg_private", "awg_public"):
                        self.assertEqual(recovered.get(key), self.db.get(key), key)
                    for uid in (self.first, self.imported):
                        self.assertEqual(dict(recovered.user(uid)), dict(self.db.user(uid)))
                    self.assertIsNone(recovered.user(self.imported)["awg_private"])
                finally:
                    recovered.close()

    def test_foreign_db_schema_rejected(self):
        self.db.close()
        dbfile = self.project / "data/vpnbot.db"
        dbfile.unlink()
        with sqlite3.connect(dbfile) as conn:
            conn.executescript("CREATE TABLE users(name); CREATE TABLE settings(value);")
        # Either boundary may reject (source snapshot or receiver validation).
        with self.assertRaises((ValueError, RuntimeError, sqlite3.Error)):
            bundle.create(self.project, self.archive)
            bundle.extract(self.archive, self.work / "bad", NEW_IP)

    def test_archive_cannot_escape_destination(self):
        outside = self.work / "outside"
        bundle.create(self.project, self.archive)
        for label, name, kind in (("traversal", "../outside", tarfile.REGTYPE),
                                  ("symlink", "site/index.html", tarfile.SYMTYPE),
                                  ("hardlink", "site/index.html", tarfile.LNKTYPE)):
            with self.subTest(case=label):
                archive = self.work / f"{label}.tgz"
                with tarfile.open(self.archive) as original, tarfile.open(archive, "w") as manipulated:
                    for m in original:
                        if m.name != name:
                            manipulated.addfile(m, original.extractfile(m) if m.isfile() else None)
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    if member.isfile():
                        member.size = 1
                        manipulated.addfile(member, io.BytesIO(b"x"))
                    else:
                        member.linkname = str(outside)
                        manipulated.addfile(member)
                with self.assertRaises((ValueError, RuntimeError, tarfile.TarError)):
                    bundle.extract(archive, self.work / label, NEW_IP)
                self.assertFalse(outside.exists())
