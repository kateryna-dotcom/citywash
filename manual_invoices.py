"""
Invoices transcribed by hand from scans that have no text layer, so the
Gmail/PDF pipeline can't read them. import_manual_invoices() (run on
startup) adds each one to מלאי as its own needs_review card -- unless a
card for the same supplier + invoice number already exists, in which case
it's skipped. Idempotent.

Source: victoriascent "חשבוניות אוקטובר" scan (13 pages, 11 invoices,
"העתק משוחזר"), uploaded by Kateryna 2026-10-29. Every invoice's line sum
was checked against the סה"כ printed on it.
"""
import datetime
import os
import re

import companies
import invoice_store
import item_mapping_store
import item_matcher

ABT = "א.ב.ת. שירותי שטיפה בע\"מ"
UBR = "יו.בי.אר שטיפת רכב בע\"מ"

# Shared barcodes / descriptions used below.
AREON_X = "3800034958943"
AREON_MON = "3800034952330"
AREON_DRY = "3800034950824"
AREON_GEL = "3800034953979"
BOTTLE_35 = "3800034954129"
PEARLS = "3800034967600"
WILD = "3800034981446"
SPRAY_BLACK = ("3800034980708", "בקבוק ספרי 30 מ\"ל פרמיום שחור - Areon Spray 30 ml -Premium black")
GILDA = ("7290016750294", "ONE גילדה צהובה באיכות מעולה")
V002 = ("7290016750737", "ONECARE V002 - ניקוי ריפודים")
V003 = ("7290016750744", "ONECARE V003 - ניקוי צמיגים")
FL303 = ("6959375197799", "FLAMINGO 303 - נוזל ניקוי לוח מחוונים, פנים הרכב")
FL304 = ("6959375198000", "FLAMINGO 304 - מנקה עור")


def _x(name):
    return (AREON_X, f"AREON X עץ ריח - {name}")


def _mon(name):
    return (AREON_MON, f"AREON MON מוון עץ ריח - {name}")


