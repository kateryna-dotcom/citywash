
"""
Standalone web page (no WhatsApp/Meta/Telegram needed) that looks like a
WhatsApp chat and generates HR documents for א.ב.ת. שירותי שטיפה:
  - חוזה עבודה חדש (employment contract)
  - מכתב פיטורים (termination letter)
  - הזמנה לשימוע (hearing invitation)
  - אישור העסקה (employment confirmation)
  - הצהרת בטיחות (safety acknowledgment)

Run locally:
    pip install -r requirements.txt
    uvicorn web_app:app --reload --port 8000
    open http://localhost:8000

Deploy anywhere that runs Docker (Render, Railway, Fly.io, a VPS, ...).
Requires LibreOffice on the host for the docx -> pdf conversion (see Dockerfile).
"""
import io
import os
import re
import threading
import time
import zipfile
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import FastAPI, Request, UploadFile, File
from typing import List
from fastapi.responses import HTMLResponse, Response, RedirectResponse, JSONResponse
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from contract_filler import (
    fill_contract,
    fill_worker_contract,
    fill_document,
    fill_incident_notice,
    fill_hearing_invitation,
    docx_to_pdf,
    merge_pdfs,
)
from esign import send_for_sms_signature
import pension_store
import pension_companies
import branches
import companies
import invoice_store
import salary_store
import sargel_parser
import office_store
import status_report
import office_notify
import attendance_report
import attendance_parser
import invoice_ingest
import suppliers
import item_matcher
import item_mapping_store
import catalog_store
import cashontab_bot

# doc_type keys that support the "send for SMS signature" option -- each of
# these templates has an invisible marker (§) placed at the signature spot.
SMS_SIGNABLE_DOC_TYPES = {"contract_manager", "contract_worker", "hearing", "confirmation"}

app = FastAPI()
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SESSION_SECRET", "dev-only-change-me"),
    max_age=60 * 60 * 24 * 14,  # 2 weeks
)
# Pages and JSON go out compressed -- ניהול משרד alone is ~95KB of HTML
# (Kateryna 2026-12-07, the app was slow).
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def _no_cache_html(request: Request, call_next):
    """Pages must never be served from the browser's cache -- live
    2026-10-29, a fix to the בירוקרטיה bulk upload was deployed but the
    browser kept running the old page, so the same error kept showing."""
    response = await call_next(request)
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    return response

BASE_DIR = os.path.dirname(__file__)
HTML_PATH = os.path.join(BASE_DIR, "chat_ui.html")
DASHBOARD_HTML_PATH = os.path.join(BASE_DIR, "dashboard.html")
LOGIN_HTML_PATH = os.path.join(BASE_DIR, "login.html")
PENSION_HTML_PATH = os.path.join(BASE_DIR, "pension.html")
INVENTORY_HTML_PATH = os.path.join(BASE_DIR, "inventory.html")
MAPPINGS_HTML_PATH = os.path.join(BASE_DIR, "mappings.html")
ACCOUNTANT_HTML_PATH = os.path.join(BASE_DIR, "accountant.html")
REPORTS_HTML_PATH = os.path.join(BASE_DIR, "reports.html")
REPORTS_HOME_HTML_PATH = os.path.join(BASE_DIR, "reports_home.html")
SALARY_HTML_PATH = os.path.join(BASE_DIR, "salary.html")
OFFICE_HTML_PATH = os.path.join(BASE_DIR, "office.html")
ATTENDANCE_REPORT_HTML_PATH = os.path.join(BASE_DIR, "attendance_report.html")
STATUS_HTML_PATH = os.path.join(BASE_DIR, "status.html")

# How often the background thread checks Gmail for new supplier invoices.
INVOICE_POLL_INTERVAL_SECONDS = 15 * 60

# Temporary diagnostic state (2026-09-28): Kateryna has reported for days
# that invoice-one.com/morning.co invoices never show up in מлАи, but
# getting a precise read of what the scan actually did back out of her
# (Render log screenshots, status-bar text) hasn't converged after many
# attempts. Records the last scan's raw result (both the background poll's
# and any manual "בדיקה עכשיו") so it can be inspected directly via
# GET /api/inventory/debug/last-scan instead of relaying it through her --
# remove this once the underlying issue is actually found and fixed.
_last_invoice_scan = {"at": None, "trigger": None, "result": None}


def _record_scan_result(trigger: str, result: dict):
    _last_invoice_scan["at"] = datetime.now(timezone.utc).isoformat()
    _last_invoice_scan["trigger"] = trigger
    _last_invoice_scan["result"] = result


def _invoice_poll_loop():
    while True:
        try:
            result = invoice_ingest.process_new_invoices()
            _record_scan_result("poll", result)
            if result.get("created"):
                print(f"[invoice-poll] created={result['created']} skipped={result['skipped']}")
            if result.get("errors"):
                print(f"[invoice-poll] errors={result['errors']}")
        except Exception as e:  # noqa: BLE001
            _record_scan_result("poll", {"exception": str(e)})
            print(f"[invoice-poll] skipped this cycle: {e}")
        time.sleep(INVOICE_POLL_INTERVAL_SECONDS)


def _backfill_reparse_barco_scents():
    """Re-runs the ברקו סנטס (morning.co) line-item parser over every
    invoice of theirs still awaiting review -- Kateryna 2026-09-29: every
    one of their invoices had come through with fewer items than the PDF
    (hyphen-glued SKUs / rows with no name before the SKU, fixed in the
    parser in #82). Only replaces an invoice's items when the fixed parser
    finds MORE of them than are stored, so it's idempotent across restarts
    and never touches an invoice that was already complete (or one already
    entered into Cash On Tab -- status 'ok' is skipped).

    Also covers zbeda.com (גלאור בע"מ, 2026-10-26): invoices picked up
    before its parser existed came in with no items at all."""
    fixed = 0
    for r in invoice_store.list_records(limit=1000):
        domain = r.get("supplier_domain")
        if domain not in ("morning.co", "zbeda.com") or r.get("status") != "needs_review":
            continue
        pdf_bytes = invoice_store.get_pdf_data(r["id"])
        new_items = invoice_ingest.parse_line_items(
            domain, r.get("raw_text") or "", pdf_bytes=pdf_bytes
        ) or []
        if len(new_items) > len(r.get("line_items") or []):
            invoice_store.update_line_items(r["id"], new_items)
            fixed += 1
    print(f"[startup] ברקו סנטס / גלאור re-parse backfill: {fixed} invoice(s) updated")


@app.on_event("startup")
def _startup():
    # Creates the pension_records table if it doesn't exist yet. If the DB
    # isn't configured yet (e.g. first deploy before Postgres is connected),
    # don't crash the whole app -- the /api/pension/* routes will just fail
    # until DATABASE_URL / PENSION_ENCRYPTION_KEY are set.
    try:
        pension_store.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] pension_store.init_db() skipped: {e}")

    try:
        office_store.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] office_store.init_db() skipped: {e}")
    try:
        office_store.seed_staff()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] office_store.seed_staff() skipped: {e}")
    try:
        office_store.init_panels()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] office_store.init_panels() skipped: {e}")
    try:
        office_store.init_branch_files()
        office_store.init_boss_logins()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] office_store.init_branch_files() skipped: {e}")
    try:
        office_store.init_boss_diary()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] office_store.init_boss_diary() skipped: {e}")
    try:
        status_report.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] status_report.init_db() skipped: {e}")
    try:
        n = office_store.import_alice_tasks()
        if n:
            print(f"[startup] imported {n} task(s) for אליס from her old app")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] import_alice_tasks() skipped: {e}")
    try:
        office_notify.init_db()
        office_notify.start_scheduler()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] office_notify skipped: {e}")

    try:
        salary_store.init_db()
        # Kateryna's October sheet as the starting template (only if empty).
        import salary_seed
        if salary_store.seed_sheet("rami", "2026-10", salary_seed.RAMI_OCTOBER_2026):
            print("[startup] seeded רמי מרדכיב October 2026 salary sheet")
        salary_store.move_loan_notes("rami")
        # One-time (Kateryna 2026-12-13): December's רמי sheet emptied, she
        # is building it again in a different order.
        if salary_store.clear_sheet_once("rami", "2026-12", "2026-12-13T11:40:00+00:00",
                                         ("פתח תקווה", "גבעת שמואל", "מפגש פתח תקווה")):
            print("[startup] cleared רמי מרדכיב December 2026 salary sheet")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] salary_store.init_db() skipped: {e}")

    try:
        # One-time (Kateryna 2026-12-28): the א.ב.ת. reports of 01-11/2026.
        import salary_import
        salary_import.start()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] salary_import skipped: {e}")

    try:
        invoice_store.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] invoice_store.init_db() skipped: {e}")

    try:
        # Creates item_mappings and seeds the product-match confirmations
        # Kateryna has already given (see item_mapping_store._SEED_MAPPINGS)
        # -- idempotent, only inserts rows that don't exist yet.
        item_mapping_store.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] item_mapping_store.init_db() skipped: {e}")

    try:
        catalog_store.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] catalog_store.init_db() skipped: {e}")

    try:
        _backfill_reparse_barco_scents()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] ברקו סנטס re-parse backfill skipped: {e}")

    try:
        # Link-delivered invoices recorded without a PDF (e.g. after morning
        # changed its download links) get fetched again.
        print(f"[startup] no-PDF link invoices refetched: {invoice_ingest.retry_linked_no_pdf()}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] no-PDF refetch skipped: {e}")

    try:
        # Emailed invoices recorded without a PDF because the attachment
        # wasn't recognised get it read again (see retry_attached_no_pdf).
        print(f"[startup] no-PDF attachment invoices refetched: {invoice_ingest.retry_attached_no_pdf()}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] no-PDF attachment refetch skipped: {e}")

    try:
        # The same invoice received twice (e.g. a forwarded copy) -- one card.
        print(f"[startup] duplicate invoices removed: {invoice_ingest.remove_duplicate_invoices()}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] duplicate removal skipped: {e}")

    try:
        # One invoice wrongly split into several cards is joined back.
        print(f"[startup] wrongly split invoices merged: {invoice_ingest.merge_wrong_splits()}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] wrong-split merge skipped: {e}")

    try:
        # A PDF holding several invoices becomes one card per invoice --
        # see invoice_ingest.split_pdf_by_invoice. Idempotent.
        split = invoice_ingest.split_existing_records()
        print(f"[startup] multi-invoice PDF split: {split} invoice(s) added")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] multi-invoice PDF split skipped: {e}")

    try:
        # Hand-transcribed invoices from text-less scans (manual_invoices.py)
        # -- only the ones not already in מלאי are added. Idempotent.
        import manual_invoices
        result = manual_invoices.import_manual_invoices()
        print(f"[startup] manual invoices: added {result['added']}, already there {result['skipped']}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] manual invoices import skipped: {e}")

    try:
        # One-time פוגל batch (data/fogel_invoices_2026-08_to_11.pdf) --
        # only invoices not already in מלאי are added. Idempotent.
        import manual_invoices
        result = manual_invoices.import_fogel_pdf()
        print(f"[startup] פוגל PDF import: added {result['added']}, already there {result['skipped']}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] פוגל PDF import skipped: {e}")

    try:
        # Hand-transcribed לדיקו scans (manual_invoices.LEDICO_SCANS_2026)
        # -- only invoices not already in מלאי are added. Idempotent.
        import manual_invoices
        result = manual_invoices.import_ledico_scans()
        print(f"[startup] לדיקו scans: added {result['added']}, already there {result['skipped']}")
    except Exception as e:  # noqa: BLE001
        print(f"[startup] לדיקו scans import skipped: {e}")

    # Background polling for new supplier invoices -- runs regardless of
    # whether anyone has the dashboard open. If GMAIL_* env vars aren't set
    # yet, each cycle just logs and retries later instead of crashing.
    threading.Thread(target=_invoice_poll_loop, daemon=True).start()


def _is_authenticated(request: Request) -> bool:
    return bool(request.session.get("authenticated"))


# ---- which sections each girl may see (Kateryna 2026-12-04) ----------------
# Set on the home page by the main login or ליה (🔐 הרשאות). A hidden section
# disappears from her menu, and its page and its own API answer 403.
SECTIONS = {
    "status": {"title": "תמונת מצב", "paths": ("/status", "/api/status")},
    "documents": {"title": "בירוקרטיה", "paths": ("/documents", "/api/generate", "/api/bulk-generate", "/api/send-for-signature")},
    "salary": {"title": "שכר", "paths": ("/salary", "/api/salary")},
    "pension": {"title": "פנסיה", "paths": ("/pension", "/api/pension")},
    "inventory": {"title": "מלאי", "paths": ("/inventory", "/mappings", "/api/mappings")},
    "accountant": {"title": "מנהלת חשבונות", "paths": ("/accountant", "/api/credits")},
    "reports": {"title": "דוחות", "paths": ("/reports", "/api/reports")},
    "office": {"title": "ניהול משרד", "paths": ("/office",)},
}
# /api/inventory feeds מלאי, מנהלת חשבונות and דוחות alike: open while any of them is.
_SHARED_PATHS = {"/api/inventory": ("inventory", "accountant", "reports")}


def _path_under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _hidden_sections(request: Request) -> list:
    """Sections hidden from the girl logged in here; the main login sees all."""
    staff_id = request.session.get("staff_id")
    login_name = request.session.get("login_name")  # Uri's own login (Kateryna 2026-12-07)
    if not staff_id and not login_name:
        return []
    try:
        if not staff_id:
            return office_store.get_boss_hidden(login_name)
        return office_store.get_hidden_sections(int(staff_id))
    except Exception as e:  # noqa: BLE001
        print(f"[access] could not read hidden sections: {e}")
        return []


