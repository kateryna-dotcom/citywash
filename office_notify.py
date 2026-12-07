"""
התראות יומיות על משימות (Kateryna 2026-12-03): every morning each girl gets
a push notification with what she has to handle today, and at 16:00 what
she finished and what is still open. The managers (the main login, ליה and
קטרינה) also get a summary of the whole team.

Sent as Web Push to the installed app (phone / computer). Web Push is done
here by hand with `cryptography` (already a dependency): a VAPID JWT for the
push service and the aes128gcm payload encryption from RFC 8291. The VAPID
key pair is created on first use and kept in the database, so nothing has
to be configured on Render.

A background thread checks the Israel clock every half minute; each send is
claimed in office_push_log first, so a restart or a second process never
sends the same digest twice.
"""
import base64
import json
import os
import struct
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import office_store
from office_store import _get_conn

TZ = ZoneInfo("Asia/Jerusalem")
MORNING_HOUR = 8      # "מה צריך לטפל היום"
EVENING_HOUR = 16     # "מה טופל ומה לא"
SEND_WINDOW_HOURS = 3  # after a long outage, don't send a stale digest
OPEN_URL = "/#office"
REPORT_URL = "/#status-report"
CLOCKIN_REMIND = (8, 30)  # "לא החתמת כניסה" -- Sun..Thu, to whoever hasn't clocked in


def israel_now() -> datetime:
    return datetime.now(TZ)


# ---- tables ------------------------------------------------------------------

def init_db():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_push_subs (
                    id SERIAL PRIMARY KEY,
                    staff_id INTEGER REFERENCES office_staff(id) ON DELETE CASCADE,
                    is_manager BOOLEAN NOT NULL DEFAULT FALSE,
                    endpoint TEXT NOT NULL UNIQUE,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_push_log (
                    kind TEXT NOT NULL,
                    day DATE NOT NULL,
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (kind, day)
                )
            """)
        conn.commit()


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---- VAPID keys (made once, kept in the DB) ------------------------------------

_KEY_LOCK = threading.Lock()
_KEY = None


def _vapid():
    """(private key, public key as base64url of the raw 65-byte point)."""
    global _KEY
    with _KEY_LOCK:
        if _KEY:
            return _KEY
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM office_settings WHERE key='vapid_private_pem'")
                row = cur.fetchone()
                if not row:
                    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
                        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()
                    cur.execute("INSERT INTO office_settings (key, value) VALUES ('vapid_private_pem', %s) "
                                "ON CONFLICT (key) DO NOTHING", (pem,))
                    cur.execute("SELECT value FROM office_settings WHERE key='vapid_private_pem'")
                    row = cur.fetchone()
            conn.commit()
        priv = serialization.load_pem_private_key(row[0].encode(), password=None)
        pub = priv.public_key().public_bytes(serialization.Encoding.X962,
                                             serialization.PublicFormat.UncompressedPoint)
        _KEY = (priv, _b64u(pub))
        return _KEY


def public_key() -> str:
    return _vapid()[1]


def _vapid_header(endpoint: str) -> str:
    priv, pub = _vapid()
    from urllib.parse import urlsplit
    u = urlsplit(endpoint)
    head = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = _b64u(json.dumps({
        "aud": f"{u.scheme}://{u.netloc}",
        "exp": int(time.time()) + 12 * 3600,
        "sub": os.environ.get("PUSH_CONTACT", "https://citywash.co.il"),
    }, separators=(",", ":")).encode())
    signing_input = f"{head}.{claims}".encode()
    r, s = decode_dss_signature(priv.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    sig = _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{claims}.{sig}, k={pub}"


# ---- payload encryption (RFC 8291, aes128gcm) -------------------------------------

def _hmac(key: bytes, data: bytes) -> bytes:
    h = hmac.HMAC(key, hashes.SHA256())
    h.update(data)
    return h.finalize()


def encrypt(payload: bytes, ua_public_b64: str, auth_b64: str, salt: bytes = None, as_private=None) -> bytes:
    ua_public = _unb64u(ua_public_b64)
    auth = _unb64u(auth_b64)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = as_private.public_key().public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    shared = as_private.exchange(ec.ECDH(), ua_key)
    prk_key = _hmac(auth, shared)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    salt = salt or os.urandom(16)
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    record = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack("!I", 4096) + bytes([len(as_public)]) + as_public + record


def send(sub: dict, message: dict) -> int:
    """Push one message to one subscription. Returns the HTTP status; a gone
    subscription (404/410) is removed."""
    body = encrypt(json.dumps(message, ensure_ascii=False).encode(), sub["p256dh"], sub["auth"])
    try:
        r = requests.post(sub["endpoint"], data=body, timeout=15, headers={
            "Authorization": _vapid_header(sub["endpoint"]),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(6 * 3600),
            "Urgency": "normal",
        })
    except requests.RequestException as e:
        print(f"[push] send failed: {e}")
        return 0
    if r.status_code in (404, 410):
        delete_subscription(sub["endpoint"])
    elif r.status_code >= 300:
        print(f"[push] {r.status_code} from push service: {r.text[:200]}")
    return r.status_code


# ---- subscriptions ----------------------------------------------------------------

def save_subscription(staff_id, is_manager: bool, endpoint: str, p256dh: str, auth: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO office_push_subs (staff_id, is_manager, endpoint, p256dh, auth)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (endpoint) DO UPDATE SET staff_id=EXCLUDED.staff_id, is_manager=EXCLUDED.is_manager,
                    p256dh=EXCLUDED.p256dh, auth=EXCLUDED.auth
            """, (staff_id, is_manager, endpoint, p256dh, auth))
        conn.commit()


