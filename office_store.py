"""
Tasks / reminders for the ניהול משרד tab (Kateryna 2026-12-03): what has to
be done, by when, for which branch and by whom, ticked off when done. Same
Postgres database as invoice_store.py.
"""
import hashlib
import hmac
import os
import secrets

import psycopg2
import psycopg2.extras

import db


def _get_conn():
    # pooled: see db.py (Kateryna 2026-12-07, the app was slow)
    return db.get_conn()


def init_db():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_tasks (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    notes TEXT,
                    due_date DATE,
                    branch TEXT,
                    assignee TEXT,
                    done_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
            # Each task can belong to one of the office staff (her file).
            cur.execute("ALTER TABLE office_tasks ADD COLUMN IF NOT EXISTS staff_id INTEGER")
            # The office team -- six circles on the page's first screen
            # (slot 0 is the one in the middle), each with her photo.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_staff (
                    id SERIAL PRIMARY KEY,
                    slot INTEGER NOT NULL UNIQUE,
                    name TEXT,
                    role TEXT,
                    photo BYTEA,
                    photo_type TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
            for slot in range(STAFF_SLOTS):
                cur.execute("INSERT INTO office_staff (slot) VALUES (%s) ON CONFLICT (slot) DO NOTHING",
                            (slot,))
            # Attendance: one row per worked shift (date, in, out).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_attendance (
                    id SERIAL PRIMARY KEY,
                    staff_id INTEGER NOT NULL REFERENCES office_staff(id) ON DELETE CASCADE,
                    work_date DATE NOT NULL,
                    time_in TIME,
                    time_out TIME,
                    note TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
            # Each girl's own login (Kateryna 2026-12-03) and the length of
            # her shift, for the "how much of her shift" percentage.
            cur.execute("ALTER TABLE office_staff ADD COLUMN IF NOT EXISTS username TEXT")
            cur.execute("ALTER TABLE office_staff ADD COLUMN IF NOT EXISTS password_hash TEXT")
            cur.execute("ALTER TABLE office_staff ADD COLUMN IF NOT EXISTS shift_hours NUMERIC(4,2)")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS office_staff_username_idx "
                        "ON office_staff (lower(username)) WHERE username IS NOT NULL")
            # Tasks: one-off (due_date), daily (Sun-Thu from due_date on) or
            # monthly (same day of month); who gave it to whom.
            cur.execute("ALTER TABLE office_tasks ADD COLUMN IF NOT EXISTS recurrence TEXT NOT NULL DEFAULT 'once'")
            cur.execute("ALTER TABLE office_tasks ADD COLUMN IF NOT EXISTS created_by INTEGER")
            # ⏳ ממתינה ל… (Kateryna 2026-12-04): waiting on someone until a
            # check date -- not overdue meanwhile, back on the check date.
            cur.execute("ALTER TABLE office_tasks ADD COLUMN IF NOT EXISTS waiting_for TEXT")
            cur.execute("ALTER TABLE office_tasks ADD COLUMN IF NOT EXISTS waiting_until DATE")
            # ➡️ every move of a task's date, with the reason (for ליה's 16:00 report)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_task_postpones (
                    id SERIAL PRIMARY KEY,
                    task_id INTEGER NOT NULL REFERENCES office_tasks(id) ON DELETE CASCADE,
                    staff_id INTEGER,
                    from_date DATE,
                    to_date DATE NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            # 🌙 סגירת יום: one row per girl per day, written at יציאה
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_day_close (
                    staff_id INTEGER NOT NULL,
                    work_date DATE NOT NULL,
                    note TEXT,
                    unresolved INTEGER NOT NULL DEFAULT 0,
                    unresolved_titles TEXT,
                    closed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (staff_id, work_date)
                )
            """)
            # Ticks of a recurring task, one per day it was done.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_task_checks (
                    task_id INTEGER NOT NULL REFERENCES office_tasks(id) ON DELETE CASCADE,
                    occ_date DATE NOT NULL,
                    done_by INTEGER,
                    done_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (task_id, occ_date)
                );
            """)
            # The shared whiteboard (Kateryna 2026-12-03): everyday office
            # chores (close the door, lights off, take the mail) -- ticked per
            # day, with who did it.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_chores (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_chore_done (
                    chore_id INTEGER NOT NULL REFERENCES office_chores(id) ON DELETE CASCADE,
                    done_date DATE NOT NULL,
                    staff_id INTEGER,
                    done_time TIME NOT NULL,
                    PRIMARY KEY (chore_id, done_date)
                );
            """)
            cur.execute("SELECT count(*) FROM office_chores")
            if cur.fetchone()[0] == 0:
                for title in ("לסגור את הדלת", "לכבות את האור", "לאסוף את הדואר"):
                    cur.execute("INSERT INTO office_chores (title) VALUES (%s)", (title,))
            # The note on the fridge: what to order this week (milk, office
            # supplies...). Bought items stay ticked until cleared.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_shopping (
                    id SERIAL PRIMARY KEY,
                    item TEXT NOT NULL,
                    done_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
        conn.commit()


STAFF_SLOTS = 6

# Length of each girl's shift in hours (Kateryna 2026-12-03): Alice 6,
# Lirit 7.5, everyone else 7. Editable in her file.
SHIFT_SEED = {2: 6, 5: 7.5}
DEFAULT_SHIFT_HOURS = 7

# The team as Kateryna sent it (2026-12-03): slot 0 is the circle in the
# middle. Photos live in data/office_staff/slot<N>.jpg.
STAFF_SEED = [
    (0, "ליה", "מנהלת"),
    (1, "טטיאנה", None),
    (2, "אליס", "מנהלת חשבונות"),
    (3, "אדלינה", "מנהלת שכר"),
    (4, "קטרינה", None),
    (5, "לירית", "שירות לקוחות"),
]
# First logins (Kateryna 2026-12-03): her email as the username and the
# starting password she chose; set only while a girl has no login yet, so a
# password she changes is never reset.
LOGIN_SEED = {
    0: "liya@citywash.co.il",
    1: "tatiana@citywash.co.il",
    2: "elis@citywash.co.il",
    3: "adelina@citywash.co.il",
    4: "kateryna@citywash.co.il",
    5: "info@citywash.co.il",
}
_START_PASSWORD = "123456"
_SEED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "office_staff")


def seed_staff():
    """Fill in names/roles/photos only where the circle is still empty, so
    anything edited on the page is never overwritten."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            for slot, name, role in STAFF_SEED:
                cur.execute(
                    "UPDATE office_staff SET name=%s, role=COALESCE(role, %s), updated_at=now() "
                    "WHERE slot=%s AND name IS NULL",
                    (name, role, slot),
                )
                cur.execute("UPDATE office_staff SET shift_hours=%s WHERE slot=%s AND shift_hours IS NULL",
                            (SHIFT_SEED.get(slot, DEFAULT_SHIFT_HOURS), slot))
                if slot in LOGIN_SEED:
                    cur.execute(
                        "UPDATE office_staff SET username=%s, password_hash=%s "
                        "WHERE slot=%s AND username IS NULL AND password_hash IS NULL "
                        "AND NOT EXISTS (SELECT 1 FROM office_staff o WHERE lower(o.username)=lower(%s))",
                        (LOGIN_SEED[slot], _hash_password(_START_PASSWORD), slot, LOGIN_SEED[slot]),
                    )
                path = os.path.join(_SEED_DIR, f"slot{slot}.jpg")
                if os.path.exists(path):
                    with open(path, "rb") as f:
                        data = f.read()
                    cur.execute(
                        "UPDATE office_staff SET photo=%s, photo_type='image/jpeg', updated_at=now() "
                        "WHERE slot=%s AND photo IS NULL",
                        (psycopg2.Binary(data), slot),
                    )
        conn.commit()

