"""
Minimal Gmail API client used to auto-detect new supplier invoices and
download their PDF attachments -- runs server-side (on Render), independent
of any interactive session.

Auth: OAuth "installed app" refresh-token flow. One-time setup was done via
Google Cloud Console + OAuth Playground (see project notes); the resulting
long-lived refresh token is exchanged for a short-lived access token on
every call.

Env vars required (set in Render, never in git):
    GMAIL_CLIENT_ID
    GMAIL_CLIENT_SECRET
    GMAIL_REFRESH_TOKEN

Scope needed: https://www.googleapis.com/auth/gmail.readonly
"""
import base64
import os
import re
from datetime import datetime

import requests

TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def _raise_with_body(resp: requests.Response):
    """requests' default raise_for_status() message doesn't include the
    response body, which is where Google puts the actual reason (disabled
    API, insufficient scope, org policy block, etc). Surface it so errors
    shown in the מלАי tab are actually actionable."""
    if resp.ok:
        return
    try:
        detail = resp.json()
    except ValueError:
        detail = resp.text
    raise requests.HTTPError(f"{resp.status_code} {resp.reason} for {resp.url}: {detail}", response=resp)

# Domains of the suppliers whose invoices should feed into מלАי. Matching by
# domain (not exact address) because some suppliers send from several
# different employee addresses at the same company (e.g. emi-1.com).
SUPPLIER_DOMAINS = [
    "hadarrosen.com",
    "emi-1.com",
    "moshaev-inv.com",
    "pavilion-spark.co.il",
    "victoriascent.co.il",
    "grow.security",
    # גלאור בע"מ -- sends from bi@zbeda.com with the invoice PDF attached
    # ("מסמך ממוחשב מחברת גלאור בע''מ ,מספר: I26..."), added 2026-10-26.
    "zbeda.com",
]

# Suppliers who deliver their invoice as a download LINK in the email body
# instead of a PDF attachment -- both invoice-one.com (Menahel4U, used by
# "פטרוטק 2017") and morning.co (Green Invoice, used by "ברקו סנטס בע\"מ")
# are shared e-invoicing platforms acting on the actual supplier's behalf
# (confirmed against real emails 2026-09-24, per Kateryna noticing these
# weren't showing up in מлАי at all). Kept separate from SUPPLIER_DOMAINS
# above because _build_supplier_query's has:attachment filter below must
# NOT apply to these -- they never have one -- or their emails would never
# match the search at all. See invoice_ingest._fetch_linked_pdf for how the
# actual PDF gets pulled from the link.
LINK_INVOICE_DOMAINS = [
    "invoice-one.com",
    "morning.co",
]

# Exact sender ADDRESSES (not domains) that should be treated as an alias
# of a SUPPLIER_DOMAINS entry -- for a supplier occasionally sending
# through a generic mailbox instead of their own domain. hr.iqdox@gmail.com
# ("HADAR ROSEN LTD 2") is the first case of this (Kateryna noticed one
# such invoice missing from מлАי, 2026-09-28) -- "hadarrosen.com" wouldn't
# match a gmail.com sender at all, and adding "gmail.com" itself to
# SUPPLIER_DOMAINS would match countless unrelated personal senders. Uses
# the SAME has:attachment-required, parse_hadarrosen pipeline as regular
# hadarrosen.com mail once aliased -- confirmed this specific sender's
# invoices do carry a real .pdf attachment, just not from that domain.
SENDER_ALIASES = {
    "hr.iqdox@gmail.com": "hadarrosen.com",
    # פוגל אופנה ואביזרים לרכב בע"מ -- Ilan Fogel sends his invoices from his
    # personal gmail (Kateryna 2026-11-24: one PDF with 17 invoices, "חשבוניות
    # פוגל"). The same mailbox also sends quotes, scans and screenshots, so
    # it's narrowed by SENDER_ALIAS_QUERY_FILTERS below.
    "ilanline64@gmail.com": "fogel.co.il",
    # לדיקו בע"מ (Bosch distributor) -- invoices come from debit@ledico.com
    # ("חשבונית מקור 6159068 מלדיקו בע מ", Kateryna 2026-12-02). Other
    # ledico.com people (sales rep, customer-onboarding forms) mail from
    # their own addresses, so only this mailbox is watched, not the domain.
    "debit@ledico.com": "ledico.com",
    # אמפייר אס -- usually through grow.security, but some invoices are sent
    # straight from the owner's gmail, with no subject, just the PDF
    # ("חשבונית מס 3807_....pdf", Kateryna 2026-12-03). Same supplier and
    # same PDF layout, so it shares grow.security's key and parser.
    "empireas80@gmail.com": "grow.security",
}

