"""
Monthly salary work sheets for the שכר tab -- the table Kateryna keeps per
company and month (one block per branch: employee, ת.ז, rate, hours at
100/125/150%, days, travel, bonus, advance, notes). Stored as one JSON
document per (company, month) so the sheet's columns can evolve without
schema changes. Same Postgres database as invoice_store.py.
"""
import os

import psycopg2

import db
import psycopg2.extras


def _get_conn():
    # pooled: see db.py (Kateryna 2026-12-07, the app was slow)
    return db.get_conn()


def init_db():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS salary_sheets (
                    company TEXT NOT NULL,
                    month TEXT NOT NULL,
                    data JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (company, month)
                );
            """)
        conn.commit()


def get_sheet(company: str, month: str):
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT data, updated_at FROM salary_sheets WHERE company=%s AND month=%s",
                        (company, month))
            row = cur.fetchone()
    return dict(row) if row else None


def list_months(company: str) -> list:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT month FROM salary_sheets WHERE company=%s ORDER BY month", (company,))
            return [r[0] for r in cur.fetchall()]


def list_reports():
    """Every saved salary report (the סרגל report of the שכר page):
    [(company, month, data)], company without its "report-" prefix."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT company, month, data FROM salary_sheets "
                        "WHERE company LIKE 'report-%%' ORDER BY month")
            return [(c[len("report-"):], m, d) for c, m, d in cur.fetchall()]


def save_sheet(company: str, month: str, data: dict):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO salary_sheets (company, month, data) VALUES (%s, %s, %s)
                ON CONFLICT (company, month) DO UPDATE SET data=EXCLUDED.data, updated_at=now()
            """, (company, month, psycopg2.extras.Json(data)))
        conn.commit()


def seed_sheet(company: str, month: str, data: dict) -> bool:
    """Insert a sheet only if that month has nothing saved yet."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO salary_sheets (company, month, data) VALUES (%s, %s, %s)
                ON CONFLICT (company, month) DO NOTHING
            """, (company, month, psycopg2.extras.Json(data)))
            inserted = cur.rowcount == 1
        conn.commit()
    return inserted


def move_loan_notes(company: str) -> int:
    """Move "הלוואה" parts of a row's notes into its own `loan` field
    (sheets saved before the loan column existed). Idempotent."""
    moved = 0
    for month in list_months(company):
        sheet = get_sheet(company, month)
        data = (sheet or {}).get("data") or {}
        changed = False
        for rows in (data.get("branches") or {}).values():
            for row in rows:
                if row.get("loan") or "הלוואה" not in (row.get("notes") or ""):
                    continue
                parts = [p.strip() for p in row["notes"].split("|")]
                loan = [p for p in parts if "הלוואה" in p]
                rest = [p for p in parts if "הלוואה" not in p and p]
                row["loan"] = " | ".join(loan)
                if rest:
                    row["notes"] = " | ".join(rest)
                else:
                    row.pop("notes", None)
                changed = True
                moved += 1
        if changed:
            save_sheet(company, month, data)
    return moved


def clear_sheet_once(company: str, month: str, saved_before: str, branch_keys=()) -> bool:
    """Saves the month as an empty sheet (no employees in any branch) if it
    was last saved before `saved_before` (ISO time). Clearing it saves it
    again, and so does anything she enters later, so this runs only once.
    Returns whether it cleared."""
    from datetime import datetime
    sheet = get_sheet(company, month)
    if sheet and sheet["updated_at"] >= datetime.fromisoformat(saved_before):
        return False
    # A month never saved still shows the previous month's employees, so it
    # is saved empty too.
    keys = (sheet["data"].get("branches") or {}) if sheet else branch_keys
    branches = {k: [] for k in keys}
    save_sheet(company, month, {"branches": branches})
    return True


# The "עובדים לפי תחנה" board is one JSON document in the same table, under
# its own key (no month).
_BOARD_KEY = ("stations", "board")


def get_stations_board():
    row = get_sheet(*_BOARD_KEY)
    if row:
        return row["data"]
    import stations_seed
    return {"stations": stations_seed.STATIONS_SEED}


def save_stations_board(data: dict):
    save_sheet(*_BOARD_KEY, data)