_FIELDS = ("title", "notes", "due_date", "branch", "assignee", "staff_id", "recurrence")
# once: a set date; daily: Sun-Thu; everyday: all 7 days; weekly: same weekday;
# monthly: same day of the month; yearly: same date every year.
RECURRENCES = ("once", "daily", "everyday", "weekly", "monthly", "yearly")


def list_tasks() -> list:
    """Open tasks first (by due date, undated last), then done ones (most
    recently done first)."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, title, notes, due_date, branch, assignee, staff_id, recurrence, created_by,
                       done_at, created_at, waiting_for, waiting_until,
                       (SELECT count(*) FROM office_task_postpones p WHERE p.task_id = office_tasks.id)::int AS postponed
                FROM office_tasks
                ORDER BY (done_at IS NOT NULL), due_date NULLS LAST, done_at DESC, id
            """)
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for k in ("due_date", "done_at", "created_at", "waiting_until"):
            if r[k] is not None:
                r[k] = r[k].isoformat()
    return rows


def _task_values(fields: dict) -> tuple:
    values = [fields.get(k) or None for k in _FIELDS]
    values[-1] = fields.get("recurrence") if fields.get("recurrence") in RECURRENCES else "once"
    return tuple(values)


def create_task(fields: dict, created_by=None) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO office_tasks (title, notes, due_date, branch, assignee, staff_id, recurrence, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                _task_values(fields) + (created_by,),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def update_task(task_id: int, fields: dict):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE office_tasks SET title=%s, notes=%s, due_date=%s, branch=%s, assignee=%s, "
                "staff_id=%s, recurrence=%s WHERE id=%s",
                _task_values(fields) + (task_id,),
            )
        conn.commit()


def set_done(task_id: int, done: bool):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE office_tasks SET done_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id=%s",
                (done, task_id),
            )
        conn.commit()


def list_checks(date_from: str, date_to: str) -> list:
    """Ticks of recurring tasks between two dates (inclusive)."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT task_id, occ_date, done_by FROM office_task_checks
                WHERE occ_date BETWEEN %s AND %s
            """, (date_from, date_to))
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["occ_date"] = r["occ_date"].isoformat()
    return rows


def set_check(task_id: int, occ_date: str, done: bool, staff_id=None):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            if done:
                cur.execute("""
                    INSERT INTO office_task_checks (task_id, occ_date, done_by) VALUES (%s, %s, %s)
                    ON CONFLICT (task_id, occ_date) DO NOTHING
                """, (task_id, occ_date, staff_id))
            else:
                cur.execute("DELETE FROM office_task_checks WHERE task_id=%s AND occ_date=%s",
                            (task_id, occ_date))
        conn.commit()