def delete_subscription(endpoint: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_push_subs WHERE endpoint=%s", (endpoint,))
        conn.commit()


def list_subscriptions() -> list:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT staff_id, is_manager, endpoint, p256dh, auth FROM office_push_subs")
            cols = ("staff_id", "is_manager", "endpoint", "p256dh", "auth")
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def _claim(kind: str, day: date) -> bool:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_push_log (kind, day) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (kind, day))
            claimed = cur.rowcount == 1
        conn.commit()
    return claimed


# ---- which tasks are on a day (same rules as the calendar in office.html) --------

def _israel_date(iso) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).astimezone(TZ).date().isoformat()
    except ValueError:
        return iso[:10]


def _last_day(y: int, m: int) -> int:
    import calendar
    return calendar.monthrange(y, m)[1]


def occurs_on(t: dict, d: str, today: str):
    """None, or {"overdue": bool} -- a port of occursOn() in office.html."""
    start = t.get("due_date") or _israel_date(t.get("created_at")) or today
    rec = t.get("recurrence") or "once"
    done_day = _israel_date(t.get("done_at"))
    if rec == "daily":
        # Sunday..Thursday (Python: Monday=0 .. Sunday=6)
        return {"overdue": False} if d >= start and date.fromisoformat(d).weekday() in (6, 0, 1, 2, 3) else None
    if rec == "everyday":
        return {"overdue": False} if d >= start else None
    if rec == "weekly":
        return {"overdue": False} if d >= start and date.fromisoformat(d).weekday() == date.fromisoformat(start).weekday() else None
    if rec in ("monthly", "yearly"):
        if d < start:
            return None
        y, m, dd = (int(x) for x in d.split("-"))
        if rec == "yearly" and m != int(start[5:7]):
            return None
        return {"overdue": False} if dd == min(int(start[8:10]), _last_day(y, m)) else None
    if t.get("waiting_for") and not t.get("done_at"):
        # ⏳ waiting: shows on its check date (or today once that has passed), never overdue
        check = t.get("waiting_until") or today
        return {"overdue": False} if d == max(check, today) else None
    if not t.get("due_date"):
        return {"overdue": False} if (done_day or today) == d else None
    if t["due_date"] == d:
        return {"overdue": False}
    if not t.get("done_at") and d == today and t["due_date"] < d:
        return {"overdue": True}
    if t.get("done_at") and t["due_date"] < d and done_day == d:
        return {"overdue": True}
    return None


def day_tasks(d: str):
    """{staff_id: [{"title", "done", "overdue"}]} for day d (Israel)."""
    checks = {(c["task_id"], c["occ_date"]) for c in office_store.list_checks(d, d)}
    out = {}
    for t in office_store.list_tasks():
        o = occurs_on(t, d, d)
        if not o:
            continue
        rec = t.get("recurrence") or "once"
        done = bool(t.get("done_at")) if rec == "once" else (t["id"], d) in checks
        out.setdefault(t.get("staff_id"), []).append(
            {"title": t["title"], "done": done, "overdue": o["overdue"],
             "dated": rec == "once" and t.get("due_date") == d})
    return out


def dated_open(d: str):
    """One-off tasks whose date is d and that are still open."""
    return [t for t in office_store.list_tasks()
            if (t.get("recurrence") or "once") == "once" and t.get("due_date") == d and not t.get("done_at")]


# ---- the digests --------------------------------------------------------------------

def _names() -> dict:
    return {s["id"]: (s.get("name") or f"עובדת {s['slot'] + 1}") for s in office_store.list_staff()}


