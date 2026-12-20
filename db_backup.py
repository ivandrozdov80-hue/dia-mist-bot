"""Автоматические проверенные копии SQLite в постоянной папке бота."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time


log = logging.getLogger("DiaMistBot.backup")
NAME = re.compile(r"dia-mist-([0-9]{8}T[0-9]{2}00Z)-([0-9a-f]{16})\.db")
STAMP = "%Y%m%dT%H00Z"


@contextmanager
def _lock(folder):
    # При пересборке два экземпляра могут временно видеть один том.
    path = folder / ".dia-mist.lock"
    if path.is_symlink():
        raise ValueError("Unexpected lock path")
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:16]


def verify_snapshot(path):
    """Проверить отдельный закрытый файл копии, вернуть количество карточек."""
    uri = Path(path).absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("Integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise sqlite3.DatabaseError("Foreign key check failed")
        guests = db.execute("SELECT COUNT(vk_id) FROM guests").fetchone()[0]
        if not guests:
            raise sqlite3.DatabaseError("Empty guest list")
        return guests


def _publish(source, folder, hour):
    fd, filename = tempfile.mkstemp(dir=folder, prefix=".dia-mist-", suffix=".tmp")
    os.close(fd)
    tmp = Path(filename)
    try:
        deadline = time.monotonic() + 60

        def check_timeout(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("SQLite backup timeout")

        # Онлайн-копирование включает подтверждённые записи из WAL.
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(tmp)) as dst:
                dst.execute("PRAGMA trusted_schema = OFF")
                src.backup(dst, pages=128, progress=check_timeout, sleep=0.1)
                dst.execute("PRAGMA journal_mode=DELETE").fetchone()
        verify_snapshot(tmp)
        with tmp.open("rb+") as f:
            os.fsync(f.fileno())
        final = folder / f"dia-mist-{hour:{STAMP}}-{_digest(tmp)}.db"
        # Уникальное имя и link исключают перезапись существующего файла.
        os.link(tmp, final)
        if os.name != "nt":
            directory = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return final
    finally:
        tmp.unlink(missing_ok=True)


def _snapshots(folder):
    for path in sorted(folder.iterdir(), reverse=True):
        match = NAME.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        try:
            hour = datetime.strptime(match[1], STAMP).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if _digest(path) == match[2]:
            yield hour, path
        else:
            log.warning("SQLite: пропущен файл с неверной контрольной суммой")


def _prune(folder, now):
    # Дневной срез может совпасть с часовым. При пропуске запуска держим
    # последние 48 доступных снимков, даже если они старше двух суток.
    days, hours = set(), set()
    for stamp, path in _snapshots(folder):
        if stamp > now:
            continue
        day = stamp.date()
        recent = len(hours) < 48 and stamp not in hours
        daily = day > now.date() - timedelta(days=30) and day not in days
        hours.add(stamp)
        days.add(day)
        if not (recent or daily):
            path.unlink()


def backup_once(db_file, *, now=None):
    """Создать или повторно проверить часовую копию, вернуть её Path."""
    source = Path(db_file).absolute()
    if source.is_symlink() or not source.is_file():
        raise FileNotFoundError("Expected SQLite source")
    folder = source.parent / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Unexpected backup directory")
    with _lock(folder):
        hour = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        hour = hour.replace(minute=0, second=0, microsecond=0)
        for stamp, path in _snapshots(folder):
            if stamp == hour:
                verify_snapshot(path)
                break
        else:
            path = _publish(source, folder, hour)
        try:
            _prune(folder, hour)
        except OSError as exc:
            log.warning("SQLite: не удалось убрать устаревшие копии (%s)", type(exc).__name__)
        return path


def _run(db_file, on_snapshot):
    while True:
        try:
            path = backup_once(db_file)
            log.info("SQLite: копия проверена, backups/%s", path.name)
        except Exception as exc:
            log.error("SQLite: сбой копирования (%s), повтор через 5 минут", type(exc).__name__)
            time.sleep(300)
            continue
        if on_snapshot:
            try:
                on_snapshot(path)
            except Exception as exc:
                log.error("SQLite: сбой передачи копии (%s)", type(exc).__name__)
        time.sleep(3600 - time.time() % 3600)


def start(db_file, *, on_snapshot=None):
    """Первый снимок при старте, следующие на границе каждого часа UTC."""
    worker = threading.Thread(target=_run, args=(db_file, on_snapshot),
                              name="sqlite-backup", daemon=True)
    worker.start()
    return worker