def delete_task(task_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_tasks WHERE id=%s", (task_id,))
        conn.commit()


# ---- staff -----------------------------------------------------------------

def list_staff() -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT s.id, s.slot, s.name, s.role, (s.photo IS NOT NULL) AS has_photo,
                       extract(epoch FROM s.updated_at)::bigint AS version,
                       s.username, (s.password_hash IS NOT NULL) AS has_password,
                       s.shift_hours::float AS shift_hours,
                       (SELECT to_char(a.time_in, 'HH24:MI') FROM office_attendance a
                         WHERE a.staff_id = s.id AND a.time_in IS NOT NULL AND a.time_out IS NULL
                           AND a.work_date >= current_date - 1
                         ORDER BY a.work_date DESC, a.time_in DESC LIMIT 1) AS in_since
                FROM office_staff s ORDER BY s.slot
            """)
            return [dict(r) for r in cur.fetchall()]


def update_staff(staff_id: int, name: str, role: str, shift_hours=None):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE office_staff SET name=%s, role=%s, shift_hours=COALESCE(%s, shift_hours), "
                        "updated_at=now() WHERE id=%s",
                        (name or None, role or None, shift_hours, staff_id))
        conn.commit()


# ---- logins ----------------------------------------------------------------

_PBKDF2_ITERATIONS = 200_000


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def _check_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


# Who may correct attendance hours and see the shift-utilisation % (Kateryna
# 2026-12-03): the manager login, ליה (slot 0) and קטרינה (slot 4).
MANAGER_SLOTS = (0, 4)


def staff_slot(staff_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT slot FROM office_staff WHERE id=%s", (staff_id,))
            row = cur.fetchone()
    return row[0] if row else None


def username_taken(username: str, staff_id: int) -> bool:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM office_staff WHERE lower(username)=lower(%s) AND id<>%s",
                        (username, staff_id))
            return cur.fetchone() is not None


def set_staff_login(staff_id: int, username: str, password):
    """Sets the username; the password only when one is given."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            if password:
                cur.execute("UPDATE office_staff SET username=%s, password_hash=%s WHERE id=%s",
                            (username, _hash_password(password), staff_id))
            else:
                cur.execute("UPDATE office_staff SET username=%s WHERE id=%s", (username, staff_id))
        conn.commit()


def check_login(username: str, password: str):
    """Returns {"id", "name"} of the girl whose login this is, or None."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, password_hash FROM office_staff "
                        "WHERE lower(username)=lower(%s) AND password_hash IS NOT NULL", (username,))
            row = cur.fetchone()
    if not row or not _check_password(password, row[2]):
        return None
    return {"id": row[0], "name": row[1]}


def set_staff_photo(staff_id: int, data: bytes, content_type: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE office_staff SET photo=%s, photo_type=%s, updated_at=now() WHERE id=%s",
                        (psycopg2.Binary(data), content_type, staff_id))
        conn.commit()


def get_staff_photo(staff_id: int):
    """Returns (content_type, bytes) or None."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT photo_type, photo FROM office_staff WHERE id=%s AND photo IS NOT NULL",
                        (staff_id,))
            row = cur.fetchone()
    return (row[0], bytes(row[1])) if row else None


# ---- attendance ------------------------------------------------------------

def list_attendance(staff_id: int, month: str) -> list:
    """month is "YYYY-MM"."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, staff_id, work_date, time_in, time_out, note FROM office_attendance
                WHERE staff_id=%s AND to_char(work_date, 'YYYY-MM') = %s
                ORDER BY work_date, time_in NULLS LAST, id
            """, (staff_id, month))
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["work_date"] = r["work_date"].isoformat()
        for k in ("time_in", "time_out"):
            r[k] = r[k].strftime("%H:%M") if r[k] is not None else None
    return rows


def create_attendance(staff_id: int, work_date: str, time_in, time_out, note) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO office_attendance (staff_id, work_date, time_in, time_out, note)
                VALUES (%s, %s, %s, %s, %s) RETURNING id
            """, (staff_id, work_date, time_in or None, time_out or None, note or None))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def update_attendance(entry_id: int, work_date: str, time_in, time_out, note):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE office_attendance SET work_date=%s, time_in=%s, time_out=%s, note=%s WHERE id=%s
            """, (work_date, time_in or None, time_out or None, note or None, entry_id))
        conn.commit()


def clock(staff_id: int, action: str, work_date: str, now_time: str) -> str:
    """The attendance clock: "in" opens a shift, "out" closes the open one
    (yesterday's too, for a shift past midnight). Returns an error message
    or ""."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, to_char(time_in, 'HH24:MI') FROM office_attendance
                WHERE staff_id=%s AND time_in IS NOT NULL AND time_out IS NULL
                  AND work_date >= %s::date - 1
                ORDER BY work_date DESC, time_in DESC LIMIT 1
            """, (staff_id, work_date))
            open_row = cur.fetchone()
            if action == "in":
                if open_row:
                    return f"כבר רשומה כניסה ב-{open_row[1]}"
                cur.execute("INSERT INTO office_attendance (staff_id, work_date, time_in) VALUES (%s, %s, %s)",
                            (staff_id, work_date, now_time))
            else:
                if not open_row:
                    return "אין כניסה פתוחה — לחצי קודם על כניסה"
                cur.execute("UPDATE office_attendance SET time_out=%s WHERE id=%s", (now_time, open_row[0]))
        conn.commit()
    return ""


def attendance_for_month(month: str) -> list:
    """Every girl's attendance rows for a "YYYY-MM" month (for the report)."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT staff_id, work_date, time_in, time_out FROM office_attendance
                WHERE to_char(work_date, 'YYYY-MM') = %s
                ORDER BY staff_id, work_date, time_in NULLS LAST
            """, (month,))
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["work_date"] = r["work_date"].isoformat()
        for k in ("time_in", "time_out"):
            r[k] = r[k].strftime("%H:%M") if r[k] is not None else None
    return rows


