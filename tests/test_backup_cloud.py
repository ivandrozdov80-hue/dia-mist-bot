"""Проверки резервной вкладки без обращения к сети."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from gspread.exceptions import WorksheetNotFound


TAB = "DIA_MIST_Backup_v1"
HEADER = ["DIA_MIST_BACKUP_V1", "UTC", "KEY_ID", "SHA256", "CHUNKS", "PAYLOAD"]
NOW = datetime(2026, 1, 15, tzinfo=timezone.utc)
KEY = "a" * 16
PEM = b"public-test"


def row(age=0, owner=KEY):
    stamp = (NOW - timedelta(days=age)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ["DM1", stamp, owner, "c" * 64, "2", "+raw", "=raw"]


def inspect(data):
    if not data or data[0] != "DM1":
        raise ValueError
    return datetime.fromisoformat(data[1]).date(), data[2]


_spec = importlib.util.spec_from_file_location(
    "backup_cloud", Path(__file__).resolve().parents[1] / "backup_cloud.py")
cloud = importlib.util.module_from_spec(_spec)
_codec = Mock(TAB=TAB, HEADER=HEADER, inspect_row=inspect, public_id=lambda pem: KEY)
with patch.dict(sys.modules, backup_codec=_codec):
    _spec.loader.exec_module(cloud)


class Cloud(unittest.TestCase):
    def setUp(self):
        self.book = Mock()
        self.sheet = self.book.worksheet.return_value
        self.sheet.id = 42
        self.sheet.index = 2
        self.sheet.col_count = 6
        self.encode = self.enterContext(patch.object(cloud, "encode_snapshot", return_value=row()))
        self.enterContext(patch.object(cloud, "_done", None))
        self.enterContext(patch.object(cloud, "_busy", threading.Lock()))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = root / "backup_public.pem"
        self.key.write_bytes(PEM)
        self.path = root / "backups" / "snapshot.db"
        self.path.parent.mkdir()

    def store(self):
        cloud._store(self.book, self.path, PEM, NOW)

    def requests(self):
        return [r for call in self.book.batch_update.call_args_list
                for r in call.args[0]["requests"]]

    def test_create_and_verify(self):
        self.book.worksheet.side_effect = [WorksheetNotFound(TAB), self.sheet]
        self.sheet.get.side_effect = [[HEADER], [HEADER, row()]]
        with patch.object(cloud.secrets, "randbelow", return_value=41):
            self.store()
        create, header, extend, data = self.requests()
        props = create["addSheet"]["properties"]
        self.assertEqual(props["title"], TAB)
        self.assertNotIn("index", props)
        self.assertEqual(extend["appendDimension"]["length"], 1)
        for req, expected in ((header, HEADER), (data, row())):
            append = req["appendCells"]
            self.assertEqual(append["sheetId"], 42)
            self.assertEqual([v["userEnteredValue"]["stringValue"]
                              for v in append["rows"][0]["values"]], expected)
        self.assertEqual(self.sheet.get.call_count, 2)

    def test_refuse_guest_tab_and_wrong_header(self):
        for index, values in ((0, [HEADER]), (2, []), (2, [[]]), (2, [["other"]])):
            self.sheet.index = index
            self.sheet.get.return_value = values
            with self.assertRaises((ValueError, RuntimeError)):
                self.store()
        self.book.batch_update.assert_not_called()

    def test_prune_only_expired_matching_rows_after_readback(self):
        before = [HEADER, row(31), row(50, "b" * 16), row(30), row(29), ["foreign"]]
        after = before + [row()]
        self.sheet.get.side_effect = [before, after, after]
        with self.assertLogs(cloud.log, level="WARNING"):
            self.store()
        deletions = [r["deleteDimension"]["range"] for r in self.requests()
                     if "deleteDimension" in r]
        self.assertEqual(deletions, [
            {"sheetId": 42, "dimension": "ROWS", "startIndex": n, "endIndex": n+1}
            for n in (3, 1)])

    def test_no_prune_on_failed_verification_or_edit(self):
        before = [HEADER, row(30)]
        after = before + [row()]
        for reads in ([before, before + [row(1)]], [before, after, [HEADER, row()]]):
            self.sheet.get.side_effect = reads
            with self.assertRaises(RuntimeError):
                self.store()
        self.assertFalse(any("deleteDimension" in r for r in self.requests()))

    def test_restart_reuses_verified_today(self):
        self.sheet.get.return_value = [HEADER, row()]
        self.store()
        self.encode.assert_not_called()
        self.book.batch_update.assert_not_called()

    def test_missing_key_never_contacts_google(self):
        self.key.unlink()
        gs = Mock()
        with patch.dict(sys.modules, google_sheets=gs), self.assertLogs(cloud.log, level="ERROR"):
            cloud.submit(self.path).join(3)
        gs._get_spreadsheet.assert_not_called()
        self.assertIsNone(cloud._done)

    def test_background_retry_and_suppress_duplicates(self):
        gs = Mock()
        gs._get_spreadsheet.return_value = self.book
        self.sheet.get.side_effect = RuntimeError("private-test-value")
        wait, started = threading.Event(), threading.Event()

        def verify(*args, **kwargs):
            started.set()
            wait.wait(3)

        with patch.dict(sys.modules, google_sheets=gs):
            with self.assertLogs(cloud.log, level="ERROR") as err:
                cloud.submit(self.path).join(3)
            self.assertNotIn("private-test-value", str(err.output))
            self.assertIsNone(cloud._done)
            with patch.object(cloud, "_store", side_effect=verify) as store:
                worker = cloud.submit(self.path)
                self.assertTrue(started.wait(3))
                self.assertIsNone(cloud.submit(self.path))
                wait.set()
                worker.join(3)
                self.assertIsNone(cloud.submit(self.path))
                store.assert_called_once()
                self.assertEqual(store.call_args.args[2], PEM)
        self.assertEqual(gs._get_spreadsheet.call_count, 2)


if __name__ == "__main__":
    unittest.main()