def _count(n: int) -> str:
    return "משימה אחת" if n == 1 else f"{n} משימות"


def _bullets(items, limit=6) -> str:
    lines = [("⏰ " if i.get("overdue") else "📅 " if i.get("dated") else "• ") + i["title"] for i in items[:limit]]
    if len(items) > limit:
        lines.append(f"ועוד {len(items) - limit}…")
    return "\n".join(lines)


def build_messages(kind: str, d: str) -> list:
    """[(subscription filter, message)] -- personal digests for each girl,
    team summaries for the managers."""
    by_staff = day_tasks(d)
    names = _names()
    out = []
    # personal
    for staff_id, items in by_staff.items():
        if staff_id is None:
            continue
        name = names.get(staff_id, "")
        if kind == "morning":
            todo = [i for i in items if not i["done"]]
            if not todo:
                continue
            title = f"☀️ בוקר טוב {name} – {_count(len(todo))} להיום"
            body = _bullets(sorted(todo, key=lambda i: not i["overdue"]))
        else:
            open_ = [i for i in items if not i["done"]]
            done_n = len(items) - len(open_)
            if open_:
                title = f"🕓 {name}: טופלו {done_n} מתוך {len(items)}"
                body = "עוד לא טופל:\n" + _bullets(open_)
            else:
                title = f"✅ כל הכבוד {name}! " + ("המשימה של היום טופלה" if len(items) == 1 else f"כל {len(items)} המשימות של היום טופלו")
                body = "יום מושלם 🎉"
        out.append(({"staff_id": staff_id}, {"title": title, "body": body, "url": OPEN_URL, "tag": f"{kind}-me"}))
    # tasks with a set date get a reminder of their own: on the day (morning)
    # and the day before (with the 16:00 update). No one assigned -> managers.
    when = d if kind == "morning" else (date.fromisoformat(d) + timedelta(days=1)).isoformat()
    for t in dated_open(when):
        target = {"staff_id": t["staff_id"]} if t.get("staff_id") else {"manager": True}
        head = "📅 היום התאריך של המשימה" if kind == "morning" else "📅 תזכורת – מחר התאריך של המשימה"
        body = t["title"] + (f"\n{t['notes']}" if t.get("notes") else "")
        out.append((target, {"title": head, "body": body, "url": OPEN_URL, "tag": f"task-{t['id']}-{kind}"}))
    # team summary for the managers
    team = [(sid, items) for sid, items in by_staff.items() if items]
    if team:
        total = sum(len(i) for _, i in team)
        done = sum(1 for _, items in team for i in items if i["done"])
        if kind == "morning":
            title = f"📋 היום בצוות: {_count(total - done)} פתוחות" if total - done != 1 else "📋 היום בצוות: משימה אחת פתוחה"
            lines = [f"{names.get(sid, 'ללא שיוך')}: {sum(1 for i in items if not i['done'])}"
                     for sid, items in team if any(not i["done"] for i in items)]
        else:
            title = f"📊 סיכום 16:00 – טופלו {done} מתוך {total}"
            lines = []
            for sid, items in team:
                open_ = [i["title"] for i in items if not i["done"]]
                who = names.get(sid, "ללא שיוך")
                lines.append(f"✅ {who}: הכל טופל" if not open_ else f"❌ {who}: " + ", ".join(open_[:3])
                             + (f" ועוד {len(open_) - 3}" if len(open_) > 3 else ""))
        # 16:00: opens ליה's daily report in 📊 תמונת מצב (Kateryna 2026-12-04)
        out.append(({"manager": True}, {"title": title, "body": "\n".join(lines) or "אין משימות פתוחות",
                                         "url": REPORT_URL if kind == "evening" else OPEN_URL, "tag": f"{kind}-team"}))
    return out


def send_digest(kind: str, d: str) -> int:
    subs = list_subscriptions()
    sent = 0
    for who, msg in build_messages(kind, d):
        for s in subs:
            if ("staff_id" in who and s["staff_id"] == who["staff_id"]) or (who.get("manager") and s["is_manager"]):
                if 200 <= send(s, msg) < 300:
                    sent += 1
    print(f"[push] {kind} digest for {d}: {sent} notification(s) sent")
    return sent