def delete_attendance(entry_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_attendance WHERE id=%s", (entry_id,))
        conn.commit()


# ---- the fridge note: what to order ----------------------------------------

def list_shopping() -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, item, done_at FROM office_shopping
                ORDER BY (done_at IS NOT NULL), id
            """)
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["done_at"] = r["done_at"].isoformat() if r["done_at"] else None
    return rows


def add_shopping(item: str) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_shopping (item) VALUES (%s) RETURNING id", (item,))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def set_shopping_done(item_id: int, done: bool):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE office_shopping SET done_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id=%s",
                (done, item_id),
            )
        conn.commit()


def delete_shopping(item_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_shopping WHERE id=%s", (item_id,))
        conn.commit()


def clear_bought_shopping():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_shopping WHERE done_at IS NOT NULL")
        conn.commit()


def clear_all_shopping():
    """'קיבלנו' -- the order arrived, the note starts empty again."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_shopping")
        conn.commit()


# ---- the shared whiteboard: everyday chores ---------------------------------

def list_chores(day: str) -> list:
    """Every chore with who did it on `day` (YYYY-MM-DD), if anyone."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT c.id, c.title, d.staff_id, to_char(d.done_time, 'HH24:MI') AS done_time,
                       (d.chore_id IS NOT NULL) AS done, s.name AS done_by
                FROM office_chores c
                LEFT JOIN office_chore_done d ON d.chore_id = c.id AND d.done_date = %s
                LEFT JOIN office_staff s ON s.id = d.staff_id
                ORDER BY c.id
            """, (day,))
            return [dict(r) for r in cur.fetchall()]


def add_chore(title: str) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_chores (title) VALUES (%s) RETURNING id", (title,))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def delete_chore(chore_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_chores WHERE id=%s", (chore_id,))
        conn.commit()