# Extra Gmail search terms ANDed into a SENDER_ALIASES clause, for a mailbox
# that sends more than invoices. Fogel: only PDFs with חשבונית/חשבוניות in
# the subject (checked live 2026-11-24 -- matches just the invoice email,
# not "Fwd: Scan to email" / screenshots / "הצעת מחיר").
SENDER_ALIAS_QUERY_FILTERS = {
    "ilanline64@gmail.com": "filename:pdf subject:(חשבונית OR חשבוניות)",
    "debit@ledico.com": "filename:pdf subject:חשבונית",
    "empireas80@gmail.com": "filename:pdf",
}


def _get_access_token() -> str:
    client_id = os.environ.get("GMAIL_CLIENT_ID")
    client_secret = os.environ.get("GMAIL_CLIENT_SECRET")
    refresh_token = os.environ.get("GMAIL_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN "
            "environment variables are not all set"
        )
    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    _raise_with_body(resp)
    return resp.json()["access_token"]


def _headers() -> dict:
    return {"Authorization": f"Bearer {_get_access_token()}"}


def _build_supplier_query(after: datetime | None) -> str:
    # Each domain gets its OWN fully self-contained parenthesized clause
    # -- (from:X has:attachment) -- joined by a top-level OR, rather than
    # one shared "(A OR B OR C) has:attachment OR (D)" group. The shared
    # form looked right but silently misbehaves: confirmed live 2026-09-28
    # (Kateryna: invoice-one.com/morning.co invoices never showing up in
    # מлАי at all, even though the domains and pagination were both
    # correct) that Gmail doesn't scope has:attachment across an OR'd
    # from: group the way that reads -- an isolated two-domain repro
    # ((from:hadarrosen.com) has:attachment OR (from:invoice-one.com))
    # returned zero invoice-one.com results and even non-attachment
    # hadarrosen.com threads (has:attachment wasn't actually filtering
    # anything), while explicit per-clause grouping
    # ((from:hadarrosen.com has:attachment) OR (from:invoice-one.com))
    # returned exactly the expected messages, confirmed again at full
    # 9-clause scale and with after: appended. LINK_INVOICE_DOMAINS clauses
    # have no has:attachment (those emails never carry one); SENDER_ALIASES
    # get the same has:attachment clause shape as SUPPLIER_DOMAINS, just
    # keyed by exact address instead of domain.
    attachment_terms = [f"(from:{d} has:attachment)" for d in SUPPLIER_DOMAINS]
    attachment_terms += [
        f"(from:{a} has:attachment {SENDER_ALIAS_QUERY_FILTERS[a]})" if a in SENDER_ALIAS_QUERY_FILTERS
        else f"(from:{a} has:attachment)"
        for a in SENDER_ALIASES
    ]
    link_terms = [f"(from:{d})" for d in LINK_INVOICE_DOMAINS]
    query = " OR ".join(attachment_terms + link_terms)
    if after:
        # Gmail's `after:` operator is date-only (no time-of-day), so we
        # over-fetch by using the date and rely on the caller to filter out
        # messages already processed (tracked by message id in our DB).
        # Confirmed live that after: correctly ANDs across the whole OR
        # chain above without needing an extra wrapping paren.
        query += f" after:{after.strftime('%Y/%m/%d')}"
    return query


