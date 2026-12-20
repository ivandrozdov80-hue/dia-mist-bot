"""Автономные проверки на вымышленных данных и одноразовых ключах."""

from contextlib import closing, redirect_stderr
import csv
from datetime import date, datetime, timezone
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import restore_backup as cli
    import backup_codec as codec


def keys():
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    return (
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()),
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo),
    )


class RestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.secret, cls.public = keys()
        cls.other, cls.other_public = keys()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.csv, self.key, self.out = root / "export.csv", root / "private.pem", root / "out.db"
        self.key.write_bytes(self.secret)
        db = root / "fixture.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE guests(vk_id INTEGER PRIMARY KEY, payload BLOB)")
            conn.execute("INSERT INTO guests VALUES(1, randomblob(36000))")
        self.old = db.read_bytes()
        self.first = codec.encode_snapshot(db, self.public, datetime(2026, 1, 1, tzinfo=timezone.utc))
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("INSERT INTO guests VALUES(2, NULL)")
        self.latest = db.read_bytes()
        self.second = codec.encode_snapshot(db, self.public, datetime(2026, 1, 2, tzinfo=timezone.utc))
        self.foreign = codec.encode_snapshot(db, self.other_public, datetime(2026, 1, 3, tzinfo=timezone.utc))
        self.export(self.foreign, self.second, [], self.first)

    def export(self, *rows):
        with self.csv.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(row + ["", ""] for row in [codec.HEADER, *rows])

    def test_latest_for_key_and_explicit_day(self):
        self.assertGreater(int(self.second[4]), 1)
        self.assertEqual(cli.restore(self.csv, self.key, self.out), self.second[1])
        self.assertEqual(self.out.read_bytes(), self.latest)
        previous = self.out.with_name("previous.db")
        cli.restore(self.csv, self.key, previous, date(2026, 1, 1))
        self.assertEqual(previous.read_bytes(), self.old)

    def test_corruption_does_not_fall_back(self):
        self.second[-1] = "broken"
        self.export(self.first, self.second)
        with self.assertRaises(cli.RestoreError):
            cli.restore(self.csv, self.key, self.out)
        self.assertFalse(self.out.exists())
        cli.restore(self.csv, self.key, self.out, date(2026, 1, 1))
        self.assertEqual(self.out.read_bytes(), self.old)

    def test_timestamp_authenticated(self):
        self.second[1] = "2026-01-03T00:00:00Z"
        self.export(self.first, self.second)
        with self.assertRaises(InvalidTag):
            cli.restore(self.csv, self.key, self.out)
        self.assertFalse(self.out.exists())

    def test_wrong_key_or_header(self):
        self.export(self.foreign)
        with self.assertRaises(cli.RestoreError):
            cli.restore(self.csv, self.key, self.out)
        self.csv.write_text("invalid-header", encoding="utf-8")
        with self.assertRaises(cli.RestoreError):
            cli.restore(self.csv, self.key, self.out)
        self.assertFalse(self.out.exists())

    def test_never_overwrite(self):
        self.out.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            cli.restore(self.csv, self.key, self.out)
        self.assertEqual(self.out.read_bytes(), b"keep")

    def test_invalid_sqlite_cleanup_and_safe_error(self):
        before = set(self.out.parent.iterdir())
        args = ["restore_backup.py", str(self.csv), "--key", str(self.key), "--output", str(self.out)]
        error = io.StringIO()
        with patch.object(codec, "decode_snapshot", return_value=b"not sqlite"), \
                patch.object(sys, "argv", args), redirect_stderr(error):
            self.assertEqual(cli.main(), 1)
        self.assertNotIn(str(self.key), error.getvalue())
        self.assertEqual(before, set(self.out.parent.iterdir()))