def set_chore_done(chore_id: int, day: str, done: bool, staff_id, now_time: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            if done:
                cur.execute("""
                    INSERT INTO office_chore_done (chore_id, done_date, staff_id, done_time)
                    VALUES (%s, %s, %s, %s) ON CONFLICT (chore_id, done_date) DO NOTHING
                """, (chore_id, day, staff_id, now_time))
            else:
                cur.execute("DELETE FROM office_chore_done WHERE chore_id=%s AND done_date=%s", (chore_id, day))
        conn.commit()


# ---- אליס's tasks, moved over from her old app (Kateryna 2026-12-03) ------------
# Read off a screenshot of December 2026 in the other app. Every day / every week /
# every month tasks become repeating tasks, so no one has to add them one by one.
# (recurrence, first date, title, notes, days ticked done already)
ALICE_IMPORT = [
    ("daily", "2026-12-01", "הכנת דוח השכרות ושליחה במייל", None, ["2026-12-01", "2026-12-02", "2026-12-03"]),
    ("weekly", "2026-12-01", "העברות בנקאיות לספקים חד-פעמיים", None, ["2026-12-01"]),
    ("weekly", "2026-12-06", "חשבונית מס – שטיפומט (רמי מרדכייב)", None, []),
    ("weekly", "2026-12-06", "חשבונית מס – פוזומט (רמי מרדכייב)", None, []),
    ("monthly", "2026-12-01", "עבודה על ריג'קטים – השכרות", None, ["2026-12-01"]),
    ("monthly", "2026-12-01", "חשבונית – סלופארק", "עד ה-3 לחודש", ["2026-12-01"]),
    ("monthly", "2026-12-01", "חשבונית – אנג'ל", "עד ה-3 לחודש", ["2026-12-01"]),
    ("monthly", "2026-12-01", "חשבונית – נינה קיי", "עד ה-3 לחודש", ["2026-12-01"]),
    ("monthly", "2026-12-01", "חשבונית – פוזומט", "עד ה-3 לחודש", ["2026-12-01"]),
    ("monthly", "2026-12-01", "חשבונית – דחף חשמל", "עד ה-3 לחודש", ["2026-12-01"]),
    ("monthly", "2026-12-01", "חשבונית – רמי מרדכייב ואבי", "זיכיון (חשבונית אחת ביחד) · עד ה-3 לחודש", ["2026-12-01"]),
    ("monthly", "2026-12-03", "הוצאת חשבוניות לחברות ההשכרה", "אחרי קבלת אישורים", []),
    ("monthly", "2026-12-06", "עבודה על המע\"מ ותשלומים", "עד ה-15 לחודש", []),
    ("monthly", "2026-12-06", "הכנסות אקספרס וקופות – מליה שותפים", "חלק מעבודת המע\"מ · עד ה-15 לחודש", []),
    ("monthly", "2026-12-06", "הכנסות אקספרס וקופות – א.ב.ת", "חלק מעבודת המע\"מ · עד ה-15 לחודש", []),
    ("monthly", "2026-12-10", "בדיקת הוצאות שוטפות מאברך – כפר סבא", "לעדכן בהוצאות לחיוב סניפים", []),
    ("monthly", "2026-12-10", "הכנסות נאייקס ודוריקס – הזנה לריווחיות", None, []),
    ("monthly", "2026-12-15", "העברות בנקאיות לספקים קבועים", None, []),
    ("once", "2026-12-16", "שיקים שכירות לשנת 2027", None, []),
    ("monthly", "2026-12-23", "גיול חובות", None, []),
    ("monthly", "2026-12-24", "גביית חובות מלקוחות", None, []),
]
_ALICE_IMPORT_KEY = "import_alice_tasks_2026_12"


def import_alice_tasks():
    """Runs once (remembered in office_settings); skips any title she already has."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS office_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cur.execute("INSERT INTO office_settings (key, value) VALUES (%s, 'done') ON CONFLICT DO NOTHING",
                        (_ALICE_IMPORT_KEY,))
            if cur.rowcount == 0:
                conn.commit()
                return 0
            cur.execute("SELECT id FROM office_staff WHERE slot = 2")
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return 0
            alice = row[0]
            cur.execute("SELECT lower(title) FROM office_tasks WHERE staff_id = %s", (alice,))
            have = {r[0] for r in cur.fetchall()}
            added = 0
            for rec, start, title, notes, ticks in ALICE_IMPORT:
                if title.lower() in have:
                    continue
                cur.execute(
                    "INSERT INTO office_tasks (title, notes, due_date, staff_id, recurrence, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (title, notes, start, alice, rec, alice))
                task_id = cur.fetchone()[0]
                for d in ticks:
                    cur.execute("INSERT INTO office_task_checks (task_id, occ_date, done_by) VALUES (%s, %s, %s) "
                                "ON CONFLICT DO NOTHING", (task_id, d, alice))
                added += 1
        conn.commit()
    return added


# ---- personal panels (Kateryna 2026-12-03): a girl's own lists on her page --------
# e.g. קטרינה's "❄️ תוכניות חורף". Each panel is a checklist; a girl can open more.
PANEL_SEED = [(4, "❄️ תוכניות חורף")]


def init_panels():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_panels (
                    id SERIAL PRIMARY KEY,
                    staff_id INTEGER NOT NULL REFERENCES office_staff(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS office_panel_items (
                    id SERIAL PRIMARY KEY,
                    panel_id INTEGER NOT NULL REFERENCES office_panels(id) ON DELETE CASCADE,
                    text TEXT NOT NULL,
                    done BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS office_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            for slot, title in PANEL_SEED:
                key = f"panel_seed_{slot}_{title}"
                cur.execute("INSERT INTO office_settings (key, value) VALUES (%s, 'done') ON CONFLICT DO NOTHING", (key,))
                if cur.rowcount:
                    cur.execute("INSERT INTO office_panels (staff_id, title) "
                                "SELECT id, %s FROM office_staff WHERE slot = %s", (title, slot))
        conn.commit()


def list_panels(staff_id: int) -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, title FROM office_panels WHERE staff_id=%s ORDER BY id", (staff_id,))
            panels = [dict(r) for r in cur.fetchall()]
            for p in panels:
                cur.execute("SELECT id, text, done FROM office_panel_items WHERE panel_id=%s "
                            "ORDER BY done, id", (p["id"],))
                p["items"] = [dict(r) for r in cur.fetchall()]
    return panels


def panel_owner(panel_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT staff_id FROM office_panels WHERE id=%s", (panel_id,))
            row = cur.fetchone()
    return row[0] if row else None


def item_owner(item_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT p.staff_id FROM office_panel_items i JOIN office_panels p ON p.id = i.panel_id "
                        "WHERE i.id=%s", (item_id,))
            row = cur.fetchone()
    return row[0] if row else None


def _exec(sql: str, args: tuple, returning=False):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            out = cur.fetchone()[0] if returning else None
        conn.commit()
    return out


def add_panel(staff_id: int, title: str) -> int:
    return _exec("INSERT INTO office_panels (staff_id, title) VALUES (%s, %s) RETURNING id", (staff_id, title), True)


def rename_panel(panel_id: int, title: str):
    _exec("UPDATE office_panels SET title=%s WHERE id=%s", (title, panel_id))


def delete_panel(panel_id: int):
    _exec("DELETE FROM office_panels WHERE id=%s", (panel_id,))


def add_panel_item(panel_id: int, text: str) -> int:
    return _exec("INSERT INTO office_panel_items (panel_id, text) VALUES (%s, %s) RETURNING id", (panel_id, text), True)


def set_panel_item(item_id: int, done=None, text=None):
    if done is not None:
        _exec("UPDATE office_panel_items SET done=%s WHERE id=%s", (bool(done), item_id))
    if text is not None:
        _exec("UPDATE office_panel_items SET text=%s WHERE id=%s", (text, item_id))


def delete_panel_item(item_id: int):
    _exec("DELETE FROM office_panel_items WHERE id=%s", (item_id,))


# ---- what each girl may see (Kateryna 2026-12-04) ---------------------------
# The main login and ליה (slot 0) choose, on the home page, which sections of
# the site each girl sees. Stored per girl in office_settings as a JSON list
# of the hidden section keys; nothing stored = she sees everything.
import json as _json

ACCESS_ADMIN_SLOTS = (0,)  # ליה; the main login always may


def _access_key(staff_id: int) -> str:
    return f"hidden_sections:{staff_id}"


# Defaults by slot, as Kateryna ticked them on 2026-12-04: what is NOT in
# the menu until someone changes it in 🔐 הרשאות.
_ALL_SECTIONS = ("status", "documents", "salary", "pension", "inventory", "accountant", "reports", "office")
# what existed before 📊 תמונת מצב: a list saved then knew only these
_FIRST_SECTIONS = ("documents", "salary", "pension", "inventory", "accountant", "reports", "office")
_SHOWN_BY_DEFAULT = {
    0: ("status", "reports"),                           # ליה
    1: ("office",),                                     # טטיאנה
    2: ("accountant", "office"),                        # אליס
    3: ("documents", "salary", "pension", "office"),    # אדלינה
    4: _ALL_SECTIONS,                                   # קטרינה
    5: ("accountant", "office"),                        # לירית
}


def get_hidden_sections(staff_id: int) -> list:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS office_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cur.execute("SELECT value FROM office_settings WHERE key=%s", (_access_key(staff_id),))
            row = cur.fetchone()
            cur.execute("SELECT slot FROM office_staff WHERE id=%s", (staff_id,))
            slot = cur.fetchone()
        conn.commit()
    shown = _SHOWN_BY_DEFAULT.get(slot[0] if slot else None, _ALL_SECTIONS)
    if not row:
        return [k for k in _ALL_SECTIONS if k not in shown]
    try:
        saved = _json.loads(row[0])
    except (ValueError, TypeError):
        saved = []
    # saved as {"hidden", "known"}; an older plain list knew _FIRST_SECTIONS.
    # A section added since then follows the default until it is set.
    hidden = list(saved.get("hidden", [])) if isinstance(saved, dict) else list(saved)
    known = saved.get("known", _FIRST_SECTIONS) if isinstance(saved, dict) else _FIRST_SECTIONS
    return hidden + [k for k in _ALL_SECTIONS if k not in known and k not in shown and k not in hidden]


def set_hidden_sections(staff_id: int, hidden: list):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS office_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cur.execute("INSERT INTO office_settings (key, value) VALUES (%s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        (_access_key(staff_id), _json.dumps({"hidden": sorted(set(hidden)), "known": list(_ALL_SECTIONS)})))
        conn.commit()


# ---- whose tasks each girl may see (Kateryna 2026-12-04) ---------------------
# On her page each girl has a 👁️ on/off switch: on (the default) = everyone
# sees her tasks; off = only she, the main login, ליה and the girls ticked
# for her in 🔐 הרשאות ("task_viewers").

def _settings_with_prefix(prefix: str) -> dict:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS office_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cur.execute("SELECT key, value FROM office_settings WHERE key LIKE %s", (prefix + "%",))
            rows = cur.fetchall()
        conn.commit()
    out = {}
    for key, value in rows:
        try:
            out[int(key[len(prefix):])] = _json.loads(value)
        except (ValueError, TypeError):
            pass
    return out


def _put_setting(key: str, value):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS office_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cur.execute("INSERT INTO office_settings (key, value) VALUES (%s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, _json.dumps(value)))
        conn.commit()


def task_privacy() -> dict:
    """{staff_id: {"public": bool, "viewers": [staff ids]}} for every girl with a setting."""
    public = _settings_with_prefix("tasks_public:")
    viewers = _settings_with_prefix("task_viewers:")
    return {sid: {"public": bool(public.get(sid, True)), "viewers": list(viewers.get(sid, []))}
            for sid in set(public) | set(viewers)}


def set_tasks_public(staff_id: int, public: bool):
    _put_setting(f"tasks_public:{staff_id}", bool(public))


def set_task_viewers(staff_id: int, viewers: list):
    _put_setting(f"task_viewers:{staff_id}", sorted({int(v) for v in viewers if int(v) != staff_id}))


def task_people(task_id: int):
    """(staff_id, created_by) of a task, or None."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT staff_id, created_by FROM office_tasks WHERE id=%s", (task_id,))
            return cur.fetchone()


