"""
Ties gmail_client + invoice_store together: finds new supplier invoice
emails, downloads the PDF, extracts its text, parses out the branch name,
invoice number, and line items (product, quantity, price), and stores
everything in Postgres for review on the מלАי dashboard tab.

Per-supplier line-item parsing was built from real sample invoices
Kateryna provided (2 per supplier). Formats are consistent within a
supplier but may have edge cases we haven't seen yet, so every parsed item
carries a `confident` flag (quantity * unit_price reconciles with the
printed line total or not) and every invoice still keeps its full
raw_text -- nothing is silently mis-entered into Cash On Tab from this
step alone; Kateryna reviews on the dashboard before anything is entered.
"""
import html
import io
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from pypdf import PdfReader, PdfWriter

import branches
import companies
import gmail_client
import invoice_store
import item_matcher
import item_mapping_store

# hadarrosen sends one email per branch with the branch name in the
# subject, e.g. "חשבונית לסניף עכו" -> branch "עכו".
_BRANCH_SUBJECT_RE = re.compile(r"לסניף\s+(.+)$")

# Common Hebrew invoice-number label variants, e.g. "חשבונית מס 213044",
# "חשבונית מס' IN264002223", "מספר תעודה: 108745", and (the optional
# "(?:מספר)?") פטרוטק 2017's subject wording "חשבונית מס מספר 2026006177",
# which repeats "מספר" between the label and the number itself (confirmed
# live 2026-09-24 -- without this, "חשבונית מס" matched but the digits
# never did, since מספר sat in between and isn't in [A-Za-z0-9\-]).
_INVOICE_NUMBER_RE = re.compile(
    r"(?:חשבונית\s*מס'?|חשבונית\s*מקור|מספר\s*תעודה|תעודה\s*מס'?)\s*(?:מספר)?\s*[:\-]?\s*([A-Za-z0-9\-]+)"
)

# grow.security's own subject line ("חשבונית מס עבור עסקה 3739 ב- אמפייר
# אס") doesn't match _INVOICE_NUMBER_RE above -- "עבור עסקה" sits between
# "מס" and the number, so the two aren't adjacent -- and its PDF's plain
# pypdf-extracted text mangles "חשבונית מס" beyond matching too (see
# parse_grow_security's docstring on the per-fragment character reversal).
# Both together meant invoice_number silently came back "" for every
# grow.security invoice (confirmed live 2026-09-14: the Cash On Tab
# "מספר תעודת ספק" field came back empty during auto-entry) -- catch the
# number straight off "עסקה" in the subject instead, which needs no PDF
# parsing at all.
_TRANSACTION_NUMBER_RE = re.compile(r"עסקה\s*[:\-]?\s*(\d+)")

# zbeda.com (גלאור בע"מ): "מסמך ממוחשב מחברת גלאור בע''מ ,מספר: I2600114989"
# -- no "חשבונית מס" label at all, the number just follows "מספר:".
_COMPUTERIZED_DOC_NUMBER_RE = re.compile(r"מסמך ממוחשב.*?מספר\s*:\s*([A-Za-z]?\d+)")

_HEBREW_CHAR_RE = re.compile(r"[֐-׿]")

# moshaev-inv.com's finance mailbox (Simona) sends more than invoices from
# the same domain+attachment pattern the Gmail query matches on -- also
# bank-transfer receipts, ledger/card statements (כרטסת), and aged-debtors
# reports (גיול חובות). None of these are purchase invoices, so their line
# items never resolve and they just sit in מלАי as "needs review" clutter
# with nothing to actually review. Skip them by subject before ever
# downloading/parsing the PDF (Kateryna 2026-09-23: "לא רלוונטי").
#
# morning.co (ברקו סנטס) sends actual payment receipts (קבלה) the same way
# it sends invoices -- link in the body, no attachment -- so once that
# link-fetch path started working (2026-09-28) these started showing up in
# מлАי too. Subject is "קבלה <number> - <supplier>", with no "העברה" for
# the pattern above to catch (Kateryna 2026-09-28: "קבלות не надо только
# хשבוניות"). Anchored to the start of the subject, same as every real
# קבלה subject seen so far, so this can't match a legitimate חשבונית
# subject that merely mentions קבלה somewhere later in the text.
#
# Extended 2026-10-26 (Kateryna: "רק חשבוניות וזיכוי"): hadarrosen.com's
# branch order confirmations ("הזמנה לסניף נס ציונה") and pavilion-spark's
# monthly purchase summaries ("ביתן ספארק - ריכוז רכישות ל-9.2026") aren't
# invoices either. הזמנה is start-anchored like קבלה, so a real invoice
# subject that merely mentions an order number later on still gets through.
#
# "ריצ'י שאיבות" (pumping services, sends via the same morning.co platform
# as ברקו סנטס: "חשבונית מס 52944 - ריצ'י שאיבות") -- not a stock supplier,
# Kateryna 2026-10-26: "они мне не нужны тут вообще".
_NON_INVOICE_SUBJECT_RE = re.compile(
    r"העברה\s*(לבנק|בנקאית)|כרטסת|גיול\s*חוב|^\s*קבלה\b|^\s*הזמנה\b|ריכוז\s*רכישות"
    r"|ריצ.?י\s*שאיבות"
)

# Credit notes (חשבונית זיכוי / תעודת זיכוי) -- Kateryna 2026-10-26: these
# must never be keyed into Cash On Tab's מלאי as a goods receipt, but still
# belong in the downloadable Excel report alongside the invoices.
_CREDIT_NOTE_RE = re.compile(r"זיכוי")


def is_credit_note(subject: str, text: str = "") -> bool:
    """True if the email subject or the invoice PDF's text mentions זיכוי.
    Computed on the fly (not stored) so it applies to already-ingested
    records too, without a backfill."""
    return bool(_CREDIT_NOTE_RE.search(subject or "") or _CREDIT_NOTE_RE.search(text or ""))


def _is_non_invoice_subject(subject: str) -> bool:
    # A credit note is always kept, whatever else its subject says.
    if is_credit_note(subject):
        return False
    return bool(_NON_INVOICE_SUBJECT_RE.search(subject or ""))


# invoice-one.com's own "לחץ כאן לצפיה במסמך" link only opens a JS-rendered
# viewer app (an Angular SPA -- confirmed 2026-09-24 trying to fetch it
# directly returns an empty shell page, no PDF). That app itself pulls the
# PDF from this API endpoint using the same DocumentID the viewer link
# carries -- confirmed live against a real "פטרוטק 2017" invoice: a plain
# unauthenticated GET returns the PDF directly, no login/session needed.
_INVOICE_ONE_LINK_RE = re.compile(
    r'href="(https://invoice-one\.com/ViewerNew/pages/Y_GreeViewer_document/([A-Za-z0-9]+))"'
)

# morning.co (Green Invoice)'s "להורדת המסמך" button IS already the direct
# download link -- no transformation needed, confirmed live against a real
# "ברקו סנטס בע\"מ" invoice.
_GREENINVOICE_LINK_RE = re.compile(
    r'href="(https://www\.greeninvoice\.co\.il/api/v1/documents/download\?[^"]+)"'
)
# Since ~2026-11, morning's "להורדת המסמך" button is a tracking link
# (api.morning.co/communication/t/<id>.0.<token>; ".1." is the "לחצו כאן"
# fallback, ".2." the payment page) that redirects to the same greeninvoice
# download -- confirmed live on invoice 51564, which ends in application/pdf.
_MORNING_TRACKED_LINK_RE = re.compile(
    r'href="(https://api\.morning\.co/communication/t/[^"]+?\.[01]\.[^"]+)"'
)


def _fetch_linked_pdf(supplier_domain: str, html_body: str) -> bytes | None:
    """Downloads the invoice PDF for gmail_client.LINK_INVOICE_DOMAINS
    suppliers, who deliver it via a link in the email body instead of an
    attachment (Kateryna noticed these weren't showing up in מлАי at all,
    2026-09-24). Returns None if the expected link isn't found in this
    email's HTML -- caller then falls back to the same no_pdf_found record
    a PDF-attachment supplier gets when nothing was actually attached."""
    if not html_body:
        return None
    if supplier_domain == "invoice-one.com":
        m = _INVOICE_ONE_LINK_RE.search(html_body)
        if not m:
            return None
        document_id = m.group(2)
        url = f"https://invoice-one.com/ViewerNew/api/GreeViewer/Document/Download?DocumentID={document_id}"
    elif supplier_domain == "morning.co":
        m = _GREENINVOICE_LINK_RE.search(html_body)
        if m:
            url = html.unescape(m.group(1))
        else:
            # New tracking links: try the download button (.0.) first, then
            # the "לא מצליחים להוריד" fallback (.1.); only a real PDF counts.
            links = [html.unescape(x) for x in _MORNING_TRACKED_LINK_RE.findall(html_body)]
            links.sort(key=lambda u: ".1." in u)
            for link in links:
                resp = requests.get(link, timeout=30)
                if resp.ok and resp.content[:4] == b"%PDF":
                    return resp.content
            return None
    else:
        return None
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.content


