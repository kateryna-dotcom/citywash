"""
Storage layer for the "מלАי" (inventory) section: incoming supplier
invoices detected in Gmail, their extracted text, and (once parsing is
tuned per-supplier) structured line items ready for review before entry
into Cash On Tab.

Backed by the same Postgres database as pension_store.py (DATABASE_URL).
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
    """Creates the invoice_records table if it doesn't exist yet. Safe to call on every startup."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS invoice_records (
                    id SERIAL PRIMARY KEY,
                    gmail_message_id TEXT UNIQUE NOT NULL,
                    supplier_domain TEXT,
                    sender_email TEXT,
                    subject TEXT,
                    received_at TIMESTAMPTZ,
                    pdf_filename TEXT,
                    raw_text TEXT,
                    branch TEXT,
                    invoice_number TEXT,
                    line_items JSONB,
                    status TEXT NOT NULL DEFAULT 'needs_review',
                    note TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
            # Original PDF bytes -- lets a parser fix be re-applied to an
            # already-ingested invoice (via /api/inventory/reparse) without
            # needing a fresh Gmail fetch, and lets some suppliers'
            # parsers re-extract with a different method (e.g. pdftotext
            # -layout for hadarrosen, which keeps table columns pypdf's
            # plain extract_text() sometimes garbles or drops).
            cur.execute("ALTER TABLE invoice_records ADD COLUMN IF NOT EXISTS pdf_data BYTEA;")
            # Which City Wash legal entity (companies.py) the invoice was
            # billed to -- same auto-detect-then-editable pattern as branch.
            cur.execute("ALTER TABLE invoice_records ADD COLUMN IF NOT EXISTS company TEXT;")
            # When the bookkeeper marked the invoice שולם on the מנהלת
            # חשבונות tab (NULL = still to pay).
            cur.execute("ALTER TABLE invoice_records ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;")
            # One-time backfill (idempotent -- the WHERE clause matches
            # nothing on later startups) for records ingested before
            # invoice_ingest._is_non_invoice_subject existed: bank-transfer
            # receipts / כרטסת / גיול חובות that got created as ordinary
            # needs_review/no_pdf_found rows and were cluttering the מлАи
            # review list with nothing to actually review (Kateryna
            # 2026-09-23). Restricted to those two statuses so a completed
            # ("ok") record is never silently hidden. Extended 2026-09-28
            # for morning.co's קבלה payment receipts, which only started
            # arriving once the has:attachment query-grouping bug was fixed
            # (#72) -- same "^" start-anchor as the Python regex, so this
            # can't match a real חשבונית subject that merely mentions קבלה
            # later in the text. Extended 2026-10-26 for order confirmations
            # (הזמנה) and purchase summaries (ריכוז רכישות), and for
            # ריצ'י שאיבות (pumping services, not stock) -- never a
            # subject mentioning זיכוי, which must stay visible.
            cur.execute(r"""
                UPDATE invoice_records SET status='irrelevant', updated_at=now()
                WHERE status IN ('needs_review', 'no_pdf_found')
                  AND subject ~ 'העברה\s*(לבנק|בנקאית)|כרטסת|גיול\s*חוב|^\s*קבלה\y|^\s*הזמנה\y|ריכוז\s*רכישות|ריצ.?י\s*שאיבות'
                  AND subject !~ 'זיכוי'
            """)
            # Credits Kateryna is still waiting for from a supplier (the
            # מנהלת חשבונות tab's red "מחכה לזיכוי" mark). received_at NULL =
            # still open; invoice_number is free text so a credit can refer
            # to an invoice outside the current filter or with no record.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pending_credits (
                    id SERIAL PRIMARY KEY,
                    supplier_domain TEXT NOT NULL,
                    invoice_number TEXT,
                    amount NUMERIC,
                    note TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    received_at TIMESTAMPTZ
                );
            """)
            # Photos / PDFs attached to a pending credit (e.g. a picture of
            # the damaged product), Kateryna 2026-12-03.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pending_credit_files (
                    id SERIAL PRIMARY KEY,
                    credit_id INTEGER NOT NULL REFERENCES pending_credits(id) ON DELETE CASCADE,
                    filename TEXT,
                    content_type TEXT NOT NULL,
                    data BYTEA NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
            """)
        conn.commit()


