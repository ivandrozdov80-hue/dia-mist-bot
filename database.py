"""SQLite persistence for the VK listener and scheduler."""

from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import random
import sqlite3
import threading

from config import FREE_HOOKAH_VISITS, PRIZES

logger = logging.getLogger(__name__)

# The first 15 fields match Google Sheets A:O in both database layouts.
GUEST_FIELDS = (
    "vk_id", "name", "phone", "birth", "created_at", "visits", "level", "status",
    "updated_at", "registration_step", "last_activity", "last_reminder",
    "visits_in_cycle", "free_visit_available", "agreement_given",
)


class Database:
    def __init__(self, db_path=None):
        require_data = db_path is None
        if require_data:
            folder = os.getenv("DATA_DIR") or Path(__file__).resolve().parent / "data"
            db_path = Path(folder).resolve() / "bot_data.db"
            if not db_path.is_file():
                raise FileNotFoundError(f"Отсутствует база гостей {db_path}")
        self.db_path = str(db_path)
        # mode=rw also protects against a missing mount between the check and open.
        target = db_path.as_uri() + "?mode=rw" if require_data else self.db_path
        self.conn = sqlite3.connect(target, uri=require_data, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.cursor = self.conn.cursor()
        try:
            self.conn.execute("PRAGMA trusted_schema = OFF")
            if require_data:
                if self.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("Повреждена база гостей")
                if not self.conn.execute("SELECT 1 FROM guests LIMIT 1").fetchone():
                    raise sqlite3.DatabaseError("Таблица гостей пуста")
            self._init_db()
        except Exception:
            self.conn.close()
            raise

    def _init_db(self):
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS guests (
                    vk_id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    phone TEXT,
                    birth TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    visits INTEGER DEFAULT 0,
                    level INTEGER DEFAULT 1,
                    status TEXT DEFAULT 'active',
                    updated_at TEXT,
                    registration_step INTEGER DEFAULT 0,
                    last_activity TEXT,
                    last_reminder TEXT,
                    visits_in_cycle INTEGER DEFAULT 0,
                    free_visit_available INTEGER DEFAULT 0,
                    agreement_given INTEGER DEFAULT 0,
                    command_counts TEXT DEFAULT '{}',
                    raffle_participations INTEGER DEFAULT 0,
                    free_visits_used INTEGER DEFAULT 0,
                    cycles_completed INTEGER DEFAULT 0,
                    awaiting_review INTEGER DEFAULT 0,
                    last_request_time TEXT
                )
            """)
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS visit_codes (
                    code INTEGER PRIMARY KEY,
                    vk_id INTEGER,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    expires_at TEXT,
                    used INTEGER DEFAULT 0
                )
            """)
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS raffles (
                    raffle_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    prize TEXT,
                    status TEXT DEFAULT 'active',
                    winner_id INTEGER,
                    end_at TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS raffle_participants (
                    raffle_id INTEGER,
                    vk_id INTEGER,
                    PRIMARY KEY (raffle_id, vk_id)
                )
            """)
            self._migrate()

    def _columns(self, table):
        return [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]

    def _migrate(self):
        # Preserve the August data, including unique participant pairs and code expiry.
        renames = [
            ("raffles", "id", "raffle_id"),
            ("raffle_participants", "user_id", "vk_id"),
            ("visit_codes", "guest_id", "vk_id"),
            ("visit_codes", "generated_at", "created_at"),
        ]
        for table, old, new in renames:
            columns = self._columns(table)
            if new not in columns:
                if old not in columns:
                    raise sqlite3.DatabaseError(f"Отсутствует поле {table}.{new}")
                self.conn.execute(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")

        additions = {
            "guests": {
                "agreement_given": "INTEGER DEFAULT 0",
                "awaiting_review": "INTEGER DEFAULT 0",
                "last_request_time": "TEXT",
                "command_counts": "TEXT DEFAULT '{}'",
                "raffle_participations": "INTEGER DEFAULT 0",
                "free_visits_used": "INTEGER DEFAULT 0",
                "cycles_completed": "INTEGER DEFAULT 0",
            },
            "raffles": {"end_at": "TEXT"},
            "visit_codes": {"expires_at": "TEXT"},
        }
        for table, fields in additions.items():
            columns = self._columns(table)
            for name, spec in fields.items():
                if name not in columns:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
        self.conn.execute("""
            UPDATE visit_codes SET expires_at = datetime(created_at, '+1 hour')
            WHERE expires_at IS NULL AND created_at IS NOT NULL
        """)
        columns = self._columns("guests")
        if not set(GUEST_FIELDS).issubset(columns):
            raise sqlite3.DatabaseError("Неполная схема таблицы гостей")
        self.guest_columns = GUEST_FIELDS + tuple(c for c in columns if c not in GUEST_FIELDS)
        self.guest_select = ", ".join(f'"{c}"' for c in self.guest_columns)

    # ==================== ГОСТИ ====================
    def add_guest(self, vk_id, name):
        try:
            with self.conn:
                self.cursor.execute("""
                    INSERT OR IGNORE INTO guests (vk_id, name, created_at, updated_at, registration_step)
                    VALUES (?, ?, ?, ?, 0)
                """, (vk_id, name, datetime.now().isoformat(), datetime.now().isoformat()))
            return True
        except Exception as e:
            logger.error(f"Ошибка добавления гостя: {e}")
            return False

    def get_guest(self, vk_id):
        return self.conn.execute(
            f"SELECT {self.guest_select} FROM guests WHERE vk_id = ?", (vk_id,)
        ).fetchone()

    def update_guest(self, vk_id, **kwargs):
        if not kwargs:
            return False
        if not set(kwargs).issubset(self.guest_columns):
            raise ValueError("Неизвестная колонка в таблице гостей")
        set_clause = ", ".join([f"{k} = ?" for k in kwargs.keys()])
        values = list(kwargs.values()) + [vk_id]
        with self.conn:
            self.cursor.execute(f"UPDATE guests SET {set_clause} WHERE vk_id = ?", values)
        return True

    def delete_guest(self, vk_id):
        with self.conn:
            self.cursor.execute("DELETE FROM guests WHERE vk_id = ?", (vk_id,))
        return self.cursor.rowcount > 0

    def get_all_guests(self):
        return self.conn.execute(f"SELECT {self.guest_select} FROM guests").fetchall()

    def update_activity(self, vk_id):
        now = datetime.now().isoformat()
        self.update_guest(vk_id, last_activity=now, updated_at=now)

    # ==================== ВИЗИТЫ ====================
    def get_last_request_time(self, vk_id):
        self.cursor.execute("SELECT last_request_time FROM guests WHERE vk_id = ?", (vk_id,))
        row = self.cursor.fetchone()
        if row:
            return row[0]
        return None

    def update_last_request_time(self, vk_id):
        self.update_guest(vk_id, last_request_time=datetime.now().isoformat())

    def use_free_visit(self, vk_id):
        guest = self.get_guest(vk_id)
        if not guest:
            return False
        free_available = self.get_guest_column_value(guest, 'free_visit_available')
        if free_available == 1:
            self.update_guest(vk_id, free_visit_available=0, visits_in_cycle=0)
            return True
        return False

    def increment_cycle(self, vk_id):
        guest = self.get_guest(vk_id)
        if not guest:
            return False
        visits_in_cycle = self.get_guest_column_value(guest, 'visits_in_cycle')
        new_visits_in_cycle = visits_in_cycle + 1
        if new_visits_in_cycle >= FREE_HOOKAH_VISITS:
            self.update_guest(vk_id, visits_in_cycle=0, free_visit_available=1)
            return True
        else:
            self.update_guest(vk_id, visits_in_cycle=new_visits_in_cycle)
            return False

    def get_cycle_info(self, vk_id):
        guest = self.get_guest(vk_id)
        if not guest:
            return (0, 0)
        return (self.get_guest_column_value(guest, 'visits_in_cycle'), self.get_guest_column_value(guest, 'free_visit_available'))

    def get_guest_column_value(self, guest, column_name):
        if guest is None or column_name not in self.guest_columns:
            return 0
        if isinstance(guest, sqlite3.Row):
            return guest[column_name]
        index = self.guest_columns.index(column_name)
        return guest[index] if index < len(guest) else 0

    def add_code(self, code, vk_id):
        now = datetime.now()
        expires = now + timedelta(hours=1)
        with self.conn:
            self.conn.execute("""
                INSERT INTO visit_codes (code, vk_id, created_at, expires_at, used)
                VALUES (?, ?, ?, ?, 0)
            """, (code, vk_id, now.isoformat(), expires.isoformat()))

    def get_valid_code(self, code):
        row = self.conn.execute("""
            SELECT code, vk_id FROM visit_codes
            WHERE code = ? AND used = 0 AND julianday(expires_at) > julianday(?)
        """, (code, datetime.now().isoformat())).fetchone()
        return tuple(row) if row is not None else None

    def mark_code_used(self, code):
        with self.conn:
            self.cursor.execute("UPDATE visit_codes SET used = 1 WHERE code = ?", (code,))

    # ==================== ОТЗЫВЫ ====================
    def set_awaiting_review(self, vk_id, awaiting):
        self.update_guest(vk_id, awaiting_review=1 if awaiting else 0)

    def get_awaiting_review(self, vk_id):
        guest = self.get_guest(vk_id)
        if not guest:
            return False
        return self.get_guest_column_value(guest, 'awaiting_review') == 1

    # ==================== РОЗЫГРЫШИ ====================
    def create_raffle(self, prize=None):
        if not prize:
            prize = random.choice(PRIZES)  # выбираем случайный из списка
        with self.conn:
            self.cursor.execute("""
                INSERT INTO raffles (prize, status, created_at)
                VALUES (?, 'active', ?)
            """, (prize, datetime.now().isoformat()))
        return self.cursor.lastrowid

    def get_active_raffle(self):
        self.cursor.execute("SELECT raffle_id, prize FROM raffles WHERE status = 'active' ORDER BY raffle_id DESC LIMIT 1")
        row = self.cursor.fetchone()
        if row:
            return (row[0], row[1])
        return None

    def get_raffle_participants(self, raffle_id):
        self.cursor.execute("SELECT vk_id FROM raffle_participants WHERE raffle_id = ?", (raffle_id,))
        rows = self.cursor.fetchall()
        return [r[0] for r in rows]

    def add_raffle_participant(self, raffle_id, vk_id):
        with self.conn:
            self.cursor.execute("""
                INSERT OR IGNORE INTO raffle_participants (raffle_id, vk_id)
                VALUES (?, ?)
            """, (raffle_id, vk_id))
        return self.cursor.rowcount > 0

    def is_raffle_participant(self, raffle_id, vk_id):
        self.cursor.execute("SELECT 1 FROM raffle_participants WHERE raffle_id = ? AND vk_id = ?", (raffle_id, vk_id))
        return self.cursor.fetchone() is not None

    def finish_raffle(self, raffle_id, winner_id):
        with self.conn:
            self.cursor.execute("""
                UPDATE raffles SET status = 'finished', winner_id = ?, end_at = ?
                WHERE raffle_id = ? AND status = 'active'
            """, (winner_id, datetime.now().isoformat(), raffle_id))

    def close(self):
        self.conn.close()


# The scheduler and VK listener must not share a cursor or a transaction.
_thread = threading.local()
_thread.db = Database()


def _current():
    if not hasattr(_thread, "db"):
        _thread.db = Database()
    return _thread.db


def __getattr__(name):
    if name in {"conn", "cursor"}:
        return getattr(_current(), name)
    raise AttributeError(name)


def get_guest(vk_id):
    return _current().get_guest(vk_id)

def add_guest(vk_id, name):
    return _current().add_guest(vk_id, name)

def update_guest(vk_id, **kwargs):
    return _current().update_guest(vk_id, **kwargs)

def delete_guest(vk_id):
    return _current().delete_guest(vk_id)

def get_all_guests():
    return _current().get_all_guests()

def update_activity(vk_id):
    return _current().update_activity(vk_id)

def get_last_request_time(vk_id):
    return _current().get_last_request_time(vk_id)

def update_last_request_time(vk_id):
    return _current().update_last_request_time(vk_id)

def use_free_visit(vk_id):
    return _current().use_free_visit(vk_id)

def increment_cycle(vk_id):
    return _current().increment_cycle(vk_id)

def get_cycle_info(vk_id):
    return _current().get_cycle_info(vk_id)

def add_code(code, vk_id):
    return _current().add_code(code, vk_id)

def get_valid_code(code):
    return _current().get_valid_code(code)

def mark_code_used(code):
    return _current().mark_code_used(code)

def set_awaiting_review(vk_id, awaiting):
    return _current().set_awaiting_review(vk_id, awaiting)

def get_awaiting_review(vk_id):
    return _current().get_awaiting_review(vk_id)

def create_raffle(prize=None):
    return _current().create_raffle(prize)

def get_active_raffle():
    return _current().get_active_raffle()

def get_raffle_participants(raffle_id):
    return _current().get_raffle_participants(raffle_id)

def add_raffle_participant(raffle_id, vk_id):
    return _current().add_raffle_participant(raffle_id, vk_id)

def is_raffle_participant(raffle_id, vk_id):
    return _current().is_raffle_participant(raffle_id, vk_id)

def finish_raffle(raffle_id, winner_id):
    return _current().finish_raffle(raffle_id, winner_id)

def get_guest_column_value(guest, column_name):
    return _current().get_guest_column_value(guest, column_name)