# (invoice number, date, branch, company, [(barcode, description, qty, unit price)])
VICTORIA_OCT_2026 = [
    ("39466", "2026-10-11", "ראשון לציון", UBR, [
        ("7640186844079", "LITTLE JOE ליטל ג'ו כלבלב - MAUVE MAGIC", 6, 7.0),
        ("7640186844079", "LITTLE JOE ליטל ג'ו כלבלב - VANILLA", 6, 7.0),
        ("7290020367044", "ONE מגן שמש מהודר M - 2025", 10, 15.0),
        (*FL303, 12, 13.0),
        (*FL304, 12, 15.0),
    ]),
    ("39457", "2026-10-11", "באר יעקב", UBR, [
        ("3800034965217", "wips מגבונים עור", 6, 7.5),
        (*FL304, 12, 15.0),
        ("6959375198352", "FLAMINGO 201 - מיקרו מטלית איכותית פלמינגו 3 יח'", 12, 9.5),
        ("6959375199342", "FLAMINGO 003 - קצף לניקוי צמיגים 650 מ\"ל", 12, 14.0),
    ]),
    ("39328", "2026-10-04", "באר יעקב", UBR, [
        (*GILDA, 36, 10.0),
    ]),
    ("39500", "2026-10-12", "ירושלים", ABT, [
        (*SPRAY_BLACK, 24, 10.2),
        (*GILDA, 12, 10.0),
        (*V002, 12, 11.0),
        (*V003, 12, 12.0),
    ]),
    ("39358", "2026-10-05", "ירושלים", ABT, [
        (*_x("שחור"), 50, 2.0),
        (AREON_DRY, "AREON DRY עץ ריח יבש לתליה - קוקוס", 50, 2.0),
        (*FL303, 24, 13.0),
        (*FL304, 12, 15.0),
        ("7290020367501", "ONE כבל 2 מטר טעינה מהירה 3A 30W VQ-D54", 5, 15.0),
        ("7290020367556", "ONE כבל 1 מטר 3A טעינה מהיר סי טו סי VQ-D02 60W", 5, 13.0),
        ("7290020367600", "ONE כבל טעינה 2 מטר שחור 60W TYPE C TO C VQ-D022", 5, 15.0),
    ]),
    ("39695", "2026-10-22", "יבנה", ABT, [
        (*_x("מרכך כביסה חדש"), 50, 2.0),
        (*_mon("תות"), 50, 2.1),
        (*_mon("עור"), 50, 2.1),
        (*_mon("קוקוס"), 50, 2.1),
        ("3800034979818", "בקבוק ספרי 30 מ\"ל - מיקס Areon Spray 30 ml", 24, 9.5),
        (*SPRAY_BLACK, 24, 10.2),
        ("3800034967884", "AROMA BOX ארומה בקופסא - ונילה", 36, 14.5),
        (*V002, 24, 11.0),
    ]),
    ("39479", "2026-10-12", "חדרה", ABT, [
        (*_x("שחור"), 50, 2.0),
        (*_x("KISS נשיקה"), 30, 2.0),
        (*_x("צהוב"), 30, 2.0),
        (*_x("לבן"), 40, 2.0),
        (*_mon("בלק קריסטל"), 30, 2.1),
        (*_mon("תות"), 20, 2.1),
        (*_mon("דאבל בבל"), 30, 2.1),
        (*_mon("סילבר לנין"), 10, 2.1),
        (*_mon("ניו קאר"), 20, 2.1),
        (*_mon("אבטיח"), 20, 2.1),
        (*_mon("סאמר דרים"), 20, 2.1),
        (*_mon("קוקוס"), 20, 2.1),
        (AREON_DRY, "AREON DRY עץ ריח יבש לתליה - לימון", 20, 2.0),
        (AREON_DRY, "AREON DRY עץ ריח יבש לתליה - אורן", 20, 2.0),
        (AREON_GEL, "AREON GEL פחית ג'ל - בלק קריסטל", 12, 15.0),
        (AREON_GEL, "AREON GEL פחית ג'ל - תות", 12, 15.0),
        (AREON_GEL, "AREON GEL פחית ג'ל - ונילה", 12, 15.0),
        ("3800034978989", "AREON GEL LUX פחית ג'ל - גולד", 12, 15.0),
        (*V003, 12, 12.0),
    ]),
    ("39485", "2026-10-12", "באר שבע", ABT, [
        (AREON_GEL, "AREON GEL פחית ג'ל - אבטיח", 12, 15.0),
        (AREON_GEL, "AREON GEL פחית ג'ל - פאשון", 12, 15.0),
        ("3800034967181", "בושם 80 מ\"ל - מקלות X לרכב - מיקס", 24, 11.5),
        (*V002, 12, 11.0),
        (*V003, 24, 12.0),
    ]),
    ("39444", "2026-10-08", "נס ציונה", ABT, [
        (*_x("שחור"), 60, 2.0),
        (*_x("מרכך כביסה חדש"), 30, 2.0),
        (*_x("צהוב"), 30, 2.0),
        (*_x("כחול"), 30, 2.0),
        (*_mon("סילבר לנין"), 40, 2.1),
        (*_mon("דובדבן"), 40, 2.1),
        (*_mon("קוקוס"), 40, 2.1),
        ("3800034979382", "AREON GARDEN DRY SPA - עץ גרדן", 40, 3.5),
        (WILD, "WILD CUTE MONKEY - עץ ריח ווילד קוף מתוק", 40, 2.5),
        (WILD, "WILD BLACK CAT - עץ ריח ווילד חתול שחור", 40, 2.5),
        (WILD, "WILD PROFESSOR - עץ ריח ווילד קוף פרופסור", 40, 2.5),
        (BOTTLE_35, "בקבוק 35 מ\"ל - בלק קריסטל", 12, 9.5),
        (BOTTLE_35, "בקבוק 35 מ\"ל - מסטיק", 12, 9.5),
        (BOTTLE_35, "בקבוק 35 מ\"ל - ונילה", 12, 9.5),
        (BOTTLE_35, "בקבוק 35 מ\"ל - דובדבן", 12, 9.5),
        (PEARLS, "Areon Pearls שקית פנינים מפיץ ריח - בלק קריסטל", 12, 6.5),
        (PEARLS, "Areon Pearls שקית פנינים מפיץ ריח - ונילה בלק", 12, 6.5),
        (PEARLS, "Areon Pearls שקית פנינים מפיץ ריח - תות", 12, 6.5),
        (PEARLS, "Areon Pearls שקית פנינים מפיץ ריח - ניו קאר", 12, 6.5),
        (PEARLS, "Areon Pearls שקית פנינים מפיץ ריח - אבטיח", 12, 6.5),
        (PEARLS, "Areon Pearls שקית פנינים מפיץ ריח - ונילה", 12, 6.5),
        (*SPRAY_BLACK, 24, 10.2),
        ("3800034961677", "PERFUME 50 ML - בושם יוקרתי 50 מ\"ל - גולד", 24, 27.0),
        ("3800034967884", "AROMA BOX ארומה בקופסא - בלק קריסטל", 30, 14.5),
    ]),
    ("39701", "2026-10-22", "נחלים", ABT, [
        (*_x("שחור"), 50, 2.0),
        (*_x("צהוב"), 50, 2.0),
        (*_x("לבן"), 50, 2.0),
        (*_mon("דובדבן"), 50, 2.1),
        (AREON_DRY, "AREON DRY עץ ריח יבש לתליה - לימון", 50, 2.0),
        ("7290020367365", "ONE מפוח אוויר TF-40A1", 1, 129.0),
    ]),
    ("39374", "2026-10-06", "נחלים", ABT, [
        (*_x("שחור"), 50, 2.0),
        (*_x("צהוב"), 50, 2.0),
        (*_x("לבן"), 50, 2.0),
        (*_mon("מסטיק"), 50, 2.1),
        (*_mon("דובדבן"), 50, 2.1),
        (*GILDA, 12, 10.0),
        ("7290020367099", "ONE מגן שמש מהודר L - 2025", 5, 15.0),
        ("7290020367143", "ONE מגן שמש מהודר XL - 2025", 5, 15.0),
        (*V003, 12, 12.0),
    ]),
]