def message_already_processed(gmail_message_id: str) -> bool:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM invoice_records WHERE gmail_message_id=%s", (gmail_message_id,))
            return cur.fetchone() is not None


def create_record(fields: dict) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO invoice_records
                    (gmail_message_id, supplier_domain, sender_email, subject, received_at,
                     pdf_filename, raw_text, branch, invoice_number, line_items, status, note, pdf_data, company)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (gmail_message_id) DO NOTHING
                RETURNING id
            """, (
                fields.get("gmail_message_id"),
                fields.get("supplier_domain"),
                fields.get("sender_email"),
                fields.get("subject"),
                fields.get("received_at"),
                fields.get("pdf_filename"),
                fields.get("raw_text"),
                fields.get("branch"),
                fields.get("invoice_number"),
                psycopg2.extras.Json(fields.get("line_items")) if fields.get("line_items") is not None else None,
                fields.get("status", "needs_review"),
                fields.get("note"),
                psycopg2.Binary(fields["pdf_data"]) if fields.get("pdf_data") is not None else None,
                fields.get("company"),
            ))
            row = cur.fetchone()
        conn.commit()
    return row[0] if row else None


# Columns for list/get -- deliberately excludes pdf_data (can be several
# hundred KB per row; would bloat every list response and can't be JSON-
# serialized directly). Use get_pdf_data() to fetch it when actually needed.
_RECORD_COLUMNS = (
    "id, gmail_message_id, supplier_domain, sender_email, subject, received_at, "
    "pdf_filename, raw_text, branch, invoice_number, line_items, status, note, "
    "created_at, updated_at, company"
)


def get_pdf_data(record_id: int) -> bytes:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pdf_data FROM invoice_records WHERE id=%s", (record_id,))
            row = cur.fetchone()
    if not row or row[0] is None:
        return None
    return bytes(row[0])


def list_records(branch: str = None, limit: int = 200) -> list:
    """status='irrelevant' (bank-transfer receipts, כרטסת, גיול חובות --
    see invoice_ingest._is_non_invoice_subject) is excluded by default: those
    rows only exist so the message isn't re-fetched on a future scan, not to
    be reviewed."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if branch:
                cur.execute(f"""
                    SELECT {_RECORD_COLUMNS} FROM invoice_records
                    WHERE branch=%s AND status <> 'irrelevant'
                    ORDER BY (status = 'needs_review') DESC, received_at DESC LIMIT %s
                """, (branch, limit))
            else:
                cur.execute(f"""
                    SELECT {_RECORD_COLUMNS} FROM invoice_records
                    WHERE status <> 'irrelevant'
                    ORDER BY (status = 'needs_review') DESC, received_at DESC LIMIT %s
                """, (limit,))
            return [dict(r) for r in cur.fetchall()]


def list_records_for_report() -> list:
    """Every invoice/credit note (status <> 'irrelevant'), whatever its
    review status, for the מלאי tab's Excel report -- deliberately
    unlimited, unlike list_records()'s 200-row page cap, so a report over a
    long date range isn't silently cut off. Includes raw_text only so the
    caller can backfill a blank invoice_number / detect זיכוי; strip it
    before sending to the client."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, branch, supplier_domain, sender_email, company, received_at, line_items,
                       invoice_number, subject, raw_text, status, paid_at
                FROM invoice_records WHERE status <> 'irrelevant'
                ORDER BY received_at
            """)
            return [dict(r) for r in cur.fetchall()]


def list_open_records_for_supplier(supplier_domain: str) -> list:
    """id + line_items of every not-yet-handled invoice from this supplier
    -- used to apply an item correction Kateryna just made to the same
    product on the other invoices still waiting in the review list."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, line_items FROM invoice_records
                WHERE supplier_domain=%s AND status IN ('needs_review', 'no_pdf_found')
                  AND line_items IS NOT NULL
            """, (supplier_domain,))
            return [dict(r) for r in cur.fetchall()]


