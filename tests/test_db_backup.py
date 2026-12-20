"""Проверки на временной SQLite без подключения к VK и Google."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import errno
import importlib.util
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch


_spec = importlib.util.spec_from_file_location(
    "db_backup", Path(__file__).resolve().parents[1] / "db_backup.py"
)
bk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bk)
NOW = datetime(2026, 12, 31, 23, tzinfo=timezone.utc)


class Backups(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.live = self.root / "bot_data.db"
        self.folder = self.root / "backups"
        with closing(sqlite3.connect(self.live)) as db:
            db.executescript("""
                CREATE TABLE guests(vk_id INTEGER PRIMARY KEY, visits INTEGER);
                CREATE TABLE visits(guest INTEGER REFERENCES guests(vk_id));
                INSERT INTO guests VALUES(1, 5);
                INSERT INTO visits VALUES(1);
            """)

    def take(self, now=NOW):
        return bk.backup_once(self.live, now=now)

    def snapshots(self):
        return sorted(self.folder.glob("*.db"))

    def test_wal_restore_while_live(self):
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            with db:
                db.execute("UPDATE guests SET visits=6")
            db.execute("UPDATE guests SET visits=7")
            snapshot = self.take()
            self.assertEqual(bk.verify_snapshot(snapshot), 1)
            self.assertEqual(db.execute("SELECT visits FROM guests").fetchone(), (7,))
        self.live.unlink()
        shutil.copyfile(snapshot, self.live)
        with closing(sqlite3.connect(self.live)) as restored:
            self.assertEqual(restored.execute("SELECT * FROM guests").fetchall(), [(1, 6)])
            self.assertEqual(restored.execute("SELECT * FROM visits").fetchall(), [(1,)])
            with restored:
                restored.execute("INSERT INTO guests VALUES(2, 1)")
        self.assertEqual(bk.verify_snapshot(self.live), 2)
        self.assertEqual(bk.verify_snapshot(snapshot), 1)
        if os.name == "posix":
            self.assertEqual(snapshot.stat().st_mode & 0o077, 0)

    def test_same_hour_is_idempotent(self):
        snap = self.take()
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("UPDATE guests SET visits=100")
        with patch.object(bk, "_publish", side_effect=AssertionError):
            self.assertEqual(self.take(NOW + timedelta(minutes=59)), snap)
        self.assertNotEqual(self.take(NOW + timedelta(hours=1)), snap)
        self.assertEqual(len(self.snapshots()), 2)

    def test_two_workers_one_copy(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(self.take, [NOW, NOW]))
        self.assertEqual(result[0], result[1])
        self.assertEqual(self.snapshots(), [result[0]])
        self.assertEqual(bk.verify_snapshot(result[0]), 1)

    def test_48_hourly_and_30_daily(self):
        snapshot = self.take()
        suffix = snapshot.name[snapshot.name.rindex("-"):]
        for i in range(1, 60):
            stamp = NOW - timedelta(hours=i)
            shutil.copyfile(snapshot, self.folder / f"dia-mist-{stamp:{bk.STAMP}}{suffix}")
        for i in range(3, 35):
            for h in (0, 1):
                stamp = NOW - timedelta(days=i, hours=h)
                shutil.copyfile(snapshot, self.folder / f"dia-mist-{stamp:{bk.STAMP}}{suffix}")
        foreign = self.folder / "dia-mist-20250903T1000Z-ffff0123456789ab.db"
        foreign.write_bytes(b"other")
        for name in ("notes.txt", "bot_data.db", "dia-mist-manual.db"):
            (self.folder / name).write_bytes(b"other")
        with self.assertLogs(bk.log, level="WARNING"):
            self.take()
        with self.assertLogs(bk.log, level="WARNING"):
            stamps = {stamp for stamp, _ in bk._snapshots(self.folder)}
        expected = {NOW - timedelta(hours=h) for h in range(48)}
        expected.update(NOW - timedelta(days=i) for i in range(30))
        self.assertEqual(stamps, expected)
        for name in (foreign.name, "notes.txt", "bot_data.db", "dia-mist-manual.db"):
            self.assertEqual((self.folder / name).read_bytes(), b"other")

    def test_invalid_source_does_not_replace_good_copy(self):
        original = self.take()
        content = original.read_bytes()
        when = NOW + timedelta(hours=1)
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("DELETE FROM visits")
            db.execute("DELETE FROM guests")
        with self.assertRaises(sqlite3.DatabaseError):
            self.take(when)
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("INSERT INTO guests VALUES(1,5)")
            db.execute("INSERT INTO visits VALUES(2)")
        with self.assertRaises(sqlite3.DatabaseError):
            self.take(when)
        self.live.write_bytes(b"broken")
        with self.assertRaises(sqlite3.DatabaseError):
            self.take(when)
        self.live.unlink()
        with self.assertRaises(FileNotFoundError):
            self.take(when)
        self.assertFalse(self.live.exists())
        self.assertFalse(list(self.folder.glob("*.tmp")))
        self.assertEqual(self.snapshots(), [original])
        self.assertEqual(original.read_bytes(), content)

    def test_corrupted_copy_detected(self):
        first = self.take()
        first.write_bytes(b"bad")
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("INSERT INTO guests VALUES(2,6)")
        with self.assertLogs(bk.log, level="WARNING"):
            current = self.take()
        self.assertNotEqual(first, current)
        self.assertEqual(first.read_bytes(), b"bad")
        self.assertEqual(bk.verify_snapshot(current), 2)

    def test_full_disk_no_partial_file_or_pruning(self):
        first = self.take()
        with patch.object(bk.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), \
                patch.object(bk, "_prune") as prune, self.assertRaises(OSError):
            self.take(NOW + timedelta(hours=1))
        prune.assert_not_called()
        self.assertEqual(self.snapshots(), [first])
        self.assertFalse(list(self.folder.glob("*.tmp")))
        self.assertEqual(bk.verify_snapshot(first), 1)

    def test_symlink_folder_rejected(self):
        target = self.root / "elsewhere"
        target.mkdir()
        try:
            self.folder.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("No symlink privileges")
        with self.assertRaises(ValueError):
            self.take()
        self.assertFalse(list(target.iterdir()))

    def test_timer_retries_and_redacts_errors(self):
        class Stop(Exception):
            pass
        receiver = Mock(side_effect=RuntimeError("private-test-value"))
        with patch.object(bk, "backup_once", side_effect=[
                OSError("private-test-value"), self.root / "snapshot.db"
        ]), patch.object(bk.time, "sleep", side_effect=[None, Stop]) as sleep, \
                self.assertLogs(bk.log, level="INFO") as logs, self.assertRaises(Stop):
            bk._run(self.live, receiver)
        receiver.assert_called_once_with(self.root / "snapshot.db")
        self.assertEqual(sleep.call_args_list[0].args, (300,))
        self.assertTrue(0 < sleep.call_args_list[1].args[0] <= 3600)
        self.assertNotIn("private-test-value", str(logs.output))


if __name__ == "__main__":
    unittest.main()