# ---- ליה's panel (Kateryna 2026-12-04): per girl, may she see ניצול משמרת,
# and may she clock in/out from the app on a phone. -------------------------
# Defaults: ניצול משמרת as before (ליה and קטרינה); phone clock allowed.
GIRL_FLAGS = {
    "see_util": lambda slot: slot in MANAGER_SLOTS,
    "phone_clock": lambda slot: True,
}


def girl_flags() -> dict:
    """{flag: {staff_id: bool}} -- only what was set; see GIRL_FLAGS for defaults."""
    return {f: {k: bool(v) for k, v in _settings_with_prefix(f + ":").items()} for f in GIRL_FLAGS}


def girl_flag(flag: str, staff_id: int, slot) -> bool:
    return girl_flags()[flag].get(staff_id, GIRL_FLAGS[flag](slot))


def set_girl_flag(flag: str, staff_id: int, value: bool):
    _put_setting(f"{flag}:{staff_id}", bool(value))



# ---- ⏳ waiting, ➡️ postponing, 🌙 closing the day (Kateryna 2026-12-04) ------
POSTPONE_REASONS = ("לא הספקתי", "חיכיתי למישהו", "עדיפות אחרת", "אחר")
WAITING_FOR = ("ספק", 'רו"ח', "לקוח", "ליה", "קטרינה", "אחר")


def postpone_task(task_id: int, to_date: str, reason: str, staff_id=None):
    """Moves a one-off task to to_date (ends any waiting) and logs it."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT due_date FROM office_tasks WHERE id=%s", (task_id,))
            row = cur.fetchone()
            if not row:
                return
            cur.execute("UPDATE office_tasks SET due_date=%s, waiting_for=NULL, waiting_until=NULL WHERE id=%s",
                        (to_date, task_id))
            cur.execute("INSERT INTO office_task_postpones (task_id, staff_id, from_date, to_date, reason) "
                        "VALUES (%s, %s, %s, %s, %s)", (task_id, staff_id, row[0], to_date, reason))
        conn.commit()


def set_waiting(task_id: int, waiting_for, until):
    """waiting_for None ends the waiting."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE office_tasks SET waiting_for=%s, waiting_until=%s WHERE id=%s",
                        (waiting_for, until if waiting_for else None, task_id))
        conn.commit()