def _section_blocked(request: Request) -> bool:
    if not request.session.get("staff_id") and not request.session.get("login_name"):
        return False
    path = request.url.path
    for prefix, sections in _SHARED_PATHS.items():
        if _path_under(path, prefix):
            hidden = _hidden_sections(request)
            return all(s in hidden for s in sections)
    for key, sec in SECTIONS.items():
        if any(_path_under(path, p) for p in sec["paths"]):
            return key in _hidden_sections(request)
    return False


_BLOCKED_PAGE = ('<!DOCTYPE html><html lang="he" dir="rtl"><meta charset="UTF-8">'
                 '<body style="font-family:Tahoma,Arial,sans-serif;display:flex;align-items:center;'
                 'justify-content:center;height:90vh;color:#0b4f8a"><h2>🔒 אין לך הרשאה לדף הזה</h2></body></html>')


def _require_page_auth(request: Request):
    """Returns a redirect Response if not logged in, otherwise None."""
    if not _is_authenticated(request):
        return RedirectResponse("/login", status_code=303)
    if _section_blocked(request):
        return HTMLResponse(_BLOCKED_PAGE, status_code=403)
    return None


def _require_api_auth(request: Request):
    """Returns a 401 Response if not logged in, otherwise None."""
    if not _is_authenticated(request):
        return Response("Unauthorized - please log in again", status_code=401)
    if _section_blocked(request):
        return Response("אין לך הרשאה לחלק הזה", status_code=403)
    return None


def _can_set_access(request: Request) -> bool:
    """The main login and ליה."""
    staff_id = request.session.get("staff_id")
    if not staff_id:
        return True
    try:
        return office_store.staff_slot(int(staff_id)) in office_store.ACCESS_ADMIN_SLOTS
    except Exception:  # noqa: BLE001
        return False



def _girl_flag(request: Request, flag: str) -> bool:
    """A per-girl switch from ליה's panel for the girl logged in here; the
    main login always may."""
    staff_id = _session_staff_id(request)
    if staff_id is None:
        return True
    try:
        return office_store.girl_flag(flag, staff_id, office_store.staff_slot(staff_id))
    except Exception as e:  # noqa: BLE001
        print(f"[access] flag {flag}: {e}")
        return flag != "see_util"


def _can_see_util(request: Request) -> bool:
    return _girl_flag(request, "see_util")


_PHONE_RE = re.compile(r"iPhone|iPod|Android.*Mobile|Windows Phone|Mobile.*Firefox", re.I)


def _is_phone(request: Request) -> bool:
    """A phone (not an iPad / tablet / computer), by its user agent."""
    return bool(_PHONE_RE.search(request.headers.get("user-agent", "")))


def _is_main_login(request: Request) -> bool:
    return _session_staff_id(request) is None

def _can_see_tasks_of(request: Request, owner_id, privacy: dict) -> bool:
    """👁️ Her tasks are seen by everyone while public; when private only by
    her, the main login, ליה and the girls ticked for her in 🔐 הרשאות."""
    if owner_id is None:
        return True
    setting = privacy.get(owner_id, {})
    if setting.get("public", True):
        return True
    viewer = _session_staff_id(request)
    if viewer == owner_id or viewer in setting.get("viewers", []):
        return True
    return _can_set_access(request)


def _can_see_task(request: Request, owner_id, created_by, privacy: dict) -> bool:
    # a task she gave someone stays visible to her
    viewer = _session_staff_id(request)
    return (viewer is not None and created_by == viewer) or _can_see_tasks_of(request, owner_id, privacy)


def _task_guard(request: Request, task_id: int):
    try:
        people = office_store.task_people(task_id)
        if people and not _can_see_task(request, people[0], people[1], office_store.task_privacy()):
            return Response("המשימות שלה פרטיות", status_code=403)
    except Exception as e:  # noqa: BLE001
        print(f"[tasks] privacy check failed: {e}")
    return None

# doc_type key -> template file. Must match the keys used in chat_ui.html's DOC_TYPES.
DOCUMENT_REGISTRY = {
    "contract_manager": {"template": "employment_contract_template_ABT.docx", "kind": "contract"},
    "contract_worker": {"template": "employment_contract_template_worker.docx", "kind": "worker_contract"},
    "termination": {"template": "template_piturim.docx", "kind": "generic"},
    "hearing": {"template": "template_shimua.docx", "kind": "hearing_invitation"},
    "confirmation": {"template": "template_ishur_haaskaa.docx", "kind": "generic"},
    "safety": {"template": "template_betichut.docx", "kind": "generic"},
    "incident_notice": {"template": "template_incident_notice.docx", "kind": "incident_notice"},
}

# When the key document is generated, also generate and append these documents.
# EMPLOYEE_NAME / EMPLOYEE_ID are shared automatically; SIGN_DATE for the safety
# declaration defaults to the contract's START_DATE (signed on the first day).
BUNDLES = {
    "contract_manager": ["safety"],
    "contract_worker": ["safety"],
}


def _build_pdf_for(doc_type: str, fields: dict) -> bytes:
    entry = DOCUMENT_REGISTRY[doc_type]
    if entry["kind"] == "contract":
        pay_type = fields.pop("PAY_TYPE", None)
        amount = fields.pop("AMOUNT", None)
        if pay_type not in ("hourly", "monthly"):
            raise ValueError("PAY_TYPE must be 'hourly' or 'monthly'")
        if pay_type == "hourly":
            fields["HOURLY_WAGE"] = amount
        else:
            fields["MONTHLY_SALARY"] = amount
        docx_bytes = fill_contract(entry["template"], fields, pay_type)
    elif entry["kind"] == "worker_contract":
        pay_type = fields.pop("PAY_TYPE", None)
        amount = fields.pop("AMOUNT", None)
        schedule_type = fields.pop("SCHEDULE_TYPE", None)
        if pay_type not in ("hourly", "monthly"):
            raise ValueError("PAY_TYPE must be 'hourly' or 'monthly'")
        if schedule_type not in ("fixed", "shift"):
            raise ValueError("SCHEDULE_TYPE must be 'fixed' or 'shift'")
        if pay_type == "hourly":
            fields["HOURLY_WAGE"] = amount
        else:
            fields["MONTHLY_SALARY"] = amount
        docx_bytes = fill_worker_contract(entry["template"], fields, pay_type, schedule_type)
    elif entry["kind"] == "incident_notice":
        docx_bytes = fill_incident_notice(entry["template"], fields)
    elif entry["kind"] == "hearing_invitation":
        docx_bytes = fill_hearing_invitation(entry["template"], fields)
    else:
        docx_bytes = fill_document(entry["template"], fields)
    return docx_to_pdf(docx_bytes)


def _fields_for_bundle_doc(bundle_doc_type: str, main_fields: dict) -> dict:
    """Derive the field set for an auto-attached document from the main document's answers."""
    if bundle_doc_type == "safety":
        return {
            "EMPLOYEE_NAME": main_fields.get("EMPLOYEE_NAME", ""),
            "EMPLOYEE_ID": main_fields.get("EMPLOYEE_ID", ""),
            "SIGN_DATE": main_fields.get("START_DATE", ""),
        }
    return {}


def _build_final_pdf(doc_type: str, fields: dict) -> bytes:
    """Builds the main document PDF and merges in any bundled documents (e.g. safety declaration)."""
    # main_fields is consumed (mutated) by _build_pdf_for for "contract" kind,
    # so derive bundle fields from a copy first.
    bundle_source_fields = dict(fields)
    pdf_bytes = _build_pdf_for(doc_type, fields)

    for bundle_doc_type in BUNDLES.get(doc_type, []):
        bundle_fields = _fields_for_bundle_doc(bundle_doc_type, bundle_source_fields)
        bundle_pdf = _build_pdf_for(bundle_doc_type, bundle_fields)
        pdf_bytes = merge_pdfs([pdf_bytes, bundle_pdf])
    return pdf_bytes


# ---- the installable app (PWA): /apk opens the install page ----------------

