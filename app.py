import base64
import hashlib
import heapq
import hmac
import html
import json
import logging
import os
import re
import smtplib
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATABASE_PATH = Path(
    os.environ.get("DATABASE_PATH") or ROOT / "data" / "reservations.sqlite3"
)
MAX_BODY_SIZE = 1_000_000
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TAIPEI_TIMEZONE = timezone(timedelta(hours=8))
DINING_DURATION = timedelta(minutes=90)
REMINDER_LEAD_TIME = timedelta(minutes=60)
WAITLIST_HOLD_DURATION = timedelta(minutes=10)
TABLES_BY_SIZE = {
    "雙人桌": 6,
    "四人桌": 6,
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def create_schema(connection):
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS drafts (
            user_id TEXT PRIMARY KEY,
            reservation_date TEXT NOT NULL DEFAULT '',
            reservation_time TEXT NOT NULL DEFAULT '',
            party_size INTEGER NOT NULL DEFAULT 0,
            email TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            stage TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            reservation_date TEXT NOT NULL,
            reservation_time TEXT NOT NULL,
            party_size INTEGER NOT NULL,
            email TEXT NOT NULL,
            table_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT '已確認',
            name TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS reservations_by_slot
            ON reservations(reservation_date, reservation_time, status);
        CREATE TABLE IF NOT EXISTS waitlist (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '',
            reservation_date TEXT NOT NULL,
            reservation_time TEXT NOT NULL,
            party_size INTEGER NOT NULL,
            table_type TEXT NOT NULL,
            table_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '候補中',
            offer_expires_at TEXT NOT NULL DEFAULT '',
            reservation_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS waitlist_by_slot
            ON waitlist(reservation_date, reservation_time, table_type, status, created_at);
        CREATE INDEX IF NOT EXISTS waitlist_by_phone
            ON waitlist(phone, status, reservation_date);
        CREATE TABLE IF NOT EXISTS pending_confirmations (
            user_id TEXT PRIMARY KEY,
            reservation_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reminders (
            reservation_id TEXT PRIMARY KEY,
            due_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT '待提醒',
            sent_at TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS reminders_by_status_due
            ON reminders(status, due_at);
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT '',
            recipient TEXT NOT NULL,
            message TEXT NOT NULL,
            reservation_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            sent_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ticket_counters (
            prefix TEXT PRIMARY KEY,
            next_value INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS processed_events (
            event_id TEXT PRIMARY KEY,
            reply_token TEXT,
            reply_text TEXT,
            delivered INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    draft_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(drafts)").fetchall()
    }
    for column, definition in (
        ("reservation_date", "TEXT NOT NULL DEFAULT ''"),
        ("reservation_time", "TEXT NOT NULL DEFAULT ''"),
        ("party_size", "INTEGER NOT NULL DEFAULT 0"),
        ("email", "TEXT NOT NULL DEFAULT ''"),
        ("name", "TEXT NOT NULL DEFAULT ''"),
        ("phone", "TEXT NOT NULL DEFAULT ''"),
        ("stage", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in draft_columns:
            connection.execute(f"ALTER TABLE drafts ADD COLUMN {column} {definition}")
    reservation_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(reservations)").fetchall()
    }
    for column, definition in (
        ("name", "TEXT NOT NULL DEFAULT ''"),
        ("phone", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in reservation_columns:
            connection.execute(f"ALTER TABLE reservations ADD COLUMN {column} {definition}")
    connection.execute(
        """CREATE INDEX IF NOT EXISTS reservations_by_phone
           ON reservations(phone, status, reservation_date)"""
    )
    waitlist_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(waitlist)").fetchall()
    }
    if "email" not in waitlist_columns:
        connection.execute("ALTER TABLE waitlist ADD COLUMN email TEXT NOT NULL DEFAULT ''")
    notification_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(notifications)").fetchall()
    }
    if "reservation_date" not in notification_columns:
        connection.execute(
            "ALTER TABLE notifications ADD COLUMN reservation_date TEXT NOT NULL DEFAULT ''"
        )


def connect_database():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


@contextmanager
def database():
    connection = connect_database()
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
    finally:
        connection.close()


def initialize_database():
    connection = connect_database()
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        with connection:
            create_schema(connection)
            RESERVATION_STRUCTURES.rebuild(connection)
    finally:
        connection.close()


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def now_in_taipei(connection=None):
    if connection is not None:
        row = connection.execute(
            "SELECT value FROM app_state WHERE key = 'simulated_now'"
        ).fetchone()
        if row:
            return datetime.fromisoformat(row["value"]).astimezone(TAIPEI_TIMEZONE)
    return datetime.now(TAIPEI_TIMEZONE)


def today_in_taipei(connection=None):
    return now_in_taipei(connection).date()


class ReservationStructures:
    def __init__(self):
        self.lock = threading.RLock()
        self.reservations_by_id = {}
        self.reservation_ids_by_phone = defaultdict(set)
        self.waitlists_by_id = {}
        self.waitlist_ids_by_phone = defaultdict(set)
        self.waitlist_ids_by_user = defaultdict(set)
        self.waitlist_queues = defaultdict(deque)
        self.reminder_heap = []
        self.waitlist_offer_heap = []

    @staticmethod
    def queue_key(entry):
        return (
            entry["reservation_date"],
            entry["reservation_time"],
            entry["table_type"],
        )

    def rebuild(self, connection):
        with self.lock:
            self.reservations_by_id.clear()
            self.reservation_ids_by_phone.clear()
            self.waitlists_by_id.clear()
            self.waitlist_ids_by_phone.clear()
            self.waitlist_ids_by_user.clear()
            self.waitlist_queues.clear()
            self.reminder_heap.clear()
            self.waitlist_offer_heap.clear()
            for row in connection.execute("SELECT * FROM reservations").fetchall():
                item = dict(row)
                self.reservations_by_id[item["id"]] = item
                if item.get("phone"):
                    self.reservation_ids_by_phone[item["phone"]].add(item["id"])
            rows = connection.execute(
                """SELECT * FROM waitlist
                   WHERE status IN ('候補中', '保留中')
                   ORDER BY created_at, id"""
            ).fetchall()
            for row in rows:
                item = dict(row)
                self.waitlists_by_id[item["id"]] = item
                self.waitlist_ids_by_phone[item["phone"]].add(item["id"])
                if item["user_id"]:
                    self.waitlist_ids_by_user[item["user_id"]].add(item["id"])
                if item["status"] == "候補中":
                    self.waitlist_queues[self.queue_key(item)].append(item["id"])
                elif item["status"] == "保留中":
                    heapq.heappush(
                        self.waitlist_offer_heap,
                        (item["offer_expires_at"], item["id"]),
                    )
            for row in connection.execute(
                "SELECT reservation_id, due_at FROM reminders WHERE status = '待提醒'"
            ).fetchall():
                heapq.heappush(
                    self.reminder_heap, (row["due_at"], row["reservation_id"])
                )

    def add_reservation(self, reservation):
        item = dict(reservation)
        self.reservations_by_id[item["id"]] = item
        if item.get("phone"):
            self.reservation_ids_by_phone[item["phone"]].add(item["id"])

    def update_reservation(self, reservation_id, **changes):
        item = self.reservations_by_id.get(reservation_id)
        if item:
            item.update(changes)

    def add_waitlist(self, entry):
        item = dict(entry)
        self.waitlists_by_id[item["id"]] = item
        self.waitlist_ids_by_phone[item["phone"]].add(item["id"])
        if item["user_id"]:
            self.waitlist_ids_by_user[item["user_id"]].add(item["id"])
        self.waitlist_queues[self.queue_key(item)].append(item["id"])

    def update_waitlist(self, waitlist_id, **changes):
        item = self.waitlists_by_id.get(waitlist_id)
        if item:
            item.update(changes)
            if item["status"] not in {"候補中", "保留中"}:
                self.waitlist_ids_by_phone[item["phone"]].discard(waitlist_id)
                self.waitlist_ids_by_user[item["user_id"]].discard(waitlist_id)

    def add_reminder(self, reservation_id, due_at):
        heapq.heappush(self.reminder_heap, (due_at, reservation_id))

    def add_waitlist_offer(self, waitlist_id, expires_at):
        heapq.heappush(self.waitlist_offer_heap, (expires_at, waitlist_id))


RESERVATION_STRUCTURES = ReservationStructures()


def taipei_datetime(reservation_date, reservation_time):
    return datetime.combine(
        date.fromisoformat(reservation_date),
        datetime.strptime(reservation_time, "%H:%M").time(),
        tzinfo=TAIPEI_TIMEZONE,
    )


def reservation_time_error(reservation_date, reservation_time):
    try:
        booking_start = taipei_datetime(reservation_date, reservation_time)
    except (TypeError, ValueError):
        return "時間格式錯誤，請使用 HH:MM，例如：12:00。"

    sessions = (
        (datetime.strptime("11:30", "%H:%M").time(), datetime.strptime("14:30", "%H:%M").time()),
        (datetime.strptime("17:00", "%H:%M").time(), datetime.strptime("20:00", "%H:%M").time()),
    )
    for opening, closing in sessions:
        session_start = datetime.combine(booking_start.date(), opening, tzinfo=TAIPEI_TIMEZONE)
        session_end = datetime.combine(booking_start.date(), closing, tzinfo=TAIPEI_TIMEZONE)
        if session_start <= booking_start < session_end:
            if booking_start + DINING_DURATION <= session_end:
                return None
            latest_start = (session_end - DINING_DURATION).strftime("%H:%M")
            return (
                f"這個時段太接近打烊，需保留 90 分鐘用餐時間。"
                f"此餐期最晚入座時間為 {latest_start}。"
            )
    return "無法符合營業時間：營業時段為 11:30–14:30、17:00–20:00。"


def find_available_table(connection, reservation_date, reservation_time, party_size):
    table_prefix = "雙人桌" if party_size <= 2 else "四人桌"
    requested_start = taipei_datetime(reservation_date, reservation_time)
    requested_end = requested_start + DINING_DURATION
    reservations = connection.execute(
        """SELECT reservation_time, table_name FROM reservations
           WHERE reservation_date = ? AND status = '已確認'""",
        (reservation_date,),
    ).fetchall()
    holds = connection.execute(
        """SELECT reservation_time, table_name FROM waitlist
           WHERE reservation_date = ? AND status = '保留中'""",
        (reservation_date,),
    ).fetchall()
    occupied_tables = set()
    for reservation in [*reservations, *holds]:
        existing_start = taipei_datetime(reservation_date, reservation["reservation_time"])
        existing_end = existing_start + DINING_DURATION
        if existing_start < requested_end and existing_end > requested_start:
            occupied_tables.add(reservation["table_name"])

    for number in range(1, TABLES_BY_SIZE[table_prefix] + 1):
        table_name = f"{table_prefix}-{number}"
        if table_name not in occupied_tables:
            return table_name
    return None


def reservations_for_date(connection, selected_date):
    rows = connection.execute(
        """SELECT id, reservation_date, reservation_time, party_size,
                  email, table_name, status, created_at, name, phone
           FROM reservations
           WHERE reservation_date = ?
           ORDER BY reservation_time, table_name""",
        (selected_date,),
    ).fetchall()
    return [dict(row) for row in rows]


def dashboard_for_date(connection, selected_date):
    reservation_rows = reservations_for_date(connection, selected_date)
    waitlist_rows = [
        dict(row)
        for row in connection.execute(
            """SELECT id, name, phone, reservation_date, reservation_time,
                      party_size, table_type, table_name, status, offer_expires_at
               FROM waitlist WHERE reservation_date = ?
               ORDER BY reservation_time, table_type, created_at""",
            (selected_date,),
        ).fetchall()
    ]
    notification_rows = [
        dict(row)
        for row in connection.execute(
            """SELECT recipient, message, status, created_at
               FROM notifications WHERE reservation_date = ?
               ORDER BY id DESC LIMIT 100""",
            (selected_date,),
        ).fetchall()
    ]
    occupancy = {}
    for row in reservation_rows:
        if row["status"] != "已確認":
            continue
        table_type = row["table_name"].split("-", 1)[0]
        key = (row["reservation_time"], table_type)
        occupancy[key] = occupancy.get(key, 0) + 1
    for row in waitlist_rows:
        if row["status"] != "保留中":
            continue
        key = (row["reservation_time"], row["table_type"])
        occupancy[key] = occupancy.get(key, 0) + 1
    return {
        "reservation_date": selected_date,
        "rows": reservation_rows,
        "waitlist": waitlist_rows,
        "notifications": notification_rows,
        "occupancy": [
            {
                "reservation_time": reservation_time,
                "table_type": table_type,
                "used": used,
                "total": TABLES_BY_SIZE[table_type],
            }
            for (reservation_time, table_type), used in sorted(occupancy.items())
        ],
        "simulated_now": now_in_taipei(connection).isoformat(timespec="minutes"),
        "simulation_enabled": connection.execute(
            "SELECT 1 FROM app_state WHERE key = 'simulated_now'"
        ).fetchone()
        is not None,
    }


def clear_fake_test_data(connection, selected_date):
    test_phones = [
        f"090000000{number}" for number in range(1, 10)
    ]
    placeholders = ",".join("?" for _ in test_phones)
    reservation_rows = connection.execute(
        f"""SELECT id FROM reservations
            WHERE reservation_date = ? AND phone IN ({placeholders})""",
        [selected_date, *test_phones],
    ).fetchall()
    reservation_ids = [row["id"] for row in reservation_rows]
    waitlist_rows = connection.execute(
        f"""SELECT id FROM waitlist
            WHERE reservation_date = ? AND phone IN ({placeholders})""",
        [selected_date, *test_phones],
    ).fetchall()
    waitlist_ids = [row["id"] for row in waitlist_rows]
    if reservation_ids:
        connection.executemany(
            "DELETE FROM reminders WHERE reservation_id = ?",
            [(reservation_id,) for reservation_id in reservation_ids],
        )
        connection.executemany(
            "DELETE FROM reservations WHERE id = ?",
            [(reservation_id,) for reservation_id in reservation_ids],
        )
    if waitlist_ids:
        connection.executemany(
            "DELETE FROM waitlist WHERE id = ?",
            [(waitlist_id,) for waitlist_id in waitlist_ids],
        )
    connection.execute(
        f"""DELETE FROM drafts WHERE reservation_date = ?
            AND phone IN ({placeholders})""",
        [selected_date, *test_phones],
    )
    pending_rows = connection.execute(
        "SELECT user_id, reservation_json FROM pending_confirmations"
    ).fetchall()
    test_phone_set = set(test_phones)
    for row in pending_rows:
        try:
            pending = json.loads(row["reservation_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if (
            pending.get("reservation_date") == selected_date
            and normalize_phone(pending.get("phone", "")) in test_phone_set
        ):
            connection.execute(
                "DELETE FROM pending_confirmations WHERE user_id = ?",
                (row["user_id"],),
            )
    notification_rows = connection.execute(
        """SELECT id, recipient FROM notifications
           WHERE reservation_date = ?""",
        (selected_date,),
    ).fetchall()
    for row in notification_rows:
        normalized_recipient = normalize_phone(row["recipient"])
        if any(phone in normalized_recipient for phone in test_phones):
            connection.execute(
                "DELETE FROM notifications WHERE id = ?", (row["id"],)
            )
    return len(reservation_ids), len(waitlist_ids)


def normalize_phone(value):
    return re.sub(r"\D", "", value)


def parse_fields(text, reference_date=None):
    fields = {}
    date_match = re.search(r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})", text)
    if date_match:
        fields["reservation_date"] = f"{int(date_match.group(1))}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}"
    elif "明天" in text:
        fields["reservation_date"] = (
            (reference_date or today_in_taipei()) + timedelta(days=1)
        ).isoformat()
    elif "後天" in text:
        fields["reservation_date"] = (
            (reference_date or today_in_taipei()) + timedelta(days=2)
        ).isoformat()
    elif "今天" in text:
        fields["reservation_date"] = (
            reference_date or today_in_taipei()
        ).isoformat()

    time_match = re.search(
        r"(上午|早上|下午|晚上|傍晚|中午)?\s*(\d{1,2})[:：點時](\d{0,2})",
        text,
    )
    if time_match:
        hour = int(time_match.group(2))
        minute = int(time_match.group(3)) if time_match.group(3) else 0
        if time_match.group(1) in {"下午", "晚上", "傍晚", "中午"} and hour < 12:
            hour += 12
        elif time_match.group(1) in {"上午", "早上"} and hour == 12:
            hour = 0
        fields["reservation_time"] = f"{hour:02d}:{minute:02d}"
    else:
        time_match = re.search(r"\b(\d{1,2}):(\d{2})\b", text)
        if time_match:
            fields["reservation_time"] = f"{int(time_match.group(1)):02d}:{time_match.group(2)}"

    party_match = re.search(r"(?:人數|幾位|幾人)\s*[:：]?\s*(\d{1,2})\s*(?:位|人)?", text)
    if not party_match:
        party_match = re.search(r"\b(\d{1,2})\s*(?:位|人)\b", text)
    if party_match:
        fields["party_size"] = int(party_match.group(1))

    email_match = re.search(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    if email_match:
        fields["email"] = email_match.group(0)

    date_label = re.search(r"日期\s*[:：]\s*([^\s;；]+)", text)
    if date_label:
        value = date_label.group(1).replace("/", "-")
        parts = value.split("-")
        if len(parts) == 3:
            try:
                fields["reservation_date"] = (
                    f"{int(parts[0])}-{int(parts[1]):02d}-{int(parts[2]):02d}"
                )
            except ValueError:
                fields["reservation_date"] = value
    time_label = re.search(r"時間\s*[:：]\s*(\d{1,2})[:：點時]?(\d{0,2})", text)
    if time_label:
        hour = int(time_label.group(1))
        minute = int(time_label.group(2)) if time_label.group(2) else 0
        fields["reservation_time"] = f"{hour:02d}:{minute:02d}"
    party_label = re.search(r"人數\s*[:：]\s*(\d{1,2})", text)
    if party_label:
        fields["party_size"] = int(party_label.group(1))
    email_label = re.search(r"(?:Email|EMAIL|email|信箱)\s*[:：]\s*([^\s;；]+)", text)
    if email_label:
        fields["email"] = email_label.group(1)
    name_match = re.search(r"(?:姓名|名字)\s*[:：]\s*([^;；\s]+)", text)
    if name_match:
        fields["name"] = name_match.group(1)
    phone_match = re.search(r"(?:電話|手機)\s*[:：]\s*([0-9+\-()\s]+)", text)
    if phone_match:
        fields["phone"] = normalize_phone(phone_match.group(1))
    return fields


def missing_fields(draft):
    labels = (
        ("name", "姓名"),
        ("phone", "電話"),
        ("reservation_date", "日期"),
        ("reservation_time", "時間"),
        ("party_size", "人數"),
        ("email", "Email"),
    )
    return [label for key, label in labels if not draft.get(key)]


def save_draft(connection, user_id, draft):
    connection.execute(
        """INSERT INTO drafts(
             user_id, reservation_date, reservation_time, party_size, email,
             name, phone, stage, updated_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
             reservation_date = excluded.reservation_date,
             reservation_time = excluded.reservation_time,
             party_size = excluded.party_size,
             email = excluded.email,
             name = excluded.name,
             phone = excluded.phone,
             stage = excluded.stage,
             updated_at = excluded.updated_at""",
        (
            user_id,
            draft["reservation_date"],
            draft["reservation_time"],
            draft["party_size"],
            draft["email"],
            draft.get("name", ""),
            draft.get("phone", ""),
            draft.get("stage", ""),
            now_utc(),
        ),
    )


def next_ticket(connection, prefix):
    row = connection.execute(
        "SELECT next_value FROM ticket_counters WHERE prefix = ?", (prefix,)
    ).fetchone()
    if row is None:
        value = 1
        connection.execute(
            "INSERT INTO ticket_counters(prefix, next_value) VALUES (?, ?)",
            (prefix, 2),
        )
    else:
        value = row["next_value"]
        connection.execute(
            "UPDATE ticket_counters SET next_value = ? WHERE prefix = ?",
            (value + 1, prefix),
        )
    return f"{prefix}{value:04d}"


def add_notification(connection, user_id, recipient, message, reservation_date=""):
    connection.execute(
        """INSERT INTO notifications(
             user_id, recipient, message, reservation_date, status, created_at
           ) VALUES (?, ?, ?, ?, ?, ?)""",
        (
            user_id or "",
            recipient,
            message,
            reservation_date,
            "待推播" if user_id else "網頁通知（無 LINE 帳號）",
            now_utc(),
        ),
    )


def register_reminder(connection, structures, reservation):
    due_at = (
        taipei_datetime(
            reservation["reservation_date"], reservation["reservation_time"]
        )
        - REMINDER_LEAD_TIME
    ).isoformat()
    connection.execute(
        """INSERT OR REPLACE INTO reminders(reservation_id, due_at, status, sent_at)
           VALUES (?, ?, '待提醒', '')""",
        (reservation["id"], due_at),
    )
    structures.add_reminder(reservation["id"], due_at)


def overlapping_booking(connection, structures, phone, reservation_date, reservation_time):
    requested_start = taipei_datetime(reservation_date, reservation_time)
    for reservation_id in structures.reservation_ids_by_phone.get(phone, ()):
        reservation = structures.reservations_by_id.get(reservation_id)
        if not reservation or reservation["status"] != "已確認":
            continue
        if reservation["reservation_date"] != reservation_date:
            continue
        existing_start = taipei_datetime(
            reservation["reservation_date"], reservation["reservation_time"]
        )
        if abs(existing_start - requested_start) < DINING_DURATION:
            return reservation
    for waitlist_id in structures.waitlist_ids_by_phone.get(phone, ()):
        entry = structures.waitlists_by_id.get(waitlist_id)
        if not entry or entry["status"] not in {"候補中", "保留中"}:
            continue
        if entry["reservation_date"] != reservation_date:
            continue
        existing_start = taipei_datetime(
            entry["reservation_date"], entry["reservation_time"]
        )
        if abs(existing_start - requested_start) < DINING_DURATION:
            return entry
    return None


def create_reservation(
    connection,
    structures,
    user_id,
    draft,
    *,
    skip_duplicate_check=False,
    assigned_table=None,
):
    try:
        reservation_date = date.fromisoformat(draft["reservation_date"])
    except (TypeError, ValueError):
        return "日期格式錯誤，請使用 YYYY-MM-DD，例如：2026-12-24"
    if reservation_date < now_in_taipei(connection).date():
        return "此日期已過，請選擇今天或未來的日期。"
    time_error = reservation_time_error(
        draft["reservation_date"], draft["reservation_time"]
    )
    if time_error:
        return time_error
    party_size = int(draft["party_size"]) if str(draft["party_size"]).isdigit() else 0
    if party_size < 1 or party_size > 4:
        return "無法符合人數：最多可預約 4 人；超過 4 人請分開訂位。"
    if not EMAIL_PATTERN.match(draft["email"].strip()):
        return "Email 格式錯誤，請提供有效的 Email 地址。"
    if not 8 <= len(normalize_phone(draft["phone"])) <= 15:
        return "電話格式錯誤，請輸入 8 到 15 位數字。"

    draft = dict(draft)
    draft["phone"] = normalize_phone(draft["phone"])
    if not skip_duplicate_check:
        conflict = overlapping_booking(
            connection,
            structures,
            draft["phone"],
            draft["reservation_date"],
            draft["reservation_time"],
        )
        if conflict:
            connection.execute(
                """INSERT INTO pending_confirmations(user_id, reservation_json, created_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     reservation_json = excluded.reservation_json,
                     created_at = excluded.created_at""",
                (user_id, json.dumps(draft, ensure_ascii=False), now_utc()),
            )
            return (
                f"這支電話在 {draft['reservation_date']} 已有 "
                f"{conflict['reservation_time']} 的訂位或候補"
                f"（{conflict['id']}，{conflict['party_size']} 人），"
                "和這次時間重疊。要再訂一筆請回覆「確認」；不需要請回覆「取消」。"
            )

    table_name = assigned_table or find_available_table(
        connection,
        draft["reservation_date"],
        draft["reservation_time"],
        party_size,
    )
    if not table_name:
        draft["stage"] = "等待候補選擇"
        save_draft(connection, user_id, draft)
        table_type = "雙人桌" if party_size <= 2 else "四人桌"
        return (
            f"很抱歉，{draft['reservation_date']} {draft['reservation_time']} "
            f"{table_type}已客滿。要登記候補請回覆「候補」，不需要請回覆「取消」。"
        )

    reservation_id = next_ticket(connection, "R")
    reservation = {
        "id": reservation_id,
        "user_id": user_id,
        "reservation_date": draft["reservation_date"],
        "reservation_time": draft["reservation_time"],
        "party_size": party_size,
        "email": draft["email"].strip(),
        "table_name": table_name,
        "status": "已確認",
        "name": draft["name"].strip(),
        "phone": draft["phone"],
        "created_at": now_utc(),
    }
    connection.execute(
        """INSERT INTO reservations(
             id, user_id, reservation_date, reservation_time, party_size, email,
             table_name, status, name, phone, created_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, '已確認', ?, ?, ?)""",
        (
            reservation["id"],
            reservation["user_id"],
            reservation["reservation_date"],
            reservation["reservation_time"],
            reservation["party_size"],
            reservation["email"],
            reservation["table_name"],
            reservation["name"],
            reservation["phone"],
            reservation["created_at"],
        ),
    )
    connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM pending_confirmations WHERE user_id = ?", (user_id,))
    structures.add_reservation(reservation)
    register_reminder(connection, structures, reservation)
    return (
        f"已預約成功！訂位編號：{reservation_id}\n"
        f"姓名：{reservation['name']}\n"
        f"日期：{reservation['reservation_date']}\n"
        f"時間：{reservation['reservation_time']}\n"
        f"人數：{party_size}人\n"
        f"桌位：{table_name}"
    )


def enqueue_waitlist(connection, structures, user_id, draft):
    table_type = "雙人桌" if int(draft["party_size"]) <= 2 else "四人桌"
    waitlist_id = next_ticket(connection, "W")
    entry = {
        "id": waitlist_id,
        "user_id": user_id,
        "name": draft["name"].strip(),
        "phone": normalize_phone(draft["phone"]),
        "email": draft["email"].strip(),
        "reservation_date": draft["reservation_date"],
        "reservation_time": draft["reservation_time"],
        "party_size": int(draft["party_size"]),
        "table_type": table_type,
        "table_name": "",
        "status": "候補中",
        "offer_expires_at": "",
        "reservation_id": "",
        "created_at": now_utc(),
    }
    connection.execute(
        """INSERT INTO waitlist(
             id, user_id, name, phone, email, reservation_date, reservation_time,
             party_size, table_type, status, created_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '候補中', ?)""",
        (
            entry["id"],
            entry["user_id"],
            entry["name"],
            entry["phone"],
            entry["email"],
            entry["reservation_date"],
            entry["reservation_time"],
            entry["party_size"],
            entry["table_type"],
            entry["created_at"],
        ),
    )
    connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
    structures.add_waitlist(entry)
    position = len(structures.waitlist_queues[structures.queue_key(entry)])
    return f"候補編號 {waitlist_id}，目前第 {position} 位。"


def remove_waitlist_from_queue(structures, entry):
    queue = structures.waitlist_queues[structures.queue_key(entry)]
    try:
        queue.remove(entry["id"])
    except ValueError:
        pass


def offer_next_waiter(
    connection, structures, reservation_date, reservation_time, table_type,
    table_name, current_time,
):
    key = (reservation_date, reservation_time, table_type)
    queue = structures.waitlist_queues[key]
    while queue:
        waitlist_id = queue.popleft()
        entry = structures.waitlists_by_id.get(waitlist_id)
        if not entry or entry["status"] != "候補中":
            continue
        expires_at = (current_time + WAITLIST_HOLD_DURATION).isoformat()
        connection.execute(
            """UPDATE waitlist SET status = '保留中', table_name = ?,
               offer_expires_at = ? WHERE id = ? AND status = '候補中'""",
            (table_name, expires_at, waitlist_id),
        )
        structures.update_waitlist(
            waitlist_id,
            status="保留中",
            table_name=table_name,
            offer_expires_at=expires_at,
        )
        structures.add_waitlist_offer(waitlist_id, expires_at)
        add_notification(
            connection,
            entry["user_id"],
            f"{entry['name']}（{entry['phone']}）",
            f"{reservation_date} {reservation_time} 有空位，已為你保留"
            f"{table_name}，請在 10 分鐘內回覆「確認」，逾時將讓給下一位。",
            reservation_date,
        )
        return waitlist_id
    return None


def finish_waitlist_offer(connection, structures, entry, current_time):
    if datetime.fromisoformat(entry["offer_expires_at"]) <= current_time:
        return "候補保留已逾時，請重新登記候補。"
    booking = {
        "name": entry["name"],
        "phone": entry["phone"],
        "email": entry["email"],
        "reservation_date": entry["reservation_date"],
        "reservation_time": entry["reservation_time"],
        "party_size": entry["party_size"],
    }
    reply = create_reservation(
        connection,
        structures,
        entry["user_id"],
        booking,
        skip_duplicate_check=True,
        assigned_table=entry["table_name"],
    )
    if not reply.startswith("已預約成功"):
        return reply
    reservation_id = re.search(r"訂位編號：(R\d+)", reply).group(1)
    connection.execute(
        """UPDATE waitlist SET status = '已遞補', reservation_id = ?
           WHERE id = ?""",
        (reservation_id, entry["id"]),
    )
    structures.update_waitlist(
        entry["id"], status="已遞補", reservation_id=reservation_id
    )
    add_notification(
        connection,
        entry["user_id"],
        f"{entry['name']}（{entry['phone']}）",
        f"候補遞補成功，訂位編號 {reservation_id}，"
        f"{entry['reservation_date']} {entry['reservation_time']}，"
        f"{entry['table_name']}。",
        entry["reservation_date"],
    )
    return (
        f"候補已確認，訂位成功！訂位編號：{reservation_id}\n"
        f"日期：{entry['reservation_date']} {entry['reservation_time']}\n"
        f"桌位：{entry['table_name']}"
    )


def release_waitlist_offer(connection, structures, entry, current_time, status, message):
    connection.execute(
        "UPDATE waitlist SET status = ? WHERE id = ?",
        (status, entry["id"]),
    )
    structures.update_waitlist(entry["id"], status=status)
    add_notification(
        connection,
        entry["user_id"],
        f"{entry['name']}（{entry['phone']}）",
        message,
        entry["reservation_date"],
    )
    offer_next_waiter(
        connection,
        structures,
        entry["reservation_date"],
        entry["reservation_time"],
        entry["table_type"],
        entry["table_name"],
        current_time,
    )


def expire_waitlist_offers(connection, structures, current_time):
    now_key = current_time.isoformat()
    while (
        structures.waitlist_offer_heap
        and structures.waitlist_offer_heap[0][0] <= now_key
    ):
        expires_at, waitlist_id = heapq.heappop(
            structures.waitlist_offer_heap
        )
        entry = structures.waitlists_by_id.get(waitlist_id)
        if (
            not entry
            or entry["status"] != "保留中"
            or entry["offer_expires_at"] != expires_at
        ):
            continue
        release_waitlist_offer(
            connection,
            structures,
            entry,
            current_time,
            "已逾時",
            "候補保留時間已到，保留已取消。",
        )


def process_due_reminders(connection, structures, current_time):
    sent = []
    now_key = current_time.isoformat()
    while structures.reminder_heap and structures.reminder_heap[0][0] <= now_key:
        _, reservation_id = heapq.heappop(structures.reminder_heap)
        reminder = connection.execute(
            "SELECT status FROM reminders WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        if not reminder or reminder["status"] != "待提醒":
            continue
        reservation = connection.execute(
            """SELECT * FROM reservations WHERE id = ? AND status = '已確認'""",
            (reservation_id,),
        ).fetchone()
        if not reservation:
            connection.execute(
                "UPDATE reminders SET status = '已作廢' WHERE reservation_id = ?",
                (reservation_id,),
            )
            continue
        item = dict(reservation)
        message = (
            f"用餐提醒：{item['reservation_date']} {item['reservation_time']}，"
            f"{item['party_size']}人，桌位 {item['table_name']}。"
        )
        add_notification(
            connection,
            item["user_id"],
            f"{item['name']}（{item['phone']}）",
            message,
            item["reservation_date"],
        )
        connection.execute(
            """UPDATE reminders SET status = '已排入通知', sent_at = ?
               WHERE reservation_id = ?""",
            (current_time.isoformat(), reservation_id),
        )
        sent.append(reservation_id)
    return sent


def cancel_reservation(connection, structures, reservation_id, requesting_user=""):
    reservation = structures.reservations_by_id.get(reservation_id)
    if not reservation or reservation["status"] != "已確認":
        return "查無此訂位，或訂位已取消。"
    if (
        requesting_user
        and reservation["user_id"]
        and reservation["user_id"] != requesting_user
    ):
        return "查無此訂位。"
    connection.execute(
        "UPDATE reservations SET status = '已取消' WHERE id = ?",
        (reservation_id,),
    )
    connection.execute(
        """UPDATE reminders SET status = '已作廢'
           WHERE reservation_id = ? AND status = '待提醒'""",
        (reservation_id,),
    )
    structures.update_reservation(reservation_id, status="已取消")
    table_type = "雙人桌" if reservation["party_size"] <= 2 else "四人桌"
    promoted = offer_next_waiter(
        connection,
        structures,
        reservation["reservation_date"],
        reservation["reservation_time"],
        table_type,
        reservation["table_name"],
        now_in_taipei(connection),
    )
    if promoted:
        candidate = structures.waitlists_by_id[promoted]
        extra = (
            f"已通知候補 {promoted}（{candidate['name']}）保留空位，"
            "請於 10 分鐘內回覆「確認」。"
        )
    else:
        extra = "目前沒有候補，已釋出桌位。"
    return f"訂位 {reservation_id} 已取消。{extra}"


def find_reservation_for_query(connection, structures, identifier):
    if identifier.startswith("R"):
        reservation = structures.reservations_by_id.get(identifier)
        return [reservation] if reservation else []
    phone = normalize_phone(identifier)
    reservation_ids = structures.reservation_ids_by_phone.get(phone, set())
    return [
        structures.reservations_by_id[item_id]
        for item_id in sorted(reservation_ids)
        if item_id in structures.reservations_by_id
    ]


def process_message(connection, user_id, text, structures=None):
    structures = structures or ReservationStructures()
    if not structures.reservations_by_id and not structures.waitlists_by_id:
        structures.rebuild(connection)
    normalized = text.strip()
    current_time = now_in_taipei(connection)
    expire_waitlist_offers(connection, structures, current_time)
    process_due_reminders(connection, structures, current_time)

    if normalized.lower() in {"help", "說明", "幫助", "使用說明"}:
        return (
            "請提供姓名、電話、日期、時間、人數和 Email。\n"
            "範例：姓名：測試01；電話：0900-000-001；日期：2026-12-24；"
            "時間：18:00；人數：2；Email：p01@example.test\n"
            "指令：查詢 R0001／電話、取消 R0001、查詢 W0001、取消候補 W0001。"
        )

    held_ids = sorted(structures.waitlist_ids_by_user.get(user_id, ()))
    held_entry = next(
        (
            structures.waitlists_by_id[item_id]
            for item_id in held_ids
            if structures.waitlists_by_id[item_id]["status"] == "保留中"
        ),
        None,
    )
    if normalized == "確認" and held_entry:
        return finish_waitlist_offer(
            connection, structures, held_entry, current_time
        )
    if normalized in {"放棄", "取消"} and held_entry and normalized == "放棄":
        release_waitlist_offer(
            connection,
            structures,
            held_entry,
            current_time,
            "已放棄",
            "你已放棄候補保留。",
        )
        return "候補保留已放棄，已通知下一位候補。"

    pending = connection.execute(
        "SELECT reservation_json FROM pending_confirmations WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if normalized == "確認" and pending:
        draft = json.loads(pending["reservation_json"])
        connection.execute(
            "DELETE FROM pending_confirmations WHERE user_id = ?", (user_id,)
        )
        return create_reservation(
            connection,
            structures,
            user_id,
            draft,
            skip_duplicate_check=True,
        )
    if normalized == "取消" and pending:
        connection.execute(
            "DELETE FROM pending_confirmations WHERE user_id = ?", (user_id,)
        )
        connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
        return "已取消這筆待確認的訂位；原本的訂位不受影響。"

    command = re.fullmatch(r"(查詢|取消候補)\s+(W\d{4,})", normalized)
    if command:
        waitlist_id = command.group(2)
        entry = structures.waitlists_by_id.get(waitlist_id)
        if not entry:
            row = connection.execute(
                "SELECT * FROM waitlist WHERE id = ?", (waitlist_id,)
            ).fetchone()
            entry = dict(row) if row else None
        if not entry or (
            entry["user_id"] and entry["user_id"] != user_id
        ):
            return "查無此候補資料。"
        if command.group(1) == "取消候補":
            if entry["status"] == "候補中":
                remove_waitlist_from_queue(structures, entry)
                connection.execute(
                    "UPDATE waitlist SET status = '已取消' WHERE id = ?",
                    (waitlist_id,),
                )
                structures.update_waitlist(waitlist_id, status="已取消")
                return f"候補 {waitlist_id} 已取消。"
            if entry["status"] == "保留中":
                release_waitlist_offer(
                    connection,
                    structures,
                    entry,
                    current_time,
                    "已放棄",
                    "你已放棄候補保留。",
                )
                return f"候補 {waitlist_id} 已取消，已通知下一位候補。"
            return f"候補 {waitlist_id} 目前狀態：{entry['status']}。"
        if entry["status"] == "候補中":
            queue = structures.waitlist_queues[structures.queue_key(entry)]
            position = list(queue).index(waitlist_id) + 1 if waitlist_id in queue else 0
            return f"候補 {waitlist_id}：{entry['reservation_date']} {entry['reservation_time']}，目前第 {position} 位。"
        return f"候補 {waitlist_id} 目前狀態：{entry['status']}。"

    command = re.fullmatch(r"(查詢|取消)\s+(R\d{4,})", normalized)
    if command and command.group(1) == "取消":
        return cancel_reservation(
            connection, structures, command.group(2), user_id
        )
    if command and command.group(1) == "查詢":
        reservations = find_reservation_for_query(
            connection, structures, command.group(2)
        )
        reservations = [
            row for row in reservations
            if not row["user_id"] or row["user_id"] == user_id
        ]
        if not reservations:
            return "查無此訂位。"
        return "\n".join(
            f"{row['id']}｜{row['name']}｜{row['reservation_date']} "
            f"{row['reservation_time']}｜{row['party_size']}人｜"
            f"{row['table_name']}｜{row['status']}"
            for row in reservations
        )
    if normalized.startswith("查詢 "):
        identifier = normalized[3:].strip()
        reservations = find_reservation_for_query(
            connection, structures, identifier
        )
        reservations = [
            row for row in reservations
            if not row["user_id"] or row["user_id"] == user_id
        ]
        if not reservations:
            return "查無此訂位。"
        return "\n".join(
            f"{row['id']}｜{row['name']}｜{row['reservation_date']} "
            f"{row['reservation_time']}｜{row['party_size']}人｜"
            f"{row['table_name']}｜{row['status']}"
            for row in reservations
        )
    if normalized.startswith("取消 "):
        return "請輸入「取消 R0001」取消訂位，或「取消候補 W0001」取消候補。"

    if normalized in {"取消", "重來", "取消訂位"}:
        connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
        return "已取消這筆尚未完成的訂位資料。"
    if normalized in {"我的訂位", "訂位紀錄"}:
        reservation_ids = structures.reservation_ids_by_phone
        del reservation_ids
        rows = connection.execute(
            """SELECT id, reservation_date, reservation_time, party_size,
                      table_name, status
               FROM reservations WHERE user_id = ? AND status = '已確認'
               ORDER BY created_at DESC LIMIT 10""",
            (user_id,),
        ).fetchall()
        if not rows:
            return "目前還沒有已確認的訂位。"
        return "你最近的訂位：\n" + "\n".join(
            f"{row['id']}｜{row['reservation_date']} {row['reservation_time']}｜"
            f"{row['party_size']}人｜{row['table_name']}"
            for row in rows
        )

    current = connection.execute(
        """SELECT reservation_date, reservation_time, party_size, email,
                  name, phone, stage FROM drafts WHERE user_id = ?""",
        (user_id,),
    ).fetchone()
    draft = dict(current) if current else {
        "reservation_date": "",
        "reservation_time": "",
        "party_size": 0,
        "email": "",
        "name": "",
        "phone": "",
        "stage": "",
    }
    if normalized in {"候補", "登記候補", "加入候補", "要候補"}:
        if draft.get("stage") != "等待候補選擇":
            return "目前沒有等待登記候補的訂位資料，請先提供完整訂位資訊。"
        return enqueue_waitlist(connection, structures, user_id, draft)

    draft.update(
        parse_fields(normalized, reference_date=current_time.date())
    )
    missing = missing_fields(draft)
    if missing:
        save_draft(connection, user_id, draft)
        return (
            f"缺少以下資訊：{'、'.join(missing)}。\n"
            "請補充：姓名、電話、日期、時間、人數、Email。"
        )
    save_draft(connection, user_id, draft)
    if normalized in {"取消", "重來", "取消訂位"}:
        connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
        return "已取消這筆尚未完成的訂位資料。"
    return create_reservation(connection, structures, user_id, draft)


def verify_signature(body, signature, channel_secret):
    if not signature:
        return False
    digest = hmac.new(
        channel_secret.encode("utf-8"), body, hashlib.sha256
    ).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


def reply_to_line(reply_token, text, access_token):
    body = json.dumps(
        {
            "replyToken": reply_token,
            "messages": [{"type": "text", "text": text}],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        "https://api.line.me/v2/bot/message/reply",
        data=body,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"LINE reply returned HTTP {response.status}")
    except HTTPError as error:
        raise RuntimeError(f"LINE reply returned HTTP {error.code}") from None
    except URLError:
        raise RuntimeError("Could not reach the LINE Messaging API") from None


def push_to_line(user_id, text, access_token):
    body = json.dumps(
        {"to": user_id, "messages": [{"type": "text", "text": text}]},
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        "https://api.line.me/v2/bot/message/push",
        data=body,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"LINE push returned HTTP {response.status}")
    except HTTPError as error:
        raise RuntimeError(f"LINE push returned HTTP {error.code}") from None
    except URLError:
        raise RuntimeError("Could not reach the LINE Messaging API") from None


def dispatch_notifications(connection, access_token):
    if not access_token:
        return
    rows = connection.execute(
        """SELECT id, user_id, message FROM notifications
           WHERE status = '待推播' ORDER BY id"""
    ).fetchall()
    for row in rows:
        try:
            push_to_line(row["user_id"], row["message"], access_token)
        except RuntimeError as error:
            logging.error("LINE push failed: %s", error)
            connection.execute(
                "UPDATE notifications SET status = '推播失敗' WHERE id = ?",
                (row["id"],),
            )
        else:
            connection.execute(
                """UPDATE notifications SET status = '已推播', sent_at = ?
                   WHERE id = ?""",
                (now_utc(), row["id"]),
            )


def set_simulated_time(connection, structures, value):
    try:
        current_time = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("時間格式需為 YYYY-MM-DDTHH:MM") from None
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=TAIPEI_TIMEZONE)
    else:
        current_time = current_time.astimezone(TAIPEI_TIMEZONE)
    current_time = current_time.replace(second=0, microsecond=0)
    connection.execute(
        """INSERT INTO app_state(key, value) VALUES ('simulated_now', ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (current_time.isoformat(),),
    )
    expire_waitlist_offers(connection, structures, current_time)
    sent = process_due_reminders(connection, structures, current_time)
    return current_time, sent


def clear_simulated_time(connection):
    connection.execute("DELETE FROM app_state WHERE key = 'simulated_now'")


def notification_worker(access_token):
    while True:
        try:
            with RESERVATION_STRUCTURES.lock:
                with database() as connection:
                    current_time = now_in_taipei(connection)
                    expire_waitlist_offers(
                        connection, RESERVATION_STRUCTURES, current_time
                    )
                    process_due_reminders(
                        connection, RESERVATION_STRUCTURES, current_time
                    )
                    dispatch_notifications(connection, access_token)
        except (OSError, sqlite3.Error):
            logging.exception("Scheduled notification check failed.")
        time.sleep(5)


def build_reply(connection, event, structures=None):
    source = event.get("source") or {}
    if not isinstance(source, dict) or source.get("type") != "user" or not source.get("userId"):
        return "請以一對一聊天私訊助理，避免在群組中分享訂位資料。"
    user_id = source["userId"]
    if event.get("type") == "follow":
        return (
            "你好！我是餐廳訂位助理。請傳送日期、時間、人數和 Email；"
            "並提供姓名和電話。營業時段為 11:30–14:30、17:00–20:00；"
            "每筆用餐 90 分鐘。輸入「說明」查看格式。"
        )
    message = event.get("message") or {}
    if not isinstance(message, dict):
        return "訊息格式無法辨識，請傳送文字訂位資訊。"
    if message.get("type") != "text":
        return None
    text = message.get("text", "")
    if not isinstance(text, str):
        return "訊息格式無法辨識，請傳送文字訂位資訊。"
    return process_message(connection, user_id, text, structures)


def process_event(connection, event, structures=None):
    event_id = event.get("webhookEventId")
    if event_id:
        previous = connection.execute(
            """SELECT reply_token, reply_text, delivered
               FROM processed_events WHERE event_id = ?""",
            (event_id,),
        ).fetchone()
        if previous:
            if previous["delivered"]:
                return None
            return previous["reply_token"], previous["reply_text"], event_id

    reply_text = build_reply(connection, event, structures)
    reply_token = event.get("replyToken")
    if event_id:
        connection.execute(
            """INSERT INTO processed_events
               (event_id, reply_token, reply_text, delivered, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                event_id,
                reply_token if reply_text else None,
                reply_text,
                0 if reply_text and reply_token else 1,
                now_utc(),
            ),
        )
        connection.execute(
            """DELETE FROM processed_events WHERE event_id NOT IN
               (SELECT event_id FROM processed_events
                ORDER BY created_at DESC LIMIT 2000)"""
        )
    if reply_text and reply_token:
        return reply_token, reply_text, event_id
    return None


def send_notification_email(recipient, subject, body):
    host = os.environ.get("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "587"))
    username = os.environ.get("SMTP_USERNAME")
    password = os.environ.get("SMTP_PASSWORD")
    sender = os.environ.get("SMTP_FROM", username or "")
    if not host or not sender:
        raise RuntimeError("SMTP_HOST and SMTP_FROM (or SMTP_USERNAME) are not configured.")

    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    with smtplib.SMTP(host, port, timeout=15) as smtp:
        smtp.ehlo()
        smtp.starttls()
        if username:
            smtp.login(username, password or "")
        smtp.send_message(message)


ADMIN_PAGE = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>餐廳訂位後台</title>
<style>
body{margin:0;background:#f4f6f3;font:15px/1.6 system-ui,-apple-system,"Microsoft JhengHei",sans-serif;color:#1f2937}
.wrap{max-width:1180px;margin:auto;padding:24px}h1{margin:0 0 8px}.note{color:#526273;margin:0 0 18px}
.filter,.toolbar{display:flex;align-items:end;gap:10px;flex-wrap:wrap;margin:18px 0}
label{display:grid;gap:4px;font-weight:700}input,button{font:inherit;border:1px solid #cbd5df;border-radius:8px;padding:9px 11px}
button{background:#087f5b;border-color:#087f5b;color:#fff;font-weight:700;cursor:pointer}.secondary{background:#fff;color:#087f5b}
.danger{background:#9f2d2d;border-color:#9f2d2d}.grid{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.box{background:#fff;border:1px solid #dfe6df;border-radius:12px;padding:14px 18px;min-width:150px}.box strong{display:block;font-size:24px}
.table-wrap{overflow-x:auto;margin:10px 0 24px}table{width:100%;border-collapse:collapse;background:#fff}
th,td{padding:9px;border-bottom:1px solid #e7ece8;text-align:left;white-space:nowrap}th{background:#edf4ef}
#status,#clockStatus{min-height:24px;color:#526273}.empty{color:#64748b}.section{margin-top:24px}
@media(max-width:600px){.wrap{padding:14px}th,td{padding:7px;font-size:12px}}
</style>
</head>
<body>
<main class="wrap">
  <h1>餐廳訂位後台</h1>
  <p class="note">雙人桌與四人桌各 6 張；每筆用餐 90 分鐘。此頁的通知紀錄也會顯示沒有 LINE 帳號的測試資料通知。</p>
  <section class="section">
    <h2>模擬時間（測試提醒與候補保留用）</h2>
    <div class="toolbar">
      <label for="simulatedTime">模擬日期時間<input id="simulatedTime" type="datetime-local"></label>
      <button id="setTime">設定模擬時間並處理到期事件</button>
      <button id="useRealTime" class="secondary">改回即時時間</button>
    </div>
    <p id="clockStatus" aria-live="polite"></p>
  </section>
  <form id="dateFilter" class="filter">
    <label for="reservationDate">訂位日期<input id="reservationDate" type="date" required></label>
    <button type="submit">查詢日期</button>
    <button id="clearTestData" type="button" class="danger">清除所選日期 P01–P09 測試資料</button>
  </form>
  <div class="grid">
    <div class="box">雙人桌總數<strong>6 張</strong></div>
    <div class="box">四人桌總數<strong>6 張</strong></div>
    <div class="box">所選日期訂位<strong id="total">0 筆</strong></div>
  </div>
  <p id="status" aria-live="polite"></p>
  <section class="section"><h2>訂位與桌位使用</h2><div class="table-wrap">
    <table><thead><tr><th>訂位編號</th><th>姓名</th><th>電話</th><th>日期</th><th>時間</th><th>人數</th><th>桌位</th><th>狀態</th><th>操作</th></tr></thead><tbody id="rows"></tbody></table>
  </div></section>
  <section class="section"><h2>候補佇列與保留中</h2><div class="table-wrap">
    <table><thead><tr><th>候補編號</th><th>姓名</th><th>電話</th><th>時間</th><th>桌型</th><th>狀態</th><th>保留到期</th></tr></thead><tbody id="waitlistRows"></tbody></table>
  </div></section>
  <section class="section"><h2>桌位使用摘要</h2><div class="table-wrap">
    <table><thead><tr><th>時間</th><th>桌型</th><th>已使用／保留</th></tr></thead><tbody id="occupancyRows"></tbody></table>
  </div></section>
  <section class="section"><h2>通知紀錄</h2><div class="table-wrap">
    <table><thead><tr><th>時間</th><th>對象</th><th>內容</th><th>狀態</th></tr></thead><tbody id="notificationRows"></tbody></table>
  </div></section>
</main>
<script>
const dateInput=document.getElementById('reservationDate');
const simInput=document.getElementById('simulatedTime');
const today=new Date();
dateInput.value=new Date(today.getTime()-today.getTimezoneOffset()*60000).toISOString().slice(0,10);
function addCell(row,value){const cell=document.createElement('td');cell.textContent=value||'—';row.append(cell)}
function emptyRow(body,columns,message){const row=document.createElement('tr');const cell=document.createElement('td');cell.colSpan=columns;cell.className='empty';cell.textContent=message;row.append(cell);body.append(row)}
async function requestJson(url,options={}){const response=await fetch(url,options);const data=await response.json();if(!response.ok)throw new Error(data.error||'要求失敗');return data}
async function loadDashboard(){
  const status=document.getElementById('status'),rows=document.getElementById('rows');
  status.textContent='正在載入資料…';rows.replaceChildren();
  const data=await requestJson(`/admin/api/dashboard?date=${encodeURIComponent(dateInput.value)}`);
  document.getElementById('total').textContent=`${data.rows.filter(item=>item.status==='已確認').length} 筆`;
  if(!data.rows.length)emptyRow(rows,9,'這一天沒有訂位資料。');
  for(const item of data.rows){
    const row=document.createElement('tr');
    for(const value of [item.id,item.name,item.phone,item.reservation_date,item.reservation_time,`${item.party_size} 人`,item.table_name,item.status])addCell(row,value);
    const action=document.createElement('td');
    if(item.status==='已確認'){
      const cancel=document.createElement('button');cancel.type='button';cancel.textContent='取消訂位';cancel.className='danger';
      cancel.addEventListener('click',()=>cancelReservation(item.id));action.append(cancel);
      const email=document.createElement('button');email.type='button';email.textContent='傳送 Email';email.className='secondary';email.addEventListener('click',()=>sendEmail(item.id));action.append(email);
    }else action.textContent='—';
    row.append(action);rows.append(row);
  }
  const waits=document.getElementById('waitlistRows');waits.replaceChildren();
  if(!data.waitlist.length)emptyRow(waits,7,'沒有候補或保留中的資料。');
  for(const item of data.waitlist){const row=document.createElement('tr');for(const value of [item.id,item.name,item.phone,`${item.reservation_date} ${item.reservation_time}`,item.table_type,item.status,item.offer_expires_at])addCell(row,value);waits.append(row)}
  const occupancy=document.getElementById('occupancyRows');occupancy.replaceChildren();
  if(!data.occupancy.length)emptyRow(occupancy,3,'尚無桌位使用資料。');
  for(const item of data.occupancy){const row=document.createElement('tr');for(const value of [item.reservation_time,item.table_type,`${item.used}/${item.total}`])addCell(row,value);occupancy.append(row)}
  const notices=document.getElementById('notificationRows');notices.replaceChildren();
  if(!data.notifications.length)emptyRow(notices,4,'尚無通知紀錄。');
  for(const item of data.notifications){const row=document.createElement('tr');for(const value of [item.created_at,item.recipient,item.message,item.status])addCell(row,value);notices.append(row)}
  simInput.value=data.simulated_now.slice(0,16);
  document.getElementById('clockStatus').textContent=`目前時間：${data.simulated_now.replace('T',' ')}（${data.simulation_enabled?'模擬時間':'即時時間'}）`;
  status.textContent=`目前顯示 ${dateInput.value}；候補、保留、取消狀態與通知紀錄已載入。`;
}
async function cancelReservation(id){if(!confirm(`確定取消訂位 ${id}？這會觸發候補遞補。`))return;try{const data=await requestJson('/admin/api/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});alert(data.message);await loadDashboard()}catch(error){alert(error.message)}}
async function sendEmail(id){if(!confirm('確定要對顧客寄送訂位 Email？'))return;try{const data=await requestJson('/admin/api/send-email',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});alert(data.message);await loadDashboard()}catch(error){alert(error.message)}}
document.getElementById('dateFilter').addEventListener('submit',event=>{event.preventDefault();loadDashboard().catch(error=>{document.getElementById('status').textContent=error.message})});
document.getElementById('setTime').addEventListener('click',async()=>{try{const data=await requestJson('/admin/api/clock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({value:simInput.value})});document.getElementById('clockStatus').textContent=`模擬時間已設為 ${data.current_time}；新增提醒 ${data.reminders_processed} 筆。`;await loadDashboard()}catch(error){document.getElementById('clockStatus').textContent=error.message}});
document.getElementById('useRealTime').addEventListener('click',async()=>{try{await requestJson('/admin/api/clock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clear:true})});await loadDashboard()}catch(error){document.getElementById('clockStatus').textContent=error.message}});
document.getElementById('clearTestData').addEventListener('click',async()=>{if(!confirm(`只清除 ${dateInput.value} 的 P01–P09 假資料及其提醒／通知，確定嗎？`))return;try{const data=await requestJson('/admin/api/test/reset',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({date:dateInput.value})});alert(`已清除 ${data.reservations_removed} 筆訂位、${data.waitlist_removed} 筆候補。`);await loadDashboard()}catch(error){alert(error.message)}});
loadDashboard().catch(error=>{document.getElementById('status').textContent=`載入失敗：${error.message}`});
</script>
</body>
</html>"""


def serve():
    channel_secret = os.environ.get("LINE_CHANNEL_SECRET")
    access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    if not channel_secret or not access_token:
        raise RuntimeError(
            "Set LINE_CHANNEL_SECRET and LINE_CHANNEL_ACCESS_TOKEN before starting."
        )
    initialize_database()
    threading.Thread(
        target=notification_worker,
        args=(access_token,),
        daemon=True,
        name="reservation-notification-worker",
    ).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format_string, *args):
            logging.info("%s - %s", self.address_string(), format_string % args)

        def send_json(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def read_json_payload(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_json(400, {"error": "Invalid content length"})
                return None
            if length <= 0 or length > MAX_BODY_SIZE:
                self.send_json(413, {"error": "Request body is missing or too large"})
                return None
            body = self.rfile.read(length)
            if len(body) != length:
                self.send_json(400, {"error": "Incomplete request body"})
                return None
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.send_json(400, {"error": "Invalid JSON request"})
                return None
            if not isinstance(payload, dict):
                self.send_json(400, {"error": "Request body must be a JSON object"})
                return None
            return payload

        @staticmethod
        def valid_date(value):
            try:
                if not isinstance(value, str) or not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}", value
                ):
                    return False
                date.fromisoformat(value)
                return True
            except ValueError:
                return False

        def is_admin(self):
            password = os.environ.get("ADMIN_PASSWORD")
            if not password:
                return False
            authorization = self.headers.get("Authorization", "")
            if not authorization.startswith("Basic "):
                return False
            try:
                credentials = base64.b64decode(
                    authorization.split(" ", 1)[1]
                ).decode("utf-8")
                _, supplied = credentials.split(":", 1)
            except (ValueError, UnicodeDecodeError):
                return False
            return hmac.compare_digest(supplied, password)

        def require_admin(self):
            if not os.environ.get("ADMIN_PASSWORD"):
                self.send_json(503, {"error": "Admin dashboard password is not configured"})
                return False
            if self.is_admin():
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Restaurant Reservation Admin"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/health":
                try:
                    with database() as db:
                        db.execute("SELECT 1").fetchone()
                    self.send_json(200, {"status": "ok"})
                except sqlite3.Error:
                    logging.exception("Health check could not access the database.")
                    self.send_json(500, {"status": "error"})
                return
            if path in {"/", "/line-assistant.html"}:
                page = (ROOT / "line-assistant.html").read_text(encoding="utf-8")
                add_friend_url = html.escape(
                    os.environ.get("LINE_ADD_FRIEND_URL", ""), quote=True
                )
                page = page.replace("__LINE_ADD_FRIEND_URL__", add_friend_url)
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/admin":
                if not self.require_admin():
                    return
                body = ADMIN_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/admin/api/reservations":
                if not self.require_admin():
                    return
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                selected_date = query.get("date", [today_in_taipei().isoformat()])[0]
                try:
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", selected_date):
                        raise ValueError
                    date.fromisoformat(selected_date)
                except ValueError:
                    self.send_json(400, {"error": "Date must use YYYY-MM-DD format"})
                    return
                with database() as db:
                    data = reservations_for_date(db, selected_date)
                self.send_json(200, {
                    "reservation_date": selected_date,
                    "rows": data,
                    "total": len(data),
                })
                return
            if path == "/admin/api/dashboard":
                if not self.require_admin():
                    return
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                selected_date = query.get("date", [today_in_taipei().isoformat()])[0]
                if not self.valid_date(selected_date):
                    self.send_json(400, {"error": "Date must use YYYY-MM-DD format"})
                    return
                with database() as db:
                    data = dashboard_for_date(db, selected_date)
                self.send_json(200, data)
                return
            self.send_json(404, {"error": "Not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path in {
                "/admin/api/send-email",
                "/admin/api/cancel",
                "/admin/api/clock",
                "/admin/api/test/reset",
            } and not self.require_admin():
                return
            if path == "/admin/api/clock":
                payload = self.read_json_payload()
                if payload is None:
                    return
                try:
                    with RESERVATION_STRUCTURES.lock:
                        with database() as db:
                            if payload.get("clear") is True:
                                clear_simulated_time(db)
                                current_time = now_in_taipei(db)
                                reminders_processed = []
                            else:
                                current_time, reminders_processed = set_simulated_time(
                                    db,
                                    RESERVATION_STRUCTURES,
                                    payload.get("value"),
                                )
                            dispatch_notifications(db, access_token)
                except ValueError as error:
                    self.send_json(400, {"error": str(error)})
                    return
                self.send_json(
                    200,
                    {
                        "current_time": current_time.isoformat(timespec="minutes"),
                        "reminders_processed": len(reminders_processed),
                    },
                )
                return
            if path == "/admin/api/cancel":
                payload = self.read_json_payload()
                if payload is None:
                    return
                reservation_id = payload.get("id")
                if not isinstance(reservation_id, str):
                    self.send_json(400, {"error": "Reservation id is required"})
                    return
                try:
                    with RESERVATION_STRUCTURES.lock:
                        with database() as db:
                            message = cancel_reservation(
                                db,
                                RESERVATION_STRUCTURES,
                                reservation_id,
                            )
                            if not message.startswith("訂位 ") or " 已取消。" not in message:
                                self.send_json(404, {"error": message})
                                return
                            dispatch_notifications(db, access_token)
                except sqlite3.Error:
                    logging.exception("Admin cancellation failed.")
                    self.send_json(500, {"error": "Could not cancel reservation"})
                    return
                self.send_json(200, {"message": message})
                return
            if path == "/admin/api/test/reset":
                payload = self.read_json_payload()
                if payload is None:
                    return
                selected_date = payload.get("date")
                if not self.valid_date(selected_date):
                    self.send_json(400, {"error": "Date must use YYYY-MM-DD format"})
                    return
                try:
                    with RESERVATION_STRUCTURES.lock:
                        with database() as db:
                            reservations_removed, waitlist_removed = (
                                clear_fake_test_data(db, selected_date)
                            )
                        with database() as db:
                            RESERVATION_STRUCTURES.rebuild(db)
                except sqlite3.Error:
                    logging.exception("Test data reset failed.")
                    self.send_json(500, {"error": "Could not clear test data"})
                    return
                self.send_json(
                    200,
                    {
                        "reservations_removed": reservations_removed,
                        "waitlist_removed": waitlist_removed,
                    },
                )
                return
            if path == "/admin/api/send-email":
                payload = self.read_json_payload()
                if payload is None:
                    return
                reservation_id = payload.get("id")
                with database() as db:
                    row = db.execute(
                        """SELECT reservation_date, reservation_time, party_size,
                                  email, table_name FROM reservations
                           WHERE id = ? AND status = '已確認'""",
                        (reservation_id,),
                    ).fetchone()
                if not row:
                    self.send_json(404, {"error": "Reservation not found"})
                    return
                notification = (
                    "親愛的顧客您好，\n\n"
                    "您的訂位已確認：\n"
                    f"日期：{row['reservation_date']}\n"
                    f"時間：{row['reservation_time']}\n"
                    f"人數：{row['party_size']}人\n"
                    f"桌位：{row['table_name']}\n\n"
                    "期待您的蒞臨。"
                )
                try:
                    send_notification_email(
                        row["email"],
                        "餐廳訂位確認通知",
                        notification,
                    )
                except (RuntimeError, smtplib.SMTPException, OSError) as error:
                    logging.error("Email notification failed: %s", error)
                    self.send_json(500, {"error": "Email notification failed"})
                    return
                self.send_json(200, {"message": "已傳送 Email 通知"})
                return
            if path != "/webhook":
                self.send_json(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_json(400, {"error": "Invalid content length"})
                return
            if length <= 0 or length > MAX_BODY_SIZE:
                self.send_json(413, {"error": "Request body is missing or too large"})
                return
            body = self.rfile.read(length)
            if len(body) != length:
                self.send_json(400, {"error": "Incomplete request body"})
                return
            if not verify_signature(
                body, self.headers.get("x-line-signature"), channel_secret
            ):
                self.send_json(401, {"error": "Invalid LINE signature"})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Webhook payload must be a JSON object.")
                events = payload.get("events")
                if (
                    not isinstance(events, list)
                    or not all(isinstance(event, dict) for event in events)
                ):
                    raise ValueError("Webhook payload must contain an events array.")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                self.send_json(400, {"error": str(error)})
                return

            try:
                for event in events:
                    with RESERVATION_STRUCTURES.lock:
                        with database() as db:
                            reply = process_event(
                                db, event, RESERVATION_STRUCTURES
                            )
                    if reply:
                        reply_token, reply_text, event_id = reply
                        try:
                            reply_to_line(reply_token, reply_text, access_token)
                        except RuntimeError as error:
                            logging.error("LINE reply failed: %s", error)
                            self.send_json(502, {"error": "Could not reply through LINE"})
                            return
                        if event_id:
                            with database() as db:
                                db.execute(
                                    """UPDATE processed_events
                                       SET delivered = 1, reply_token = NULL
                                       WHERE event_id = ?""",
                                    (event_id,),
                                )
                with RESERVATION_STRUCTURES.lock:
                    with database() as db:
                        dispatch_notifications(db, access_token)
                self.send_json(200, {"status": "ok"})
            except (sqlite3.Error, OSError, ValueError) as error:
                logging.error("Webhook processing failed: %s", type(error).__name__)
                self.send_json(500, {"error": "Webhook processing failed"})

    port = int(os.environ.get("PORT", "3000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    logging.info("LINE restaurant reservation assistant listening on port %s", port)
    server.serve_forever()


if __name__ == "__main__":
    serve()
