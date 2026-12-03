"""
Tasks / reminders for the ניהול משרד tab (Kateryna 2026-12-03): what has to
be done, by when, for which branch and by whom, ticked off when done. Same
Postgres database as invoice_store.py.
"""
import os

import psycopg2
import psycopg2.extras


def _get_conn():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is not set")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return psycopg2.connect(url)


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

_FIELDS = ("title", "notes", "due_date", "branch", "assignee", "staff_id")


def list_tasks() -> list:
    """Open tasks first (by due date, undated last), then done ones (most
    recently done first)."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, title, notes, due_date, branch, assignee, staff_id, done_at, created_at
                FROM office_tasks
                ORDER BY (done_at IS NOT NULL), due_date NULLS LAST, done_at DESC, id
            """)
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for k in ("due_date", "done_at", "created_at"):
            if r[k] is not None:
                r[k] = r[k].isoformat()
    return rows


def create_task(fields: dict) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO office_tasks (title, notes, due_date, branch, assignee, staff_id) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                tuple(fields.get(k) or None for k in _FIELDS),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def update_task(task_id: int, fields: dict):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE office_tasks SET title=%s, notes=%s, due_date=%s, branch=%s, assignee=%s, "
                "staff_id=%s WHERE id=%s",
                tuple(fields.get(k) or None for k in _FIELDS) + (task_id,),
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
                SELECT id, slot, name, role, (photo IS NOT NULL) AS has_photo,
                       extract(epoch FROM updated_at)::bigint AS version
                FROM office_staff ORDER BY slot
            """)
            return [dict(r) for r in cur.fetchall()]


def update_staff(staff_id: int, name: str, role: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE office_staff SET name=%s, role=%s, updated_at=now() WHERE id=%s",
                        (name or None, role or None, staff_id))
        conn.commit()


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