INSTALL_HTML_PATH = os.path.join(BASE_DIR, "install.html")
STATIC_DIR = os.path.join(BASE_DIR, "static")
_MANIFEST = {
    "name": "Express City Wash",
    "short_name": "City Wash",
    "description": "פאנל הניהול של Express City Wash",
    "lang": "he", "dir": "rtl",
    "start_url": "/", "scope": "/", "id": "/",
    "display": "standalone",
    "background_color": "#0b4f8a", "theme_color": "#0b4f8a",
    "icons": [
        {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
    ],
}
# Network-only: the app always shows live data; the worker only makes the
# site installable.
_SERVICE_WORKER = """
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
self.addEventListener("push", e => {
  let m = {};
  try { m = e.data ? e.data.json() : {}; } catch (_) { m = { title: e.data && e.data.text() }; }
  e.waitUntil(self.registration.showNotification(m.title || "City Wash", {
    body: m.body || "", tag: m.tag, icon: "/static/icon-192.png", badge: "/static/icon-192.png",
    dir: "rtl", lang: "he", data: { url: m.url || "/" },
  }));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/";
  e.waitUntil(clients.matchAll({ type: "window", includeUncontrolled: true }).then(list => {
    for (const c of list) { if ("focus" in c) { c.navigate(url).catch(() => {}); return c.focus(); } }
    return clients.openWindow(url);
  }));
});
"""


# 🔄 Open pages update themselves after a deploy (Kateryna 2026-12-07: "the
# girls should get my fixes without refreshing"). Every page loads
# /autoupdate.js; it asks /api/version once a minute (and when the app comes
# back to the screen) and reloads when the version changed -- but never while
# someone is typing or has a window (modal) open: then it waits, showing a
# small "גרסה חדשה" bar she can tap.
_APP_VERSION = os.environ.get("RENDER_GIT_COMMIT") or str(int(time.time()))


@app.get("/api/version")
def app_version():
    return JSONResponse({"version": _APP_VERSION}, headers={"Cache-Control": "no-store"})


_AUTOUPDATE_JS = r"""
(function () {
  // Inside the dashboard's frames the top page does the checking.
  // Every key / tap anywhere (frames too) is reported to the top page.
  function listen(touch) {
    ["keydown", "pointerdown", "input", "wheel", "touchstart"].forEach(function (ev) {
      window.addEventListener(ev, function () { touch(ev === "input" || ev === "keydown"); }, true);
    });
  }
  try { if (window.top !== window && window.top.__cwAutoUpdate) { listen(window.top.__cwTouch); return; } } catch (e) {}
  window.__cwAutoUpdate = true;
  var first = null, pending = false, lastInput = Date.now(), lastTyped = 0, bar = null;
  window.__cwTouch = function (typed) { lastInput = Date.now(); if (typed) lastTyped = lastInput; };
  listen(window.__cwTouch);
  // an open window (modal) on any page: never reload under it
  var MODALS = ".modal-bg:not([hidden]), .modal:not([hidden]), .overlay:not([hidden]), dialog[open], [role=dialog]:not([hidden])";
  function busyIn(doc) {
    if (!doc) return false;
    try {
      var ms = doc.querySelectorAll(MODALS);
      for (var i = 0; i < ms.length; i++) if (ms[i].getClientRects().length) return true;
      var a = doc.activeElement;
      if (!a) return false;
      if (a.tagName === "IFRAME") { try { return busyIn(a.contentDocument); } catch (e) { return false; } }
      return a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName);
    } catch (e) { return false; }
  }
  function reload() { location.reload(); }
  function showBar() {
    if (bar || !document.body) return;
    bar = document.createElement("div");
    bar.textContent = "🔄 יש גרסה חדשה – לחצי לעדכון";
    bar.style.cssText = "position:fixed;left:50%;bottom:16px;transform:translateX(-50%);z-index:2147483647;" +
      "background:#0b4f8a;color:#fff;padding:10px 18px;border-radius:22px;font:600 15px Tahoma,Arial,sans-serif;" +
      "box-shadow:0 4px 14px rgba(0,0,0,.25);cursor:pointer;direction:rtl";
    bar.onclick = reload;
    document.body.appendChild(bar);
  }
  function tryReload() {
    if (!pending) return;
    // typed something in the last 5 minutes: maybe a form not saved yet -- only the bar
    var calm = !busyIn(document) && Date.now() - lastTyped > 300000;
    if (calm && (document.hidden || Date.now() - lastInput > 20000)) reload();
    else showBar();
  }
  function check() {
    fetch("/api/version", { cache: "no-store", credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (!j || !j.version) return;
        if (first === null) first = j.version;
        else if (j.version !== first) pending = true;
        tryReload();
      }).catch(function () {});
  }
  check();
  setInterval(check, 60000);
  setInterval(tryReload, 5000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) check(); });
})();
"""


@app.get("/autoupdate.js")
def autoupdate_js():
    return Response(_AUTOUPDATE_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/apk", response_class=HTMLResponse)
@app.get("/app", response_class=HTMLResponse)
@app.get("/iphone", response_class=HTMLResponse)
def install_page():
    with open(INSTALL_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/manifest.webmanifest")
def web_manifest():
    return JSONResponse(_MANIFEST, media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return Response(_SERVICE_WORKER, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


# iPhone / iPad look for the home-screen icon at the site root too.
@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    return static_file("apple-touch-icon.png")


@app.get("/static/{name}")
def static_file(name: str):
    if name not in ("icon-192.png", "icon-512.png", "apple-touch-icon.png", "logo.png", "boss.png"):
        return Response("Not found", status_code=404)
    with open(os.path.join(STATIC_DIR, name), "rb") as f:
        return Response(f.read(), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(DASHBOARD_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/documents", response_class=HTMLResponse)
def documents_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/pension", response_class=HTMLResponse)
def pension_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(PENSION_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/inventory", response_class=HTMLResponse)
def inventory_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(INVENTORY_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/mappings", response_class=HTMLResponse)
def mappings_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(MAPPINGS_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/accountant", response_class=HTMLResponse)
def accountant_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(ACCOUNTANT_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/reports", response_class=HTMLResponse)
def reports_home_page(request: Request):
    """The דוחות tab's first page: one card per report (מלאי, שכר, הכנסות)."""
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(REPORTS_HOME_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/reports/inventory", response_class=HTMLResponse)
def reports_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(REPORTS_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/reports/attendance", response_class=HTMLResponse)
def attendance_report_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(ATTENDANCE_REPORT_HTML_PATH, encoding="utf-8") as f:
        return f.read()


def _attendance_people(request: Request, month: str, staff_id=None) -> list:
    staff = office_store.list_staff()
    if staff_id:
        staff = [s for s in staff if s["id"] == staff_id]
    people = attendance_report.build(staff, office_store.attendance_for_month(month))
    if not _can_see_util(request):  # ניצול משמרת: set per girl in ליה's 🔐 panel
        for p in people:
            p["utilization"] = None
            p["shift_hours"] = None
    return people


@app.get("/api/reports/attendance")
def attendance_report_data(request: Request, month: str):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        return Response("month must be YYYY-MM", status_code=400)
    try:
        return _attendance_people(request, month)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading report: {e}", status_code=500)


@app.get("/api/reports/attendance/pdf")
def attendance_report_pdf(request: Request, month: str, staff_id: int = 0):
    """דו"ח נוכחות as a PDF -- one girl (staff_id) or everyone, a page each."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        return Response("month must be YYYY-MM", status_code=400)
    try:
        people = _attendance_people(request, month, staff_id or None)
        if not people:
            return Response("Not found", status_code=404)
        printed = _israel_now().strftime("%H:%M:%S %d/%m/%y")
        pdf = attendance_report.to_pdf(attendance_report.report_html(month, people, printed))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error building PDF: {e}", status_code=500)
    who = people[0]["name"] if staff_id else "כל העובדות"
    filename = f"דוח נוכחות {who} {month}.pdf"
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename=\"attendance-{month}.pdf\"; filename*=UTF-8''{quote(filename)}",
    })


@app.get("/status", response_class=HTMLResponse)
def status_page(request: Request):
    """📊 תמונת מצב: the live picture of the team and ליה's daily reports."""
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(STATUS_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/api/status/now")
def status_now(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return status_report.build(_israel_now().strftime("%Y-%m-%d"))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)


@app.get("/api/status/reports")
def status_reports(request: Request, date: str = ""):
    """{dates: [...]} and, for `date` (default: the latest), the report as it was
    frozen at 16:00."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if date and not _DATE_RE.match(date):
        return Response("bad date", status_code=400)
    try:
        dates = status_report.dates()
        day = date or (dates[0] if dates else "")
        return {"dates": dates, "date": day, "report": status_report.get(day) if day else None}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)


@app.get("/office", response_class=HTMLResponse)
def office_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(OFFICE_HTML_PATH, encoding="utf-8") as f:
        return f.read()


def _office_task_fields(payload: dict):
    """Validated task fields from a request body, or an error string."""
    title = (payload.get("title") or "").strip()
    if not title:
        return "חסרה כותרת למשימה"
    due = (payload.get("due_date") or "").strip()
    if due and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
        return "תאריך לא תקין"
    return {
        "title": title[:300],
        "notes": (payload.get("notes") or "").strip()[:5000],
        "due_date": due,
        "branch": (payload.get("branch") or "").strip()[:100],
        "assignee": (payload.get("assignee") or "").strip()[:100],
        "staff_id": int(payload["staff_id"]) if str(payload.get("staff_id") or "").isdigit() else None,
        "recurrence": payload.get("recurrence") if payload.get("recurrence") in office_store.RECURRENCES else "once",
    }


def _session_staff_id(request: Request):
    """The office girl logged in on this browser, or None for the main
    (manager) login."""
    value = request.session.get("staff_id")
    return int(value) if value else None


def _is_office_manager(request: Request) -> bool:
    """The manager login, ליה or קטרינה: may correct attendance hours and
    see how much of her shift each girl worked."""
    staff_id = _session_staff_id(request)
    if staff_id is None:
        return True
    try:
        return office_store.staff_slot(staff_id) in office_store.MANAGER_SLOTS
    except Exception:  # noqa: BLE001
        return False


def _office_manager_only(request: Request):
    if not _is_office_manager(request):
        return Response("רק ליה וקטרינה יכולות לתקן שעות", status_code=403)
    return None


def _israel_now() -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Jerusalem"))


@app.get("/api/office/me")
def office_me(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    staff_id = _session_staff_id(request)
    now = _israel_now()
    name = None
    if staff_id:
        try:
            name = next((s["name"] for s in office_store.list_staff() if s["id"] == staff_id), None)
        except Exception:  # noqa: BLE001
            pass
    return {"staff_id": staff_id, "name": name, "is_manager": staff_id is None, "can_manage": _is_office_manager(request),
            "hidden_sections": _hidden_sections(request), "can_set_access": _can_set_access(request),
            "is_main": staff_id is None, "can_see_util": _can_see_util(request),
            "phone_clock": _girl_flag(request, "phone_clock"),
            "today": now.strftime("%Y-%m-%d"), "now": now.strftime("%H:%M")}


@app.get("/api/access")
def access_list(request: Request):
    """🔐 הרשאות on the home page: everything for every girl (menu sections,
    task privacy, ניצול משמרת, phone clock). The main login and ליה, who is
    a manager and may arrange it like the main login (Kateryna 2026-12-06)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not _can_set_access(request):
        return Response("רק הכניסה הראשית וליה", status_code=403)
    full = True
    flags = office_store.girl_flags()
    privacy = office_store.task_privacy() if full else {}
    out = []
    for s in office_store.list_staff():
        if not s["name"]:
            continue
        g = {"id": s["id"], "name": s["name"], "role": s.get("role"), "has_photo": s.get("has_photo"),
             "version": s.get("version"),
             "see_util": flags["see_util"].get(s["id"], office_store.GIRL_FLAGS["see_util"](s["slot"])),
             "phone_clock": flags["phone_clock"].get(s["id"], office_store.GIRL_FLAGS["phone_clock"](s["slot"]))}
        if full:
            g.update(hidden=office_store.get_hidden_sections(s["id"]),
                     tasks_public=privacy.get(s["id"], {}).get("public", True),
                     task_viewers=privacy.get(s["id"], {}).get("viewers", []))
        out.append(g)
    return {"full": full, "sections": [{"key": k, "title": v["title"]} for k, v in SECTIONS.items()], "staff": out,
            "bosses": office_store.boss_logins()}


@app.post("/api/access/boss-hidden")
async def access_boss_hidden(request: Request):
    """{username, hidden}: which menu sections Uri's login doesn't see."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not _can_set_access(request):
        return Response("רק הכניסה הראשית וליה", status_code=403)
    payload = await request.json()
    if not office_store.set_boss_hidden(payload.get("username"), [h for h in payload.get("hidden") or [] if h in SECTIONS]):
        return Response("Not found", status_code=404)
    return {"status": "ok"}


@app.post("/api/access/boss-password")
async def access_boss_password(request: Request):
    """{username, password}: a new password for Uri's login (main login or ליה)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not _can_set_access(request):
        return Response("רק הכניסה הראשית וליה", status_code=403)
    payload = await request.json()
    password = payload.get("password") or ""
    if len(password) < 6:
        return Response("סיסמה של 6 תווים לפחות", status_code=400)
    if not office_store.set_boss_password(payload.get("username"), password):
        return Response("Not found", status_code=404)
    return {"status": "ok"}


@app.post("/api/access/{staff_id}")
async def access_set(staff_id: int, request: Request):
    """{see_util}, {phone_clock}, {hidden}, {tasks_public}, {task_viewers}:
    the main login or ליה."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not _can_set_access(request):
        return Response("רק הכניסה הראשית וליה", status_code=403)
    if office_store.staff_slot(staff_id) is None:
        return Response("Not found", status_code=404)
    payload = await request.json()
    if "hidden" in payload:
        office_store.set_hidden_sections(staff_id, [h for h in payload["hidden"] or [] if h in SECTIONS])
    if "tasks_public" in payload:
        office_store.set_tasks_public(staff_id, bool(payload["tasks_public"]))
    if "task_viewers" in payload:
        office_store.set_task_viewers(staff_id, [v for v in payload["task_viewers"] or [] if str(v).isdigit()])
    for flag in office_store.GIRL_FLAGS:
        if flag in payload:
            office_store.set_girl_flag(flag, staff_id, bool(payload[flag]))
    return {"status": "ok"}


# ---- daily task notifications (Web Push to the installed app) ----

@app.get("/api/push/key")
def push_key(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return {"key": office_notify.public_key()}


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    sub = await request.json()
    keys = sub.get("keys") or {}
    endpoint = sub.get("endpoint") or ""
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        return Response("Bad subscription", status_code=400)
    office_notify.save_subscription(_session_staff_id(request), _is_office_manager(request),
                                    endpoint, keys["p256dh"], keys["auth"])
    return {"status": "ok"}


@app.post("/api/push/unsubscribe")
async def push_unsubscribe(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    endpoint = (await request.json()).get("endpoint") or ""
    office_notify.delete_subscription(endpoint)
    return {"status": "ok"}


@app.post("/api/push/test")
async def push_test(request: Request):
    """Sends this device a sample notification right now."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    endpoint = (await request.json()).get("endpoint") or ""
    sub = next((s for s in office_notify.list_subscriptions() if s["endpoint"] == endpoint), None)
    if not sub:
        return Response("Not subscribed", status_code=404)
    status = office_notify.send(sub, {"title": "🔔 ההתראות פועלות!",
                                      "body": "כל בוקר ב-08:00: מה צריך לטפל היום. ב-16:00: מה טופל ומה לא.",
                                      "url": office_notify.OPEN_URL, "tag": "test"})
    return {"status": status}


@app.post("/api/office/clock")
async def office_clock(request: Request):
    """שעון נוכחות: clock in / out for the girl logged in on this browser,
    at the server's Israel time."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    staff_id = _session_staff_id(request)
    if not staff_id:
        return Response("כדי להחתים שעון צריך להתחבר עם החשבון האישי", status_code=400)
    if _is_phone(request) and not _girl_flag(request, "phone_clock"):
        return Response("אין לך הרשאה להחתים שעון מהטלפון – יש להחתים מהמחשב במשרד", status_code=403)
    action = (await request.json()).get("action")
    if action not in ("in", "out"):
        return Response("bad action", status_code=400)
    now = _israel_now()
    try:
        error = office_store.clock(staff_id, action, now.strftime("%Y-%m-%d"), now.strftime("%H:%M"))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    if error:
        return Response(error, status_code=400)
    return {"status": "ok", "time": now.strftime("%H:%M")}


# ---- personal panels on a girl's page (e.g. קטרינה's "תוכניות חורף") ----
# Everyone may look; she herself or a manager may change them.

def _panel_guard(request: Request, owner):
    if owner is None:
        return Response("Not found", status_code=404)
    if owner != _session_staff_id(request) and not _is_office_manager(request):
        return Response("רק היא עצמה או מנהלת יכולות לשנות", status_code=403)
    return None


@app.get("/api/office/staff/{staff_id}/panels")
def office_panels(staff_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return office_store.list_panels(staff_id)


@app.post("/api/office/staff/{staff_id}/panels")
async def office_panel_add(staff_id: int, request: Request):
    unauthorized = _require_api_auth(request) or _panel_guard(request, staff_id)
    if unauthorized:
        return unauthorized
    title = ((await request.json()).get("title") or "").strip()[:80]
    if not title:
        return Response("חסר שם", status_code=400)
    return {"id": office_store.add_panel(staff_id, title)}


@app.post("/api/office/panels/{panel_id}")
async def office_panel_edit(panel_id: int, request: Request):
    """{title} renames, {delete: true} removes the panel, {add: text} adds an item."""
    unauthorized = _require_api_auth(request) or _panel_guard(request, office_store.panel_owner(panel_id))
    if unauthorized:
        return unauthorized
    payload = await request.json()
    if payload.get("delete"):
        office_store.delete_panel(panel_id)
    elif (payload.get("add") or "").strip():
        office_store.add_panel_item(panel_id, payload["add"].strip()[:500])
    elif (payload.get("title") or "").strip():
        office_store.rename_panel(panel_id, payload["title"].strip()[:80])
    return {"status": "ok"}


# 📅 Uri's diary: ליה, קטרינה and the main login (Kateryna 2026-12-07).
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _boss_diary_guard(request: Request):
    if not _is_office_manager(request):
        return Response("היומן של אורי – רק ליה וקטרינה", status_code=403)
    return None


def _boss_event_fields(payload: dict):
    d = (payload.get("date") or "").strip()
    t = (payload.get("time") or "").strip()
    title = (payload.get("title") or "").strip()[:200]
    if not _DATE_RE.match(d):
        return "תאריך לא תקין"
    if t and not _TIME_RE.match(t):
        return "שעה לא תקינה"
    if not title:
        return "חסר מה"
    return d, t, title, (payload.get("note") or "").strip()[:2000]


@app.get("/api/office/boss-events")
def office_boss_events(request: Request, date_from: str, date_to: str):
    unauthorized = _require_api_auth(request) or _boss_diary_guard(request)
    if unauthorized:
        return unauthorized
    if not (_DATE_RE.match(date_from) and _DATE_RE.match(date_to)):
        return Response("bad dates", status_code=400)
    return office_store.list_boss_events(date_from, date_to)


@app.post("/api/office/boss-events")
async def office_boss_event_add(request: Request):
    unauthorized = _require_api_auth(request) or _boss_diary_guard(request)
    if unauthorized:
        return unauthorized
    f = _boss_event_fields(await request.json())
    if isinstance(f, str):
        return Response(f, status_code=400)
    return {"id": office_store.add_boss_event(*f, _session_staff_id(request))}


@app.post("/api/office/boss-events/{event_id}")
async def office_boss_event_edit(event_id: int, request: Request):
    """{delete: true}, or the same fields as adding."""
    unauthorized = _require_api_auth(request) or _boss_diary_guard(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    if payload.get("delete"):
        office_store.delete_boss_event(event_id)
        return {"status": "deleted"}
    f = _boss_event_fields(payload)
    if isinstance(f, str):
        return Response(f, status_code=400)
    office_store.update_boss_event(event_id, *f)
    return {"status": "updated"}


# 🏪 station files (Kateryna 2026-12-07): the lease (+ its dates) is for
# ליה, קטרינה and the main login (אורי); תוכניות / דוחות for everyone.
_BRANCH_MAX_BYTES = 25 * 1024 * 1024


def _branch_kind_guard(request: Request, kind: str):
    if kind not in office_store.BRANCH_DOC_KINDS:
        return Response("bad kind", status_code=400)
    if kind == "lease" and not _is_office_manager(request):
        return Response("הסכם השכירות – רק אורי, ליה וקטרינה", status_code=403)
    return None


def _branch_name(name: str):
    name = (name or "").strip()
    return name[:100] if name else None


@app.get("/api/office/branch-files")
def office_branch_files(request: Request, branch: str):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    b = _branch_name(branch)
    if not b:
        return Response("bad branch", status_code=400)
    mgr = _is_office_manager(request)
    docs = [d for d in office_store.branch_docs(b) if mgr or d["kind"] != "lease"]
    return {"can_lease": mgr, "lease": office_store.branch_lease(b) if mgr else None, "docs": docs,
            "can_plan": mgr, "plan": office_store.branch_plan(b)}


@app.get("/api/office/lease-ends")
def office_lease_ends(request: Request):
    """{branch: end} -- the board marks a lease that is ending (managers only)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return office_store.all_lease_ends() if _is_office_manager(request) else {}


@app.post("/api/office/branch-files")
async def office_branch_file_upload(request: Request, branch: str, kind: str, file: UploadFile = File(...)):
    unauthorized = _require_api_auth(request) or _branch_kind_guard(request, kind)
    if unauthorized:
        return unauthorized
    b = _branch_name(branch)
    if not b:
        return Response("bad branch", status_code=400)
    data = await file.read()
    if not data:
        return Response("הקובץ ריק", status_code=400)
    if len(data) > _BRANCH_MAX_BYTES:
        return Response("הקובץ גדול מדי (עד 25MB)", status_code=400)
    name = os.path.basename(file.filename or "file")[:200]
    doc_id = office_store.add_branch_doc(b, kind, name, file.content_type or "application/octet-stream",
                                         data, _session_staff_id(request))
    return {"id": doc_id}


@app.get("/api/office/branch-files/{doc_id}")
def office_branch_file_get(doc_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    doc = office_store.get_branch_doc(doc_id)
    if not doc:
        return Response("Not found", status_code=404)
    blocked = _branch_kind_guard(request, doc["kind"])
    if blocked:
        return blocked
    return Response(doc["data"], media_type=doc["mime"],
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(doc['filename'])}"})


@app.post("/api/office/branch-files/{doc_id}/delete")
def office_branch_file_delete(doc_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    kind = office_store.branch_doc_kind(doc_id)
    if not kind:
        return {"status": "gone"}
    blocked = _branch_kind_guard(request, kind)
    if blocked:
        return blocked
    office_store.delete_branch_doc(doc_id)
    return {"status": "deleted"}


_REGIONS = ("center", "south", "north")


def _station_admin_only(request: Request):
    if not _is_office_manager(request):
        return Response("רק אורי, ליה וקטרינה", status_code=403)
    return None


@app.get("/api/office/custom-branches")
def office_custom_branches(request: Request):
    """Stations added from the board (Kateryna 2026-12-07)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return {"can_add": _is_office_manager(request), "branches": office_store.custom_branches()}


@app.post("/api/office/custom-branches")
async def office_custom_branch_add(request: Request):
    """{name, net, region, company, addr, mgr, phone} -- managers only."""
    unauthorized = _require_api_auth(request) or _station_admin_only(request)
    if unauthorized:
        return unauthorized
    p = await request.json()
    name = _branch_name(p.get("name"))
    net = p.get("net") if p.get("net") in ("citywash", "washpoint") else "citywash"
    region = p.get("region") if p.get("region") in _REGIONS else "center"
    if not name:
        return Response("צריך שם תחנה", status_code=400)
    clip = lambda k, n: (str(p.get(k) or "")).strip()[:n]  # noqa: E731
    phone = re.sub(r"\D", "", clip("phone", 30))
    office_store.add_custom_branch({"name": name, "net": net, "region": region, "company": clip("company", 120),
                                    "addr": clip("addr", 200), "mgr": clip("mgr", 60), "phone": phone})
    return {"status": "added"}


@app.post("/api/office/custom-branches/delete")
async def office_custom_branch_delete(request: Request):
    unauthorized = _require_api_auth(request) or _station_admin_only(request)
    if unauthorized:
        return unauthorized
    office_store.delete_custom_branch(str((await request.json()).get("id") or ""))
    return {"status": "deleted"}


def _pct(v):
    try:
        return max(0, min(100, int(v)))
    except (TypeError, ValueError):
        return None


@app.get("/api/office/plan-progress")
def office_plan_progress(request: Request):
    """{branch: average % done} -- the board shows it under each station."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return office_store.plan_progress()


@app.post("/api/office/branch-plan")
async def office_branch_plan_add(request: Request):
    """{branch, title, pct} -- Uri, Lia and Katerina write the station's plan."""
    unauthorized = _require_api_auth(request) or _station_admin_only(request)
    if unauthorized:
        return unauthorized
    p = await request.json()
    b, title = _branch_name(p.get("branch")), (p.get("title") or "").strip()[:300]
    if not b or not title:
        return Response("צריך לכתוב מה בתוכנית", status_code=400)
    office_store.add_plan_item(b, title, _pct(p.get("pct")) or 0)
    return {"status": "added"}


@app.post("/api/office/branch-plan/{item_id}")
async def office_branch_plan_update(request: Request, item_id: int):
    """{pct} and/or {title}."""
    unauthorized = _require_api_auth(request) or _station_admin_only(request)
    if unauthorized:
        return unauthorized
    p = await request.json()
    title = (p.get("title") or "").strip()[:300] if "title" in p else None
    office_store.update_plan_item(item_id, title or None, _pct(p.get("pct")) if "pct" in p else None)
    return {"status": "saved"}


@app.post("/api/office/branch-plan/{item_id}/delete")
def office_branch_plan_delete(request: Request, item_id: int):
    unauthorized = _require_api_auth(request) or _station_admin_only(request)
    if unauthorized:
        return unauthorized
    office_store.delete_plan_item(item_id)
    return {"status": "deleted"}


@app.post("/api/office/branch-lease")
async def office_branch_lease_set(request: Request):
    """{branch, start, end, note}."""
    unauthorized = _require_api_auth(request) or _branch_kind_guard(request, "lease")
    if unauthorized:
        return unauthorized
    payload = await request.json()
    b = _branch_name(payload.get("branch"))
    start, end = (payload.get("start") or "").strip(), (payload.get("end") or "").strip()
    if not b or any(x and not _DATE_RE.match(x) for x in (start, end)):
        return Response("תאריך לא תקין", status_code=400)
    office_store.set_branch_lease(b, start, end, (payload.get("note") or "").strip()[:1000])
    return {"status": "saved"}


@app.post("/api/office/panel-items/{item_id}")
async def office_panel_item(item_id: int, request: Request):
    """{done}, {text} or {delete: true}."""
    unauthorized = _require_api_auth(request) or _panel_guard(request, office_store.item_owner(item_id))
    if unauthorized:
        return unauthorized
    payload = await request.json()
    if payload.get("delete"):
        office_store.delete_panel_item(item_id)
    else:
        text = (payload.get("text") or "").strip()[:500] or None
        office_store.set_panel_item(item_id, payload.get("done"), text)
    return {"status": "ok"}


@app.get("/api/office/chores")
def office_chores(request: Request):
    """The shared whiteboard: today's everyday chores and who did each."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return office_store.list_chores(_israel_now().strftime("%Y-%m-%d"))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)


@app.post("/api/office/chores")
async def office_chore_add(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    title = ((await request.json()).get("title") or "").strip()[:120]
    if not title:
        return Response("חסר שם משימה", status_code=400)
    try:
        return {"status": "created", "id": office_store.add_chore(title)}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)


@app.post("/api/office/chores/{chore_id}/delete")
def office_chore_delete(chore_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        office_store.delete_chore(chore_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "deleted"}


@app.post("/api/office/chores/{chore_id}/done")
async def office_chore_done(chore_id: int, request: Request):
    """Tick a chore for today; it records who is logged in and the time."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    done = bool((await request.json()).get("done"))
    now = _israel_now()
    try:
        office_store.set_chore_done(chore_id, now.strftime("%Y-%m-%d"), done,
                                    _session_staff_id(request), now.strftime("%H:%M"))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "updated"}


@app.get("/api/office/checks")
def office_checks(request: Request, date_from: str, date_to: str):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not (_DATE_RE.match(date_from) and _DATE_RE.match(date_to)):
        return Response("bad dates", status_code=400)
    try:
        return office_store.list_checks(date_from, date_to)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)


@app.post("/api/office/tasks/{task_id}/check")
async def office_task_check(task_id: int, request: Request):
    """Tick (or untick) one day of a repeating task."""
    unauthorized = _require_api_auth(request) or _task_guard(request, task_id)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    occ_date = (payload.get("date") or "").strip()
    if not _DATE_RE.match(occ_date):
        return Response("bad date", status_code=400)
    try:
        office_store.set_check(task_id, occ_date, bool(payload.get("done")), _session_staff_id(request))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "updated"}


@app.get("/api/office/tasks")
def office_tasks(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        tasks = office_store.list_tasks()
        privacy = office_store.task_privacy()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading tasks: {e}", status_code=500)
    return [t for t in tasks if _can_see_task(request, t["staff_id"], t["created_by"], privacy)]


@app.post("/api/office/tasks/{task_id}/postpone")
async def office_task_postpone(task_id: int, request: Request):
    """➡️ {to_date, reason}: any girl may move a one-off task; logged with the
    reason for ליה's 16:00 report."""
    unauthorized = _require_api_auth(request) or _task_guard(request, task_id)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    to_date, reason = (payload.get("to_date") or "").strip(), (payload.get("reason") or "").strip()
    if not _DATE_RE.match(to_date):
        return Response("תאריך לא תקין", status_code=400)
    if reason not in office_store.POSTPONE_REASONS:
        return Response("בחרי סיבה", status_code=400)
    office_store.postpone_task(task_id, to_date, reason, _session_staff_id(request))
    return {"status": "ok"}


@app.post("/api/office/tasks/{task_id}/wait")
async def office_task_wait(task_id: int, request: Request):
    """⏳ {waiting_for, until} starts waiting; {waiting_for: null} ends it."""
    unauthorized = _require_api_auth(request) or _task_guard(request, task_id)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    who, until = payload.get("waiting_for"), (payload.get("until") or "").strip()
    if who is None:
        office_store.set_waiting(task_id, None, None)
        return {"status": "ok"}
    if who not in office_store.WAITING_FOR:
        return Response("ממי מחכים?", status_code=400)
    if not _DATE_RE.match(until):
        return Response("תאריך בדיקה לא תקין", status_code=400)
    office_store.set_waiting(task_id, who, until)
    return {"status": "ok"}


@app.post("/api/office/day-close")
async def office_day_close(request: Request):
    """🌙 סגירת יום at יציאה: {note, unresolved: [titles left without a decision]}.
    The יציאה itself is recorded separately and always goes through."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    staff_id = _session_staff_id(request)
    if not staff_id:
        return Response("רק עם החשבון האישי", status_code=400)
    payload = await request.json()
    titles = [str(t)[:300] for t in (payload.get("unresolved") or [])][:100]
    office_store.close_day(staff_id, _israel_now().strftime("%Y-%m-%d"),
                          (payload.get("note") or "").strip()[:1000], titles)
    return {"status": "ok"}


@app.get("/api/office/task-options")
def office_task_options(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return {"postpone_reasons": office_store.POSTPONE_REASONS, "waiting_for": office_store.WAITING_FOR}


@app.get("/api/office/branches")
def office_branches(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    import branches
    return branches.BRANCHES


@app.post("/api/office/tasks")
async def office_task_create(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    fields = _office_task_fields(await request.json())
    if isinstance(fields, str):
        return Response(fields, status_code=400)
    try:
        new_id = office_store.create_task(fields, _session_staff_id(request))
        office_notify.notify_new_task(new_id, fields, _session_staff_id(request))
        return {"status": "created", "id": new_id}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving task: {e}", status_code=500)


@app.post("/api/office/tasks/{task_id}")
async def office_task_update(task_id: int, request: Request):
    unauthorized = _require_api_auth(request) or _task_guard(request, task_id)
    if unauthorized:
        return unauthorized
    fields = _office_task_fields(await request.json())
    if isinstance(fields, str):
        return Response(fields, status_code=400)
    try:
        office_store.update_task(task_id, fields)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving task: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/office/tasks/{task_id}/done")
async def office_task_done(task_id: int, request: Request):
    unauthorized = _require_api_auth(request) or _task_guard(request, task_id)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    try:
        office_store.set_done(task_id, bool(payload.get("done")))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating task: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/office/tasks/{task_id}/delete")
def office_task_delete(task_id: int, request: Request):
    unauthorized = _require_api_auth(request) or _task_guard(request, task_id)
    if unauthorized:
        return unauthorized
    try:
        office_store.delete_task(task_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting task: {e}", status_code=500)
    return {"status": "deleted"}


# ---- ניהול משרד: the team, attendance, the fridge note -------------------

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


@app.get("/api/office/staff")
def office_staff(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        staff = office_store.list_staff()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading staff: {e}", status_code=500)
    if not _can_see_util(request):
        for s in staff:
            s["shift_hours"] = None
    try:
        privacy = office_store.task_privacy()
    except Exception:  # noqa: BLE001
        privacy = {}
    for s in staff:
        s["tasks_public"] = privacy.get(s["id"], {}).get("public", True)
        s["can_see_tasks"] = _can_see_tasks_of(request, s["id"], privacy)
        s["can_set_tasks_public"] = _can_set_access(request) or _session_staff_id(request) == s["id"]
    return staff


@app.post("/api/office/staff/{staff_id}/tasks-public")
async def office_tasks_public(staff_id: int, request: Request):
    """👁️ on her page: {public: bool}. She herself, the main login or ליה."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not (_can_set_access(request) or _session_staff_id(request) == staff_id):
        return Response("רק היא עצמה, הכניסה הראשית או ליה", status_code=403)
    office_store.set_tasks_public(staff_id, bool((await request.json()).get("public")))
    return {"status": "ok"}


@app.post("/api/office/staff/{staff_id}")
async def office_staff_update(staff_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    shift = None
    if str(payload.get("shift_hours") or "").strip() and _is_office_manager(request):
        try:
            shift = float(payload["shift_hours"])
        except (TypeError, ValueError):
            return Response("אורך משמרת לא תקין", status_code=400)
        if not 0 < shift <= 24:
            return Response("אורך משמרת לא תקין", status_code=400)
    try:
        office_store.update_staff(staff_id, (payload.get("name") or "").strip()[:60],
                                  (payload.get("role") or "").strip()[:60], shift)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/office/staff/{staff_id}/login")
async def office_staff_login(staff_id: int, request: Request):
    """Set a girl's own username / password. The managers (the main login,
    ליה, קטרינה) or the girl herself may change it."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    me = _session_staff_id(request)
    if not _is_office_manager(request) and me != staff_id:
        return Response("רק היא עצמה או המנהלת יכולות לשנות את הסיסמה", status_code=403)
    payload = await request.json()
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not re.fullmatch(r"[A-Za-z0-9._+@-]{3,80}", username):
        return Response("שם משתמש: מייל או אותיות באנגלית / ספרות", status_code=400)
    if password and len(password) < 6:
        return Response("סיסמה: לפחות 6 תווים", status_code=400)
    expected_user = os.environ.get("DASHBOARD_USERNAME") or ""
    try:
        if username.lower() == expected_user.lower() or office_store.username_taken(username, staff_id):
            return Response("שם המשתמש הזה כבר תפוס", status_code=400)
        office_store.set_staff_login(staff_id, username, password or None)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/office/staff/{staff_id}/photo")
async def office_staff_photo_upload(staff_id: int, request: Request, photo: UploadFile = File(...)):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    data = await photo.read()
    content_type = (photo.content_type or "").lower()
    if content_type not in _PHOTO_TYPES:
        return Response("יש להעלות תמונה (JPG / PNG)", status_code=400)
    if not data or len(data) > 5 * 1024 * 1024:
        return Response("התמונה ריקה או גדולה מדי (עד 5MB)", status_code=400)
    try:
        office_store.set_staff_photo(staff_id, data, content_type)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving photo: {e}", status_code=500)
    return {"status": "uploaded"}


@app.get("/api/office/staff/{staff_id}/photo")
def office_staff_photo(staff_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    found = office_store.get_staff_photo(staff_id)
    if not found:
        return Response("Not found", status_code=404)
    content_type, data = found
    if content_type not in _PHOTO_TYPES:
        content_type = "application/octet-stream"
    return Response(data, media_type=content_type,
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"})


def _attendance_fields(payload: dict):
    work_date = (payload.get("work_date") or "").strip()
    if not _DATE_RE.match(work_date):
        return "תאריך לא תקין"
    times = []
    for key in ("time_in", "time_out"):
        value = (payload.get(key) or "").strip()
        if value and not _TIME_RE.match(value):
            return "שעה לא תקינה"
        times.append(value)
    return work_date, times[0], times[1], (payload.get("note") or "").strip()[:300]


@app.get("/api/office/attendance")
def office_attendance(request: Request, staff_id: int, month: str):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        return Response("month must be YYYY-MM", status_code=400)
    try:
        return office_store.list_attendance(staff_id, month)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading attendance: {e}", status_code=500)


@app.post("/api/office/attendance")
async def office_attendance_create(request: Request):
    unauthorized = _require_api_auth(request) or _office_manager_only(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    fields = _attendance_fields(payload)
    if isinstance(fields, str):
        return Response(fields, status_code=400)
    try:
        new_id = office_store.create_attendance(int(payload.get("staff_id")), *fields)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving attendance: {e}", status_code=500)
    return {"status": "created", "id": new_id}


@app.post("/api/office/attendance/{entry_id}")
async def office_attendance_update(entry_id: int, request: Request):
    unauthorized = _require_api_auth(request) or _office_manager_only(request)
    if unauthorized:
        return unauthorized
    fields = _attendance_fields(await request.json())
    if isinstance(fields, str):
        return Response(fields, status_code=400)
    try:
        office_store.update_attendance(entry_id, *fields)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving attendance: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/office/attendance/{entry_id}/delete")
def office_attendance_delete(entry_id: int, request: Request):
    unauthorized = _require_api_auth(request) or _office_manager_only(request)
    if unauthorized:
        return unauthorized
    try:
        office_store.delete_attendance(entry_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting: {e}", status_code=500)
    return {"status": "deleted"}


@app.get("/api/office/shopping")
def office_shopping(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return office_store.list_shopping()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading list: {e}", status_code=500)


@app.post("/api/office/shopping")
async def office_shopping_add(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    item = ((await request.json()).get("item") or "").strip()[:120]
    if not item:
        return Response("מה להזמין?", status_code=400)
    try:
        return {"status": "created", "id": office_store.add_shopping(item)}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving: {e}", status_code=500)


@app.post("/api/office/shopping/clear-bought")
def office_shopping_clear(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        office_store.clear_bought_shopping()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "cleared"}


@app.post("/api/office/shopping/clear-all")
def office_shopping_clear_all(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        office_store.clear_all_shopping()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "cleared"}


@app.post("/api/office/shopping/{item_id}/done")
async def office_shopping_done(item_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        office_store.set_shopping_done(item_id, bool((await request.json()).get("done")))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/office/shopping/{item_id}/delete")
def office_shopping_delete(item_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        office_store.delete_shopping(item_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error: {e}", status_code=500)
    return {"status": "deleted"}


@app.get("/salary", response_class=HTMLResponse)
def salary_page(request: Request):
    redirect = _require_page_auth(request)
    if redirect:
        return redirect
    with open(SALARY_HTML_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/login", response_class=HTMLResponse)
def login_page():
    with open(LOGIN_HTML_PATH, encoding="utf-8") as f:
        return f.read().replace("ERROR_PLACEHOLDER", "")


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""

    expected_user = os.environ.get("DASHBOARD_USERNAME")
    expected_pass = os.environ.get("DASHBOARD_PASSWORD")

    if expected_user and expected_pass and username == expected_user and password == expected_pass:
        request.session.clear()
        request.session["authenticated"] = True
        return RedirectResponse("/", status_code=303)

    # Uri's own login: full access, like the main login (Kateryna 2026-12-07).
    try:
        boss = bool(username and password) and office_store.check_boss_login(username, password)
    except Exception as e:  # noqa: BLE001
        print(f"[login] boss login check failed: {e}")
        boss = False
    if boss:
        request.session.clear()
        request.session["authenticated"] = True
        request.session["login_name"] = username.lower()
        return RedirectResponse("/", status_code=303)

    # Each office girl's own login (set in her file in ניהול משרד).
    staff = None
    if username and password:
        try:
            staff = office_store.check_login(username, password)
        except Exception as e:  # noqa: BLE001
            print(f"[login] staff login check failed: {e}")
    if staff:
        request.session.clear()
        request.session["authenticated"] = True
        request.session["staff_id"] = staff["id"]
        return RedirectResponse("/", status_code=303)

    with open(LOGIN_HTML_PATH, encoding="utf-8") as f:
        html = f.read()
    error_html = '<div class="error">שם משתמש או סיסמה שגויים</div>'
    return HTMLResponse(html.replace("ERROR_PLACEHOLDER", error_html), status_code=401)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.post("/api/generate")
async def generate(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    doc_type = payload.get("doc_type")
    fields = payload.get("fields") or {}

    entry = DOCUMENT_REGISTRY.get(doc_type)
    if entry is None:
        return Response(f"Unknown doc_type: {doc_type}", status_code=400)

    try:
        pdf_bytes = _build_final_pdf(doc_type, fields)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error generating document: {e}", status_code=500)

    name_part = fields.get("EMPLOYEE_NAME") or fields.get("BRANCH_NAME") or "document"
    filename = f"{doc_type}_{name_part}.pdf"
    # HTTP headers must be latin-1; Hebrew names aren't, so send an ASCII
    # fallback plus the real UTF-8 name via the filename* parameter (RFC 5987).
    ascii_filename = re.sub(r"[^\x20-\x7E]", "_", filename)
    utf8_filename = quote(filename)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_filename}"; '
                f"filename*=UTF-8''{utf8_filename}"
            )
        },
    )


# doc_type per bulk-row "type" -- worker uses the same contract_worker
# template/flow as the one-by-one chat, manager uses contract_manager.
BULK_DOC_TYPE_BY_ROW_TYPE = {"worker": "contract_worker", "manager": "contract_manager"}

# Fields every row needs regardless of type, plus the extra ones only the
# worker contract template requires (JOB_TITLE, SCHEDULE_TYPE -- the
# manager template doesn't have those tokens at all).
_BULK_COMMON_FIELDS = ["EMPLOYEE_NAME", "EMPLOYEE_ID", "STATION_NAME", "START_DATE", "PAY_TYPE", "AMOUNT"]
_BULK_WORKER_ONLY_FIELDS = ["JOB_TITLE", "SCHEDULE_TYPE"]


def _sanitize_filename_part(name: str) -> str:
    # Keep Hebrew/Latin letters, digits, spaces and a few safe punctuation
    # marks; drop anything a filesystem/zip reader could choke on.
    cleaned = re.sub(r'[\\/:*?"<>|]', "", name or "").strip()
    return cleaned or "עובד"


@app.post("/api/bulk-generate")
async def bulk_generate(request: Request):
    """Generates a merged (contract + הצהרת בטיחות) PDF for each person in
    a bulk list -- one company for the whole batch, each row independently
    typed as a worker or a station manager. Returns a ZIP of all the PDFs
    for a single download, or a 400 listing exactly which rows are invalid
    (so she can fix the Excel and re-upload, rather than silently skipping
    people)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    company_name = (payload.get("company_name") or "").strip()
    company_id = (payload.get("company_id") or "").strip()
    people = payload.get("people")

    if not company_name or not company_id:
        return Response("company_name and company_id are required", status_code=400)
    if not isinstance(people, list) or not people:
        return Response("Body must include a non-empty 'people' list", status_code=400)

    errors = []
    built = []  # [(filename, pdf_bytes), ...]
    used_filenames = {}

    for i, person in enumerate(people):
        row_label = person.get("EMPLOYEE_NAME") or f"שורה {i + 1}"
        row_type = person.get("type")
        doc_type = BULK_DOC_TYPE_BY_ROW_TYPE.get(row_type)
        if not doc_type:
            errors.append(f'{row_label}: סוג לא תקין ("{row_type}") -- חייב להיות עובד או מנהל')
            continue

        required = list(_BULK_COMMON_FIELDS)
        if row_type == "worker":
            required += _BULK_WORKER_ONLY_FIELDS
        missing = [f for f in required if not str(person.get(f) or "").strip()]
        if missing:
            errors.append(f"{row_label}: חסרים שדות ({', '.join(missing)})")
            continue

        fields = {"COMPANY_NAME": company_name, "COMPANY_ID": company_id}
        for f in required:
            fields[f] = person[f]

        try:
            pdf_bytes = _build_final_pdf(doc_type, dict(fields))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{row_label}: שגיאה ביצירת המסמך ({e})")
            continue

        base_name = _sanitize_filename_part(str(person.get("EMPLOYEE_NAME")))
        filename = f"{base_name}.pdf"
        if filename in used_filenames:
            used_filenames[filename] += 1
            filename = f"{base_name} ({used_filenames[filename]}).pdf"
        else:
            used_filenames[filename] = 0
        built.append((filename, pdf_bytes))

    if errors:
        return Response(
            "לא נוצרו מסמכים -- יש לתקן ולהעלות מחדש:\n" + "\n".join(errors),
            status_code=400,
        )

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for filename, pdf_bytes in built:
            zf.writestr(filename, pdf_bytes)
    zip_bytes = zip_buf.getvalue()

    zip_filename = f"חוזים_{company_name}.zip"
    ascii_filename = re.sub(r"[^\x20-\x7E]", "_", zip_filename)
    utf8_filename = quote(zip_filename)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_filename}"; '
                f"filename*=UTF-8''{utf8_filename}"
            )
        },
    )


@app.post("/api/send-for-signature")
async def send_for_signature(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    doc_type = payload.get("doc_type")
    fields = payload.get("fields") or {}
    phone = (payload.get("phone") or "").strip()

    if doc_type not in SMS_SIGNABLE_DOC_TYPES:
        return Response(f"SMS signing not available for: {doc_type}", status_code=400)
    if not phone:
        return Response("Missing phone number", status_code=400)
    if DOCUMENT_REGISTRY.get(doc_type) is None:
        return Response(f"Unknown doc_type: {doc_type}", status_code=400)

    name_part = fields.get("EMPLOYEE_NAME") or fields.get("BRANCH_NAME") or "document"

    try:
        pdf_bytes = _build_final_pdf(doc_type, fields)
        result = send_for_sms_signature(
            pdf_bytes,
            phone=phone,
            subject=f"מסמך לחתימה - {name_part}",
            filename=f"{doc_type}_{name_part}.pdf",
        )
    except Exception as e:  # noqa: BLE001
        return Response(f"Error sending for signature: {e}", status_code=500)

    return {"status": "sent", "task_guid": result.get("TaskGuid")}


@app.get("/api/pension/list")
def pension_list(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return pension_store.list_records()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading pension records: {e}", status_code=500)


@app.post("/api/pension/create")
async def pension_create(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    fields = await request.json()
    if not (fields.get("employee_name") or "").strip():
        return Response("employee_name is required", status_code=400)
    try:
        new_id = pension_store.create_record(fields)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error creating pension record: {e}", status_code=500)
    return {"status": "created", "id": new_id}


@app.post("/api/pension/update/{record_id}")
async def pension_update(record_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    fields = await request.json()
    if not (fields.get("employee_name") or "").strip():
        return Response("employee_name is required", status_code=400)
    try:
        pension_store.update_record(record_id, fields)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating pension record: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/pension/delete/{record_id}")
def pension_delete(record_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        pension_store.delete_record(record_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting pension record: {e}", status_code=500)
    return {"status": "deleted"}


# --- Redesigned פנסיה: company -> fund matrix (replaces the old
# per-employee CRUD above; kept alongside it so nothing else breaks). ---

@app.get("/api/pension/companies")
def pension_companies_list(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return pension_companies.COMPANIES


@app.get("/api/pension/funds")
def pension_funds_list(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return pension_companies.FUNDS


@app.get("/api/pension/summary")
def pension_summary(request: Request, company: str):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return pension_store.list_summary_for_company(company)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading summary: {e}", status_code=500)


@app.get("/api/pension/debts")
def pension_debts(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return pension_store.list_debts()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading debts: {e}", status_code=500)


@app.post("/api/pension/debt")
async def pension_debt_save(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    company = (payload.get("company") or "").strip()
    fund = (payload.get("fund") or "").strip()
    if not company or not fund:
        return Response("company and fund are required", status_code=400)
    try:
        record_id = pension_store.save_debt(company, fund, payload)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving debt: {e}", status_code=500)
    return {"status": "saved", "id": record_id}


@app.get("/api/pension/cell")
def pension_cell(request: Request, company: str, fund: str):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        record = pension_store.get_record(company, fund)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading record: {e}", status_code=500)
    return record or {}


@app.post("/api/pension/cell")
async def pension_cell_save(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    company = (payload.get("company") or "").strip()
    fund = (payload.get("fund") or "").strip()
    if not company or not fund:
        return Response("company and fund are required", status_code=400)
    try:
        record_id = pension_store.upsert_record(company, fund, payload)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving record: {e}", status_code=500)
    return {"status": "saved", "id": record_id}


@app.get("/api/pension/attachments/{record_id}")
def pension_attachments_list(record_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return pension_store.list_attachments(record_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading attachments: {e}", status_code=500)


@app.post("/api/pension/attachments/{record_id}")
async def pension_attachments_upload(record_id: int, request: Request, files: List[UploadFile] = File(...)):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        uploaded = []
        for f in files:
            data = await f.read()
            if not data:
                continue
            att_id = pension_store.add_attachment(record_id, f.filename, f.content_type, data)
            uploaded.append(att_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error uploading attachment: {e}", status_code=500)
    return {"status": "uploaded", "ids": uploaded}


@app.get("/api/pension/attachment/{attachment_id}")
def pension_attachment_download(attachment_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    att = pension_store.get_attachment(attachment_id)
    if not att:
        return Response("Not found", status_code=404)
    ascii_filename = re.sub(r"[^\x20-\x7E]", "_", att["filename"] or "attachment.pdf")
    utf8_filename = quote(att["filename"] or "attachment.pdf")
    return Response(
        content=att["file_data"],
        media_type=att["content_type"] or "application/pdf",
        headers={
            "Content-Disposition": (
                f'inline; filename="{ascii_filename}"; filename*=UTF-8\'\'{utf8_filename}'
            )
        },
    )


@app.post("/api/pension/attachment/delete/{attachment_id}")
def pension_attachment_delete(attachment_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        pension_store.delete_attachment(attachment_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting attachment: {e}", status_code=500)
    return {"status": "deleted"}


@app.get("/api/inventory/list")
def inventory_list(request: Request, branch: str = None):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        records = invoice_store.list_records(branch=branch)
        # Same JIT fallback as _ready_for_entry_shape (see its comment) --
        # applied here too so the card display and the מס' חשבונית search
        # box both see a number for records whose stored value is still
        # blank, without needing a reparse or re-deriving this in JS.
        for r in records:
            if not r.get("invoice_number"):
                r["invoice_number"] = invoice_ingest.guess_invoice_number(
                    r.get("subject") or "", r.get("raw_text") or ""
                )
            r["is_credit"] = invoice_ingest.is_credit_note(r.get("subject"), r.get("raw_text"))
        return records
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading invoice records: {e}", status_code=500)


@app.get("/api/inventory/report")
def inventory_report(request: Request):
    """Full-history feed for the מלאי tab's "⬇️ דוח אקסל" button: every
    invoice and credit note (not just the 200 most recent /api/inventory/list
    returns), with just the columns the report needs. The page applies its
    own סניף/חברה/ספק/date filters to this client-side, same as its cards.
    Credit notes (זיכוי) are included and flagged -- they never go into
    Cash On Tab (see _ready_for_entry_shape) but do belong in the report."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        records = invoice_store.list_records_for_report()
        for r in records:
            raw_text = r.pop("raw_text", None) or ""
            if not r.get("invoice_number"):
                r["invoice_number"] = invoice_ingest.guess_invoice_number(r.get("subject") or "", raw_text)
            r["is_credit"] = invoice_ingest.is_credit_note(r.get("subject"), raw_text)
        return records
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading report: {e}", status_code=500)


def _ready_for_entry_shape(r: dict) -> dict | None:
    """None if this invoice record isn't ready to key into Cash On Tab yet
    (branch missing/a non-inventory category, or any line item still
    unmatched) -- otherwise the {id, branch, supplier_name, invoice_number,
    items} shape both /api/inventory/ready-for-entry and
    /api/inventory/auto-enter build on. Skipped line items are left out;
    an invoice with a line item still needing confirmation returns None
    entirely rather than a partial result."""
    if r["status"] != "needs_review" or not r.get("branch"):
        return None
    if r["branch"] in branches.NON_INVENTORY_CATEGORIES:
        return None
    # Credit notes (זיכוי) never go into Cash On Tab's מלאי -- Kateryna
    # 2026-10-26. They still show in the report (/api/inventory/report).
    if invoice_ingest.is_credit_note(r.get("subject"), r.get("raw_text")):
        return None
    entries = []
    for it in r.get("line_items") or []:
        if it.get("match_source") == "skip":
            continue
        if it.get("needs_confirmation", True):
            return None
        entries.append({
            "code": it.get("matched_code"),
            "name": it.get("matched_name") or it.get("description"),
            "quantity": it.get("quantity"),
            "unit_price": it.get("unit_price"),
        })
    if not entries:
        return None

    # Merge entries that share the same Cash On Tab item code into one,
    # summing quantity -- confirmed live 2026-08-31: typing an item code
    # into the grid a second time (a supplier invoice listed the same
    # קוד פריט on two separate lines) doesn't create an independent second
    # row in Cash On Tab, it merges into the already-linked row with
    # כמות/אריזות both blown up to 999,999 (same failure shape as the
    # already-linked-row duplication bug fixed earlier for a different
    # cause). Never hand cashontab_bot.py two entries with the same code.
    merged_by_code = {}
    merged_entries = []
    for entry in entries:
        code = entry.get("code")
        existing = merged_by_code.get(code) if code else None
        if existing is not None:
            existing["quantity"] = (existing.get("quantity") or 0) + (entry.get("quantity") or 0)
            continue
        if code:
            merged_by_code[code] = entry
        merged_entries.append(entry)
    entries = merged_entries
    # Falls back to re-deriving the invoice number on the fly when the
    # stored one is still blank (e.g. a grow.security record ingested
    # before the עסקה-subject fallback existed) -- confirmed live
    # 2026-09-14: the "🔄 פרש מחדש" button that would otherwise backfill it
    # only renders in the UI when an invoice has zero parsed line items, so
    # for a record like this one (items already parsed, only the number
    # missing) there was no way to trigger that fix at all. Computed fresh
    # here instead of relying on any button click -- cheap (subject-only,
    # no PDF re-fetch) and this is the one code path that actually needs
    # the value, so it can't go stale.
    invoice_number = r.get("invoice_number") or invoice_ingest.guess_invoice_number(
        r.get("subject") or "", r.get("raw_text") or ""
    )
    return {
        "id": r["id"],
        "branch": r["branch"],
        "branch_code_hint": branches.cashontab_code_hint(r["branch"]),
        "supplier_domain": r.get("supplier_domain"),
        "supplier_name": suppliers.cashontab_search_value(r.get("supplier_domain")),
        "invoice_number": invoice_number,
        "received_at": r.get("received_at"),
        "items": entries,
    }


@app.get("/api/inventory/ready-for-entry")
def inventory_ready_for_entry(request: Request):
    """Invoices that are fully reviewed -- branch assigned, every line item
    either matched to a Cash On Tab product code or explicitly skipped --
    but not yet marked "ok". This is the exact list a browser session
    entering goods receipts into Cash On Tab's מלאי screens needs, with
    nothing left to guess: skipped items are left out, and any invoice with
    a line item still needing confirmation is left out entirely rather than
    risking a partial/wrong entry. See docs/cashontab-entry-playbook.md.

    Invoices filed under a non-inventory category (branches.NON_INVENTORY_CATEGORIES
    -- וואש פוינט / השכורות / שונה) are excluded too: those are expense
    buckets Kateryna tracks for their total cost, not real Cash On Tab
    branches, so there's nothing to key in."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        out = []
        for r in invoice_store.list_records():
            entry = _ready_for_entry_shape(r)
            if entry:
                out.append(entry)
        return out
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading ready-for-entry invoices: {e}", status_code=500)


@app.post("/api/inventory/auto-enter/{record_id}")
def inventory_auto_enter(record_id: int, request: Request):
    """The server-side path Kateryna chose over the browser-supervised one
    (see docs/cashontab-entry-playbook.md): logs into Cash On Tab itself
    (cashontab_bot.py, headless Chromium) and creates the ת.מ. רכש document
    for this one invoice, then marks it "ok" here on success. On any
    ambiguity cashontab_bot.py refuses to guess and raises instead -- the
    error (with a screenshot of whatever Cash On Tab screen it was on)
    comes back as-is rather than silently leaving a half-entered document."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    record = invoice_store.get_record(record_id)
    if not record:
        return Response("Invoice record not found", status_code=404)
    if invoice_ingest.is_credit_note(record.get("subject"), record.get("raw_text")):
        return Response("חשבונית זיכוי לא נכנסת למלאי", status_code=400)
    entry = _ready_for_entry_shape(record)
    if not entry:
        return Response("This invoice isn't ready for entry (branch/items not fully confirmed)", status_code=400)
    try:
        cashontab_bot.enter_invoice(entry)
    except cashontab_bot.CashOnTabError as e:
        return JSONResponse(
            {"error": str(e), "screenshot_b64": e.screenshot_b64},
            status_code=502,
        )
    except Exception as e:  # noqa: BLE001
        return Response(f"Unexpected error entering invoice: {e}", status_code=500)
    invoice_store.update_status(record_id, "ok")
    return {"status": "created"}


@app.post("/api/inventory/fetch-sales-report")
async def inventory_fetch_sales_report(request: Request):
    """Experimental, manually-triggered first step toward real sales/
    profitability/reorder stats (Kateryna 2026-09-23): drives Cash On Tab's
    own "מכירות לתקופה" report the same way cashontab_bot.py already drives
    invoice entry -- no manual export needed. First draft, expect a live
    debugging pass same as enter_invoice needed; on failure the error +
    screenshot come back as-is (same shape as /api/inventory/auto-enter) so
    the next selector fix can be made from what it actually shows."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    date_from = payload.get("date_from")
    date_to = payload.get("date_to")
    if not date_from or not date_to:
        return Response("date_from and date_to are required (YYYY-MM-DD)", status_code=400)
    try:
        return cashontab_bot.fetch_sales_report(date_from, date_to)
    except cashontab_bot.CashOnTabError as e:
        return JSONResponse(
            {"error": str(e), "screenshot_b64": e.screenshot_b64},
            status_code=502,
        )
    except Exception as e:  # noqa: BLE001
        return Response(f"Unexpected error fetching sales report: {e}", status_code=500)


@app.get("/api/inventory/branches")
def inventory_branches(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return invoice_store.list_branches()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading branches: {e}", status_code=500)


@app.get("/api/inventory/supplier-names")
def inventory_supplier_names(request: Request):
    """supplier_domain -> friendly Hebrew name, so the מלАי supplier filter
    can show real names instead of raw email domains."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return suppliers.SUPPLIER_CASHONTAB_NAMES


@app.get("/api/inventory/branch-options")
def inventory_branch_options(request: Request):
    """Canonical branch list (matches the Cash On Tab dropdown) plus the
    non-inventory expense categories (וואש פוינט / השכורות / שונה) -- used to
    populate the editable branch picker on each invoice card. An invoice
    filed under one of the categories still shows up (and totals) in the
    branch filter, it's just excluded from /api/inventory/ready-for-entry
    since there's no real Cash On Tab branch to enter it into."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return branches.BRANCHES + branches.NON_INVENTORY_CATEGORIES


@app.post("/api/inventory/set-branch/{record_id}")
async def inventory_set_branch(record_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    branch = (payload.get("branch") or "").strip()
    try:
        invoice_store.update_branch(record_id, branch)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating branch: {e}", status_code=500)
    return {"status": "updated"}


@app.get("/api/inventory/companies")
def inventory_companies(request: Request):
    """City Wash's own billing entities (companies.py) -- used to populate
    both the editable per-invoice company picker and the מלАי company
    filter."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    return companies.COMPANY_NAMES


@app.post("/api/inventory/set-company/{record_id}")
async def inventory_set_company(record_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    company = (payload.get("company") or "").strip()
    try:
        invoice_store.update_company(record_id, company)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating company: {e}", status_code=500)
    return {"status": "updated"}


_SALARY_COMPANIES = {"abt", "ubr", "bui", "aa", "rami"}
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


@app.get("/api/salary/sheet")
def salary_sheet_get(request: Request, company: str, month: str):
    """The שכר tab's monthly work sheet for one company ({} if none yet)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if company not in _SALARY_COMPANIES or not _MONTH_RE.match(month or ""):
        return Response("bad company or month", status_code=400)
    try:
        row = salary_store.get_sheet(company, month)
        return {"data": row["data"] if row else None,
                "updated_at": row["updated_at"] if row else None,
                "months": salary_store.list_months(company)}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading sheet: {e}", status_code=500)


@app.post("/api/salary/sheet")
async def salary_sheet_save(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    company, month, data = payload.get("company"), payload.get("month"), payload.get("data")
    if company not in _SALARY_COMPANIES or not _MONTH_RE.match(month or "") or not isinstance(data, dict):
        return Response("bad company, month or data", status_code=400)
    if len(str(data)) > 2_000_000:
        return Response("sheet too large", status_code=413)
    try:
        salary_store.save_sheet(company, month, data)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving sheet: {e}", status_code=500)
    return {"status": "saved"}


@app.get("/api/salary/stations")
def salary_stations_get(request: Request):
    """The "עובדים לפי תחנה" board: every station with its employees, a
    note per employee on how he is paid and one note per station."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return {"data": salary_store.get_stations_board()}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading stations: {e}", status_code=500)


@app.post("/api/salary/stations")
async def salary_stations_save(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("stations"), list):
        return Response("bad data", status_code=400)
    if len(str(data)) > 1_000_000:
        return Response("board too large", status_code=413)
    try:
        salary_store.save_stations_board(data)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving stations: {e}", status_code=500)
    return {"status": "saved"}


@app.post("/api/salary/attendance")
async def salary_attendance(request: Request, file: UploadFile = File(...)):
    """Cash On Tab attendance report (PDF) -> shifts, for the hours check
    on the שכר page. Nothing is stored."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    data = await file.read()
    if not data.startswith(b"%PDF"):
        return Response("not a PDF file", status_code=400)
    if len(data) > 20_000_000:
        return Response("file too large", status_code=413)
    try:
        parsed = attendance_parser.parse_pdf(data)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error reading PDF: {e}", status_code=500)
    return parsed


@app.post("/api/salary/report/parse")
async def salary_report_parse(request: Request, file: UploadFile = File(...)):
    """A payroll סרגל (PDF) -> employer cost per department with the
    foreign-worker deposit of each employee. Nothing is stored here: the
    page saves the report with /api/salary/report."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    data = await file.read()
    if not data.startswith(b"%PDF"):
        return Response("not a PDF file", status_code=400)
    if len(data) > 30_000_000:
        return Response("file too large", status_code=413)
    try:
        return sargel_parser.parse(data)
    except ValueError as e:
        return Response(str(e), status_code=422)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error reading PDF: {e}", status_code=500)


def _report_totals(data: dict) -> dict:
    """What a saved salary report adds up to -- the same sums as the page:
    employer cost of the employees in the report minus their foreign-worker
    deposit, plus the כוח אדם lines."""
    excluded = set((data or {}).get("excluded") or [])
    stations = {}

    def st(name):
        return stations.setdefault(name or "ללא סניף", {"cost": 0.0, "deposit": 0.0, "koach": 0.0, "count": 0})

    for d in ((data or {}).get("sargel") or {}).get("departments") or []:
        for e in d.get("employees") or []:
            if e.get("num") in excluded:
                continue
            s = st(d.get("name"))
            s["cost"] += float(e.get("total") or 0)
            s["deposit"] += float(e.get("deposit") or 0)
            s["count"] += 1
    for a in (data or {}).get("advances") or []:
        try:
            st(a.get("station"))["koach"] += float(a.get("amount") or 0)
        except (TypeError, ValueError):
            pass
    for s in stations.values():
        for k in ("cost", "deposit", "koach"):
            s[k] = round(s[k], 2)
        s["total"] = round(s["cost"] - s["deposit"] + s["koach"], 2)
    tot = {k: round(sum(s[k] for s in stations.values()), 2) for k in ("cost", "deposit", "koach", "total")}
    return {**tot, "stations": stations}


@app.get("/api/salary/report/summary")
def salary_report_summary(request: Request):
    """Totals of every saved salary report, for the cost chart at the top of
    the שכר page: {company: {month: totals}}. A month with no סרגל uploaded
    yet is left out."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        out = {}
        for company, month, data in salary_store.list_reports():
            if company not in _SALARY_COMPANIES or not (data or {}).get("sargel"):
                continue
            out.setdefault(company, {})[month] = _report_totals(data)
        return {"byCompany": out}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading reports: {e}", status_code=500)


@app.get("/api/salary/report")
def salary_report_get(request: Request, company: str, month: str):
    """The salary report (from the סרגל) of one company and month; stored in
    salary_sheets under "report-<company>"."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    if company not in _SALARY_COMPANIES or not _MONTH_RE.match(month or ""):
        return Response("bad company or month", status_code=400)
    try:
        key = f"report-{company}"
        row = salary_store.get_sheet(key, month)
        months = salary_store.list_months(key)
        prev = None
        if not row:
            # A new month starts with the exclusions of the latest earlier one.
            earlier = [m for m in months if m < month]
            if earlier:
                p = salary_store.get_sheet(key, earlier[-1])
                prev = (p or {}).get("data") or None
        return {"data": row["data"] if row else None, "months": months,
                "excluded_prev": (prev or {}).get("excluded") or []}
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading report: {e}", status_code=500)


@app.post("/api/salary/report")
async def salary_report_save(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    company, month, data = payload.get("company"), payload.get("month"), payload.get("data")
    if company not in _SALARY_COMPANIES or not _MONTH_RE.match(month or "") or not isinstance(data, dict):
        return Response("bad company, month or data", status_code=400)
    if len(str(data)) > 3_000_000:
        return Response("report too large", status_code=413)
    try:
        salary_store.save_sheet(f"report-{company}", month, data)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving report: {e}", status_code=500)
    return {"status": "saved"}


@app.get("/api/credits/list")
def credits_list(request: Request):
    """Open "מחכה לזיכוי" entries for the מנהלת חשבונות tab."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return invoice_store.list_open_credits()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading credits: {e}", status_code=500)


@app.post("/api/credits/create")
async def credits_create(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    supplier_domain = (payload.get("supplier_domain") or "").strip()
    if not supplier_domain:
        return Response("supplier_domain is required", status_code=400)
    amount = payload.get("amount")
    try:
        amount = float(amount) if amount not in (None, "") else None
    except (TypeError, ValueError):
        return Response("amount must be a number", status_code=400)
    try:
        new_id = invoice_store.create_credit(
            supplier_domain, (payload.get("invoice_number") or "").strip(),
            amount, (payload.get("note") or "").strip(),
        )
    except Exception as e:  # noqa: BLE001
        return Response(f"Error saving credit: {e}", status_code=500)
    return {"status": "created", "id": new_id}


@app.post("/api/credits/received/{credit_id}")
def credits_received(credit_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        invoice_store.mark_credit_received(credit_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating credit: {e}", status_code=500)
    return {"status": "updated"}


# What a pending credit may carry: photos (a damaged product, a short
# delivery) and PDFs. Served back only as these types.
_CREDIT_FILE_TYPES = {
    "image/jpeg", "image/png", "image/gif", "image/webp", "image/heic", "image/heif",
    "application/pdf",
}
_CREDIT_FILE_MAX_BYTES = 15 * 1024 * 1024


@app.post("/api/credits/note/{credit_id}")
async def credits_note(credit_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    try:
        invoice_store.update_credit_note(credit_id, (payload.get("note") or "").strip())
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating credit: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/credits/{credit_id}/files")
async def credits_add_files(credit_id: int, request: Request, files: list[UploadFile] = File(...)):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    added = []
    for f in files:
        data = await f.read()
        content_type = (f.content_type or "").lower()
        if data[:4] == b"%PDF":
            content_type = "application/pdf"
        if content_type not in _CREDIT_FILE_TYPES:
            return Response(f"סוג קובץ לא נתמך: {f.filename}", status_code=400)
        if not data or len(data) > _CREDIT_FILE_MAX_BYTES:
            return Response(f"הקובץ ריק או גדול מדי (עד 15MB): {f.filename}", status_code=400)
        try:
            added.append(invoice_store.add_credit_file(credit_id, f.filename, content_type, data))
        except Exception as e:  # noqa: BLE001
            return Response(f"Error saving file: {e}", status_code=500)
    return {"status": "uploaded", "ids": added}


@app.get("/api/credits/file/{file_id}")
def credits_file(file_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    found = invoice_store.get_credit_file(file_id)
    if not found:
        return Response("Not found", status_code=404)
    _, content_type, data = found
    if content_type not in _CREDIT_FILE_TYPES:
        content_type = "application/octet-stream"
    return Response(data, media_type=content_type,
                    headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"})


@app.post("/api/credits/file/delete/{file_id}")
def credits_file_delete(file_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        invoice_store.delete_credit_file(file_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting file: {e}", status_code=500)
    return {"status": "deleted"}


@app.post("/api/credits/delete/{credit_id}")
def credits_delete(credit_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        invoice_store.delete_credit(credit_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting credit: {e}", status_code=500)
    return {"status": "deleted"}


@app.post("/api/inventory/set-paid/{record_id}")
async def inventory_set_paid(record_id: int, request: Request):
    """The מנהלת חשבונות tab's שולם toggle -- {"paid": true|false}."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    try:
        invoice_store.update_paid(record_id, bool(payload.get("paid")))
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating paid status: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/inventory/check-now")
def inventory_check_now(request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        result = invoice_ingest.process_new_invoices()
        _record_scan_result("manual", result)
        return result
    except Exception as e:  # noqa: BLE001
        _record_scan_result("manual", {"exception": str(e)})
        return Response(f"Error checking for new invoices: {e}", status_code=500)


@app.get("/api/inventory/debug/last-scan")
def inventory_debug_last_scan(request: Request):
    """Temporary diagnostic (2026-09-28) -- see _last_invoice_scan's
    comment. Same login requirement as every other /api/inventory/*
    endpoint -- Kateryna opens this URL herself in her already-logged-in
    browser and sends what it shows, same as any other page here. Remove
    once the invoice-one.com/morning.co issue is found and fixed."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        by_supplier = invoice_store.count_by_supplier_and_status()
    except Exception as e:  # noqa: BLE001
        by_supplier = [{"error": str(e)}]
    return {**_last_invoice_scan, "by_supplier": by_supplier}


@app.post("/api/inventory/upload-pdf/{record_id}")
async def inventory_upload_pdf(record_id: int, request: Request, file: UploadFile = File(...)):
    """For a card saved without a PDF ("אין PDF"): Kateryna uploads the PDF
    herself and it's read exactly as if it had come with the email."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    record = invoice_store.get_record(record_id)
    if not record:
        return Response("Invoice record not found", status_code=404)
    if record.get("status") != "no_pdf_found":
        return Response("לחשבונית הזו כבר יש PDF", status_code=400)
    pdf_bytes = await file.read()
    if not pdf_bytes.startswith(b"%PDF"):
        return Response("הקובץ אינו PDF", status_code=400)
    try:
        invoice_ingest.fill_pdf_for_record(record, pdf_bytes, file.filename or f"{record_id}.pdf")
    except Exception as e:  # noqa: BLE001
        return Response(f"Error reading PDF: {e}", status_code=500)
    return {"status": "filled"}


@app.post("/api/inventory/reparse/{record_id}")
def inventory_reparse(record_id: int, request: Request):
    """Re-runs the line-item parser (and, if it's still blank, the
    invoice-number detector) against this invoice's already-stored
    raw_text/subject and original PDF, if we have it -- for records
    ingested before a parser fix (or bug), so she doesn't have to wait
    for/trigger a fresh Gmail fetch to pick it up."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    record = invoice_store.get_record(record_id)
    if not record:
        return Response("Invoice record not found", status_code=404)
    try:
        pdf_bytes = invoice_store.get_pdf_data(record_id)
        line_items = invoice_ingest.parse_line_items(
            record.get("supplier_domain") or "", record.get("raw_text") or "", pdf_bytes=pdf_bytes
        )
        invoice_store.update_line_items(record_id, line_items or None)
        # Only backfills a blank invoice_number (e.g. grow.security records
        # ingested before the עסקה-subject fallback existed) -- never
        # overwrites one she may have corrected by hand.
        guessed = invoice_ingest.guess_invoice_number(
            record.get("subject") or "", record.get("raw_text") or "", pdf_bytes=pdf_bytes
        )
        # Also replaces a wrongly stored SI number on a ביתן ספארק credit note
        # with its own CR number (the SI is the credited invoice's).
        if guessed and (not record.get("invoice_number")
                        or (guessed.startswith("CR") and record.get("invoice_number") != guessed)):
            invoice_store.update_invoice_number(record_id, guessed)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error reparsing invoice: {e}", status_code=500)
    return {"status": "reparsed", "item_count": len(line_items or [])}


@app.get("/api/inventory/search-catalog")
def inventory_search_catalog(request: Request, q: str = ""):
    """Live catalogue search backing the fix/resolve box in the review UI --
    lets her browse real product names (e.g. distinguishing '... TITANIUM
    14\"' from '... TITANIUM 16\"') instead of typing a barcode blind."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    q = (q or "").strip()
    if not q:
        return []
    try:
        return item_matcher.search_by_name(q, limit=10)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error searching catalog: {e}", status_code=500)


@app.post("/api/inventory/resolve-item/{record_id}/{item_index}")
async def inventory_resolve_item(record_id: int, item_index: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    resolved = bool(payload.get("resolved", True))
    try:
        invoice_store.update_line_item(record_id, item_index, {"resolved": resolved})
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating item: {e}", status_code=500)
    return {"status": "updated"}


def _item_mapping_key(line_items: list, index: int) -> str:
    """The item_mappings key to save a fix of line `index` under: the
    supplier's sku, the normalized description when the invoice prints no
    מק"ט, or "sku|description" when that sku repeats on this invoice for
    different products (see item_matcher.invoice_line_keys)."""
    keys = item_matcher.invoice_line_keys(line_items)[index]
    # Plain sku when it's unambiguous here, so the fix still applies to the
    # same product on invoices where its description is worded differently.
    return keys[-1] if keys else ""


def _apply_fix_to_other_open_invoices(supplier_domain: str, mapping_key: str,
                                      updates: dict, record_id: int, item_index: int) -> int:
    """A saved mapping used to only take effect on invoices ingested
    *after* the fix -- the same product on another invoice already sitting
    in the review list kept its old (wrong) match, so it looked like the
    correction hadn't been remembered at all (Kateryna 2026-10-26). Applies
    the same correction to every matching line on this supplier's other
    open invoices right away. Returns how many lines were updated."""
    if not mapping_key:
        return 0
    changed = 0
    for rec in invoice_store.list_open_records_for_supplier(supplier_domain):
        items = rec.get("line_items") or []
        touched = False
        for idx, (it, keys) in enumerate(zip(items, item_matcher.invoice_line_keys(items))):
            # Never onto other lines of the same invoice -- those are
            # separate lines by definition, even when they look alike.
            if rec["id"] == record_id:
                continue
            if mapping_key in keys:
                it.update(updates)
                touched = True
                changed += 1
        if touched:
            invoice_store.update_line_items(rec["id"], items)
    return changed


@app.post("/api/inventory/match-item/{record_id}/{item_index}")
async def inventory_match_item(record_id: int, item_index: int, request: Request):
    """Resolves a line item the automatic matcher couldn't confidently
    place: either Kateryna types/scans the Cash On Tab barcode of the
    correct product, or searches the catalogue by name and picks a result
    ("matched"), or marks it as never-to-be-entered ("skip"). The decision
    is also saved to item_mappings so the same product is never asked about
    again on future invoices. Normally keyed by the supplier's own sku, but
    some suppliers' invoices (e.g. אמפייר אס / grow.security) print no מק"ט
    at all -- for those the mapping is keyed by the normalized product
    description instead (item_matcher.description_key), so it's still
    remembered next time the same product name shows up on an invoice from
    that supplier, even with no stable code to key it on."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    action = payload.get("action")
    barcode = (payload.get("barcode") or "").strip()
    # True when she's confirming a product that isn't in our catalogue
    # snapshot at all (e.g. she just added it in Cash On Tab directly --
    # our cashontab_catalog.json is a point-in-time export of Items.xlsx
    # and doesn't see that until she re-sends an updated export).
    force = bool(payload.get("force"))

    record = invoice_store.get_record(record_id)
    if not record:
        return Response("Invoice record not found", status_code=404)
    items = record.get("line_items") or []
    if item_index < 0 or item_index >= len(items):
        return Response("Item index out of range", status_code=404)
    line_item = items[item_index]
    supplier_domain = record.get("supplier_domain") or ""
    # Clean in case this line item was stored before the bidi-mark fix --
    # keeps the mapping key consistent with what future (already-clean)
    # ingests will look up. Falls back to a description-derived key when
    # the supplier's invoice has no מק"ט at all (see item_matcher.
    # description_key), so there's always something stable to save a
    # reusable mapping under.
    mapping_key = _item_mapping_key(items, item_index)

    try:
        if action == "skip":
            if mapping_key:
                item_mapping_store.upsert_mapping(supplier_domain, mapping_key, "skip")
            updates = {
                "match_source": "skip", "needs_confirmation": False,
                "matched_code": None, "matched_barcode": None, "matched_name": None,
            }
            invoice_store.update_line_item(record_id, item_index, updates)
            also_updated = _apply_fix_to_other_open_invoices(
                supplier_domain, mapping_key, updates, record_id, item_index)
            return {"status": "updated", "match_source": "skip", "also_updated": also_updated}

        if action == "matched":
            if not barcode:
                return Response("barcode is required for action=matched", status_code=400)
            item = item_matcher.lookup(barcode)
            if not item and not force:
                # Doesn't exist in the catalogue snapshot -- ask her to
                # confirm it's a genuinely new product (not a typo) before
                # saving a mapping we can't verify against anything.
                return Response(
                    f'הברקוד "{barcode}" לא נמצא בקטלוג השמור (יתכן שהוספת את המוצר ישירות ב-Cash On Tab '
                    'ועדיין לא עדכנת אותי בקובץ מוצרים חדש) — אם זה נכון, לחצי "שמור בכל זאת".',
                    status_code=409,
                )
            catalog_code = item["code"] if item else barcode
            catalog_name = item["name"] if item else (line_item.get("description") or barcode)
            if mapping_key:
                item_mapping_store.upsert_mapping(
                    supplier_domain, mapping_key, "matched",
                    catalog_code=catalog_code, catalog_name=catalog_name,
                    notes=None if item else "force-saved: not in the cashontab_catalog.json snapshot at save time",
                )
            updates = {
                "match_source": "matched", "needs_confirmation": False,
                "matched_code": catalog_code, "matched_barcode": item.get("barcode") if item else barcode,
                "matched_name": catalog_name,
            }
            invoice_store.update_line_item(record_id, item_index, updates)
            also_updated = _apply_fix_to_other_open_invoices(
                supplier_domain, mapping_key, updates, record_id, item_index)
            return {"status": "updated", "match_source": "matched", "matched_name": catalog_name,
                    "also_updated": also_updated}

        return Response('action must be "matched" or "skip"', status_code=400)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error resolving item: {e}", status_code=500)


@app.get("/api/inventory/catalog-status")
def inventory_catalog_status(request: Request):
    """Shows when the catalogue was last synced from Cash On Tab, and how
    many products are loaded -- so the review UI can show her whether her
    latest export has actually been picked up."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        rows = catalog_store.get_catalog()
        synced_at = catalog_store.last_synced_at()
        return {
            "synced_from_db": bool(rows),
            "item_count": len(rows) if rows else item_matcher.catalog_size(),
            "last_synced_at": synced_at.isoformat() if synced_at else None,
        }
    except Exception as e:  # noqa: BLE001
        return Response(f"Error reading catalog status: {e}", status_code=500)


@app.post("/api/inventory/sync-catalog")
async def inventory_sync_catalog(request: Request):
    """Live catalogue refresh -- replaces the whole product list in one
    shot and makes it effective immediately (no redeploy). Body:
    {"items": [{"code", "barcode", "name", "active"}, ...]}. Used after
    Kateryna re-exports the product list from her own logged-in Cash On
    Tab session (via Claude in Chrome reading the export, or by her
    uploading a fresh Items.xlsx that gets converted to this shape)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return Response("Body must include a non-empty 'items' list", status_code=400)
    try:
        count = catalog_store.replace_catalog(items)
        item_matcher.reload()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error syncing catalog: {e}", status_code=500)
    return {"status": "synced", "item_count": count}


@app.get("/api/mappings/list")
def mappings_list(request: Request):
    """All confirmed supplier-sku -> Cash On Tab mappings, for the review
    page -- lets Kateryna see/fix/delete a learned match without having to
    wait for it to show up on a new invoice again."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        return item_mapping_store.list_mappings()
    except Exception as e:  # noqa: BLE001
        return Response(f"Error loading mappings: {e}", status_code=500)


@app.post("/api/mappings/update/{mapping_id}")
async def mappings_update(mapping_id: int, request: Request):
    """Edits an existing mapping in place (e.g. fixing a wrong catalog_code,
    or switching a row between matched/skip/new_pending). Body:
    {"action", "catalog_code", "catalog_name", "notes"}."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    action = payload.get("action")
    if action not in ("matched", "skip", "new_pending"):
        return Response('action must be "matched", "skip" or "new_pending"', status_code=400)
    catalog_code = (payload.get("catalog_code") or "").strip() or None
    catalog_name = (payload.get("catalog_name") or "").strip() or None
    notes = (payload.get("notes") or "").strip() or None
    if action == "matched" and not catalog_code:
        return Response("catalog_code is required when action is \"matched\"", status_code=400)
    try:
        updated = item_mapping_store.update_mapping_by_id(
            mapping_id, action, catalog_code=catalog_code, catalog_name=catalog_name, notes=notes,
        )
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating mapping: {e}", status_code=500)
    if not updated:
        return Response("Mapping not found", status_code=404)
    return {"status": "updated"}


@app.post("/api/mappings/delete/{mapping_id}")
def mappings_delete(mapping_id: int, request: Request):
    """Removes a learned mapping entirely -- the next invoice with this
    supplier sku will go back to being flagged for review from scratch."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        item_mapping_store.delete_mapping(mapping_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting mapping: {e}", status_code=500)
    return {"status": "deleted"}


@app.post("/api/inventory/mark/{record_id}")
async def inventory_mark(record_id: int, request: Request):
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    payload = await request.json()
    status = payload.get("status", "ok")
    note = payload.get("note")
    try:
        invoice_store.update_status(record_id, status, note)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error updating record: {e}", status_code=500)
    return {"status": "updated"}


@app.post("/api/inventory/delete/{record_id}")
def inventory_delete(record_id: int, request: Request):
    """Removes an invoice card from the מלАי review list -- for ones she
    doesn't need there (duplicates, irrelevant, already handled another
    way). Hidden rather than deleted, so the next mail check never brings
    it back (see invoice_store.delete_record)."""
    unauthorized = _require_api_auth(request)
    if unauthorized:
        return unauthorized
    try:
        invoice_store.delete_record(record_id)
    except Exception as e:  # noqa: BLE001
        return Response(f"Error deleting record: {e}", status_code=500)
    return {"status": "deleted"}


@app.get("/health")
def health():
    return {"status": "alive"}