def count_by_supplier_and_status() -> list:
    """Temporary diagnostic (2026-09-28, see web_app._last_invoice_scan) --
    every (supplier_domain, status) pair with its row count, INCLUDING
    status='irrelevant' (list_records() excludes those). Answers directly
    whether any row exists at all for a given supplier_domain, regardless
    of what status it landed in -- a record that got created early with
    status='no_pdf_found' before check-now's errors were made visible
    would otherwise look identical to "never seen" from the outside."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT supplier_domain, status, count(*) AS n
                FROM invoice_records GROUP BY supplier_domain, status
                ORDER BY supplier_domain, status
            """)
            return [dict(r) for r in cur.fetchall()]


def list_branches() -> list:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT branch FROM invoice_records
                WHERE branch IS NOT NULL AND branch <> '' ORDER BY branch
            """)
            return [r[0] for r in cur.fetchall()]


def get_record(record_id: int) -> dict:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SELECT {_RECORD_COLUMNS} FROM invoice_records WHERE id=%s", (record_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def replace_pdf_content(record_id: int, pdf_data: bytes, raw_text: str,
                        invoice_number: str, line_items: list):
    """Used when a stored PDF turned out to hold several invoices and was
    split: this record keeps just the first one."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET pdf_data=%s, raw_text=%s, invoice_number=%s, "
                "line_items=%s, updated_at=now() WHERE id=%s",
                (psycopg2.Binary(pdf_data), raw_text, invoice_number,
                 psycopg2.extras.Json(line_items) if line_items is not None else None, record_id),
            )
        conn.commit()


def fill_missing_pdf(record_id: int, pdf_filename: str, pdf_data: bytes, raw_text: str,
                     invoice_number: str, branch: str, company: str, line_items: list):
    """A no_pdf_found record whose PDF could be fetched after all becomes a
    normal needs_review invoice. Keeps a branch/company already set."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET pdf_filename=%s, pdf_data=%s, raw_text=%s, "
                "invoice_number=COALESCE(NULLIF(invoice_number, ''), %s), "
                "branch=COALESCE(NULLIF(branch, ''), %s), company=COALESCE(NULLIF(company, ''), %s), "
                "line_items=%s, status='needs_review', updated_at=now() "
                "WHERE id=%s AND status='no_pdf_found'",
                (pdf_filename, psycopg2.Binary(pdf_data), raw_text, invoice_number, branch, company,
                 psycopg2.extras.Json(line_items) if line_items is not None else None, record_id),
            )
        conn.commit()


def update_line_items(record_id: int, line_items: list):
    """Full replace of an invoice's line_items -- used after re-running the
    parser against the already-stored raw_text (e.g. following a parser
    bug fix), so she doesn't have to wait for a fresh Gmail fetch."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET line_items=%s, "
                "status = CASE WHEN status IN ('no_pdf_found', 'irrelevant') THEN status ELSE 'needs_review' END, "
                "updated_at=now() WHERE id=%s",
                (psycopg2.extras.Json(line_items) if line_items is not None else None, record_id),
            )
        conn.commit()


def update_line_item(record_id: int, item_index: int, updates: dict):
    """Merges `updates` into line_items[item_index] for one invoice record
    (used e.g. to mark a low-confidence / price-mismatch item as resolved
    once Kateryna has fixed or confirmed it)."""
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT line_items FROM invoice_records WHERE id=%s", (record_id,))
            row = cur.fetchone()
            if not row or not row["line_items"]:
                return
            items = row["line_items"]
            if item_index < 0 or item_index >= len(items):
                return
            items[item_index].update(updates)
            cur.execute(
                "UPDATE invoice_records SET line_items=%s, updated_at=now() WHERE id=%s",
                (psycopg2.extras.Json(items), record_id),
            )
        conn.commit()