SUPPLIER = "victoriascent.co.il"


def _existing_numbers(supplier_domain: str) -> set:
    import invoice_ingest  # local: invoice_ingest imports a lot at module load
    out = set()
    for r in invoice_store.list_records(limit=5000):
        if r.get("supplier_domain") != supplier_domain:
            continue
        number = r.get("invoice_number") or invoice_ingest.guess_invoice_number(
            r.get("subject") or "", r.get("raw_text") or "")
        if number:
            out.add(number.strip())
    return out


def import_manual_invoices() -> dict:
    """Adds every transcribed invoice that isn't in מלאי yet. Returns
    {"added": [...numbers], "skipped": [...numbers already there]}."""
    existing = _existing_numbers(SUPPLIER)
    try:
        learned = item_mapping_store.get_mappings_for_supplier(SUPPLIER)
    except Exception:  # noqa: BLE001
        learned = {}
    added, skipped = [], []
    for number, date, branch, company, rows in VICTORIA_OCT_2026:
        key = f"manual:{SUPPLIER}:{number}"
        if number in existing or invoice_store.message_already_processed(key):
            skipped.append(number)
            continue
        items = [{
            "sku": barcode, "description": desc, "quantity": float(qty),
            "unit_price": price, "total": round(qty * price, 2), "confident": True,
        } for barcode, desc, qty, price in rows]
        try:
            items = item_matcher.match_invoice_items(items, learned)
        except Exception:  # noqa: BLE001
            pass
        invoice_store.create_record({
            "gmail_message_id": key,
            "supplier_domain": SUPPLIER,
            "sender_email": "ויקטוריה מוצרי ריח (סריקה)",
            "subject": f"חשבונית מס {number} - ויקטוריה מוצרי ריח (מסריקת חשבוניות אוקטובר)",
            "received_at": datetime.datetime.fromisoformat(date + "T12:00:00+03:00"),
            "pdf_filename": None,
            "raw_text": "הוזן ידנית מסריקה (העתק משוחזר) -- אין טקסט מקורי.",
            "branch": branch,
            "invoice_number": number,
            "company": company if company in companies.COMPANY_NAMES else None,
            "line_items": items,
            "status": "needs_review",
        })
        added.append(number)
    return {"added": added, "skipped": skipped}