def _num(s):
    try:
        return float(str(s).replace(",", ""))
    except (ValueError, AttributeError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Per-supplier line-item parsers.
# ---------------------------------------------------------------------------

# emi-1.com ("אי.אמ.איי מערכות שטיפה לרכב"): one line per item, columns
# (right-to-left as printed, so left-to-right in extracted text) total /
# unit_price ש"ח / qty יח' / description / sku / row#. Matched against
# pdftotext -layout output -- pypdf's plain extract_text() badly truncates
# this invoice's wide table (it was dropping half the description, which
# is why CW010078 used to come through unmatchable against the catalogue).
# The unit isn't always יח' -- live 2026-11-16 (IN264003409) a row sold by
# the pack read "12.00 מאר" (מארז, cut off), and the row was skipped. Any
# short Hebrew unit word is accepted now.
_EMI_UNIT = r'[\u05d0-\u05ea]{1,5}[\'"׳]?'
_EMI_LAYOUT_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})\s*'
    r'(?P<unit_price>[\d,]+\.\d{2})\s*ש"ח\s*'
    r'(?P<qty>[\d,]+\.\d{2})\s*' + _EMI_UNIT + r'\s*'
    r'(?P<desc>.+?)\s*'
    r'(?P<sku>[A-Za-z]{1,3}\d{5,})\s+'
    r'(?P<row_num>\d+)\s*$',
    re.MULTILINE,
)

# Legacy pattern, built against pypdf's plain (often-truncated) extraction
# -- kept as a fallback for when pdf_bytes isn't available (e.g. re-parsing
# an invoice ingested before this fix) or pdftotext fails for some reason.
_EMI_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})\s*ש"ח'
    r'(?P<unit_price>[\d,]+\.\d{2})\s*' + _EMI_UNIT + r'\s*'
    r'(?P<qty>[\d,]+\.\d{2})\s*'
    r'(?P<middle>.*?)'
    r'(?P<sku>[A-Za-z]{1,3}\d{5,})\s+(?P<row_num>\d+)\s*$',
    re.MULTILINE,
)


def _parse_emi_layout(text: str) -> list:
    items = []
    for m in _EMI_LAYOUT_ROW_RE.finditer(text):
        qty, unit_price, total = _num(m.group("qty")), _num(m.group("unit_price")), _num(m.group("total"))
        confident = None not in (qty, unit_price, total) and abs(round(qty * unit_price, 2) - total) < 0.5
        items.append({
            "sku": m.group("sku"), "description": m.group("desc").strip(), "quantity": qty,
            "unit_price": unit_price, "total": total, "confident": confident,
        })
    return items


def parse_emi(text: str, pdf_bytes: bytes = None) -> list:
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            items = _parse_emi_layout(layout_text)
            if items:
                return items
    items = []
    for m in _EMI_ROW_RE.finditer(text):
        middle = m.group("middle")
        hm = _HEBREW_CHAR_RE.search(middle)
        desc = middle[hm.start():].strip() if hm else middle.strip()
        qty, unit_price, total = _num(m.group("qty")), _num(m.group("unit_price")), _num(m.group("total"))
        confident = None not in (qty, unit_price, total) and abs(round(qty * unit_price, 2) - total) < 0.5
        items.append({
            "sku": m.group("sku"), "description": desc, "quantity": qty,
            "unit_price": unit_price, "total": total, "confident": confident,
        })
    return items


# moshaev-inv.com ("מושייב השקעות" / חשבשבת "HashDoc" PDFs -- also used by
# oz-b-g.com "עוז בת גלים"), matched against pdftotext -layout output:
# one line per item, columns (right-to-left as printed) barcode / total /
# discount% / price / qty / name / sku. Name sometimes wraps onto its own
# following line (e.g. a size like "23KG") which pypdf's plain
# extract_text() lost entirely -- that's the "695-20 Afb 23KG" item that
# used to come through with no usable description at all.
_MOSHAEV_LAYOUT_ROW_RE = re.compile(
    r'^[ \t]*(?P<barcode>\d{13})\s+'
    r'(?P<total>[\d,]+\.\d{2})\s+'
    r'(?P<discount>[\d,]+\.\d{2})\s+'
    r'(?P<price>[\d,]+\.\d{2})\s+'
    r'(?P<qty>[\d,]+\.\d{2})\s+'
    r'(?P<desc>.+?)\s+'
    r'(?P<sku>[A-Za-z0-9][A-Za-z0-9\-]{3,})[ \t]*$',
    re.MULTILINE,
)
# Lines that mean "this isn't a wrapped description continuation" when
# peeking at the line right after a matched row.
_MOSHAEV_NOT_CONTINUATION_RE = re.compile(r'^\s*(\d{13}\s|יתרת|תאריך תשלום|סה"כ)')


def _consume_wrapped_continuation(text: str, match_end: int, desc: str) -> str:
    """Some suppliers' item names wrap onto a lone following line (no
    numbers, just the rest of the description, e.g. a size like "23KG" or
    a model name). If the line right after this row match looks like that
    (not a new data row, not blank, not a totals/footer line), fold it
    into the description."""
    after = text[match_end:match_end + 300].split("\n", 2)
    cont = after[1].strip() if len(after) > 1 else ""
    if cont and not _MOSHAEV_NOT_CONTINUATION_RE.match(cont):
        return f"{desc} {cont}".strip()
    return desc


def _parse_moshaev_layout(text: str) -> list:
    items = []
    for m in _MOSHAEV_LAYOUT_ROW_RE.finditer(text):
        qty, price, discount, total = (
            _num(m.group("qty")), _num(m.group("price")),
            _num(m.group("discount")), _num(m.group("total")),
        )
        expected = round(qty * price * (1 - (discount or 0) / 100), 2) if qty is not None and price is not None else None
        confident = expected is not None and total is not None and abs(expected - total) < 0.5
        desc = _consume_wrapped_continuation(text, m.end(), m.group("desc").strip())
        items.append({
            "sku": m.group("sku"), "description": desc,
            "quantity": qty, "unit_price": price, "discount_pct": discount,
            "total": total, "barcode": m.group("barcode"), "confident": confident,
        })
    return items


# Legacy line-by-line parser, built against pypdf's plain (often-truncated)
# extraction -- kept as a fallback for when pdf_bytes isn't available or
# pdftotext fails.
_MOSHAEV_NUM_LINE_RE = re.compile(
    r'^(?P<qty>\d+\.\d{2})(?P<price>[\d,]+\.\d{2})(?P<discount>\d+\.\d{2})(?P<total>[\d,]+\.\d{2})(?P<barcode>\d{13})\s*$'
)
# Same numeric block, but not anchored to the start of the line -- some
# suppliers put the item key + name + numbers all on a single line instead
# of the number block getting its own line.
_MOSHAEV_TRAILING_NUM_RE = re.compile(
    r'(?P<qty>\d+\.\d{2})(?P<price>[\d,]+\.\d{2})(?P<discount>\d+\.\d{2})(?P<total>[\d,]+\.\d{2})(?P<barcode>\d{13})\s*$'
)
# Key must be >= 4 chars so we don't misfire on short header fields like
# "1מחסן" (warehouse: 1) or "2סוכן" (agent: 2). Name can start in Hebrew
# (most items) or Latin (a few English-only product names).
_MOSHAEV_KEY_LINE_RE = re.compile(r'^(?P<key>[A-Za-z0-9][A-Za-z0-9\-]{3,}?)(?P<name_start>[^\d\s].*)$')


def parse_moshaev(text: str, pdf_bytes: bytes = None) -> list:
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            items = _parse_moshaev_layout(layout_text)
            if items:
                return items
    items = []
    pending_key = None
    pending_name_parts = []

    def close_item(num_match):
        nonlocal pending_key, pending_name_parts
        qty, price, discount, total = (
            _num(num_match.group("qty")), _num(num_match.group("price")),
            _num(num_match.group("discount")), _num(num_match.group("total")),
        )
        expected = round(qty * price * (1 - (discount or 0) / 100), 2) if qty is not None and price is not None else None
        confident = expected is not None and total is not None and abs(expected - total) < 0.5
        items.append({
            "sku": pending_key, "description": " ".join(pending_name_parts).strip(),
            "quantity": qty, "unit_price": price, "discount_pct": discount,
            "total": total, "barcode": num_match.group("barcode"), "confident": confident,
        })
        pending_key, pending_name_parts = None, []

    for line in text.split("\n"):
        line_stripped = line.strip()
        num_m = _MOSHAEV_NUM_LINE_RE.match(line_stripped)
        if num_m and pending_key:
            close_item(num_m)
            continue
        key_m = _MOSHAEV_KEY_LINE_RE.match(line_stripped)
        if key_m and not pending_key:
            pending_key = key_m.group("key")
            name_start = key_m.group("name_start")
            trailing_m = _MOSHAEV_TRAILING_NUM_RE.search(name_start)
            if trailing_m:
                # key + name + numbers all on one line -- close immediately.
                pending_name_parts = [name_start[:trailing_m.start()].strip()]
                close_item(trailing_m)
            else:
                pending_name_parts = [name_start.strip()]
        elif pending_key and line_stripped:
            pending_name_parts.append(line_stripped)
    return items


# oz-b-g.com ("עוז בת גלים") -- also חשבשבת-produced, matched against
# pdftotext -layout output. Two sub-templates seen on real invoices,
# distinguished by whether the header includes a "מס' סיריאלי" column:
#   no סיריאלי: ship-doc# / total / unit_price / qty / description / sku / row#
#      (this is the "DE207500500 PowerWringer" template -- its description
#      used to come through as an unusable fragment under pypdf)
#   with סיריאלי: ship-doc# / total / unit_price / qty / sku / description / row#
#      (sku sits before the description instead of after it)
_OZBG_LAYOUT_ROW_A_RE = re.compile(  # no סיריאלי column
    r'^[ \t]*(?P<ship>\d+)\s+'
    r'(?P<total>[\d,]+\.\d{2})\s+'
    r'(?P<price>[\d,]+\.\d{2})\s+'
    r'(?P<qty>[\d,]+\.\d{2})\s+'
    r'(?P<desc>.+?)\s+'
    r'(?P<sku>[A-Za-z0-9][A-Za-z0-9\-]{3,})\s+'
    r'(?P<row_num>\d{1,3})[ \t]*$',
    re.MULTILINE,
)
_OZBG_LAYOUT_ROW_B_RE = re.compile(  # with סיריאלי column
    r'^[ \t]*(?P<ship>\d+)\s+'
    r'(?P<total>[\d,]+\.\d{2})\s+'
    r'(?P<price>[\d,]+\.\d{2})\s+'
    r'(?P<qty>[\d,]+\.\d{2})\s+'
    r'(?P<sku>[A-Za-z0-9][A-Za-z0-9\-]{4,})\s*'
    r'(?P<desc>.+?)\s+'
    r'(?P<row_num>\d{1,3})[ \t]*$',
    re.MULTILINE,
)
_OZBG_NOT_CONTINUATION_RE = re.compile(r'^\s*(\d+\s|סה"כ|האחריות|יש צורך)')