def close_day(staff_id: int, work_date: str, note: str, unresolved_titles: list):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO office_day_close (staff_id, work_date, note, unresolved, unresolved_titles)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (staff_id, work_date) DO UPDATE SET note=EXCLUDED.note,
                    unresolved=EXCLUDED.unresolved, unresolved_titles=EXCLUDED.unresolved_titles, closed_at=now()
            """, (staff_id, work_date, note or None, len(unresolved_titles), _json.dumps(unresolved_titles, ensure_ascii=False)))
        conn.commit()


def postpones_between(date_from: str, date_to: str) -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT p.task_id, p.staff_id, p.from_date, p.to_date, p.reason, p.created_at, t.title, t.staff_id AS owner
                FROM office_task_postpones p JOIN office_tasks t ON t.id = p.task_id
                WHERE (p.created_at AT TIME ZONE 'Asia/Jerusalem')::date BETWEEN %s AND %s ORDER BY p.created_at
            """, (date_from, date_to))
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for k in ("from_date", "to_date", "created_at"):
            if r[k] is not None:
                r[k] = r[k].isoformat()
    return rows


def day_closes(work_date: str) -> dict:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT staff_id, note, unresolved, unresolved_titles, closed_at FROM office_day_close "
                        "WHERE work_date=%s", (work_date,))
            rows = cur.fetchall()
    out = {}
    for r in rows:
        r = dict(r)
        r["unresolved_titles"] = _json.loads(r["unresolved_titles"] or "[]")
        r["closed_at"] = r["closed_at"].isoformat()
        out[r["staff_id"]] = r
    return out


# ---------- 📅 Uri's diary (Kateryna 2026-12-07) ----------
# Meetings / appointments for אורי, kept by ליה, קטרינה and the main login
# from his room in the office drawing.
def init_boss_diary():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_boss_events (
                    id SERIAL PRIMARY KEY,
                    ev_date DATE NOT NULL,
                    ev_time TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_by INTEGER,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS office_boss_events_date ON office_boss_events (ev_date);
            """)


def list_boss_events(date_from: str, date_to: str) -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, ev_date, ev_time, title, note FROM office_boss_events "
                        "WHERE ev_date BETWEEN %s AND %s ORDER BY ev_date, ev_time = '', ev_time, id",
                        (date_from, date_to))
            rows = cur.fetchall()
    for r in rows:
        r["ev_date"] = r["ev_date"].isoformat()
    return rows


def add_boss_event(ev_date: str, ev_time: str, title: str, note: str, created_by) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_boss_events (ev_date, ev_time, title, note, created_by) "
                        "VALUES (%s, %s, %s, %s, %s) RETURNING id", (ev_date, ev_time, title, note, created_by))
            return cur.fetchone()[0]


def update_boss_event(event_id: int, ev_date: str, ev_time: str, title: str, note: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE office_boss_events SET ev_date=%s, ev_time=%s, title=%s, note=%s WHERE id=%s",
                        (ev_date, ev_time, title, note, event_id))


def delete_boss_event(event_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_boss_events WHERE id=%s", (event_id,))


# ---------- 🏪 station files: lease, plans, reports (Kateryna 2026-12-07) ----------
# Per City Wash branch (keyed by its name as on Uri's board): the lease with
# its start / end dates (an alert to אורי and ליה as the end gets close) and
# files under תוכניות / דוחות.
BRANCH_DOC_KINDS = ("lease", "plans", "reports")


def init_branch_files():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_branch_docs (
                    id SERIAL PRIMARY KEY,
                    branch TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    mime TEXT NOT NULL DEFAULT 'application/octet-stream',
                    data BYTEA NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0,
                    uploaded_by INTEGER,
                    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS office_branch_docs_branch ON office_branch_docs (branch, kind);
                CREATE TABLE IF NOT EXISTS office_branch_lease (
                    branch TEXT PRIMARY KEY,
                    start_date DATE,
                    end_date DATE,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS office_branch_plan (
                    id SERIAL PRIMARY KEY,
                    branch TEXT NOT NULL,
                    title TEXT NOT NULL,
                    pct INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS office_branch_plan_branch ON office_branch_plan (branch);
            """)


def _iso(d):
    return d.isoformat() if d else ""


def branch_docs(branch: str) -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, kind, filename, size, uploaded_at FROM office_branch_docs "
                        "WHERE branch=%s ORDER BY uploaded_at DESC", (branch,))
            rows = cur.fetchall()
    for r in rows:
        r["uploaded_at"] = r["uploaded_at"].isoformat()
    return rows


def add_branch_doc(branch: str, kind: str, filename: str, mime: str, data: bytes, uploaded_by) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_branch_docs (branch, kind, filename, mime, data, size, uploaded_by) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                        (branch, kind, filename, mime, psycopg2.Binary(data), len(data), uploaded_by))
            return cur.fetchone()[0]