def update_branch(record_id: int, branch: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET branch=%s, updated_at=now() WHERE id=%s",
                (branch, record_id),
            )
        conn.commit()


def update_paid(record_id: int, paid: bool):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET paid_at = CASE WHEN %s THEN now() ELSE NULL END, "
                "updated_at=now() WHERE id=%s",
                (paid, record_id),
            )
        conn.commit()


def update_company(record_id: int, company: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET company=%s, updated_at=now() WHERE id=%s",
                (company, record_id),
            )
        conn.commit()


def update_invoice_number(record_id: int, invoice_number: str):
    """Used by /api/inventory/reparse so a fix to invoice-number detection
    (e.g. a supplier whose subject/PDF text didn't match the regex before)
    can backfill already-ingested records without a fresh Gmail fetch."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET invoice_number=%s, updated_at=now() WHERE id=%s",
                (invoice_number, record_id),
            )
        conn.commit()


def update_status(record_id: int, status: str, note: str = None):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE invoice_records SET status=%s, note=%s, updated_at=now() WHERE id=%s
            """, (status, note, record_id))
        conn.commit()


def delete_record(record_id: int):
    """Removes an invoice card from the review list (e.g. she doesn't need
    it -- a duplicate, or not relevant to her). The row is kept, marked
    'irrelevant' (hidden everywhere, like a bank-transfer receipt), rather
    than deleted: live 2026-11-12, a deleted card came straight back on the
    next mail check, because with no row left for its Gmail message the
    scan treated it as new. The PDF bytes are dropped -- they're no longer
    needed. Does not touch item_mappings."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE invoice_records SET status='irrelevant', note='נמחק ע\"י המשתמשת', "
                "pdf_data=NULL, updated_at=now() WHERE id=%s",
                (record_id,),
            )
        conn.commit()


def list_open_credits() -> list:
    with _get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, supplier_domain, invoice_number, amount, note, created_at
                FROM pending_credits WHERE received_at IS NULL ORDER BY created_at
            """)
            rows = [dict(r) for r in cur.fetchall()]
            files = {}
            if rows:
                cur.execute("""
                    SELECT id, credit_id, filename, content_type FROM pending_credit_files
                    WHERE credit_id = ANY(%s) ORDER BY id
                """, ([r["id"] for r in rows],))
                for f in cur.fetchall():
                    files.setdefault(f["credit_id"], []).append(
                        {"id": f["id"], "filename": f["filename"], "content_type": f["content_type"]})
    for r in rows:
        if r["amount"] is not None:
            r["amount"] = float(r["amount"])
        r["files"] = files.get(r["id"], [])
    return rows


def create_credit(supplier_domain: str, invoice_number: str, amount, note: str) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO pending_credits (supplier_domain, invoice_number, amount, note)
                VALUES (%s, %s, %s, %s) RETURNING id
            """, (supplier_domain, invoice_number or None, amount, note or None))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def mark_credit_received(credit_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE pending_credits SET received_at=now() WHERE id=%s", (credit_id,))
        conn.commit()


def update_credit_note(credit_id: int, note: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE pending_credits SET note=%s WHERE id=%s", (note or None, credit_id))
        conn.commit()


def add_credit_file(credit_id: int, filename: str, content_type: str, data: bytes) -> int:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO pending_credit_files (credit_id, filename, content_type, data)
                VALUES (%s, %s, %s, %s) RETURNING id
            """, (credit_id, filename or None, content_type, psycopg2.Binary(data)))
            new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def get_credit_file(file_id: int):
    """Returns (filename, content_type, bytes) or None."""
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT filename, content_type, data FROM pending_credit_files WHERE id=%s",
                        (file_id,))
            row = cur.fetchone()
    return (row[0], row[1], bytes(row[2])) if row else None


def delete_credit_file(file_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_credit_files WHERE id=%s", (file_id,))
        conn.commit()


def delete_credit(credit_id: int):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_credits WHERE id=%s", (credit_id,))
        conn.commit()