def _parse_oz_bg_layout(text: str) -> list:
    row_re = _OZBG_LAYOUT_ROW_B_RE if "סיריאלי" in text else _OZBG_LAYOUT_ROW_A_RE
    items = []
    for m in row_re.finditer(text):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        desc = m.group("desc").strip()
        after = text[m.end():m.end() + 200].split("\n", 2)
        cont = after[1].strip() if len(after) > 1 else ""
        if cont and not _OZBG_NOT_CONTINUATION_RE.match(cont):
            desc = f"{desc} {cont}".strip()
        items.append({
            "sku": m.group("sku"), "description": desc,
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


# Legacy line-by-line parser, built against pypdf's plain (often-truncated)
# extraction -- kept as a fallback for when pdf_bytes isn't available or
# pdftotext fails. Item key spans 1-2 short lines, then
# "<name><qty.XX><price.XX><total.XX><serial#>" closes the item.
_OZBG_CLOSE_RE = re.compile(
    r'^(?P<name>[^\d]*?)(?P<qty>\d+\.\d{2})(?P<price>[\d,]+\.\d{2})(?P<total>[\d,]+\.\d{2})\s+(?P<serial>\d+)\s*$'
)
_OZBG_HEADER_MARKER = "מפתח פריט"


def parse_oz_bat_galim(text: str, pdf_bytes: bytes = None) -> list:
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            items = _parse_oz_bg_layout(layout_text)
            if items:
                return items
    items = []
    key_lines = []
    seen_header = False
    for line in text.split("\n"):
        line_stripped = line.strip()
        if not seen_header:
            if _OZBG_HEADER_MARKER in line_stripped:
                seen_header = True
            continue
        if not line_stripped:
            continue
        m = _OZBG_CLOSE_RE.match(line_stripped)
        if m:
            qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
            confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
            code_parts = [l for l in key_lines if not _HEBREW_CHAR_RE.search(l)]
            name_parts = [l for l in key_lines if _HEBREW_CHAR_RE.search(l)]
            trailing_name = m.group("name").strip()
            if trailing_name:
                name_parts.append(trailing_name)
            items.append({
                "sku": "".join(code_parts) or "".join(key_lines),
                "description": " ".join(name_parts).strip(),
                "quantity": qty, "unit_price": price, "total": total, "confident": confident,
            })
            key_lines = []
        else:
            key_lines.append(line_stripped)
    return items


# hadarrosen.com (per-branch invoices; printed vendor name on the PDF
# varies, e.g. "ברקו סנטס"): "₪<total> ₪<price> <scent name><12-13 digit
# barcode> <qty> <description, may continue on next line>"
_HADARROSEN_ROW_RE = re.compile(
    r'₪(?P<total>[\d,]+\.\d{2})\s*'
    r'₪(?P<price>[\d,]+\.\d{2})\s*'
    r'(?P<scent>.*?)'
    r'(?P<barcode>\d{12,13})\s*'
    r'(?P<qty>\d+)\s*'
    r'(?P<desc>[^\n₪]+)'
)


def parse_hadarrosen(text: str, pdf_bytes: bytes = None) -> list:
    items = []
    for m in _HADARROSEN_ROW_RE.finditer(text):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        items.append({
            "sku": m.group("barcode"),
            "description": (m.group("desc").strip() + " " + m.group("scent").strip()).strip(),
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    if items:
        return items
    # Some hadarrosen invoices (e.g. wiper-blade orders) use a completely
    # different table layout -- no barcode column, and pypdf's plain
    # extract_text() actually DROPS the size/model text this layout has
    # (e.g. 'TITANIUM + "16'), because it can't follow this particular
    # table's column order. pdftotext -layout preserves columns properly
    # and gets the full description, so re-extract with that instead of
    # working from the (incomplete) text pypdf already gave us.
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            items = parse_hadarrosen_wipers(layout_text)
            if items:
                return items
    return parse_hadarrosen_wipers(text)


def _extract_pdf_text_layout(pdf_bytes: bytes) -> str:
    """Re-extracts a PDF's text via poppler's pdftotext -layout, which
    keeps table columns in their visual order -- pypdf's extract_text()
    sometimes drops or garbles tokens in wide/multi-column tables. Returns
    "" (never raises) if poppler isn't installed or extraction fails, so
    callers can fall back to the pypdf text."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(pdf_bytes)
            f.flush()
            result = subprocess.run(
                ["pdftotext", "-layout", f.name, "-"],
                capture_output=True, timeout=30,
            )
        if result.returncode != 0:
            return ""
        text = result.stdout.decode("utf-8", errors="replace")
        # Strip bidi embedding/mark control chars (LRM/RLM/LRE/RLE/PDF/
        # LRI/RLI/FSI/PDI) that pdftotext wraps RTL runs in -- invisible
        # but break substring/regex matching otherwise.
        return re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)
    except Exception:  # noqa: BLE001
        return ""


# hadarrosen.com, second layout seen on some invoices (e.g. wiper blades):
# columns (right-to-left as printed, so left-to-right in extracted text)
# are total, price, qty, description (may include an English model name
# like "TITANIUM + \"16"), item code, row#. Only matched against
# pdftotext -layout output (see parse_hadarrosen) -- the column spacing
# this regex relies on isn't there in pypdf's plain-text extraction.
_HADARROSEN_WIPER_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})\s*₪\s*'
    r'(?P<price>[\d,]+\.\d{2})\s*₪\s*'
    r'(?P<qty>\d+)\s+'
    r'(?P<desc>.+?)\s+'
    r'(?P<code>\d{6,9})\s+'
    r'(?P<row>\d+)\s*$',
    re.MULTILINE,
)
_HADARROSEN_WIPER_HEADER = "מס' פריט"


def parse_hadarrosen_wipers(text: str) -> list:
    start_idx = text.find(_HADARROSEN_WIPER_HEADER)
    if start_idx == -1:
        return []
    end_m = re.search(r'סה"כ\s*:?\s*\d', text[start_idx:])
    end = start_idx + end_m.start() if end_m else len(text)
    section = text[start_idx:end]

    items = []
    for m in _HADARROSEN_WIPER_ROW_RE.finditer(section):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        items.append({
            "sku": m.group("code"),
            "description": m.group("desc").strip(),
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


# pavilion-spark.co.il ("ביתן ספארק סחר בע"מ" -- Priority-software invoices),
# matched against pdftotext -layout output: one line per item, columns
# (right-to-left as printed) total / net_price שח / discount% / gross_price
# שח / qty יח / description / sku+document-ref / row#. Reconciles as
# qty * net_price == total (net_price already has the discount applied).
_PAVILION_LAYOUT_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})\s*'
    r'(?P<net_price>[\d,]+\.\d{2})\s*שח\s*'
    r'(?P<discount>[\d,]+\.\d{2})%\s*'
    r'(?P<gross_price>[\d,]+\.\d{2})\s*שח\s*'
    r'(?P<qty>\d+)\s*יח\s*'
    r'(?P<desc>.+?)\s+'
    r'(?P<sku>[A-Za-z0-9][A-Za-z0-9\-]{2,})\s+SH\d+\s+'
    r'(?P<row_num>\d+)\s*$',
    re.MULTILINE,
)
_PAVILION_INVOICE_RE = re.compile(r'SI\d{6,}')
# Their credit notes ("חשבונית זיכוי מרכזת CR267013336") also print the SI
# number of each credited invoice on every row -- the CR number is the
# document's own, so it has to win.
_PAVILION_CREDIT_RE = re.compile(r'CR\d{6,}')


def _parse_pavilion_layout(text: str) -> list:
    items = []
    for m in _PAVILION_LAYOUT_ROW_RE.finditer(text):
        qty, net, total = _num(m.group("qty")), _num(m.group("net_price")), _num(m.group("total"))
        confident = None not in (qty, net, total) and abs(round(qty * net, 2) - total) < 0.5
        items.append({
            "sku": m.group("sku"), "description": m.group("desc").strip(),
            "quantity": qty, "unit_price": net, "total": total, "confident": confident,
        })
    return items


# Legacy pattern, built against pypdf's plain (often-truncated) extraction
# -- kept as a fallback for when pdf_bytes isn't available or pdftotext
# fails. Structurally near-identical to the layout regex above; pavilion's
# invoices happened to hold up reasonably well under pypdf, but keeping
# this separate avoids re-verifying that assumption under time pressure.
_PAVILION_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})\s*שח'
    r'(?P<net_price>[\d,]+\.\d{2})\s*'
    r'(?P<discount>[\d,]+\.\d{2})%\)?\s*שח'
    r'(?P<gross_price>[\d,]+\.\d{2})\s*יח'
    r'(?P<qty>\d+)\s*'
    r'(?P<desc>.*?)'
    r'(?P<sku>[A-Za-z0-9][A-Za-z0-9\-]{2,})\s+SH\d+\s+\d+\s*$',
    re.MULTILINE,
)


# Credit note rows (חשבונית זיכוי מרכזת, live 2026-11-12, CR267013336): the
# description wraps onto the next line(s), and the row ends with the
# credited invoice's SI number, a line no., the order no. and the SH
# delivery note before the row no.:
#   492.00 שח41.00 50.00% שח82.00 יח12 HOT SHINE TIREמל טריגר710מבריק צמיגים
#   SPRAY
#   MGRG12024 SI266037001 4 1301500120 SH26082300 1
_PAVILION_CREDIT_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})\s*שח'
    r'(?P<net_price>[\d,]+\.\d{2})\s*'
    r'(?P<discount>[\d,]+\.\d{2})%\)?\s*שח'
    r'(?P<gross_price>[\d,]+\.\d{2})\s*יח'
    r'(?P<qty>\d+)\s*'
    r'(?P<desc>.*?)\n'
    r'(?P<sku>[A-Za-z0-9][A-Za-z0-9\-]{2,})\s+SI\d+\s+\d+\s+\d+\s+SH\d+\s+\d+[ \t]*$',
    re.MULTILINE | re.DOTALL,
)


def _parse_pavilion_credit(text: str) -> list:
    # Only the "מקור" copy -- the PDF repeats everything as "העתק".
    text = _galor_original_part(text)
    items = []
    for m in _PAVILION_CREDIT_ROW_RE.finditer(text):
        qty, net, total = _num(m.group("qty")), _num(m.group("net_price")), _num(m.group("total"))
        confident = None not in (qty, net, total) and abs(round(qty * net, 2) - total) < 0.5
        items.append({
            "sku": m.group("sku"), "description": re.sub(r"\s+", " ", m.group("desc")).strip(),
            "quantity": qty, "unit_price": net, "total": total, "confident": confident,
        })
    return items


def parse_pavilion_spark(text: str, pdf_bytes: bytes = None) -> list:
    if _PAVILION_CREDIT_RE.search(text or ""):
        items = _parse_pavilion_credit(text)
        if items:
            return items
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            items = _parse_pavilion_layout(layout_text)
            if items:
                return items
    items = []
    for m in _PAVILION_ROW_RE.finditer(text):
        qty, net, total = _num(m.group("qty")), _num(m.group("net_price")), _num(m.group("total"))
        confident = None not in (qty, net, total) and abs(round(qty * net, 2) - total) < 0.5
        items.append({
            "sku": m.group("sku"), "description": m.group("desc").strip(),
            "quantity": qty, "unit_price": net, "total": total, "confident": confident,
        })
    return items


# victoriascent.co.il ("ויקטוריה מוצרי ריח בע"מ" -- also חשבשבת). Under
# pdftotext -layout the column order (as it appears in the raw text stream)
# is: total, discount%, "ש"ח", price (3 decimals), qty, description, then
# the 13-digit barcode (which doubles as this supplier's sku -- Victoria's
# invoices don't carry a separate alpha sku). Some descriptions wrap onto a
# lone following line (e.g. "Spray 30 ml -Premium black").
_VICTORIA_LAYOUT_ROW_RE = re.compile(
    r'(?P<total>[\d,]+\.\d{2})[ \t]+'
    r'(?P<discount>[\d,]+\.\d{2})[ \t]+'
    r'ש"ח[ \t]+'
    r'(?P<price>[\d,]+\.\d{3})[ \t]+'
    r'(?P<qty>[\d,]+\.\d{2})[ \t]+'
    r'(?P<desc>.+?)[ \t]+'
    r'(?P<barcode>\d{12,13})[ \t]*$',
    re.MULTILINE,
)
# A continuation line is a bare description fragment. Anything starting
# with a barcode, a totals/footer marker, or a "total" amount (i.e. the
# first column of the NEXT data row) is not a continuation.
_VICTORIA_NOT_CONTINUATION_RE = re.compile(r'^\s*(\d{12,13}|סה"כ|תאריך|הנחה|\d+\s*%|[\d,]+\.\d{2}\s)')


def _parse_victoria_layout(text: str) -> list:
    items = []
    for m in _VICTORIA_LAYOUT_ROW_RE.finditer(text):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        desc = m.group("desc").strip()
        after = text[m.end():m.end() + 200].split("\n", 2)
        cont = after[1].strip() if len(after) > 1 else ""
        if cont and not _VICTORIA_NOT_CONTINUATION_RE.match(cont):
            desc = f"{desc} {cont}".strip()
        items.append({
            "sku": m.group("barcode"), "description": desc,
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


# Legacy pattern, built against pypdf's plain extraction -- kept as a
# fallback for when pdf_bytes isn't available.
_VICTORIA_ROW_RE = re.compile(
    r'(?P<name>.+?)'
    r'(?P<qty>-?\d+\.\d{2})'
    r'(?P<price>\d+\.\d{3})'
    r'ש"ח'
    r'(?P<discount>\d+\.\d{2})'
    r'(?P<total>\d+\.\d{2})\s*'
    r'(?P<barcode>\d{12,13})',
    re.DOTALL,
)


def parse_victoria_scent(text: str, pdf_bytes: bytes = None) -> list:
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            items = _parse_victoria_layout(layout_text)
            if items:
                return items

    start_marker = "בר קוד"
    start_idx = text.find(start_marker)
    start = start_idx + len(start_marker) if start_idx != -1 else 0
    end_m = re.search(r'סה"כ\d', text[start:])
    end = start + end_m.start() if end_m else len(text)
    section = text[start:end]

    items = []
    for m in _VICTORIA_ROW_RE.finditer(section):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(abs(qty) * price, 2) - total) < 0.5
        items.append({
            "sku": m.group("barcode"), "description": m.group("name").strip().replace("\n", " "),
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


# grow.security ("אמפייר אס" -- e-invoices sent via the Grow billing
# platform). Under a layout-preserving extraction the column order (as it
# appears in the raw text stream) is: total, price (both "₪"-prefixed),
# description (פירוט), qty, then מק"ט -- but built from the one real sample
# seen so far (invoice 3741) the מק"ט cell is genuinely blank; this
# supplier's invoices don't print a product code at all (confirmed by
# Kateryna 2026-09-01), so sku always comes back None here and these items
# rely on the review UI's name-search matching instead of a learned
# per-sku mapping. No legacy (pypdf plain-extract, no layout mode) fallback:
# unlike the other suppliers, pypdf's plain extraction reverses this PDF's
# Hebrew character-by-character in unpredictable fragment lengths (not just
# per-line), which no regex here could reliably parse -- a layout-preserving
# extraction is required. Column gaps can be many spaces wide (layout mode
# pads to align columns), hence the liberal [ \t]+ and the whitespace
# collapse on desc below.
_GROW_LAYOUT_ROW_RE = re.compile(
    r'₪\s*(?P<total>[\d,]+\.\d{2})[ \t]+'
    r'₪\s*(?P<price>[\d,]+\.\d{2})[ \t]+'
    r'(?P<desc>.+?)[ \t]+'
    r'(?P<qty>\d+)'
    r'(?:[ \t]+(?P<sku>\S+))?'
    r'[ \t]*$',
    re.MULTILINE,
)


def _parse_grow_layout(text: str) -> list:
    items = []
    for m in _GROW_LAYOUT_ROW_RE.finditer(text):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        items.append({
            "sku": m.group("sku"), "description": re.sub(r"\s+", " ", m.group("desc")).strip(),
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


def parse_grow_security(text: str, pdf_bytes: bytes = None) -> list:
    if not pdf_bytes:
        return []
    # Primary: pypdf's own layout-preserving extraction -- pure Python, no
    # dependency on the pdftotext binary actually being reachable/working
    # in whatever container this runs in (unlike every other supplier's
    # parser here, which shells out via _extract_pdf_text_layout).
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        layout_text = "\n".join((page.extract_text(extraction_mode="layout") or "") for page in reader.pages)
    except Exception:  # noqa: BLE001
        layout_text = ""
    if layout_text:
        items = _parse_grow_layout(layout_text)
        if items:
            return items
    # Fallback: the pdftotext -layout subprocess other suppliers use, in
    # case a future אמפייר אס invoice renders differently under pypdf's
    # layout mode than it does under poppler's.
    layout_text = _extract_pdf_text_layout(pdf_bytes)
    if layout_text:
        return _parse_grow_layout(layout_text)
    return []


# "פטרוטק 2017" (Petrotech), delivered via invoice-one.com/Menahel4U (see
# gmail_client.LINK_INVOICE_DOMAINS). Built from one real sample (invoice
# 2026006177, 3 line items) fetched live 2026-09-24 -- pypdf's PLAIN
# extract_text() (not layout mode, unlike most suppliers above) keeps this
# PDF's Hebrew in correct reading order, so no un-reversing is needed here.
# The row's own numeric columns come out reliably in a fixed order (total,
# price, then a warehouse code glued right before the barcode) confirmed by
# reconciling qty*price against the printed total on all 3 sample rows --
# but the ROW NUMBER glues directly onto the quantity digits with no
# separator when a row has no description text of its own (e.g. "1208" for
# row 1 = row "1" + qty "208"), so _strip_row_number below strips it using
# the row's own known 1-based position rather than trying to regex the
# split -- same reasoning as description, which similarly may have the row
# number glued onto its front when text IS present (e.g. "2ANTI RUST...").
_PETROTECH_ROW_RE = re.compile(
    r'(?P<desc>.*?)(?P<qty>\d+)₪\s*(?P<total>[\d,]+\.\d{2})\s*'
    r'₪\s*(?P<price>[\d,]+\.\d{2})\s*\d+\s*(?P<barcode>\d{10,14})',
    re.DOTALL,
)


def _strip_row_number(row_number: int, qty: str, desc: str) -> tuple:
    expected = str(row_number)
    if qty.startswith(expected) and len(qty) > len(expected):
        qty = qty[len(expected):]
        return qty, desc
    # desc always starts with whatever text sat right after the PREVIOUS
    # row's match (a leading newline for every row but the first) --
    # confirmed live 2026-09-24: without lstrip() first, "\n2ANTI RUST..."
    # never matched startswith("2") at all, so the row number silently
    # stayed glued onto every description after the first row.
    stripped = desc.lstrip()
    if stripped.startswith(expected):
        desc = stripped[len(expected):]
    return qty, desc


def parse_petrotech(text: str, pdf_bytes: bytes = None) -> list:
    start_idx = text.find("# ")
    start = start_idx + 2 if start_idx != -1 else 0
    end_m = re.search(r"\d{1,2}/\d{1,2}/\d{4}", text[start:])
    end = start + end_m.start() if end_m else len(text)
    section = text[start:end]

    items = []
    for i, m in enumerate(_PETROTECH_ROW_RE.finditer(section), start=1):
        qty_str, desc = _strip_row_number(i, m.group("qty"), m.group("desc"))
        qty, price, total = _num(qty_str), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        items.append({
            "barcode": m.group("barcode"), "description": re.sub(r"\s+", " ", desc).strip(),
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


# "ברקו סנטס בע\"מ" (Barco Scents), delivered via morning.co/Green Invoice
# (see gmail_client.LINK_INVOICE_DOMAINS). First built from one single-item
# sample (invoice 51400, 2026-09-24) with desc1 as exactly one \S+ token
# before the sku -- confirmed broken live 2026-09-28 against a real
# multi-item invoice (51412): its 3rd item's product name is TWO words
# before the barcode ("tsunami- laundery 810624033397"), not one, so that
# item silently never matched at all (only 2 of 3 items came through,
# undercounting the invoice total from 424.80 to 270 -- Kateryna's own
# report). desc1 is now a lazy .+? instead of \S+, so it absorbs however
# many words sit before the sku digits, same as desc2 already does after.
#
# morning.co is a shared e-invoicing platform other suppliers could also
# use -- this parser is keyed to morning.co only because ברקו סנטס is the
# only one seen through it so far; if a different supplier starts sending
# invoices via morning.co too, this would wrongly apply to their layout as
# well, since _LINE_ITEM_PARSERS below dispatches by domain, not by sender
# name. Revisit (dispatch on the actual supplier name from the PDF instead,
# same as companies.detect_company already does by ח.פ regardless of
# domain) if/when that happens.
#
# Second live fix 2026-09-29 (invoice 51399, 20 items, only 11 parsed and
# most of those garbled): some product names end in a hyphen glued straight
# onto the sku ("black-810624033427", "coco loco -810624033526"), and some
# rows have no desc1 at all ("₪102.60 ₪5.70 729001384284 18 ..."). The old
# `.+?\s+` desc1 required whitespace before the sku, so on those rows it
# ran on across the following rows (DOTALL) until it found a spaced sku,
# swallowing several items into one. desc1 now can't cross a ₪ or newline
# (it's always on the row's own first line), and the sku only needs to not
# be preceded by another digit.
_BARCO_SCENTS_ROW_RE = re.compile(
    r'₪(?P<total>[\d,]+\.\d{2})\s*₪(?P<price>[\d,]+\.\d{2})\s*'
    r'(?P<desc1>[^₪\n]*?)\s*(?<!\d)(?P<sku>\d{8,14})\s+(?P<qty>\d+)\s+'
    r'(?P<desc2>.+?)(?=₪|\Z)',
    re.DOTALL,
)
# Repeated table header at the top of every page after the first -- would
# otherwise end up appended to the last item before a page break.
_BARCO_SCENTS_PAGE_HEADER_RE = re.compile(r'\s*הופק ב\s*סה"כמחיר פירוטכמות מק"ט\s*')


def parse_barco_scents(text: str, pdf_bytes: bytes = None) -> list:
    items = []
    for m in _BARCO_SCENTS_ROW_RE.finditer(text):
        qty, price, total = _num(m.group("qty")), _num(m.group("price")), _num(m.group("total"))
        confident = None not in (qty, price, total) and abs(round(qty * price, 2) - total) < 0.5
        desc2 = _BARCO_SCENTS_PAGE_HEADER_RE.sub(" ", m.group("desc2"))
        desc = m.group("desc1").strip() + " " + re.sub(r"\s+", " ", desc2).strip()
        items.append({
            "sku": m.group("sku"), "description": desc.strip(),
            "quantity": qty, "unit_price": price, "total": total, "confident": confident,
        })
    return items


# zbeda.com (גלאור בע"מ, Priority-generated PDF). Item table columns, right
# to left: מק"ט | ברקוד | תאור מוצר | כמות | מחיר לצרכן | מחיר נטו | סה"כ לשורה.
# Real pypdf text of invoice I2600114989 (2026-10-26) puts each row on one
# line, numbers first, with the shekel sign glued to the *next* number and
# only a trailing asterisk on the barcode:
#   246.60 שח6.85 שח18.33 36.00פחית קליפורניה לבית מבשם כביסה091400032210* ACC37575
#   (total)   (net)  (retail)(qty) (description)          (barcode)     (sku)
# The numbers that carry "שח" are the total and the net price; qty never
# does. So qty is picked from the plain numbers and the price from the שח
# ones, with qty × price ≈ total -- independent of column order.
#
# The PDF holds the invoice twice, "מקור" then "העתק" -- only the part
# before the copy's header is read, or every item would come in twice.
_GALOR_BARCODE_RE = re.compile(r"\*?\s*(\d{6,14})\s*\*")
_GALOR_SHEKEL_NUM_RE = re.compile(r'(\d[\d,]*\.\d{2})\s*(?:ש"?ח|ח"?ש)')
_GALOR_NUM_RE = re.compile(r"(?<![\d.,])\d[\d,]*\.\d{2}(?![\d])")
_GALOR_SKU_RE = re.compile(r"^[A-Z]{1,6}\d[A-Z0-9]*$")
_GALOR_COPY_HEADER_RE = re.compile(r"^.*העתק.*חשבונית|^.*חשבונית.*העתק", re.MULTILINE)


# Newer גלאור layout (invoice I2600127508, 2026-12-02): no barcode column,
# the unit "יח" glued in front of the quantity, only the retail price
# carrying "שח", and the item code + row number at the end of the line:
#   86.41 2.40 שח7.15 יח36.00 Vanilla Pride Little Treeעץ ריחFRO2010 1
#   (total) (net) (retail) (qty)  (description)            (sku)   (row)
_GALOR_LEAD_NUM_RE = re.compile(r"""\s*(ש"?ח|יח'?)?\s*(\d[\d,]*\.\d{2})""")
_GALOR_ROW_TAIL_RE = re.compile(r"(?P<sku>[A-Z]{1,6}\d[A-Z0-9]*)\s+\d{1,3}\s*$")
_SCRIPT_BOUNDARY_RE = re.compile(r"(?<=[֐-׿])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[֐-׿])")


def _parse_galor_line_no_barcode(line: str):
    tail = _GALOR_ROW_TAIL_RE.search(line)
    if not tail:
        return None
    pos, nums, qty_marked = 0, [], None
    head = line[:tail.start()]
    while True:
        m = _GALOR_LEAD_NUM_RE.match(head, pos)
        if not m:
            break
        value = _num(m.group(2))
        nums.append(value)
        if m.group(1) and m.group(1).startswith("יח"):
            qty_marked = len(nums) - 1
        pos = m.end()
    if len(nums) < 3:
        return None
    total = nums[0]
    qty_candidates = [qty_marked] if qty_marked is not None else range(1, len(nums))
    best = None
    for qi in qty_candidates:
        for pi in range(1, len(nums)):
            if pi == qi:
                continue
            err = abs(nums[qi] * nums[pi] - total)
            if best is None or err < best[0]:
                best = (err, nums[qi], nums[pi])
    _err, qty, price = best
    desc = _SCRIPT_BOUNDARY_RE.sub(" ", head[pos:])
    return {
        "sku": tail.group("sku"), "barcode": None,
        "description": re.sub(r"\s+", " ", desc).strip(),
        "quantity": qty, "unit_price": price, "total": total,
        "confident": abs(round(qty * price, 2) - total) < 0.5,
    }


def _parse_galor_line(line: str):
    bm = _GALOR_BARCODE_RE.search(line)
    if not bm:
        return _parse_galor_line_no_barcode(line)
    before_barcode = line[:bm.start()]
    shekel = [_num(x) for x in _GALOR_SHEKEL_NUM_RE.findall(line)]
    numbers = [_num(x) for x in _GALOR_NUM_RE.findall(before_barcode)]
    plain = [n for n in numbers if n not in shekel]
    if not shekel or not plain:
        return None
    best = None
    for qty in plain:
        for price in shekel:
            for total in numbers:
                if total is qty or total is price:
                    continue
                err = abs(qty * price - total)
                if best is None or err < best[0]:
                    best = (err, qty, price, total)
    if best is None:
        return None
    _err, qty, price, total = best
    tokens = line.split()
    sku = tokens[-1] if tokens and _GALOR_SKU_RE.match(tokens[-1]) else None
    if not sku and tokens and _GALOR_SKU_RE.match(tokens[0]):
        sku = tokens[0]
    # Description: what's left before the barcode once the numbers and
    # shekel signs are gone.
    desc = re.sub(r'ש"?ח|ח"?ש', " ", before_barcode)
    desc = _GALOR_NUM_RE.sub(" ", desc)
    return {
        "sku": sku, "barcode": bm.group(1),
        "description": re.sub(r"\s+", " ", desc).strip(),
        "quantity": qty, "unit_price": price, "total": total,
        "confident": abs(round(qty * price, 2) - total) < 0.5,
    }


def _galor_original_part(text: str) -> str:
    m = _GALOR_COPY_HEADER_RE.search(text)
    return text[:m.start()] if m else text


def parse_galor(text: str, pdf_bytes: bytes = None) -> list:
    sources = [text or ""]
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            sources.append(layout_text)
    for source in sources:
        lines = _galor_original_part(source).splitlines()
        items = [it for it in (_parse_galor_line(l) for l in lines) if it]
        if items:
            return items
    return []


# fogel.co.il (פוגל אופנה ואביזרים לרכב, sent from ilanline64@gmail.com).
# One invoice per page, "חשבונית מס  מספר : 01/057748". pypdf's plain text
# drops the Latin size letters from item names ("מגן שמש" for "מגן שמש BLUE
# מידה XL"), so rows are read from pypdf's layout text instead, where each
# row is "total  unit-price  qty  <name>  <item code>  <row #>" -- but the
# name comes out in visual (reversed) order and is turned back here.
_FOGEL_DOC_NUMBER_RE = re.compile(r"(?:מספר|רפסמ)\s*:?\s*(\d{2}/\d{6})(?!\d)")
_FOGEL_ROW_RE = re.compile(
    r"^\s*(?P<total>[\d,]+\.\d{2})\s+(?P<price>[\d,]+\.\d{2})\s+(?P<qty>[\d,]+\.\d{2})\s+"
    r"(?P<desc>.+?)\s+(?P<code>\S*\d\S*)\s+(?P<row>\d{1,3})\s*$"
)
_LTR_RUN_RE = re.compile(r"[A-Za-z0-9]+(?:[.,/\-][A-Za-z0-9]+)*")
_MIRROR = str.maketrans("()[]<>{}", ")(][><}{")


def _visual_to_logical(s: str) -> str:
    """Reverses a visually-ordered RTL string, keeping Latin/number runs
    ("BLUE", "XL", "2016") in their own left-to-right order."""
    rev = s[::-1].translate(_MIRROR)
    return _LTR_RUN_RE.sub(lambda m: m.group(0)[::-1], rev)


def parse_fogel(text: str, pdf_bytes: bytes = None) -> list:
    if not pdf_bytes:
        return []
    reader = PdfReader(io.BytesIO(pdf_bytes))
    items = []
    for page in reader.pages:
        layout = page.extract_text(extraction_mode="layout") or ""
        for line in layout.splitlines():
            m = _FOGEL_ROW_RE.match(line)
            if not m:
                continue
            qty, price, total = _num(m["qty"]), _num(m["price"]), _num(m["total"])
            code = m["code"]
            items.append({
                "sku": code,
                "barcode": code if code.isdigit() and len(code) >= 8 else None,
                "description": re.sub(r"\s+", " ", _visual_to_logical(m["desc"].strip())),
                "quantity": qty, "unit_price": price, "total": total,
                "confident": abs(round(qty * price, 2) - total) < 0.5,
            })
    return items


# ledico.com (לדיקו בע"מ, EasyOutput400 PDF). pypdf's plain text drops the
# item table almost entirely, so rows are read from layout text, where each
# one is a box-drawn line in visual (reversed) order:
#   │ 465.00 │ 15.50│     │ 55.00│ 30 │ ║ דיחי מ"מ 650 26" AEROECO בגמ│B   AE65 │ 1│
#   (total)  (net)  (disc%) (list) (qty)  (description)               (sku)   (row)
# Amounts under 1 drop the leading zero (".01"). The unit price taken is the
# net one, after the line discount.
_LEDICO_AMOUNT = r"\d*\.\d{2}"
_LEDICO_ROW_RE = re.compile(
    r"^\s*│\s*(?P<total>" + _LEDICO_AMOUNT + r")\s*│\s*(?P<net>" + _LEDICO_AMOUNT + r")\s*│[^│]*│"
    r"\s*(?P<list>" + _LEDICO_AMOUNT + r")?\s*│\s*(?P<qty>\d+(?:\.\d+)?)\s*│"
    r"(?P<desc>[^│]*)│(?P<sku>[^│]*)│\s*\d{1,3}\s*│"
)


def parse_ledico(text: str, pdf_bytes: bytes = None) -> list:
    if not pdf_bytes:
        return []
    items = []
    for page in PdfReader(io.BytesIO(pdf_bytes)).pages:
        for line in (page.extract_text(extraction_mode="layout") or "").splitlines():
            m = _LEDICO_ROW_RE.match(line)
            if not m:
                continue
            qty, price, total = _num(m["qty"]), _num(m["net"]), _num(m["total"])
            sku = re.sub(r"\s+", " ", m["sku"]).strip()
            desc = _visual_to_logical(m["desc"].replace("║", " ").strip())
            items.append({
                "sku": sku, "barcode": None,
                "description": re.sub(r"\s+", " ", desc).strip(),
                "quantity": qty, "unit_price": price, "total": total,
                "confident": abs(round(qty * price, 2) - total) < 0.5,
            })
    return items


_LINE_ITEM_PARSERS = {
    "emi-1.com": parse_emi,
    "moshaev-inv.com": parse_moshaev,
    "oz-b-g.com": parse_oz_bat_galim,
    "hadarrosen.com": parse_hadarrosen,
    "pavilion-spark.co.il": parse_pavilion_spark,
    "victoriascent.co.il": parse_victoria_scent,
    "grow.security": parse_grow_security,
    "invoice-one.com": parse_petrotech,
    "morning.co": parse_barco_scents,
    "zbeda.com": parse_galor,
    "fogel.co.il": parse_fogel,
    "ledico.com": parse_ledico,
}


def parse_line_items(supplier_domain: str, text: str, pdf_bytes: bytes = None) -> list:
    parser = _LINE_ITEM_PARSERS.get(supplier_domain)
    if not parser or not text:
        return []
    try:
        # Only parse_hadarrosen currently accepts pdf_bytes (to re-extract
        # via pdftotext -layout when needed) -- other parsers' signatures
        # don't take it, so fall back to the text-only call for those.
        items = parser(text, pdf_bytes=pdf_bytes) if pdf_bytes is not None else parser(text)
    except TypeError:
        items = parser(text)
    except Exception:  # noqa: BLE001
        return []
    return _match_to_catalog(supplier_domain, items)


def _match_to_catalog(supplier_domain: str, items: list) -> list:
    """Enriches each parsed line item with its Cash On Tab catalogue match
    (matched_code/matched_name/match_source/needs_confirmation), using any
    mapping Kateryna has already confirmed for this supplier so the same
    item is never asked about twice. Doesn't fail the whole invoice if the
    catalogue or mapping table isn't reachable -- items just come back
    unmatched, still reviewable by hand."""
    if not items:
        return items
    try:
        learned = item_mapping_store.get_mappings_for_supplier(supplier_domain)
    except Exception:  # noqa: BLE001
        learned = {}
    try:
        return item_matcher.match_invoice_items(items, learned)
    except Exception:  # noqa: BLE001
        return items


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as e:  # noqa: BLE001
        return f"[could not extract text: {e}]"


def _company_detection_text(pdf_bytes: bytes, plain_text: str) -> str:
    """companies.detect_company just needs the ח.פ digits to appear
    somewhere, but pypdf's plain extract_text() can drop a field's value
    entirely rather than garble it (confirmed live 2026-09-24: a ברקו סנטס
    invoice's own ח.פ/ת.ז value was simply missing from plain_text, while
    pypdf's layout-mode extraction -- pure Python, same low-risk approach
    parse_grow_security already uses -- had it intact). Appends layout text
    as a supplementary source for every supplier, not just this one, since
    it only ever adds more text to search and can't make detection worse."""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        layout_text = "\n".join((page.extract_text(extraction_mode="layout") or "") for page in reader.pages)
    except Exception:  # noqa: BLE001
        layout_text = ""
    return plain_text + "\n" + layout_text if layout_text else plain_text


def _guess_branch(subject: str, text: str) -> str:
    # hadarrosen sends one email per branch with the branch name spelled
    # out in the subject -- that's the most reliable signal when present.
    m = _BRANCH_SUBJECT_RE.search(subject or "")
    if m:
        return m.group(1).strip()
    # Otherwise, best-effort match against the canonical branch list inside
    # the invoice text itself (e.g. moshaev/oz-b-g PDFs print the branch
    # name on the "לכבוד" / bill-to line). Just a starting guess -- always
    # shown as an editable dropdown in the review UI so it can be corrected
    # in one click if wrong or missing.
    return branches.detect_branch(text) or ""


def guess_invoice_number(subject: str, text: str, pdf_bytes: bytes = None) -> str:
    for source in (subject or "", text or ""):
        # פוגל -- checked first: its "מספר : 01/057748חשבונית מס" puts the
        # number BEFORE the label, so _INVOICE_NUMBER_RE would grab the
        # customer number ("מספרכם 02199") printed after it instead.
        m = _FOGEL_DOC_NUMBER_RE.search(source)
        if m:
            return m.group(1)
        m = _INVOICE_NUMBER_RE.search(source)
        if m:
            return m.group(1).strip()
        # pavilion-spark (Priority software) prints the invoice number as
        # "SI<digits>" with no "חשבונית מס" label nearby it in the
        # extracted text order -- catch it as a fallback.
        m = _PAVILION_CREDIT_RE.search(source) or _PAVILION_INVOICE_RE.search(source)
        if m:
            return m.group(0)
        # grow.security -- see _TRANSACTION_NUMBER_RE's comment.
        m = _TRANSACTION_NUMBER_RE.search(source)
        if m:
            return m.group(1).strip()
        m = _COMPUTERIZED_DOC_NUMBER_RE.search(source)
        if m:
            return m.group(1).strip()
    # Last resort: re-extract via pdftotext -layout, which (unlike pypdf's
    # plain extraction) keeps "חשבונית מס <number>" in normal reading order
    # for grow.security's PDFs -- confirmed against a real sample. Only
    # reached when every text-only signal above missed.
    if pdf_bytes:
        layout_text = _extract_pdf_text_layout(pdf_bytes)
        if layout_text:
            m = _INVOICE_NUMBER_RE.search(layout_text)
            if m:
                return m.group(1).strip()
    return ""


def _page_texts(pdf_bytes: bytes) -> list:
    """Text of each page: pdftotext -layout pages (form-feed separated) when
    they line up with the page count, otherwise pypdf page by page."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    count = len(reader.pages)
    layout = _extract_pdf_text_layout(pdf_bytes)
    pages = layout.split("\f") if layout else []
    if len(pages) >= count and all(p.strip() for p in pages[:count]):
        return pages[:count]
    return [(p.extract_text() or "") for p in reader.pages]


# Same label as _INVOICE_NUMBER_RE but with the number BEFORE it -- the
# visual (right-to-left) order pdftotext -layout can give, "39533 חשבונית מס".
# Not after "/" -- live 2026-12-03, ברקו סנטס 51585: page 2's footer
# "הופק ב | 09:58 03/12/2026חשבונית מס | 51585" read as invoice "2026" and
# the one invoice was split into two cards.
_INVOICE_NUMBER_BEFORE_RE = re.compile(r"(?<![\d.,/])(\d{4,})\s*:?\s*חשבונית\s*מס(?!\s*\d)")


def _page_invoice_number(text: str) -> str:
    m = _INVOICE_NUMBER_BEFORE_RE.search(text or "")
    return guess_invoice_number("", text) or (m.group(1) if m else "")


def split_pdf_by_invoice(pdf_bytes: bytes) -> list:
    """One PDF sometimes holds several invoices, one after another (live
    2026-10-29, victoriascent: two invoices came in as a single card).
    Groups consecutive pages by the invoice number printed on them -- a
    page without a number belongs to the invoice before it, the same number
    repeated (e.g. גלאור's מקור + העתק) stays one invoice. Returns one PDF
    per invoice, or [] when the file holds just one."""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if len(reader.pages) < 2:
            return []
        numbers = [_page_invoice_number(t) for t in _page_texts(pdf_bytes)]
    except Exception:  # noqa: BLE001
        return []
    groups = []
    current = None
    for idx, number in enumerate(numbers):
        if not groups or (number and current and number != current):
            groups.append([idx])
        else:
            groups[-1].append(idx)
        if number:
            current = number
    if len(groups) < 2:
        return []
    parts = []
    for pages in groups:
        writer = PdfWriter()
        for idx in pages:
            writer.add_page(reader.pages[idx])
        buf = io.BytesIO()
        writer.write(buf)
        parts.append(buf.getvalue())
    return parts


def _create_pdf_record(record_key, supplier_domain, sender, subject, received_at,
                       pdf_filename, pdf_bytes, html_body, multi=False, split=True):
    """Extracts and stores one invoice PDF as a needs_review record -- or,
    when the PDF holds several invoices, one record per invoice (the first
    under record_key, the rest under "<record_key>#<n>"). Returns how many
    records were created."""
    parts = split_pdf_by_invoice(pdf_bytes) if split else []
    if parts:
        made = 0
        for n, part in enumerate(parts):
            key = record_key if n == 0 else f"{record_key}#{n}"
            if n and invoice_store.message_already_processed(key):
                continue
            made += _create_pdf_record(key, supplier_domain, sender, subject, received_at,
                                       pdf_filename, part, html_body, multi=True, split=False)
        return made
    text = _extract_pdf_text(pdf_bytes)
    line_items = parse_line_items(supplier_domain, text, pdf_bytes=pdf_bytes)
    # The branch is sometimes only named in the email body rather
    # than the PDF itself (e.g. ברקו סנטס's "...סניף רעננה" intro
    # line, with no branch on the PDF's own bill-to line) -- feed
    # both into detection. branches.detect_branch just checks
    # substring presence, so appending the (HTML, tags and all)
    # body text never hurts the PDF-only suppliers either. With several
    # PDFs in one email the file name often carries the branch
    # ("... ב.דגן 14.10.pdf"), so it goes in too.
    branch_text = text + "\n" + html_body if html_body else text
    if multi and pdf_filename:
        branch_text = pdf_filename + "\n" + branch_text
    if multi:
        # One subject for several invoices -- a number in it can only be
        # right for one of them, so read each PDF's own number first.
        invoice_number = (guess_invoice_number("", text, pdf_bytes=pdf_bytes)
                          or guess_invoice_number(subject, ""))
        branch = branches.detect_branch(branch_text) or _guess_branch(subject, "")
    else:
        invoice_number = guess_invoice_number(subject, text, pdf_bytes=pdf_bytes)
        branch = _guess_branch(subject, branch_text)
    if not branch:
        # Plain extraction can come out letter-reversed (אמפייר אס: "ףינס
        # היתב תרכזמ"), so look for the branch in the layout text too.
        branch = branches.detect_branch(_extract_pdf_text_layout(pdf_bytes) or "") or ""
    invoice_store.create_record({
        "gmail_message_id": record_key,
        "supplier_domain": supplier_domain,
        "sender_email": sender,
        "subject": subject,
        "received_at": received_at,
        "pdf_filename": pdf_filename,
        "raw_text": text,
        "pdf_data": pdf_bytes,
        "branch": branch,
        "invoice_number": invoice_number,
        "company": companies.detect_company(_company_detection_text(pdf_bytes, text)),
        "line_items": line_items or None,
        "status": "needs_review",
    })
    return 1


def split_existing_records() -> int:
    """Startup backfill for PDFs ingested before split_pdf_by_invoice
    existed: every invoice still awaiting review whose PDF holds several
    invoices keeps the first one, and the others become their own records.
    Idempotent -- once split, a record's PDF holds a single invoice."""
    added = 0
    for r in invoice_store.list_records(limit=1000):
        if r.get("status") != "needs_review" or not r.get("pdf_filename"):
            continue
        pdf_bytes = invoice_store.get_pdf_data(r["id"])
        parts = split_pdf_by_invoice(pdf_bytes) if pdf_bytes else []
        if not parts:
            continue
        domain = r.get("supplier_domain")
        for n, part in enumerate(parts[1:], start=1):
            key = f"{r['gmail_message_id']}#{n}"
            if invoice_store.message_already_processed(key):
                continue
            added += _create_pdf_record(key, domain, r.get("sender_email"), r.get("subject"),
                                        r.get("received_at"), r.get("pdf_filename"), part, "",
                                        multi=True, split=False)
        first = parts[0]
        text = _extract_pdf_text(first)
        invoice_store.replace_pdf_content(
            r["id"], first, text,
            guess_invoice_number("", text, pdf_bytes=first) or r.get("invoice_number"),
            parse_line_items(domain, text, pdf_bytes=first) or None,
        )
    return added


def _items_total(record) -> float:
    return round(sum(float(i.get("total") or 0) for i in (record.get("line_items") or [])), 2)


def remove_duplicate_invoices() -> int:
    """The same invoice can arrive twice -- live 2026-12-03, אי.אם.איי's
    credit note CR267000093 came once from emi-1.com and once more in a
    forwarded "RE:" email, and both cards got its PDF. Cards of the same
    supplier with the same invoice number and the same items total are one
    invoice: the one already handled (not needs_review) or else the oldest
    is kept, the other cards still awaiting review are removed (marked
    irrelevant, so the scan won't bring them back). Returns how many."""
    groups = {}
    for r in invoice_store.list_records(limit=1000):
        number = (r.get("invoice_number") or "").strip()
        total = _items_total(r)
        # No items read -> nothing to compare, so never treated as a copy.
        if not number or not total or r.get("status") == "no_pdf_found":
            continue
        key = (r.get("supplier_domain"), number, total)
        groups.setdefault(key, []).append(r)
    removed = 0
    for cards in groups.values():
        if len(cards) < 2:
            continue
        cards.sort(key=lambda r: (r.get("status") == "needs_review", r["id"]))
        for r in cards[1:]:
            if r.get("status") == "needs_review":
                invoice_store.update_status(r["id"], "irrelevant", "כפילות של חשבונית שכבר קיימת")
                removed += 1
    return removed


def merge_wrong_splits() -> int:
    """Startup repair: a PDF split into several cards ("<id>#<n>") that is
    really one invoice -- e.g. ברקו סנטס 51585, split by the footer date
    (see _INVOICE_NUMBER_BEFORE_RE) -- is joined back into the first card
    (all pages, all items) and the extra cards are removed. Only cards still
    awaiting review are touched. Idempotent. Returns how many were merged."""
    from contract_filler import merge_pdfs
    records = [r for r in invoice_store.list_records(limit=1000)
               if r.get("status") == "needs_review" and r.get("pdf_filename")]
    by_key = {r["gmail_message_id"]: r for r in records}
    extras = {}
    for r in records:
        key = r["gmail_message_id"] or ""
        base, sep, n = key.rpartition("#")
        if sep and n.isdigit() and base in by_key:
            extras.setdefault(base, []).append((int(n), r))
    merged = 0
    for base, parts in extras.items():
        first = by_key[base]
        parts.sort(key=lambda p: p[0])
        pdfs = [invoice_store.get_pdf_data(first["id"])]
        pdfs += [invoice_store.get_pdf_data(r["id"]) for _, r in parts]
        if not all(pdfs):
            continue
        whole = merge_pdfs(pdfs)
        if split_pdf_by_invoice(whole):
            continue  # really several invoices -- the split was right
        domain = first.get("supplier_domain")
        text = _extract_pdf_text(whole)
        invoice_store.replace_pdf_content(
            first["id"], whole, text,
            guess_invoice_number("", text, pdf_bytes=whole) or first.get("invoice_number"),
            parse_line_items(domain, text, pdf_bytes=whole) or None,
        )
        company = companies.detect_company(_company_detection_text(whole, text))
        if company:
            invoice_store.update_company(first["id"], company)
        branch = branches.detect_branch(text)
        if branch:
            invoice_store.update_branch(first["id"], branch)
        for _, r in parts:
            invoice_store.delete_record(r["id"])
        merged += 1
    return merged


# Message ids already checked for extra PDFs in this process -- so the
# backfill below costs one Gmail fetch per message per restart, not per scan.
_extra_pdfs_checked = set()


def retry_linked_no_pdf() -> int:
    """Startup backfill: link-delivered invoices (morning.co / invoice-one)
    that were recorded as no_pdf_found -- e.g. ברקו סנטס 51563/51564 from
    2026-11-21, when morning's download link changed format -- get their PDF
    fetched again now. Returns how many were filled in."""
    fixed = 0
    for r in invoice_store.list_records(limit=1000):
        domain = r.get("supplier_domain")
        if r.get("status") != "no_pdf_found" or domain not in gmail_client.LINK_INVOICE_DOMAINS:
            continue
        try:
            message = gmail_client.get_message(r["gmail_message_id"])
            html_body = gmail_client.extract_html_body(message)
            pdf_bytes = _fetch_linked_pdf(domain, html_body)
        except Exception:  # noqa: BLE001
            continue
        if not pdf_bytes:
            continue
        text = _extract_pdf_text(pdf_bytes)
        branch_text = text + "\n" + html_body
        invoice_store.fill_missing_pdf(
            r["id"], f"{r['gmail_message_id']}.pdf", pdf_bytes, text,
            guess_invoice_number(r.get("subject") or "", text, pdf_bytes=pdf_bytes),
            _guess_branch(r.get("subject") or "", branch_text),
            companies.detect_company(_company_detection_text(pdf_bytes, text)),
            parse_line_items(domain, text, pdf_bytes=pdf_bytes) or None,
        )
        fixed += 1
    return fixed


def fill_pdf_for_record(record: dict, pdf_bytes: bytes, pdf_filename: str) -> None:
    """Turns a no_pdf_found record into a normal needs_review invoice from
    the given PDF: text, number, branch, company and line items are read
    from it the same way as at ingest. Keeps a branch/company already set."""
    text = _extract_pdf_text(pdf_bytes)
    subject = record.get("subject") or ""
    invoice_store.fill_missing_pdf(
        record["id"], pdf_filename, pdf_bytes, text,
        guess_invoice_number(subject, text, pdf_bytes=pdf_bytes),
        _guess_branch(subject, text),
        companies.detect_company(_company_detection_text(pdf_bytes, text)),
        parse_line_items(record.get("supplier_domain") or "", text, pdf_bytes=pdf_bytes) or None,
    )


def retry_attached_no_pdf() -> int:
    """Startup backfill: attachment-delivered invoices recorded as
    no_pdf_found because the PDF part wasn't recognised (e.g. emi-1.com's
    credit note CR267000093, 2026-12-02, whose PDF is labelled
    "Content-Type: bin") get their PDF read again now. Returns how many
    were filled in."""
    fixed = 0
    for r in invoice_store.list_records(limit=1000):
        if r.get("status") != "no_pdf_found":
            continue
        if r.get("supplier_domain") in gmail_client.LINK_INVOICE_DOMAINS:
            continue
        message_id = (r.get("gmail_message_id") or "").split(":")[0]
        if not message_id or message_id.startswith("manual"):
            continue
        try:
            message = gmail_client.get_message(message_id)
            pdfs = gmail_client.find_pdf_attachments(message)
            if not pdfs:
                continue
            pdf_bytes = gmail_client.attachment_bytes(message_id, pdfs[0])
        except Exception:  # noqa: BLE001
            continue
        if pdf_bytes:
            fill_pdf_for_record(r, pdf_bytes, pdfs[0]["filename"])
            fixed += 1
    return fixed


def _backfill_extra_pdfs(message_id: str) -> int:
    """For a message ingested before every attached PDF was processed: adds
    a record for each PDF beyond the first that doesn't have one yet.
    Returns how many were added."""
    if message_id in _extra_pdfs_checked:
        return 0
    _extra_pdfs_checked.add(message_id)
    message = gmail_client.get_message(message_id)
    pdfs = gmail_client.find_pdf_attachments(message)
    if len(pdfs) < 2:
        return 0
    subject = gmail_client.extract_header(message, "Subject")
    if _is_non_invoice_subject(subject):
        return 0
    sender = gmail_client.extract_header(message, "From")
    try:
        received_at = parsedate_to_datetime(gmail_client.extract_header(message, "Date"))
    except Exception:  # noqa: BLE001
        received_at = None
    supplier_domain = gmail_client.supplier_domain_for(sender)
    added = 0
    for n, att in enumerate(pdfs[1:], start=1):
        record_key = f"{message_id}:{n}"
        if invoice_store.message_already_processed(record_key):
            continue
        pdf_bytes = gmail_client.attachment_bytes(message_id, att)
        added += _create_pdf_record(record_key, supplier_domain, sender, subject, received_at,
                                    att["filename"], pdf_bytes, "", multi=True)
    return added


def process_new_invoices(lookback_days: int = 30) -> dict:
    """Finds supplier invoice emails, downloads + extracts each new PDF, and
    stores a review-ready record. Returns a small summary dict."""
    after = datetime.now(timezone.utc) - timedelta(days=lookback_days)

    candidates = gmail_client.list_new_invoice_messages(after=after)
    created = 0
    skipped = 0
    errors = []

    for stub in candidates:
        message_id = stub["id"]
        if invoice_store.message_already_processed(message_id):
            try:
                created += _backfill_extra_pdfs(message_id)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{message_id} (extra PDFs): {e}")
            skipped += 1
            continue
        try:
            message = gmail_client.get_message(message_id)
            sender = gmail_client.extract_header(message, "From")
            subject = gmail_client.extract_header(message, "Subject")
            date_header = gmail_client.extract_header(message, "Date")
            try:
                received_at = parsedate_to_datetime(date_header)
            except Exception:  # noqa: BLE001
                received_at = None

            supplier_domain = gmail_client.supplier_domain_for(sender)

            if _is_non_invoice_subject(subject):
                # Recorded (not just skipped) so it's never re-fetched on a
                # future run -- same "track it so it doesn't get re-scanned"
                # reasoning as the no_pdf_found branch below, but excluded
                # from the מלАי list by default (see invoice_store.list_records).
                invoice_store.create_record({
                    "gmail_message_id": message_id,
                    "supplier_domain": supplier_domain,
                    "sender_email": sender,
                    "subject": subject,
                    "received_at": received_at,
                    "pdf_filename": None,
                    "raw_text": "",
                    "line_items": None,
                    "status": "irrelevant",
                })
                created += 1
                continue

            pdf_attachments = gmail_client.find_pdf_attachments(message)
            html_body = ""

            if pdf_attachments:
                # Every attached PDF is its own invoice -- live 2026-10-28,
                # victoriascent sent one email with 3 invoices and only the
                # first one ever showed up. The first keeps the plain message
                # id as its record key (so existing records stay valid);
                # the rest get "<message id>:<n>".
                for n, att in enumerate(pdf_attachments):
                    record_key = message_id if n == 0 else f"{message_id}:{n}"
                    pdf_bytes = gmail_client.attachment_bytes(message_id, att)
                    created += _create_pdf_record(
                        record_key, supplier_domain, sender, subject, received_at,
                        att["filename"], pdf_bytes, "", multi=len(pdf_attachments) > 1,
                    )
                continue
            elif supplier_domain in gmail_client.LINK_INVOICE_DOMAINS:
                # No attachment at all -- this supplier delivers the PDF via
                # a download link in the body instead (see
                # _fetch_linked_pdf). No synthetic filename beyond the
                # message id since there's no real attachment name to use.
                html_body = gmail_client.extract_html_body(message)
                pdf_bytes = _fetch_linked_pdf(supplier_domain, html_body)
                pdf_filename = f"{message_id}.pdf" if pdf_bytes else None
            else:
                pdf_bytes = None
                pdf_filename = None

            if not pdf_bytes:
                # Nothing to extract, but still record it so it doesn't get
                # re-scanned every run.
                invoice_store.create_record({
                    "gmail_message_id": message_id,
                    "supplier_domain": supplier_domain,
                    "sender_email": sender,
                    "subject": subject,
                    "received_at": received_at,
                    "pdf_filename": None,
                    "raw_text": "",
                    "branch": _guess_branch(subject, ""),
                    "invoice_number": guess_invoice_number(subject, ""),
                    "line_items": None,
                    "status": "no_pdf_found",
                })
                created += 1
                continue

            created += _create_pdf_record(
                message_id, supplier_domain, sender, subject, received_at,
                pdf_filename, pdf_bytes, html_body,
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{message_id}: {e}")

    try:
        remove_duplicate_invoices()
    except Exception:  # noqa: BLE001
        pass
    return {"created": created, "skipped": skipped, "errors": errors}