def list_new_invoice_messages(after: datetime | None = None, page_size: int = 100, max_pages: int = 10) -> list[dict]:
    """Returns [{id, threadId}, ...] for candidate invoice emails from the
    watched supplier domains, across the WHOLE lookback window -- not just
    Gmail's first page of results. Caller is responsible for
    de-duplicating against already-processed message ids (stored in
    Postgres).

    Missing until now: a single un-paginated call capped at 50 results
    (Gmail's default page size) -- fine while total matches across the
    lookback window stayed under 50, but with 8 supplier domains now
    watched (up from 6) that's no longer safe to assume: confirmed live
    2026-09-24 that the last-30-days query alone matches 200+ messages, so
    that old single-page call would only ever see the ~50 most recent ones
    -- Kateryna's own point 2026-09-24, "September's invoice-one.com/
    morning.co emails aren't showing up at all", since (being sent earlier
    in the month, at typically lower volume than the highest-traffic
    suppliers) they never made it into that top-50 window on any poll
    cycle, no matter how many times it ran. max_pages is a plain safety
    cap against an unbounded loop, not a limit anyone should expect to hit
    in practice."""
    query = _build_supplier_query(after)
    messages = []
    page_token = None
    for _ in range(max_pages):
        params = {"q": query, "maxResults": page_size}
        if page_token:
            params["pageToken"] = page_token
        resp = requests.get(f"{API_BASE}/messages", headers=_headers(), params=params, timeout=30)
        _raise_with_body(resp)
        data = resp.json()
        messages.extend(data.get("messages", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return messages


def get_message(message_id: str) -> dict:
    """Full message resource (format=full): headers, snippet, and the MIME
    part tree needed to locate PDF attachment ids."""
    resp = requests.get(
        f"{API_BASE}/messages/{message_id}",
        headers=_headers(),
        params={"format": "full"},
        timeout=30,
    )
    _raise_with_body(resp)
    return resp.json()


def _walk_parts(part: dict):
    yield part
    for sub in part.get("parts", []) or []:
        yield from _walk_parts(sub)


def extract_header(message: dict, name: str) -> str:
    headers = message.get("payload", {}).get("headers", [])
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def extract_html_body(message: dict) -> str:
    """Decoded text/html body -- used for LINK_INVOICE_DOMAINS suppliers,
    whose actual PDF-download link only exists inside the email's HTML
    (see invoice_ingest._fetch_linked_pdf), never as an attachment. Empty
    string if the message has no text/html part."""
    payload = message.get("payload", {})
    for part in _walk_parts(payload):
        if part.get("mimeType") == "text/html":
            data_b64url = part.get("body", {}).get("data")
            if data_b64url:
                raw = base64.urlsafe_b64decode(data_b64url + "=" * (-len(data_b64url) % 4))
                return raw.decode("utf-8", errors="replace")
    return ""


def _part_filename(part: dict) -> str:
    """The part's file name -- Gmail's own `filename`, or failing that the
    filename=/name= parameter of its Content-Disposition / Content-Type
    header (some senders' mailers write those in ways Gmail doesn't lift
    into `filename`)."""
    if part.get("filename"):
        return part["filename"]
    for h in part.get("headers", []) or []:
        if h.get("name", "").lower() in ("content-disposition", "content-type"):
            m = re.search(r'(?:file)?name\*?=\s*"?([^";]+)"?', h.get("value", ""), re.I)
            if m:
                return m.group(1).strip()
    return ""


def find_pdf_attachments(message: dict) -> list[dict]:
    """Returns [{filename, attachmentId, data}, ...] for every PDF part in
    the message. A part counts as a PDF by its file name or by its MIME
    type, and its bytes may sit behind an attachmentId or inline in
    body.data (davids@emi-1.com's credit note CR267000093, 2026-12-02,
    labels its PDF part "Content-Type: bin" -- see attachment_bytes)."""
    out = []
    payload = message.get("payload", {})
    for part in _walk_parts(payload):
        filename = _part_filename(part)
        body = part.get("body", {})
        att_id = body.get("attachmentId")
        data = body.get("data")
        is_pdf = filename.lower().endswith(".pdf") or part.get("mimeType") == "application/pdf"
        if is_pdf and (att_id or data):
            out.append({"filename": filename or "attachment.pdf", "attachmentId": att_id, "data": data})
    return out


def attachment_bytes(message_id: str, att: dict) -> bytes:
    """Bytes of an entry from find_pdf_attachments -- inline data when Gmail
    put it in the message itself, otherwise fetched by attachmentId."""
    if att.get("data"):
        data_b64url = att["data"]
        return base64.urlsafe_b64decode(data_b64url + "=" * (-len(data_b64url) % 4))
    return get_attachment_bytes(message_id, att["attachmentId"])


def get_attachment_bytes(message_id: str, attachment_id: str) -> bytes:
    resp = requests.get(
        f"{API_BASE}/messages/{message_id}/attachments/{attachment_id}",
        headers=_headers(),
        timeout=60,
    )
    _raise_with_body(resp)
    data_b64url = resp.json()["data"]
    # Gmail uses URL-safe base64 without padding.
    return base64.urlsafe_b64decode(data_b64url + "=" * (-len(data_b64url) % 4))


def supplier_domain_for(sender_header: str) -> str | None:
    sender_header = sender_header.lower()
    for address, aliased_domain in SENDER_ALIASES.items():
        if address in sender_header:
            return aliased_domain
    for domain in SUPPLIER_DOMAINS + LINK_INVOICE_DOMAINS:
        if domain in sender_header:
            return domain
    return None