def get_branch_doc(doc_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT kind, filename, mime, data FROM office_branch_docs WHERE id=%s", (doc_id,))
            r = cur.fetchone()
    return None if not r else {"kind": r[0], "filename": r[1], "mime": r[2], "data": bytes(r[3])}


def branch_doc_kind(doc_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT kind FROM office_branch_docs WHERE id=%s", (doc_id,))
            r = cur.fetchone()
    return r[0] if r else None


def delete_branch_doc(doc_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_branch_docs WHERE id=%s", (doc_id,))


def branch_lease(branch: str) -> dict:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT start_date, end_date, note FROM office_branch_lease WHERE branch=%s", (branch,))
            r = cur.fetchone()
    return {"start": _iso(r[0]), "end": _iso(r[1]), "note": r[2]} if r else {"start": "", "end": "", "note": ""}


def set_branch_lease(branch: str, start: str, end: str, note: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO office_branch_lease (branch, start_date, end_date, note, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (branch) DO UPDATE SET start_date=EXCLUDED.start_date, end_date=EXCLUDED.end_date,
                    note=EXCLUDED.note, updated_at=now()
            """, (branch, start or None, end or None, note))


def all_lease_ends() -> dict:
    """{branch: "YYYY-MM-DD"} for every lease with an end date."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT branch, end_date FROM office_branch_lease WHERE end_date IS NOT NULL")
            return {b: e.isoformat() for b, e in cur.fetchall()}


def get_setting(key: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM office_settings WHERE key=%s", (key,))
            r = cur.fetchone()
    return r[0] if r else None


def set_setting(key: str, value: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_settings (key, value) VALUES (%s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (key, value))


# ---------- stations added from Uri's board (Kateryna 2026-12-07) ----------
_CUSTOM_KEY = "custom_branches"


def custom_branches() -> list:
    try:
        return _json.loads(get_setting(_CUSTOM_KEY) or "[]")
    except ValueError:
        return []


def add_custom_branch(b: dict):
    items = custom_branches()
    b["id"] = secrets.token_hex(5)
    items.append(b)
    set_setting(_CUSTOM_KEY, _json.dumps(items, ensure_ascii=False))


def delete_custom_branch(bid: str):
    items = [b for b in custom_branches() if b.get("id") != bid]
    set_setting(_CUSTOM_KEY, _json.dumps(items, ensure_ascii=False))


# ---------- a work plan per station, with how much of it is done (Kateryna 2026-12-07) ----------
def branch_plan(branch: str) -> list:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, title, pct, updated_at FROM office_branch_plan WHERE branch=%s ORDER BY id", (branch,))
            return [{"id": r[0], "title": r[1], "pct": r[2], "updated_at": r[3].isoformat()} for r in cur.fetchall()]


def add_plan_item(branch: str, title: str, pct: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_branch_plan (branch, title, pct) VALUES (%s, %s, %s)", (branch, title, pct))


def update_plan_item(item_id: int, title, pct):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            if title is not None:
                cur.execute("UPDATE office_branch_plan SET title=%s, updated_at=now() WHERE id=%s", (title, item_id))
            if pct is not None:
                cur.execute("UPDATE office_branch_plan SET pct=%s, updated_at=now() WHERE id=%s", (pct, item_id))


def delete_plan_item(item_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM office_branch_plan WHERE id=%s", (item_id,))


def plan_progress() -> dict:
    """{branch: average % done} for every station that has a plan."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT branch, ROUND(AVG(pct))::int FROM office_branch_plan GROUP BY branch")
            return {r[0]: r[1] for r in cur.fetchall()}


# ---------- extra full-access logins: Uri (Kateryna 2026-12-07) ----------
# Same rights as the main login (sees and manages everything). Only the
# password hash lives here; the first time the app starts it is copied into
# office_settings, so a later password change there is not overwritten.
_BOSS_KEY = "boss_logins"
_BOSS_SEED = {
    "uri@citywash.co.il": "pbkdf2_sha256$200000$1021a7f6de6eb683a36914ccddf5f50f$66ac1c992ee88a491f4a2dee46de0fda82df162b739d67403c438b645fe474df",
}


def _boss_logins() -> dict:
    try:
        return _json.loads(get_setting(_BOSS_KEY) or "{}")
    except ValueError:
        return {}


def init_boss_logins():
    logins = _boss_logins()
    missing = {u: h for u, h in _BOSS_SEED.items() if u not in logins}
    if missing:
        logins.update(missing)
        set_setting(_BOSS_KEY, _json.dumps(logins))


BOSS_NAMES = {"uri@citywash.co.il": "אורי"}


def boss_logins() -> list:
    """[{username, name}] -- shown in 🔐 הרשאות."""
    return [{"username": u, "name": BOSS_NAMES.get(u, u), "hidden": get_boss_hidden(u)} for u in _boss_logins()]


def get_boss_hidden(username: str) -> list:
    try:
        return _json.loads(get_setting("boss_hidden:" + (username or "").strip().lower()) or "[]")
    except ValueError:
        return []


def set_boss_hidden(username: str, hidden: list) -> bool:
    u = (username or "").strip().lower()
    if u not in _boss_logins():
        return False
    set_setting("boss_hidden:" + u, _json.dumps(sorted(set(hidden))))
    return True


def set_boss_password(username: str, password: str) -> bool:
    logins = _boss_logins()
    u = (username or "").strip().lower()
    if u not in logins:
        return False
    logins[u] = _hash_password(password)
    set_setting(_BOSS_KEY, _json.dumps(logins))
    return True


def check_boss_login(username: str, password: str) -> bool:
    stored = _boss_logins().get((username or "").strip().lower())
    return bool(stored) and _check_password(password, stored)