def notify_new_task(task_id: int, fields: dict, created_by):
    """A task given to a girl by someone else -> a push to her right away
    (in a thread, so saving the task never waits on the push service)."""
    staff_id = fields.get("staff_id")
    try:
        staff_id = int(staff_id) if staff_id else None
    except (TypeError, ValueError):
        return
    if not staff_id or staff_id == created_by:
        return

    def run():
        try:
            names = _names()
            frm = names.get(created_by, "המנהלת") if created_by else "המנהלת"
            due = fields.get("due_date")
            when = f" · עד {due[8:10]}.{due[5:7]}" if due else ""
            msg = {"title": f"📝 משימה חדשה מ{frm}{when}", "body": fields.get("title") or "",
                   "url": OPEN_URL, "tag": f"new-{task_id}"}
            for sub in list_subscriptions():
                if sub["staff_id"] == staff_id:
                    send(sub, msg)
        except Exception as e:  # noqa: BLE001
            print(f"[push] new-task notice: {e}")
    threading.Thread(target=run, daemon=True).start()


# ---- the clock -------------------------------------------------------------------------

def send_clockin_reminders(d: str) -> int:
    """08:30, Sun..Thu: a girl who hasn't clocked in today gets a reminder."""
    came = {r["staff_id"] for r in office_store.attendance_for_month(d[:7])
            if str(r["work_date"])[:10] == d and r["time_in"]}
    sent = 0
    for s in list_subscriptions():
        if s["staff_id"] and s["staff_id"] not in came:
            msg = {"title": "🕒 לא החתמת כניסה", "body": "אם את בעבודה – להחתים כניסה באפליקציה",
                   "url": OPEN_URL, "tag": "clockin"}
            if 200 <= send(s, msg) < 300:
                sent += 1
    print(f"[push] clock-in reminders for {d}: {sent}")
    return sent


# ---- 🏪 lease ending: alert אורי (the main login) and ליה (Kateryna 2026-12-07) ----------
LEASE_ALERT_DAYS = (120, 90, 60, 30, 14, 7, 1, 0)  # once at each step as the end gets close
LEASE_ALERT_HOUR = 9


def _lease_step(days_left: int):
    steps = [t for t in LEASE_ALERT_DAYS if days_left <= t]
    return min(steps) if steps else None


def lease_alerts(d: date) -> int:
    ends = office_store.all_lease_ends()
    if not ends:
        return 0
    lia = {s["id"] for s in office_store.list_staff() if s.get("slot") == 0}
    targets = [s for s in list_subscriptions() if s["staff_id"] is None or s["staff_id"] in lia]
    sent = 0
    for branch, end in ends.items():
        left = (date.fromisoformat(end) - d).days
        step = _lease_step(left)
        if step is None:
            continue
        key = f"lease_alert:{branch}:{end}"
        if office_store.get_setting(key) == str(step):
            continue
        office_store.set_setting(key, str(step))
        when = f"{end[8:10]}.{end[5:7]}.{end[:4]}"
        title = (f"⚠️ הסכם השכירות של {branch} נגמר היום" if left == 0 else
                 f"⚠️ הסכם השכירות של {branch} נגמר" if left < 0 else
                 f"📄 הסכם השכירות של {branch} נגמר בעוד {left} ימים")
        msg = {"title": title, "body": f"סיום ההסכם: {when} – לטפל בחידוש", "url": "/office#boss", "tag": f"lease-{branch}"}
        for sub in targets:
            if 200 <= send(sub, msg) < 300:
                sent += 1
    if sent:
        print(f"[push] lease alerts: {sent}")
    return sent


def _tick():
    now = israel_now()
    d = now.date()
    if d.weekday() in (6, 0, 1, 2, 3):  # Sun..Thu
        h, m = CLOCKIN_REMIND
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if start <= now < start + timedelta(hours=SEND_WINDOW_HOURS) and _claim("clockin", d):
            send_clockin_reminders(d.isoformat())
    if LEASE_ALERT_HOUR <= now.hour < LEASE_ALERT_HOUR + SEND_WINDOW_HOURS and _claim("lease", d):
        lease_alerts(d)
    for kind, hour in (("morning", MORNING_HOUR), ("evening", EVENING_HOUR)):
        if hour <= now.hour < hour + SEND_WINDOW_HOURS and _claim(kind, d):
            if kind == "evening":
                try:  # freeze ליה's daily report as it is at 16:00
                    import status_report
                    status_report.save(d.isoformat())
                except Exception as e:  # noqa: BLE001
                    print(f"[status] daily report: {e}")
            send_digest(kind, d.isoformat())


def start_scheduler():
    def loop():
        while True:
            try:
                _tick()
            except Exception as e:  # noqa: BLE001 -- never let the clock die
                print(f"[push] scheduler: {e}")
            time.sleep(30)
    threading.Thread(target=loop, name="push-digests", daemon=True).start()
