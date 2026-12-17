"""
Storage layer for the "פנסיה" (pension) section: per-employee pension-fund
records, including a login/password for the fund's website.

Backed by Postgres (DATABASE_URL env var, e.g. Render's free Postgres).
Passwords are encrypted at rest with a symmetric key (PENSION_ENCRYPTION_KEY
env var, a Fernet key) -- never stored in plain text in the database.

Set these env vars in Render (Settings -> Environment), never in git:
  DATABASE_URL            postgres connection string (Render provides this)
  PENSION_ENCRYPTION_KEY  a Fernet key, generate once with:
                             python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
                           and keep it constant -- changing it makes existing
                           stored passwords undecryptable.
"""
import os

import psycopg2

import db
import psycopg2.extras
from cryptography.fernet import Fernet, InvalidToken


def _get_fernet() -> Fernet:
    key = os.environ.get("PENSION_ENCRYPTION_KEY")
    if not key:
        raise RuntimeError("PENSION_ENCRYPTION_KEY environment variable is not set")
    return Fernet(key.encode())


def _get_conn():
    # pooled: see db.py (Kateryna 2026-12-07, the app was slow)
    return db.get_conn()


def init_db():
    """Creates the pension_records table if it doesn't exist yet. Safe to call on every startup."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pension_records (
                    id SERIAL PRIMARY KEY,
                    employee_name TEXT,
                    company_name TEXT,
                    fund_name TEXT,
                    portal_url TEXT,
                    portal_username TEXT,
                    portal_password_encrypted TEXT,
                    notes TEXT,
                    has_issue BOOLEAN NOT NULL DEFAULT FALSE,
                    issue_description TEXT,
                    transfer_accounts JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
            # Table predates the company+fund redesign, where employee_name
            # was required. New records no longer set it -- relax the
            # constraint on tables created before this change (no-op if
            # already nullable).
            cur.execute("ALTER TABLE pension_records ALTER COLUMN employee_name DROP NOT NULL;")
            # Table may predate the transfer-accounts field too.
            cur.execute("ALTER TABLE pension_records ADD COLUMN IF NOT EXISTS transfer_accounts JSONB;")
            # Open-debt tracking per company+fund (Kateryna 2026-12-17): the
            # debt itself (קרן), the interest/linkage the fund adds on top
            # (פירות), the months it covers and where handling stands.
            cur.execute("ALTER TABLE pension_records ADD COLUMN IF NOT EXISTS debt_amount NUMERIC(12,2);")
            cur.execute("ALTER TABLE pension_records ADD COLUMN IF NOT EXISTS interest_amount NUMERIC(12,2);")
            cur.execute("ALTER TABLE pension_records ADD COLUMN IF NOT EXISTS debt_period TEXT;")
            cur.execute("ALTER TABLE pension_records ADD COLUMN IF NOT EXISTS handling_status TEXT;")
            # Her own short note for the debts table -- separate from the
            # fund card's internal notes (Kateryna 2026-12-17).
            cur.execute("ALTER TABLE pension_records ADD COLUMN IF NOT EXISTS debt_notes TEXT;")

            # PDF attachments for the "יש בעיה / חוב" flag -- e.g. a debt
            # notice from the fund. Stored as bytes directly in Postgres
            # (small internal tool, no need for a separate file store).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pension_attachments (
                    id SERIAL PRIMARY KEY,
                    record_id INTEGER NOT NULL REFERENCES pension_records(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,
                    content_type TEXT,
                    file_data BYTEA NOT NULL,
                    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
        conn.commit()


def list_records() -> list:
    fernet = _get_fernet()
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM pension_records ORDER BY has_issue DESC, employee_name ASC")
            rows = [dict(r) for r in cur.fetchall()]

    for row in rows:
        enc = row.pop("portal_password_encrypted", None)
        if enc:
            try:
                row["portal_password"] = fernet.decrypt(enc.encode()).decode()
            except InvalidToken:
                row["portal_password"] = None
        else:
            row["portal_password"] = ""
    return rows


def create_record(fields: dict) -> int:
    fernet = _get_fernet()
    password = fields.get("portal_password") or ""
    encrypted = fernet.encrypt(password.encode()).decode() if password else None

    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO pension_records
                    (employee_name, company_name, fund_name, portal_url, portal_username,
                     portal_password_encrypted, notes, has_issue, issue_description)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (
                fields.get("employee_name", ""),
                fields.get("company_name", ""),
                fields.get("fund_name", ""),
                fields.get("portal_url", ""),
                fields.get("portal_username", ""),
                encrypted,
                fields.get("notes", ""),
                bool(fields.get("has_issue")),
                fields.get("issue_description", ""),
            ))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def update_record(record_id: int, fields: dict):
    fernet = _get_fernet()
    password = fields.get("portal_password")
    with _get_conn() as conn:
        with conn.cursor() as cur:
            if password:
                encrypted = fernet.encrypt(password.encode()).decode()
                cur.execute("""
                    UPDATE pension_records SET
                        employee_name=%s, company_name=%s, fund_name=%s, portal_url=%s,
                        portal_username=%s, portal_password_encrypted=%s, notes=%s,
                        has_issue=%s, issue_description=%s, updated_at=now()
                    WHERE id=%s
                """, (
                    fields.get("employee_name", ""), fields.get("company_name", ""),
                    fields.get("fund_name", ""), fields.get("portal_url", ""),
                    fields.get("portal_username", ""), encrypted, fields.get("notes", ""),
                    bool(fields.get("has_issue")), fields.get("issue_description", ""),
                    record_id,
                ))
            else:
                # password left blank in the edit form -> keep the existing one
                cur.execute("""
                    UPDATE pension_records SET
                        employee_name=%s, company_name=%s, fund_name=%s, portal_url=%s,
                        portal_username=%s, notes=%s, has_issue=%s, issue_description=%s,
                        updated_at=now()
                    WHERE id=%s
                """, (
                    fields.get("employee_name", ""), fields.get("company_name", ""),
                    fields.get("fund_name", ""), fields.get("portal_url", ""),
                    fields.get("portal_username", ""), fields.get("notes", ""),
                    bool(fields.get("has_issue")), fields.get("issue_description", ""),
                    record_id,
                ))
        conn.commit()


def get_record(company_name: str, fund_name: str) -> dict:
    """One record per (company, fund) cell in the new matrix UI. Returns
    None if Kateryna hasn't filled anything in for this cell yet."""
    fernet = _get_fernet()
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM pension_records WHERE company_name=%s AND fund_name=%s ORDER BY id DESC LIMIT 1",
                (company_name, fund_name),
            )
            row = cur.fetchone()
    if not row:
        return None
    row = dict(row)
    enc = row.pop("portal_password_encrypted", None)
    if enc:
        try:
            row["portal_password"] = fernet.decrypt(enc.encode()).decode()
        except InvalidToken:
            row["portal_password"] = None
    else:
        row["portal_password"] = ""
    return row


