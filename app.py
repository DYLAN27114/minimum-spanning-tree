import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import smtplib
import sqlite3
import uuid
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
DINING_DURATION = timedelta(hours=2)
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
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS reservations_by_slot
            ON reservations(reservation_date, reservation_time, status);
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
    ):
        if column not in draft_columns:
            connection.execute(f"ALTER TABLE drafts ADD COLUMN {column} {definition}")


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
    finally:
        connection.close()


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def today_in_taipei():
    return datetime.now(TAIPEI_TIMEZONE).date()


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
                f"這個時段太接近打烊，需保留 2 小時用餐時間。"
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
    occupied_tables = set()
    for reservation in reservations:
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
                  email, table_name, status, created_at
           FROM reservations
           WHERE status = '已確認' AND reservation_date = ?
           ORDER BY reservation_time, table_name""",
        (selected_date,),
    ).fetchall()
    return [dict(row) for row in rows]


def parse_fields(text):
    fields = {}
    date_match = re.search(r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})", text)
    if date_match:
        fields["reservation_date"] = f"{int(date_match.group(1))}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}"
    elif "明天" in text:
        fields["reservation_date"] = (today_in_taipei() + timedelta(days=1)).isoformat()
    elif "後天" in text:
        fields["reservation_date"] = (today_in_taipei() + timedelta(days=2)).isoformat()
    elif "今天" in text:
        fields["reservation_date"] = today_in_taipei().isoformat()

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
    return fields


def missing_fields(draft):
    labels = (
        ("reservation_date", "日期"),
        ("reservation_time", "時間"),
        ("party_size", "人數"),
        ("email", "Email"),
    )
    return [label for key, label in labels if not draft.get(key)]


def save_draft(connection, user_id, draft):
    connection.execute(
        """INSERT INTO drafts(user_id, reservation_date, reservation_time, party_size, email, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
             reservation_date = excluded.reservation_date,
             reservation_time = excluded.reservation_time,
             party_size = excluded.party_size,
             email = excluded.email,
             updated_at = excluded.updated_at""",
        (
            user_id,
            draft["reservation_date"],
            draft["reservation_time"],
            draft["party_size"],
            draft["email"],
            now_utc(),
        ),
    )


def process_message(connection, user_id, text):
    normalized = text.strip()
    if normalized.lower() in {"help", "說明", "幫助", "使用說明"}:
        return (
            "請提供四項資料：日期、時間、人數、Email。\n"
            "範例：日期：2026-12-10；時間：12:00；人數：2；Email：guest@example.com\n"
            "營業時段：11:30–14:30、17:00–20:00；每筆保留 2 小時用餐，"
            "最晚入座為 12:30、18:00。"
        )
    if normalized in {"取消", "重來", "取消訂位"}:
        connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
        return "已取消這筆尚未完成的訂位資料。"
    if normalized in {"我的訂位", "訂位紀錄"}:
        rows = connection.execute(
            """SELECT reservation_date, reservation_time, party_size, email, table_name
               FROM reservations WHERE user_id = ? AND status = '已確認'
               ORDER BY created_at DESC LIMIT 10""",
            (user_id,),
        ).fetchall()
        if not rows:
            return "目前還沒有已確認的訂位。"
        items = [
            f"{index}. {row['reservation_date']} {row['reservation_time']}｜"
            f"{row['party_size']}人｜{row['table_name']}"
            for index, row in enumerate(rows, start=1)
        ]
        return "你最近的訂位：\n" + "\n".join(items)

    current = connection.execute(
        "SELECT reservation_date, reservation_time, party_size, email FROM drafts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    draft = dict(current) if current else {
        "reservation_date": "",
        "reservation_time": "",
        "party_size": 0,
        "email": "",
    }
    draft.update(parse_fields(normalized))
    missing = missing_fields(draft)
    if missing:
        save_draft(connection, user_id, draft)
        return (
            f"缺少以下資訊：{'、'.join(missing)}。\n"
            "請補充：日期、時間、人數、Email。"
        )

    try:
        reservation_date = date.fromisoformat(draft["reservation_date"])
    except (TypeError, ValueError):
        return "日期格式錯誤，請使用 YYYY-MM-DD，例如：2026-12-01"
    save_draft(connection, user_id, draft)
    if reservation_date < today_in_taipei():
        return "此日期已過，請選擇今天或未來的日期。"
    time_error = reservation_time_error(draft["reservation_date"], draft["reservation_time"])
    if time_error:
        return time_error
    party_size = int(draft["party_size"]) if str(draft["party_size"]).isdigit() else 0
    if party_size < 1 or party_size > 4:
        return "無法符合人數：最多可預約 4 人；超過 4 人請分開訂位。"
    if not EMAIL_PATTERN.match(draft["email"].strip()):
        return "Email 格式錯誤，請提供有效的 Email 地址。"

    table_name = find_available_table(
        connection,
        draft["reservation_date"],
        draft["reservation_time"],
        party_size,
    )
    if not table_name:
        table_type = "雙人桌" if party_size <= 2 else "四人桌"
        return (
            f"很抱歉，{draft['reservation_date']} {draft['reservation_time']} "
            f"{table_type}已客滿。請改選其他時間或日期。"
        )

    connection.execute(
        """INSERT INTO reservations
           (id, user_id, reservation_date, reservation_time, party_size, email, table_name, status, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, '已確認', ?)""",
        (
            str(uuid.uuid4()),
            user_id,
            draft["reservation_date"],
            draft["reservation_time"],
            party_size,
            draft["email"].strip(),
            table_name,
            now_utc(),
        ),
    )
    connection.execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))
    return (
        "已預約成功！\n"
        f"日期：{draft['reservation_date']}\n"
        f"時間：{draft['reservation_time']}\n"
        f"人數：{party_size}人\n"
        f"桌位：{table_name}\n"
        f"Email：{draft['email'].strip()}"
    )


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


def build_reply(connection, event):
    source = event.get("source") or {}
    if not isinstance(source, dict) or source.get("type") != "user" or not source.get("userId"):
        return "請以一對一聊天私訊助理，避免在群組中分享訂位資料。"
    user_id = source["userId"]
    if event.get("type") == "follow":
        return (
            "你好！我是餐廳訂位助理。請傳送日期、時間、人數和 Email；"
            "營業時段為 11:30–14:30、17:00–20:00。輸入「說明」查看格式。"
        )
    message = event.get("message") or {}
    if not isinstance(message, dict):
        return "訊息格式無法辨識，請傳送文字訂位資訊。"
    if message.get("type") != "text":
        return None
    text = message.get("text", "")
    if not isinstance(text, str):
        return "訊息格式無法辨識，請傳送文字訂位資訊。"
    return process_message(connection, user_id, text)


def process_event(connection, event):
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

    reply_text = build_reply(connection, event)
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
.wrap{max-width:1100px;margin:auto;padding:24px}
h1{margin:0 0 8px}
.note{color:#526273;margin:0 0 18px}
.filter{display:flex;align-items:end;gap:10px;flex-wrap:wrap;margin:18px 0}
label{display:grid;gap:4px;font-weight:700}
input,button{font:inherit;border:1px solid #cbd5df;border-radius:8px;padding:9px 11px}
button{background:#087f5b;border-color:#087f5b;color:#fff;font-weight:700;cursor:pointer}
.grid{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.box{background:#fff;border:1px solid #dfe6df;border-radius:12px;padding:14px 18px;min-width:150px}
.box strong{display:block;font-size:24px}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;background:#fff}
th,td{padding:10px;border-bottom:1px solid #e7ece8;text-align:left;white-space:nowrap}
th{background:#edf4ef}
#status{min-height:24px;color:#526273}
.empty{color:#64748b}
@media(max-width:600px){.wrap{padding:14px}th,td{padding:8px;font-size:13px}}
</style>
</head>
<body>
<main class="wrap">
  <h1>餐廳訂位後台</h1>
  <p class="note">選擇日期查看當天訂位。每桌預留 2 小時；雙人桌與四人桌各 6 張。</p>
  <form id="dateFilter" class="filter">
    <label for="reservationDate">訂位日期<input id="reservationDate" type="date" required></label>
    <button type="submit">查詢日期</button>
  </form>
  <div class="grid">
    <div class="box">雙人桌總數<strong>6 張</strong></div>
    <div class="box">四人桌總數<strong>6 張</strong></div>
    <div class="box">所選日期訂位<strong id="total">0 筆</strong></div>
  </div>
  <p id="status" aria-live="polite"></p>
  <div class="table-wrap">
    <table>
      <thead><tr><th>日期</th><th>時間</th><th>人數</th><th>桌位</th><th>Email</th><th>狀態</th><th>通知</th></tr></thead>
      <tbody id="rows"></tbody>
    </table>
  </div>
</main>
<script>
const dateInput=document.getElementById('reservationDate');
const today=new Date();
dateInput.value=new Date(today.getTime()-today.getTimezoneOffset()*60000).toISOString().slice(0,10);
function addCell(row,value){const cell=document.createElement('td');cell.textContent=value;row.append(cell)}
async function loadReservations(){
  const status=document.getElementById('status');
  const body=document.getElementById('rows');
  body.replaceChildren();
  document.getElementById('total').textContent='—';
  status.textContent='正在載入訂位資料…';
  const response=await fetch(`/admin/api/reservations?date=${encodeURIComponent(dateInput.value)}`);
  const data=await response.json();
  if(!response.ok){status.textContent=data.error||'無法載入訂位資料。';return}
  document.getElementById('total').textContent=`${data.total} 筆`;
  if(!data.rows.length){
    const row=document.createElement('tr');const cell=document.createElement('td');
    cell.colSpan=7;cell.className='empty';cell.textContent='這一天沒有訂位資料。';
    row.append(cell);body.append(row);
  }
  for(const item of data.rows){
    const row=document.createElement('tr');
    addCell(row,item.reservation_date);addCell(row,item.reservation_time);
    addCell(row,`${item.party_size} 人`);addCell(row,item.table_name);
    addCell(row,item.email);addCell(row,item.status);
    const action=document.createElement('td');const button=document.createElement('button');
    button.type='button';button.textContent='傳送 Email';
    button.addEventListener('click',()=>sendEmail(item.id));action.append(button);row.append(action);
    body.append(row);
  }
  status.textContent=`目前顯示 ${dateInput.value} 的訂位。`;
}
async function sendEmail(id){
  try{
    const response=await fetch('/admin/api/send-email',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
    const data=await response.json();
    alert(data.message||data.error||'Email 通知處理失敗。');
  }catch(error){alert(`Email 通知失敗：${error.message}`)}
}
document.getElementById('dateFilter').addEventListener('submit',event=>{event.preventDefault();loadReservations()});
loadReservations().catch(error=>{document.getElementById('status').textContent=`載入失敗：${error.message}`});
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
            self.send_json(404, {"error": "Not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == "/admin/api/send-email":
                if not self.require_admin():
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length)
                    payload = json.loads(body.decode("utf-8"))
                    reservation_id = payload.get("id")
                except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                    self.send_json(400, {"error": "Invalid request"})
                    return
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
                    with database() as db:
                        reply = process_event(db, event)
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
