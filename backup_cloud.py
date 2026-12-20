"""Суточная зашифрованная копия SQLite на отдельном листе Google."""

from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import secrets
import threading

from gspread.exceptions import WorksheetNotFound

from backup_codec import HEADER, TAB, encode_snapshot, inspect_row, public_id


log = logging.getLogger("DiaMistBot.backup")
_busy = threading.Lock()
_done = None


def _append(sheet_id, row):
    # stringValue сохраняет фрагменты шифротекста буквально.
    return {"appendCells": {
        "sheetId": sheet_id,
        "rows": [{"values": [{"userEnteredValue": {"stringValue": v}} for v in row]}],
        "fields": "userEnteredValue",
    }}


def _worksheet(book):
    try:
        sheet = book.worksheet(TAB)
    except WorksheetNotFound:
        # Один запрос создаёт лист вместе с меткой владения. Даже при потере
        # ответа не придётся перезаписывать существующий пустой лист.
        sheet_id = secrets.randbelow(2**31 - 1) + 1
        book.batch_update({"requests": [
            {"addSheet": {"properties": {
                "sheetId": sheet_id, "title": TAB,
                "gridProperties": {"rowCount": 32, "columnCount": 16},
            }}},
            _append(sheet_id, HEADER),
        ]})
        sheet = book.worksheet(TAB)
        if sheet.id != sheet_id:
            raise RuntimeError("Backup sheet changed")
    if sheet.index == 0:
        raise RuntimeError("First sheet reserved for guests")
    return sheet


def _read(sheet):
    rows = sheet.get(value_render_option="FORMULA", pad_values=False)
    if not rows or rows[0] != HEADER:
        raise ValueError("Unexpected backup header")
    return list(rows[1:])


def _store(book, path, pem, now):
    today, key_id = now.date(), public_id(pem)
    sheet = _worksheet(book)
    rows = _read(sheet)
    has_today = False
    expired = []
    for index, row in enumerate(rows, start=1):
        try:
            day, owner = inspect_row(row)
        except ValueError:
            log.warning("Google: пропущена посторонняя или повреждённая строка копий")
            continue
        if owner != key_id:
            continue
        if day == today:
            has_today = True
        if day <= today - timedelta(days=30):
            expired.append(index)

    if not has_today:
        row = encode_snapshot(path, pem, now)
        if inspect_row(row) != (today, key_id):
            raise ValueError("Invalid encrypted snapshot")
        requests = []
        if len(row) > sheet.col_count:
            requests.append({"appendDimension": {
                "sheetId": sheet.id, "dimension": "COLUMNS",
                "length": len(row) - sheet.col_count,
            }})
        requests.append(_append(sheet.id, row))
        book.batch_update({"requests": requests})
        rows.append(row)
        if _read(sheet) != rows:
            raise RuntimeError("Backup verification failed")

    if expired:
        # Повторно сверяем номер листа и содержимое перед удалением.
        current = book.worksheet(TAB)
        if current.id != sheet.id or current.index == 0 or _read(current) != rows:
            raise RuntimeError("Backup sheet changed")
        book.batch_update({"requests": [
            {"deleteDimension": {"range": {
                "sheetId": sheet.id, "dimension": "ROWS",
                "startIndex": i, "endIndex": i + 1,
            }}} for i in reversed(expired)
        ]})


def _worker(path):
    global _done
    try:
        key = path.parent.parent / "backup_public.pem"
        if key.is_symlink() or not key.is_file():
            raise FileNotFoundError("Missing backup public key")
        pem = key.read_bytes()
        public_id(pem)
        # Во время пересборки старый и новый процессы могут видеть один том.
        # У Google отдельная блокировка, чтобы не задерживать местные копии.
        with (path.parent / ".dia-mist-google.lock").open("a+b") as lock:
            if os.name == "posix":
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            from google_sheets import _get_spreadsheet
            now = datetime.now(timezone.utc)
            _store(_get_spreadsheet(), path, pem, now)
            _done = now.date()
            log.info("Google: суточная зашифрованная копия проверена")
    except Exception as exc:
        log.error("Google: сбой резервного копирования (%s), повтор со следующей копией",
                  type(exc).__name__)
    finally:
        _busy.release()


def submit(path):
    """Запустить максимум одну фоновую отправку после локальной проверки."""
    if not _busy.acquire(blocking=False):
        return
    if _done == datetime.now(timezone.utc).date():
        _busy.release()
        return
    try:
        worker = threading.Thread(target=_worker, args=(Path(path),),
                                  name="google-backup", daemon=True)
        worker.start()
        return worker
    except Exception:
        _busy.release()
        raise