def list_summary_for_company(company_name: str) -> dict:
    """{fund_name: {"exists": bool, "has_issue": bool}} for every fund that
    already has a saved record under this company -- used to show a status
    dot on each fund card without loading the full (decrypted) record."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT fund_name, has_issue FROM pension_records WHERE company_name=%s",
                (company_name,),
            )
            rows = cur.fetchall()
    return {r["fund_name"]: {"exists": True, "has_issue": r["has_issue"]} for r in rows}


def upsert_record(company_name: str, fund_name: str, fields: dict) -> int:
    """Creates the (company, fund) record if it doesn't exist yet, otherwise
    updates it in place -- one cell, one record. The password field always
    reflects (and overwrites with) whatever is currently in the form --
    the UI now shows the saved password in plain text when the cell is
    opened, so there's no more "leave blank to keep the old one" ambiguity.
    Still encrypted at rest in Postgres (Fernet); that's invisible to her,
    just protects the DB itself."""
    existing = get_record(company_name, fund_name)
    fernet = _get_fernet()
    password = fields.get("portal_password") or ""
    # 2-5 named accounts used when transferring/reporting deposits for this
    # company+fund cell. Stored as a plain JSON list of strings.
    accounts = [a.strip() for a in (fields.get("transfer_accounts") or []) if a and a.strip()]
    accounts_json = psycopg2.extras.Json(accounts)
    debt = _money(fields.get("debt_amount"))
    interest = _money(fields.get("interest_amount"))
    period = (fields.get("debt_period") or "").strip()
    status = (fields.get("handling_status") or "").strip()

    with _get_conn() as conn:
        with conn.cursor() as cur:
            if existing:
                encrypted = fernet.encrypt(password.encode()).decode() if password else None
                cur.execute("""
                    UPDATE pension_records SET
                        portal_url=%s, portal_username=%s, portal_password_encrypted=%s,
                        notes=%s, has_issue=%s, transfer_accounts=%s,
                        debt_amount=%s, interest_amount=%s, debt_period=%s, handling_status=%s,
                        updated_at=now()
                    WHERE id=%s
                """, (
                    fields.get("portal_url", ""), fields.get("portal_username", ""),
                    encrypted, fields.get("notes", ""), bool(fields.get("has_issue")),
                    accounts_json, debt, interest, period, status, existing["id"],
                ))
                conn.commit()
                return existing["id"]
            else:
                encrypted = fernet.encrypt(password.encode()).decode() if password else None
                cur.execute("""
                    INSERT INTO pension_records
                        (employee_name, company_name, fund_name, portal_url, portal_username,
                         portal_password_encrypted, notes, has_issue, transfer_accounts,
                         debt_amount, interest_amount, debt_period, handling_status)
                    VALUES ('', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                """, (
                    company_name, fund_name, fields.get("portal_url", ""),
                    fields.get("portal_username", ""), encrypted,
                    fields.get("notes", ""), bool(fields.get("has_issue")), accounts_json,
                    debt, interest, period, status,
                ))
                new_id = cur.fetchone()[0]
                conn.commit()
                return new_id


def _money(value):
    """'1,234.50' / 1234.5 / '' -> float or None (empty field = no amount)."""
    if value is None:
        return None
    text = str(value).replace(",", "").replace("₪", "").strip()
    if not text:
        return None
    try:
        return round(float(text), 2)
    except ValueError:
        return None


def save_debt(company_name: str, fund_name: str, fields: dict) -> int:
    """Only the debt columns of one company+fund cell -- edited straight in
    the debts table (Kateryna 2026-12-17). Every fund of every company is
    listed there, so a cell with no record yet gets an empty one; the
    login/notes/accounts of an existing one stay as they are."""
    values = (
        _money(fields.get("debt_amount")), _money(fields.get("interest_amount")),
        (fields.get("debt_period") or "").strip(),
        (fields.get("handling_status") or "").strip(),
        (fields.get("debt_notes") or "").strip(),
    )
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE pension_records SET
                    debt_amount=%s, interest_amount=%s, debt_period=%s, handling_status=%s,
                    debt_notes=%s, updated_at=now()
                WHERE company_name=%s AND fund_name=%s
                RETURNING id
            """, values + (company_name, fund_name))
            row = cur.fetchone()
            if not row:
                cur.execute("""
                    INSERT INTO pension_records
                        (employee_name, company_name, fund_name, has_issue, transfer_accounts,
                         debt_amount, interest_amount, debt_period, handling_status, debt_notes)
                    VALUES ('', %s, %s, false, '[]'::jsonb, %s, %s, %s, %s, %s)
                    RETURNING id
                """, (company_name, fund_name) + values)
                row = cur.fetchone()
        conn.commit()
    return row[0]