# --- פוגל: one-time import of the invoices sent before the email feed ---
# Kateryna 2026-12-02 uploaded one PDF holding 16 פוגל invoices (05/08 --
# 17/11/2026, 17 pages; 01/058746 spans two) and asked for them to go into
# מלאי once -- from now on פוגל invoices arrive one per email through the
# regular feed (gmail_client.SENDER_ALIASES, ilanline64@gmail.com). The PDF
# has a real text layer, so each invoice runs through the same split /
# parse_fogel / matching path as an emailed one and keeps its own PDF.
FOGEL_SUPPLIER = "fogel.co.il"
FOGEL_PDF_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "data", "fogel_invoices_2026-08_to_11.pdf")
_DATE_RE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")


def import_fogel_pdf() -> dict:
    """Adds each invoice in FOGEL_PDF_PATH that isn't in מלאי yet (same
    supplier + invoice number, e.g. already in from the 24/11 email, is
    skipped). Idempotent."""
    import invoice_ingest  # local: invoice_ingest imports a lot at module load
    with open(FOGEL_PDF_PATH, "rb") as f:
        pdf_bytes = f.read()
    existing = _existing_numbers(FOGEL_SUPPLIER)
    added, skipped = [], []
    for part in invoice_ingest.split_pdf_by_invoice(pdf_bytes) or [pdf_bytes]:
        text = invoice_ingest._extract_pdf_text(part)
        number = invoice_ingest.guess_invoice_number("", text, pdf_bytes=part)
        if not number:
            continue
        key = f"manual:{FOGEL_SUPPLIER}:{number}"
        if number in existing or invoice_store.message_already_processed(key):
            skipped.append(number)
            continue
        m = _DATE_RE.search(text)
        received_at = (datetime.datetime(int(m[3]), int(m[2]), int(m[1]), 12, 0,
                                          tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
                       if m else datetime.datetime.now(datetime.timezone.utc))
        invoice_ingest._create_pdf_record(
            key, FOGEL_SUPPLIER, "ilanline64@gmail.com",
            f"חשבונית מס {number} - פוגל אופנה ואביזרים לרכב (ייבוא חד-פעמי)",
            received_at, f"fogel_{number.replace('/', '-')}.pdf", part, "",
            multi=True, split=False,
        )
        added.append(number)
    return {"added": added, "skipped": skipped}



# --- לדיקו: hand-transcribed scans (no text layer) ---
# Kateryna 2026-12-02 uploaded two scanned "העתק נאמן למקור" PDFs of לדיקו
# (Bosch wipers / bulbs) invoices from before the debit@ledico.com email
# feed: 36 pages for א.ב.ת. (24/09 -- 30/11/2026, incl. credit note
# 6155993) and 7 pages for בי. יו. אי. (10/11 -- 30/11/2026). One invoice
# per page. Every invoice's line sum was checked against the סה"כ printed
# on it. Branch is taken from the "אספקה ל..." note; blank where the
# invoice doesn't name one. Unit price is the net one (after the line
# discount); the 0.01 rows are the supplier's bonus units, kept as on the
# invoice.
LEDICO_SUPPLIER = "ledico.com"
BUI = "בי. יו .אי. שטיפת רכבים"
_LEDICO_WIPER_SIZES = {
    "AE34": ('14"', 350), "AE38": ('15"', 380), "AE40": ('16"', 400), "AE45": ('18"', 450),
    "AE48": ('19"', 480), "AE50": ('20"', 500), "AE53": ('21"', 530), "AE55": ('22"', 550),
    "AE60": ('24"', 600), "AE65": ('26"', 650), "AE70": ('28"', 700),
}
_LEDICO_OTHER = {
    "AM28H": 'מגב אחורי AEROTWIN 11" 280 מ"מ',
    "AM33H": 'מגב אחורי AEROTWIN 13" 330 מ"מ',
    "AM38H": 'מגב יחיד AEROTWIN 15" 380 מ"מ',
    "64210": "נורה ראשית H7 12V/55W",
    "9006": "נורה הלוגן 12V/51W [HB4]",
}


def _ledico_description(code):
    if code in _LEDICO_WIPER_SIZES:
        inch, mm = _LEDICO_WIPER_SIZES[code]
        return f'מגב AEROECO {inch} {mm} מ"מ יחיד'
    return _LEDICO_OTHER.get(code, code)


# (invoice number, date, company, branch, is credit note, [(item code, qty, net unit price)])
LEDICO_SCANS_2026 = [
    ("6153079", "2026-11-10", BUI, "", False, [("AM33H", 10, 19.0), ("AE48", 50, 15.5), ("AE48", 5, 0.01), ("AE55", 40, 15.5), ("AE55", 4, 0.01), ("AE65", 50, 15.5), ("AE65", 5, 0.01), ("AE60", 50, 15.5), ("AE60", 5, 0.01)]),
    ("6154078", "2026-11-12", BUI, "חולון המלאכה", False, [("AE34", 20, 15.5), ("AE34", 2, 0.01), ("AE60", 20, 15.5), ("AE60", 2, 0.01), ("AE65", 20, 15.5), ("AE65", 2, 0.01), ("AE70", 10, 15.5), ("AE70", 1, 0.01), ("AE45", 10, 15.5), ("AE45", 1, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01)]),
    ("6155235", "2026-11-17", BUI, "ראשון לציון", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE50", 10, 55.0), ("AE50", 1, 0.01), ("AE55", 10, 55.0), ("AE55", 1, 0.01), ("AE60", 10, 55.0), ("AE60", 1, 0.01)]),
    ("6155310", "2026-11-18", BUI, "", False, [("AE40", 50, 15.5), ("AE40", 5, 0.01)]),
    ("6155404", "2026-11-18", BUI, "חולון המלאכה", False, [("AE40", 20, 15.5), ("AE40", 2, 0.01)]),
    ("6155405", "2026-11-18", BUI, "ראשון לציון", False, [("AE40", 10, 15.5), ("AE40", 1, 0.01), ("AE45", 10, 55.0), ("AE45", 1, 0.01)]),
    ("6158260", "2026-11-30", BUI, "ראשון לציון", False, [("AE65", 10, 55.0), ("AE65", 1, 0.01)]),
    ("6141691", "2026-09-24", ABT, "כרמיאל", False, [("AE65", 20, 15.5), ("AE65", 2, 0.01), ("AE60", 10, 15.5), ("AE60", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE50", 10, 15.5), ("AE50", 1, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE40", 10, 15.5), ("AE40", 1, 0.01)]),
    ("6141818", "2026-09-24", ABT, "כרמיאל", False, [("AM38H", 10, 19.0)]),
    ("6144340", "2026-10-05", ABT, "חדרה", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE40", 10, 15.5), ("AE40", 1, 0.01), ("AE65", 10, 15.5), ("AE65", 1, 0.01)]),
    ("6146986", "2026-10-18", ABT, "חבצלת השרון", False, [("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE45", 10, 15.5), ("AE45", 1, 0.01), ("AE40", 10, 15.5), ("AE40", 1, 0.01), ("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE50", 10, 15.5), ("AE50", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE65", 10, 15.5), ("AE65", 1, 0.01)]),
    ("6147385", "2026-10-18", ABT, "חבצלת השרון", False, [("64210", 20, 8.0), ("9006", 10, 18.0), ("AM38H", 10, 19.0)]),
    ("6149968", "2026-10-29", ABT, "חבצלת השרון", False, [("AE60", 10, 15.5), ("AE60", 1, 0.01)]),
    ("6151798", "2026-11-04", ABT, "חדרה", False, [("AE45", 10, 15.5), ("AE45", 1, 0.01), ("AE40", 10, 15.5), ("AE40", 1, 0.01), ("AE60", 10, 15.5), ("AE60", 1, 0.01), ("AE65", 10, 15.5), ("AE65", 1, 0.01), ("AM33H", 5, 19.0)]),
    ("6151806", "2026-11-04", ABT, "באר שבע", False, [("AE60", 10, 15.5), ("AE60", 1, 0.01), ("AE45", 10, 15.5), ("AE45", 1, 0.01), ("AE65", 10, 15.5), ("AE65", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE53", 10, 15.5), ("AE53", 1, 0.01), ("AE40", 10, 15.5), ("AE40", 1, 0.01)]),
    ("6151808", "2026-11-04", ABT, "קריית גת", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE40", 10, 15.5), ("AE40", 1, 0.01), ("AE45", 10, 15.5), ("AE45", 1, 0.01), ("AE60", 10, 15.5), ("AE60", 1, 0.01), ("AE65", 10, 15.5), ("AE65", 1, 0.01)]),
    ("6151861", "2026-11-04", ABT, "חבצלת השרון", False, [("AE60", 20, 15.5), ("AE60", 2, 0.01)]),
    ("6152803", "2026-11-09", ABT, "כרמיאל", False, [("AE40", 20, 15.5), ("AE40", 2, 0.01)]),
    ("6152927", "2026-11-09", ABT, "כרמיאל", False, [("AM28H", 10, 19.0), ("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE45", 20, 15.5), ("AE45", 2, 0.01), ("AE65", 20, 15.5), ("AE65", 2, 0.01), ("AE60", 20, 15.5), ("AE60", 2, 0.01)]),
    ("6153409", "2026-11-11", ABT, "רעננה", False, [("AE45", 10, 15.5), ("AE45", 1, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE50", 10, 15.5), ("AE50", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE65", 10, 15.5), ("AE65", 1, 0.01), ("AE60", 10, 15.5), ("AE60", 1, 0.01)]),
    ("6153809", "2026-11-12", ABT, "חדרה", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE45", 20, 15.5), ("AE45", 2, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE65", 30, 15.5), ("AE65", 3, 0.01), ("AE60", 30, 55.0), ("AE60", 3, 0.01)]),
    ("6153810", "2026-11-12", ABT, "חיפה", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE45", 20, 15.5), ("AE45", 2, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE60", 30, 15.5), ("AE60", 3, 0.01), ("AE65", 30, 15.5), ("AE65", 3, 0.01)]),
    ("6154080", "2026-11-12", ABT, "נס ציונה", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE45", 20, 15.5), ("AE45", 2, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE60", 30, 15.5), ("AE60", 3, 0.01), ("AE65", 30, 15.5), ("AE65", 3, 0.01)]),
    ("6154811", "2026-11-16", ABT, "כפר סבא", False, [("AE55", 36, 15.5)]),
    ("6154818", "2026-11-16", ABT, "כפר סבא", False, [("AM33H", 10, 19.0), ("AE45", 50, 15.5), ("AE45", 5, 0.01), ("AE55", 4, 15.5), ("AE55", 4, 0.01), ("AE60", 50, 15.5), ("AE60", 5, 0.01)]),
    ("6155153", "2026-11-17", ABT, "", False, [("AE45", 20, 15.5), ("AE45", 2, 0.01)]),
    ("6155231", "2026-11-17", ABT, "עכו", False, [("AE60", 30, 15.5), ("AE60", 3, 0.01), ("AM28H", 10, 19.0)]),
    ("6155232", "2026-11-17", ABT, "", False, [("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE34", 10, 15.5), ("AE34", 1, 0.01)]),
    ("6155306", "2026-11-18", ABT, "עכו", False, [("AE40", 40, 15.5), ("AE40", 4, 0.01)]),
    ("6155307", "2026-11-18", ABT, "כפר סבא", False, [("AE40", 50, 15.5), ("AE40", 5, 0.01)]),
    ("6155406", "2026-11-18", ABT, "נס ציונה", False, [("AE40", 20, 15.5), ("AE40", 2, 0.01)]),
    ("6155408", "2026-11-18", ABT, "מזכרת בתיה", False, [("AE40", 10, 15.5), ("AE40", 1, 0.01)]),
    ("6155409", "2026-11-18", ABT, "מזכרת בתיה", False, [("AE45", 10, 15.5), ("AE45", 1, 0.01)]),
    ("6155412", "2026-11-18", ABT, "חדרה", False, [("AE40", 20, 15.5), ("AE40", 2, 0.01)]),
    ("6155414", "2026-11-18", ABT, "", False, [("AE40", 20, 15.5), ("AE40", 2, 0.01)]),
    ("6155417", "2026-11-18", ABT, "חיפה", False, [("AE40", 20, 15.5), ("AE40", 2, 0.01)]),
    ("6155496", "2026-11-18", ABT, "מזכרת בתיה", False, [("AE60", 10, 15.5), ("AE60", 1, 0.01)]),
    ("6155551", "2026-11-18", ABT, "מזכרת בתיה", False, [("AE34", 10, 15.5), ("AE34", 1, 0.01), ("AE38", 10, 15.5), ("AE38", 1, 0.01), ("AE48", 10, 15.5), ("AE48", 1, 0.01), ("AE50", 10, 15.5), ("AE50", 1, 0.01), ("AE53", 10, 15.5), ("AE53", 1, 0.01), ("AE55", 10, 15.5), ("AE55", 1, 0.01), ("AE70", 10, 15.5), ("AE70", 1, 0.01)]),
    ("6155993", "2026-11-22", ABT, "", True, [("AE40", 50, 15.5), ("AE40", 5, 0.01)]),
    ("6158097", "2026-11-30", ABT, "מזכרת בתיה", False, [("AE65", 10, 15.5), ("AE65", 1, 0.01)]),
    ("6158136", "2026-11-30", ABT, "כפר סבא", False, [("AE65", 50, 15.5), ("AE65", 5, 0.01)]),
    ("6158156", "2026-11-30", ABT, "עכו", False, [("AE65", 30, 15.5), ("AE65", 3, 0.01)]),
    ("6158263", "2026-11-30", ABT, "", False, [("AE65", 30, 15.5), ("AE65", 3, 0.01)]),
]


def import_ledico_scans() -> dict:
    """Adds every transcribed לדיקו invoice that isn't in מלאי yet (same
    supplier + invoice number). Idempotent."""
    existing = _existing_numbers(LEDICO_SUPPLIER)
    try:
        learned = item_mapping_store.get_mappings_for_supplier(LEDICO_SUPPLIER)
    except Exception:  # noqa: BLE001
        learned = {}
    added, skipped = [], []
    for number, date, company, branch, credit, rows in LEDICO_SCANS_2026:
        key = f"manual:{LEDICO_SUPPLIER}:{number}"
        if number in existing or invoice_store.message_already_processed(key):
            skipped.append(number)
            continue
        items = [{
            "sku": code, "barcode": None, "description": _ledico_description(code),
            "quantity": float(qty), "unit_price": price, "total": round(qty * price, 2),
            "confident": True,
        } for code, qty, price in rows]
        try:
            items = item_matcher.match_invoice_items(items, learned)
        except Exception:  # noqa: BLE001
            pass
        kind = "חשבונית זיכוי" if credit else "חשבונית מס"
        invoice_store.create_record({
            "gmail_message_id": key,
            "supplier_domain": LEDICO_SUPPLIER,
            "sender_email": "לדיקו (סריקה)",
            "subject": f"{kind} {number} - לדיקו בע\"מ (מסריקת חשבוניות)",
            "received_at": datetime.datetime.fromisoformat(date + "T12:00:00+02:00"),
            "pdf_filename": None,
            "raw_text": "הוזן ידנית מסריקה (העתק נאמן למקור) -- אין טקסט מקורי.",
            "branch": branch or None,
            "invoice_number": number,
            "company": company if company in companies.COMPANY_NAMES else None,
            "line_items": items,
            "status": "needs_review",
        })
        added.append(number)
    return {"added": added, "skipped": skipped}