def list_debts() -> list:
    """Debt columns of every saved company+fund cell -- the page lays them
    over the full company x fund list for the debts table and the
    "כמה להעביר" page. No login details and no internal notes here."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT r.id, r.company_name, r.fund_name, r.has_issue,
                       r.debt_amount, r.interest_amount, r.debt_period, r.handling_status,
                       r.debt_notes, r.updated_at,
                       (SELECT count(*) FROM pension_attachments a WHERE a.record_id = r.id) AS attachments
                FROM pension_records r
                WHERE r.company_name IS NOT NULL AND r.company_name <> ''
                ORDER BY r.company_name, r.fund_name
            """)
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for k in ("debt_amount", "interest_amount"):
            r[k] = float(r[k]) if r[k] is not None else None
        r["updated_at"] = r["updated_at"].isoformat() if r["updated_at"] else None
    return rows


def list_attachments(record_id: int) -> list:
    """Metadata only (no file bytes) -- used to render the attachment list
    in the review UI without pulling whole PDFs over the wire."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, filename, content_type, uploaded_at FROM pension_attachments "
                "WHERE record_id=%s ORDER BY uploaded_at ASC",
                (record_id,),
            )
            return [dict(r) for r in cur.fetchall()]


def add_attachment(record_id: int, filename: str, content_type: str, data: bytes) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO pension_attachments (record_id, filename, content_type, file_data)
                VALUES (%s, %s, %s, %s)
                RETURNING id
            """, (record_id, filename, content_type, psycopg2.Binary(data)))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def get_attachment(attachment_id: int) -> dict:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, filename, content_type, file_data FROM pension_attachments WHERE id=%s",
                (attachment_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    row = dict(row)
    row["file_data"] = bytes(row["file_data"])
    return row


def delete_attachment(attachment_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pension_attachments WHERE id=%s", (attachment_id,))
        conn.commit()


def delete_record(record_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pension_records WHERE id=%s", (record_id,))
        conn.commit()
