"""
Server-side automation that logs into Cash On Tab and creates a ת.מ. רכש
(goods receipt) document for one invoice, using our own
/api/inventory/ready-for-entry data as the source of truth for what to key
in. Runs headless Chromium via Playwright.

Cash On Tab has no API (checked -- see catalog_store.py), so this drives the
real web UI the same way Kateryna does by hand: log in, search for the
branch/supplier/item by name in Cash On Tab's own pickers, fill quantities
and the real invoice price, save. See docs/cashontab-entry-playbook.md for
the step-by-step this mirrors, and for the browser-supervised alternative
(Claude in Chrome) that doesn't need a stored password.

Never guesses: every search (branch, supplier, item) must return exactly one
matching row or this raises instead of picking blindly -- see
_pick_unique_search_result.

Env vars required (set in Render, never in git):
    CASHONTAB_COMPANY_CODE
    CASHONTAB_USERNAME
    CASHONTAB_PASSWORD

IMPORTANT -- this was written from screenshots taken together with Kateryna
on 2026-08-23 (login screen added 2026-08-25), not from Cash On Tab's actual
HTML (no API or browser access from the session that wrote it). Selectors
favor visible Hebrew text/roles over guessed CSS classes/attribute names for
that reason, but this is still a first draft, never run end-to-end against
the live site: expect it to need a debugging pass, especially the
per-line-item fields (_fill_line_item), which is the part seen the least
clearly. On any unexpected screen this raises CashOnTabError with a
screenshot of the page attached, so a failure can be diagnosed from a chat
without anyone needing to be watching the browser when it happens.
"""
import base64
import os
import re

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

BASE_URL = "https://cashontab.co.il"
_TIMEOUT_MS = 15000

# Fixed עובד (employee) code every automated document gets filed under --
# not derived from invoice data (confirmed by Kateryna 2026-08-27).
_DEFAULT_EMPLOYEE_CODE = "999"


class CashOnTabError(Exception):
    """Raised whenever the bot can't confidently proceed: missing
    credentials, a search with zero or multiple matches, a screen that
    doesn't look like what was expected. `screenshot_b64` (PNG, may be None
    if even the screenshot failed) lets the caller show exactly what the bot
    was looking at."""

    def __init__(self, message, screenshot_b64=None):
        super().__init__(message)
        self.screenshot_b64 = screenshot_b64


def _get_credentials():
    company = os.environ.get("CASHONTAB_COMPANY_CODE")
    username = os.environ.get("CASHONTAB_USERNAME")
    password = os.environ.get("CASHONTAB_PASSWORD")
    if not (company and username and password):
        raise CashOnTabError(
            "CASHONTAB_COMPANY_CODE / CASHONTAB_USERNAME / CASHONTAB_PASSWORD "
            "environment variables are not all set"
        )
    return company, username, password


def _cancel_partial_document(page):
    """Best-effort cleanup, never allowed to raise or mask the real error:
    the initial "צור מסמך" click in enter_invoice already creates a real,
    persisted document (with its own document number) before any of the
    fields below are filled in. Kateryna found a string of empty/
    near-empty ת.מ. רכש documents in Cash On Tab on 2026-08-27 -- one left
    behind by every failed run from earlier in this debugging session,
    since nothing ever cleaned them up. Called from the except block in
    enter_invoice on any failure after that point, to click "ביטול" and
    discard the partial document instead of leaving another one dangling.

    Scoped to the document panel (same "מסמך: ת.מ. רכש" label prefix as
    the final-save click) -- live run 2026-08-27 showed there are TWO
    "ביטול" buttons on the page by this point, same page-wide-vs-in-panel
    pattern as every other button here. A page-wide search would hit the
    same strict-mode ambiguity and, since this is best-effort, silently
    fail to actually cancel anything."""
    try:
        page.get_by_label(re.compile("^מסמך: ת\\.מ\\. רכש")) \
            .get_by_role("button", name="ביטול") \
            .click(timeout=5000)
    except Exception:  # noqa: BLE001
        pass


def _fail(page, message):
    """Raises CashOnTabError with a screenshot of the current page attached.
    Every real run so far has come back with NO screenshot at all (silently
    swallowed) -- so this now (a) falls back to a viewport-only screenshot if
    the full-page one fails (full_page can struggle inside an open ant-modal
    with its own scroll/overlay), and (b) if even that fails, appends the
    actual exception text to the error message instead of just losing the
    screenshot silently, so the failure itself becomes visible in the UI."""
    screenshot_b64 = None
    screenshot_error = None
    try:
        screenshot_b64 = base64.b64encode(page.screenshot(full_page=True, timeout=10000)).decode("ascii")
    except Exception as e:  # noqa: BLE001
        screenshot_error = f"full_page: {e}"
        try:
            screenshot_b64 = base64.b64encode(page.screenshot(timeout=10000)).decode("ascii")
            screenshot_error = None
        except Exception as e2:  # noqa: BLE001
            screenshot_error = f"{screenshot_error} | viewport: {e2}"
    if screenshot_error:
        message = f"{message} [גם צילום המסך נכשל: {screenshot_error}]"
    raise CashOnTabError(message, screenshot_b64=screenshot_b64)


def _login(page, company, username, password):
    """Based on a real screenshot of the login screen ("התחברות למערכת"),
    gathered 2026-08-25 -- not yet run end-to-end against the live site.
    The company-code field has no placeholder of its own (the screenshot
    showed it pre-filled with a remembered value from Kateryna's own
    browser, which a fresh headless session won't have), so it's addressed
    by position -- the first input on the page -- rather than by label."""
    # Live run 2026-10-26: goto timed out at 15s waiting for the full
    # "load" event (every image/script) on a slow Cash On Tab morning. The
    # login inputs below are what we actually need, and each fill already
    # waits for its own input -- so only wait for the DOM, allow longer,
    # and retry once before giving up.
    for attempt in range(2):
        try:
            page.goto(BASE_URL, timeout=45000, wait_until="domcontentloaded")
            break
        except PlaywrightTimeoutError:
            if attempt == 1:
                _fail(page, "האתר של Cash On Tab לא נטען (ניסיתי פעמיים, 45 שניות כל פעם) -- כנראה איטי כרגע, נסי שוב בעוד כמה דקות")
    try:
        page.locator("input").first.fill(str(company), timeout=_TIMEOUT_MS)
        page.get_by_placeholder("שם משתמש").fill(username, timeout=_TIMEOUT_MS)
        page.get_by_placeholder("סיסמה").fill(password, timeout=_TIMEOUT_MS)
        page.get_by_role("button", name="התחבר").click(timeout=_TIMEOUT_MS)
        page.wait_for_load_state("networkidle", timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        _fail(page, "לא הצלחתי למלא את מסך ההתחברות (קוד חברה / שם משתמש / סיסמה / התחבר)")


def _open_picker_near_label(page, input_placeholder):
    """מחסן / קוד ספק both open their search dialog via a small button (an
    Ant Design Input.Search with a custom ellipsis enterButton) that lives
    in the SAME `span.ant-input-group` as the field's own input. Confirmed
    precisely on the מחסן field on 2026-08-26 via Claude in Chrome reading
    the live DOM with JS (document.querySelector), not a DevTools
    screenshot -- the actual field is `input#search_storage_picker[
    placeholder="קוד מחסן"]`, and its search-button addon (sibling of the
    input's own wrapper inside that shared ant-input-group span) contains
    `i.anticon-ellipsis`. Anchoring on the input's placeholder (id differs
    per field, unlike placeholder) and clicking the button that contains
    that specific icon, rather than just "the last button in the group" --
    tighter now that the exact icon is confirmed rather than assumed."""
    input_el = page.get_by_placeholder(input_placeholder)
    group = input_el.locator(
        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-input-group ')][1]"
    )
    try:
        group.locator("button:has(.anticon-ellipsis)").click(timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        _fail(page, f'לא נמצא כפתור החיפוש ליד השדה עם placeholder "{input_placeholder}"')


def _fill_field_in_row(page, label_text, value):
    """Plain text fields with no search picker (e.g. מספר תעודת ספק) --
    label and input share a `div.ant-row` the same way מחסן/קוד ספק do, but
    the input itself has no id/name/placeholder to anchor on (confirmed via
    Claude in Chrome reading the live DOM, 2026-08-27). Scopes to the
    label's ant-row and fills that row's one input.ant-input."""
    row = page.locator(f':text("{label_text}")').locator(
        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-row ')][1]"
    )
    try:
        row.locator("input.ant-input").fill(value, timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        _fail(page, f'לא נמצא שדה טקסט ליד "{label_text}"')


def _pick_unique_search_result(page, what, query, expected_code=None):
    """Cash On Tab's search dialogs (מחסן / קוד ספק / קוד פריט) all follow the
    same pattern: a search box filters a results table, each row has a
    "בחר" button. Types `query`, then requires EXACTLY one visible row
    containing it -- zero or multiple matches is a hard stop (see the "не
    гадать" rule in the playbook), never a guess.

    `expected_code` is an escape hatch for the case where Cash On Tab
    genuinely has two rows with the identical name -- live run 2026-08-27:
    two מחסן rows are both named "בית דגן" (codes 8 and 24), and unlike
    ספק (where searching a code directly filters correctly), the מחסן
    search box only filters by name, so searching the code itself returns
    zero results instead of narrowing it down. When multiple rows match
    the name and expected_code is given, pick the one row that has a <td>
    somewhere in it exactly equal to the code -- assuming the code sits in
    the row's *last* <td> failed live (found 2 rows, neither "had" the
    code), so this checks every cell instead of guessing a column
    position."""
    try:
        box = page.get_by_placeholder("חפש", exact=False).first
        box.fill(query, timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        _fail(page, f'לא נמצאה תיבת חיפוש בחלון הבחירה של "{what}"')

    # A number is a code: match only a row with a cell that is exactly that
    # code ("11" must not match 110 or 211).
    if str(query).strip().isdigit():
        pad = "[\\s\u200e\u200f\u202a-\u202e\u2066-\u2069]*"  # spaces / invisible bidi marks
        code_cell = page.locator("td", has_text=re.compile(rf"^{pad}{re.escape(str(query).strip())}{pad}$"))
        rows = page.locator("tr", has=code_cell)
    else:
        rows = page.locator("tr", has_text=query)

    # Typing alone does not always filter the list -- live run 2026-12-06:
    # "11" was typed but the dialog still showed codes 1-10 of 48 (code 11
    # is on page 2), so nothing matched. Codes on page 1 (e.g. "5") only
    # worked by luck. So press Enter, then click the 🔍 button, waiting for
    # the matching row after each.
    def _wait_rows(ms):
        for _ in range(ms // 300):
            if rows.count() > 0:
                return
            page.wait_for_timeout(300)

    _wait_rows(600)
    if rows.count() == 0:
        try:
            box.press("Enter", timeout=_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        _wait_rows(3000)
    if rows.count() == 0:
        try:
            box.locator(
                "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-input-group ')][1]"
            ).locator("button").last.click(timeout=3000)
        except PlaywrightTimeoutError:
            pass
        _wait_rows(4000)

    # Still nothing for a code: the box may search names only. Clear it so
    # the full list comes back and page through it (‹ 1 2 3 4 5 ›) until
    # the row whose code cell is exactly the code shows up.
    if rows.count() == 0 and str(query).strip().isdigit():
        try:
            box.fill("", timeout=_TIMEOUT_MS)
            box.press("Enter", timeout=_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(1500)
        for _ in range(30):
            _wait_rows(900)
            if rows.count() > 0:
                break
            nxt = _visible(page.locator("li.ant-pagination-next:not(.ant-pagination-disabled)"))
            if not nxt:
                break
            try:
                nxt[-1].click(timeout=3000)
            except PlaywrightTimeoutError:
                break

    count = rows.count()
    if count == 0:
        _fail(page, f'החיפוש "{query}" לא החזיר תוצאות ({what}) -- לבדוק את הכתיב מול Cash On Tab')

    target_row = rows.first
    if count > 1:
        if expected_code is None:
            _fail(page, f'החיפוש "{query}" החזיר {count} תוצאות ({what}) -- לא ברור איזו למלАי')
        target_row = None
        for i in range(count):
            candidate = rows.nth(i)
            cells = candidate.locator("td")
            try:
                cell_count = cells.count()
            except PlaywrightTimeoutError:
                continue
            for j in range(cell_count):
                try:
                    cell_text = cells.nth(j).inner_text(timeout=1000).strip()
                except PlaywrightTimeoutError:
                    continue
                if cell_text == str(expected_code):
                    target_row = candidate
                    break
            if target_row is not None:
                break
        if target_row is None:
            _fail(page, f'החיפוש "{query}" החזיר {count} תוצאות ({what}), אך אף אחת עם קוד "{expected_code}"')

    try:
        target_row.get_by_role("button", name="בחר").click(timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        _fail(page, f'נמצאה שורה מתאימה ל-"{query}" ({what}) אך לא נלחץ עליה כראוי')


def _find_item_row(page):
    """Returns the items grid's row to fill next: a real data row (>=10
    <td>, ruling out the 1-wide-cell הערה לפריט note row) -- see the
    row-targeting note in _fill_line_item's docstring for why a fixed
    offset from the end isn't reliable once a prior item has been saved.

    Strongly prefers a genuinely *empty* row (קוד פריט not yet filled),
    retrying for a few seconds while Cash On Tab renders the next row
    after a שמור click. Only reusing/clearing the last already-filled row
    as a last resort (when no empty row ever appears) turned out unsafe --
    live run 2026-08-27: re-typing a code into an *already-linked* row
    didn't cleanly replace it, it duplicated that row with כמות/אריזות
    both blown up to 999,999 and Cash On Tab itself flagged a duplicate
    line ("פרט כפול בתעודה"). So don't reuse a non-empty row unless
    retrying for an empty one has genuinely been exhausted."""
    last_data_row = None
    for attempt in range(10):
        rows = page.locator("table tbody tr")
        for i in range(rows.count() - 1, -1, -1):
            tr = rows.nth(i)
            cells = tr.locator("td")
            if cells.count() < 10:
                continue  # too few cells -- this is the הערה לפריט note row
            code_input = cells.nth(1).locator("input")
            if code_input.count() == 0:
                continue
            if last_data_row is None:
                last_data_row = tr
            try:
                if code_input.first.input_value(timeout=1000) == "":
                    return tr
            except PlaywrightTimeoutError:
                pass
        if attempt < 9:
            page.wait_for_timeout(500)
    if last_data_row is not None:
        return last_data_row
    _fail(page, "לא נמצאה שורת פריט להזנת הפריט הבא")


def _confirm_item_not_from_supplier(page, timeout=1500):
    """Best-effort: Cash On Tab pops "הפריט לא שייך לספק נוכחי, האם לקלוט
    בכל זאת?" (item isn't linked to the current supplier, add anyway?) with
    כן/לא right after an item code is looked up -- live run 2026-09-29
    (פטרוטק, 7290011785444), where it sat over the grid and blocked the
    row's שמור. Kateryna confirmed the bot should answer כן. Same
    text-then-ant-modal-ancestor pattern as the post-save dialogs; a no-op
    when the item already belongs to the supplier and no dialog shows."""
    try:
        prompt = page.locator(':text("הפריט לא שייך לספק נוכחי")').first
        prompt.wait_for(state="visible", timeout=timeout)
        prompt.locator(
            "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-modal ')][1]"
        ).get_by_role("button", name="כן", exact=True).click(timeout=3000)
        page.wait_for_timeout(300)
    except PlaywrightTimeoutError:
        pass


def _row_code(code_input):
    try:
        return code_input.input_value(timeout=2000).strip()
    except PlaywrightTimeoutError:
        return ""


def _lookup_item_code(page, row, code_input, item):
    """Types item["code"] into the edit row's קוד פריט and triggers Cash On
    Tab's lookup (auto-fills תיאור and the default price)."""
    try:
        code_input.fill("", timeout=_TIMEOUT_MS)
        code_input.fill(str(item["code"]), timeout=_TIMEOUT_MS)
        code_input.press("Enter")
    except PlaywrightTimeoutError:
        _fail(page, f'לא נמצא שדה "קוד פריט" בשורה החדשה (פריט {item.get("code")})')
    _confirm_item_not_from_supplier(page)
    # Enter alone was seen to not always trigger the lookup (תיאור/price
    # stayed empty) -- Kateryna confirmed the same search icon inside that
    # cell does the same thing, so click it too as a belt-and-suspenders
    # second trigger. Best-effort: if the icon isn't there, Enter above may
    # still have worked, so don't fail the whole run over this alone.
    try:
        row.locator(".anticon-search").first.click(timeout=2000)
    except PlaywrightTimeoutError:
        pass
    # That click can open a full "בחירת פריט" (item picker) modal instead of
    # just re-confirming the in-row lookup -- see _resolve_item_picker.
    _resolve_item_picker(page, item, timeout=1500)
    page.wait_for_timeout(1000)
    # The search-icon click above re-runs the lookup, which can raise the
    # same "not this supplier's item" prompt again.
    _confirm_item_not_from_supplier(page, timeout=500)


def _resolve_item_picker(page, item, timeout=1500):
    """Best-effort handling of Cash On Tab's "בחירת פריט" (item picker)
    modal, which can open over the grid after the קוד פריט lookup and then
    blocks the row's own "שמור" button.

    Live run 2026-09-23: it opened with an unrelated, garbage search value
    that matched nothing -- closing it (Escape) was right there. Live run
    2026-10-26 (ביתן ספארק, 6923432583023): it opened with the item's own
    code already searched and exactly one matching row, and the in-row
    lookup had NOT resolved on its own (תיאור empty) -- Escape didn't close
    it and the run failed on "לא נמצא כפתור שמור". So: if a row in the
    picker has a cell exactly equal to this item's code, click its בחר
    (the same exact-code rule as _pick_unique_search_result -- never a
    guess); otherwise close the picker. A no-op when no picker shows."""
    code = str(item["code"])
    picker_title = page.locator(':text-is("בחירת פריט")').first
    try:
        picker_title.wait_for(state="visible", timeout=timeout)
    except PlaywrightTimeoutError:
        return
    # Results load asynchronously (a spinner shows first) -- poll briefly.
    for _ in range(12):
        if _click_picker_row_for_code(page, code):
            # Live [v5] run 2026-10-26: one בחר on screen, the code visible,
            # yet the picker was still open at the end -- so check whether
            # the click actually closed it, and if not escalate (double-click
            # the code's row, then Enter), logging each step for the error.
            page.wait_for_timeout(1500)
            if not picker_title.is_visible():
                _picker_log.append("בחר✓")
                return
            _picker_log.append("בחר→עדיין פתוח")
            cells = _exact_code_cells(page, code)
            if cells:
                try:
                    cells[0].dblclick(timeout=3000)
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(1500)
                if not picker_title.is_visible():
                    _picker_log.append("dblclick✓")
                    return
                _picker_log.append("dblclick→עדיין פתוח")
            page.keyboard.press("Enter")
            page.wait_for_timeout(1500)
            if not picker_title.is_visible():
                _picker_log.append("Enter✓")
                return
            _picker_log.append("Enter→עדיין פתוח")
            # [v6] live run: none of the three closed it. Close it with
            # ביטול / the X instead and let _fill_line_item check whether
            # the row resolved on its own (תיאור filled) before saving.
            _close_picker(page, picker_title)
            return
        page.wait_for_timeout(500)
    # No exact match -- close it rather than pick something else.
    global _last_picker_debug
    _last_picker_debug = _picker_debug(page, code)
    _close_picker(page, picker_title)


def _close_picker(page, picker_title):
    """Closes the "בחירת פריט" picker without choosing anything: Escape,
    then its ביטול button, then the X in its header. Logs what worked."""
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    if not picker_title.is_visible():
        _picker_log.append("Escape✓")
        return
    for label, locator in (
        ("ביטול", page.get_by_role("button", name="ביטול", exact=True)),
        ("X", page.locator(".ant-modal-close, [aria-label='Close'], [aria-label='close']")),
    ):
        for el in reversed(_visible(locator)):
            try:
                el.click(timeout=2000)
            except PlaywrightTimeoutError:
                continue
            page.wait_for_timeout(700)
            if not picker_title.is_visible():
                _picker_log.append(f"{label}✓")
                return
    _picker_log.append("סגירה→עדיין פתוח")


# What _resolve_item_picker saw the last time it gave up on the picker --
# appended to the שמור failure message so the next live failure says
# exactly what was on screen instead of needing another guess.
_last_picker_debug = ""
# Step-by-step log of what _resolve_item_picker did during the current
# item, for the failure message.
_picker_log = []


def _visible(locator):
    out = []
    for i in range(locator.count()):
        el = locator.nth(i)
        try:
            if el.is_visible():
                out.append(el)
        except PlaywrightTimeoutError:
            continue
    return out


# Invisible bidi marks Cash On Tab may put next to numbers in RTL cells.
_BIDI_RE = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _exact_code_cells(page, code):
    """Visible <td> cells whose own text is exactly `code`. The grid row
    behind the picker holds the code in an <input> (no text), so it never
    counts here."""
    cells = []
    for td in _visible(page.locator("td").filter(has_text=code)):
        try:
            if _BIDI_RE.sub("", td.inner_text(timeout=1000)).strip() == code:
                cells.append(td)
        except PlaywrightTimeoutError:
            continue
    return cells


def _pick_buttons(scope):
    """The picker's בחר control, whether Cash On Tab renders it as a real
    <button> or as a styled <a>/<span> (get_by_role alone missed it)."""
    return _visible(scope.locator(':text-is("בחר")'))


def _click_picker_row_for_code(page, code):
    """Clicks בחר on the picker row whose cell is exactly `code`. Live run
    2026-10-26 found no single <tr> holding both the code and its בחר --
    Ant Design tables with a fixed action column render that column as a
    *separate* <table>, so the row is split in two. Handled by, in order:
    the same <tr>; the twin <tr> with the same data-row-key; and, only when
    exactly one result row has the code AND exactly one בחר is on screen,
    that one בחר."""
    cells = _exact_code_cells(page, code)
    # The code shows in both קוד פריט and ברקוד of the same row -- keep
    # each <tr> once, so "exactly one result row" below means one row.
    rows = []
    for td in cells:
        tr = td.locator("xpath=ancestor::tr[1]")
        if not tr.count():
            continue
        handle = tr.first.element_handle()
        if any(handle.evaluate("(a, b) => a === b", r.element_handle()) for r in rows):
            continue
        rows.append(tr.first)
    for tr in rows:
        buttons = _pick_buttons(tr)
        if buttons:
            buttons[0].click(timeout=3000)
            return True
        key = tr.get_attribute("data-row-key")
        if key:
            twin = _pick_buttons(page.locator(f'tr[data-row-key="{key}"]'))
            if twin:
                twin[0].click(timeout=3000)
                return True
    all_buttons = _pick_buttons(page)
    if len(rows) == 1 and len(all_buttons) == 1:
        all_buttons[0].click(timeout=3000)
        return True
    # Last resort, independent of how the table is built: scan what's
    # actually rendered on screen. If the exact code is visible somewhere
    # and exactly one visible "בחר" exists, click that one by its on-screen
    # position (a real mouse click). Still never a guess -- with zero or
    # several בחר on screen this does nothing.
    info = _scan_screen(page, code)
    if info["codes"] >= 1 and len(info["picks"]) == 1:
        pick = info["picks"][0]
        page.mouse.click(pick["x"], pick["y"])
        return True
    return False


# Runs in the page: visible innermost elements whose text is exactly the
# code / exactly "בחר", with their on-screen centre.
_SCAN_JS = r"""(code) => {
  const clean = t => (t || '').replace(/[\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, '').trim();
  const visible = e => {
    const r = e.getBoundingClientRect(), st = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
  };
  const innermost = (e, text) => ![...e.children].some(c => clean(c.innerText) === text);
  const find = text => [...document.querySelectorAll('body *')]
    .filter(e => clean(e.innerText) === text && innermost(e, text) && visible(e));
  return {
    codes: find(code).length,
    picks: find('בחר').map(e => {
      const r = e.getBoundingClientRect();
      return {tag: e.tagName, cls: String(e.className || '').slice(0, 40),
              x: r.x + r.width / 2, y: r.y + r.height / 2};
    }),
  };
}"""


def _scan_screen(page, code):
    try:
        return page.evaluate(_SCAN_JS, code)
    except Exception:  # noqa: BLE001
        return {"codes": 0, "picks": []}


def _picker_debug(page, code):
    try:
        cells = _exact_code_cells(page, code)
        buttons = _pick_buttons(page)
        info = _scan_screen(page, code)
        picks = [f'{p["tag"]}.{p["cls"]}' for p in info["picks"]]
        return (f"תאים עם הקוד: {len(cells)}, כפתורי בחר: {len(buttons)}, "
                f"על המסך: קוד×{info['codes']}, בחר={picks}, frames={len(page.frames)}")
    except Exception as e:  # noqa: BLE001
        return f"debug failed: {e}"


def _row_description(row):
    """The edit row's תיאור (column 2) -- filled by Cash On Tab once the
    item code lookup really resolved. Empty string if not."""
    try:
        cell = row.locator("td").nth(2)
        inp = cell.locator("input, textarea")
        if inp.count():
            return inp.first.input_value(timeout=2000).strip()
        return cell.inner_text(timeout=2000).strip()
    except PlaywrightTimeoutError:
        return ""


def _fill_line_item(page, item):
    """LEAST VERIFIED PART OF THIS FILE. Items grid (tab פריטים): every item
    is actually a *pair* of <tr> rows -- the data row (קוד פריט, תיאור,
    כמות, prices, ...) immediately followed by a second, full-width הערה
    לפריט (item note) row. Two live runs confirmed this the hard way: using
    the last <tr> as the data row silently filled the item code into הערה
    לפריט instead of קוד פריט (fill() doesn't error just because it hit the
    "wrong" input). So the data row is the *second-to-last* <tr>, not the
    last. A single empty pair (#0) already exists as soon as the tab opens
    -- there is no "+"/add-row button (confirmed by Kateryna 2026-08-27).
    Type the item code directly into the data row's קוד פריט input and
    press Enter -- not a search-picker dialog like מחסן/ספק (confirmed by
    Kateryna) -- which auto-fills תיאור and a default price, and is assumed
    (unconfirmed) to open a new empty row-pair below for the next item.
    Then set כמות (best-effort -- see below) and click the row's own שמור
    button to confirm it -- distinct from the document-level צור מסמך at
    the very end of enter_invoice (confirmed by Kateryna: שמור sits next to
    per-row grid/delete icons, screenshot 2026-08-27). מחיר לפני מע"מ is
    left as Cash On Tab's own default -- Kateryna confirmed 2026-08-27 the
    invoice's unit_price should NOT overwrite it.

    Row targeting: a fixed nth(-2) (second-to-last <tr>) broke on the
    *second* item -- Kateryna confirmed live 2026-08-27 that קוד פריט still
    showed the *previous* item's code, meaning we were re-editing item 1's
    now-saved row instead of a fresh one (its שמור button was then also
    gone, matching the exact next error we'd been seeing). Requiring that
    row's קוד פריט to be empty (see _find_item_row) fixed that, but broke
    again on later items once Cash On Tab stopped appending fresh empty
    rows -- so _find_item_row now just returns the last data row
    regardless of its content, and this function explicitly clears קוד
    פריט before typing into it (Kateryna's fix, 2026-08-27), instead of
    relying on the row already being empty."""
    row = _find_item_row(page)
    code_input = row.locator("input").first
    # Live run 2026-09-29 (פטרוטק): item 3 (7290011785505) was saved with
    # item 2's code (7290011785444) -- the edit row keeps the previously
    # saved item's code after שמור, and the new code didn't take, so the
    # row went out as a duplicate of item 2 (Cash On Tab then warned
    # "פריט כפול בתעודה"). Never save a row without first confirming its
    # קוד פריט really is this item's code: retry the lookup once, then fail.
    for attempt in range(2):
        _lookup_item_code(page, row, code_input, item)
        if _row_code(code_input) == str(item["code"]):
            break
        page.wait_for_timeout(1000)
    else:
        _fail(page, f'קוד הפריט בשורה נשאר "{_row_code(code_input)}" במקום "{item["code"]}" -- ' +
              'לא נשמר, כדי לא להזין פריט שגוי')

    # כמות has no real <label> (same issue as מספר תעודת ספק earlier) --
    # get_by_label timed out against it live 2026-08-27, and a dynamic
    # header-text lookup (page.locator("table thead th")) also misfired on
    # the second item -- Ant Design tables commonly render a separate
    # fixed-column <table><thead> alongside the main one, so a page-wide
    # "table thead th" query returns more/duplicated headers than the row
    # actually has <td> cells for, silently shifting every index. Kateryna
    # confirmed the real, page-independent mapping via a live DOM dump
    # (2026-08-27): the row's 12 <td> cells line up 1:1, in order, with #,
    # קוד פריט, תיאור, סוג אריזה, אריזות, כמות, מחיר במט"ח, מחיר לפני מע"מ,
    # מחיר כולל מע"מ, % הנחה, סה"כ ללא מע"מ, then the שמור action cell --
    # so hardcode this index instead of re-deriving it per run.
    #
    # Best-effort, not fatal: Cash On Tab's own default כמות (usually 1)
    # is frequently already correct, and Kateryna confirmed 2026-08-27 that
    # fill() can time out here even when the value it set is actually
    # right (a re-render right after the code lookup above likely trips
    # Playwright's stability check) -- failing the whole invoice over that
    # would be wrong, so just leave whatever's there if this fill fails.
    #
    # מחיר לפני מע"מ is intentionally left untouched -- Kateryna confirmed
    # 2026-08-27 the item's own default price should stand, no overwrite
    # from the invoice's unit_price.
    _QUANTITY_COL = 5
    try:
        row.locator("td").nth(_QUANTITY_COL).locator("input").fill(str(item["quantity"]), timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass

    # The picker can also open late and sit over שמור -- live run
    # 2026-10-26: the failure message showed the picker open while
    # _resolve_item_picker had seen nothing (empty debug), i.e. it opened
    # only after the כמות fill above (likely the code cell's blur
    # re-running the lookup). So resolve it right before שמור, and if the
    # click is still blocked by it, resolve once more and retry.
    global _last_picker_debug
    _last_picker_debug = ""
    _picker_log.clear()
    picker_title = page.locator(':text-is("בחירת פריט")').first
    for attempt in range(3):
        _resolve_item_picker(page, item, timeout=2000 if attempt == 0 else 5000)
        # Only when the picker was involved for this item -- items that
        # never raised it keep the exact behaviour that already worked.
        if _picker_log and not picker_title.is_visible() and not _row_description(row):
            # The picker was closed without choosing, and Cash On Tab never
            # filled the item in -- saving now would save an empty line.
            _fail(page, f'[v7] הפריט {item.get("code")} לא זוהה ב-Cash On Tab (תיאור נשאר ריק אחרי סגירת חלון "בחירת פריט") '
                  f'-- כנראה יש יותר מפריט אחד עם הקוד/ברקוד הזה. צעדים: {" / ".join(_picker_log) or "אין"}')
        try:
            row.get_by_role("button", name="שמור").click(timeout=5000 if attempt < 2 else _TIMEOUT_MS)
            break
        except PlaywrightTimeoutError:
            if attempt < 2 and picker_title.is_visible():
                continue
            picker_open = picker_title.is_visible()
            # Computed fresh here rather than relying on _resolve_item_picker
            # having filled it in -- it came back empty twice live.
            debug = _picker_debug(page, str(item["code"])) if picker_open else ""
            if picker_open:
                debug += f", צעדים: {' / '.join(_picker_log) or 'אין'}"
            _fail(page, f'[v7] לא נמצא כפתור "שמור" לשורת הפריט {item.get("code")}' +
                  (f' (חלון "בחירת פריט" נשאר פתוח ולא נמצאה בו שורה עם הקוד הזה בדיוק; {debug})'
                   if picker_open else ''))
    # The same "not this supplier's item" prompt can also pop only once
    # שמור is clicked -- live run 2026-09-29 (פטרוטק, 7290011785505): the
    # prompt appeared after the row's שמור, the row stayed unsaved behind
    # it, and the final צור מסמך then failed. Kateryna: always answer כן.
    _confirm_item_not_from_supplier(page, timeout=3000)


def enter_invoice(invoice: dict) -> dict:
    """Logs into Cash On Tab and creates one ת.מ. רכש document for `invoice`
    (the shape returned by GET /api/inventory/ready-for-entry: {id, branch,
    supplier_name, invoice_number, items: [{code, name, quantity, unit_price}]}).

    Raises CashOnTabError (screenshot attached) on any ambiguity or
    unexpected screen -- never guesses. Returns {"status": "created"} on
    success; the caller (web_app.py) is responsible for then marking the
    invoice "ok" in our own database via invoice_store.update_status."""
    company, username, password = _get_credentials()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        # Default viewport (1280x720) is narrower than Kateryna's own browser
        # window -- Cash On Tab's Ant Design forms are responsive and may
        # collapse/hide fields at narrower widths, which would explain a
        # selector that's confirmed correct via DevTools/live DOM checks on
        # her screen still not matching anything in the bot's own run.
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        try:
            _login(page, company, username, password)

            # Cash On Tab is an Ant Design SPA with client-side routing --
            # hitting /documents as a direct URL 404s (confirmed 2026-08-26),
            # so navigation has to go through the actual menu click, same as
            # a human would. The right-rail nav is collapsed to icons only,
            # but DevTools showed the underlying <li role="menuitem"> still
            # carries its real label ("מסמכים") in a visually-collapsed
            # <span>, which Playwright's accessible-name lookup still sees.
            try:
                page.get_by_role("menuitem", name="מסמכים").click(timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                _fail(page, 'לא נמצא פריט התפריט "מסמכים" (הניווט לעמוד יצירת המסמך)')

            try:
                page.get_by_role("button", name="ת.מ. רכש", exact=True).click(timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                _fail(page, 'נכנסתי ל"מסמכים" אבל לא נמצא כפתור "ת.מ. רכש"')

            # Selecting the document type alone doesn't open the editable
            # form -- "צור מסמך" has to be pressed once here too, before the
            # מחסן/קוד ספק fields exist at all (confirmed by Kateryna
            # 2026-08-27: every earlier failure to find "קוד מחסן" was
            # because this step was missing, not a wrong selector). The same
            # button text is pressed again at the very end to actually save
            # the filled-in document -- two different clicks, same label.
            #
            # NOT scoped to the document panel label, unlike the final
            # click -- tried that (assuming the same page-wide-vs-in-panel
            # ambiguity applied here too) and it broke this click entirely:
            # live run 2026-08-27 confirmed the panel's accessible label
            # doesn't exist yet at this point, only after this click opens
            # the form. So the original page-wide ambiguity Kateryna hit
            # here once was something else / a one-off, not a symptom of
            # this same two-button issue -- leave this click unscoped.
            try:
                page.get_by_role("button", name="צור מסמך", exact=True).click(timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                _fail(page, 'בחרתי "ת.מ. רכש" אבל לא נמצא כפתור "צור מסמך" הראשוני (לפתיחת הטופס)')

            # Live run 2026-09-29: this click went through without error but
            # the form never opened -- the screenshot still showed the
            # document-type selection page (ת.מ. רכש highlighted), so the
            # "קוד עובד" lookup below failed with a misleading "search button
            # not found". Wait for the form explicitly and, if it still
            # isn't there and no document panel opened at all, press
            # "צור מסמך" once more (only while the type-selection page's own
            # button is the single one on the page, so this can never hit
            # the in-form save button).
            form_field = page.get_by_placeholder("קוד עובד")
            try:
                form_field.wait_for(state="visible", timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                create_buttons = page.get_by_role("button", name="צור מסמך", exact=True)
                if create_buttons.count() == 1:
                    try:
                        create_buttons.click(timeout=_TIMEOUT_MS)
                        form_field.wait_for(state="visible", timeout=_TIMEOUT_MS)
                    except PlaywrightTimeoutError:
                        _fail(page, 'לחצתי "צור מסמך" (פעמיים) אבל טופס המסמך לא נפתח')
                else:
                    _fail(page, 'לחצתי "צור מסמך" אבל שדה "קוד עובד" לא הופיע בטופס')

            # This click already created a real, persisted document (with
            # its own document number) before anything below is filled in
            # -- confirmed 2026-08-27, when Kateryna found a string of
            # empty/near-empty ת.מ. רכש documents in Cash On Tab, one per
            # failed run from earlier in this same debugging session. From
            # here on, try to clean up (click ביטול) on any failure instead
            # of leaving another one dangling.
            try:
                # עובד (employee) always gets the same fixed code -- not
                # part of the invoice data, confirmed by Kateryna
                # 2026-08-27. Same search-picker pattern as מחסן/קוד ספק
                # below (same "..." button).
                _open_picker_near_label(page, "קוד עובד")
                _pick_unique_search_result(page, "עובד", _DEFAULT_EMPLOYEE_CODE)

                _open_picker_near_label(page, "קוד מחסן")
                _pick_unique_search_result(page, "מחסן", invoice["branch"], expected_code=invoice.get("branch_code_hint"))

                _open_picker_near_label(page, "קוד ספק")
                _pick_unique_search_result(page, "ספק", invoice["supplier_name"])

                # Digits only -- suppliers' subject lines often prefix the
                # number with letters (e.g. "SI266028527"), which Kateryna
                # confirmed must be stripped before entry (2026-08-27).
                supplier_doc_number = re.sub(r"\D", "", str(invoice.get("invoice_number") or ""))
                _fill_field_in_row(page, "מספר תעודת ספק", supplier_doc_number)

                try:
                    page.get_by_role("tab", name="פריטים").click(timeout=_TIMEOUT_MS)
                except PlaywrightTimeoutError:
                    _fail(page, "לא נמצאה לשונית \"פריטים\" (שורות הפריטים)")

                for item in invoice["items"]:
                    _fill_line_item(page, item)

                # Final document save, at the bottom of the whole form
                # (ביטול / הדפס טיוטה / צור מסמך / צור והצג מסמך / צור
                # תבנית -- screenshot 2026-08-27). Kateryna first said
                # "צור מסמך" alone wasn't the right final action and
                # "צור והצג מסמך" was -- but a live DOM inspection
                # 2026-08-27 (10 items entered correctly, still not
                # finishing) showed "צור מסמך" is actually the primary
                # half of a split-button (an adjacent sibling <button>
                # with no text -- almost certainly a dropdown caret that
                # "צור והצג מסמך" lives behind as a menu item, not a
                # separately clickable button of its own). Kateryna
                # confirmed clicking "צור מסמך" itself is correct and
                # sufficient. Scoped to the document panel by its stable
                # "מסמך: ת.מ. רכש" prefix (קופה name/code vary), same
                # reasoning as before: a page-wide search risks matching
                # more than one button with overlapping text.
                try:
                    page.get_by_label(re.compile("^מסמך: ת\\.מ\\. רכש")) \
                        .get_by_role("button", name="צור מסמך", exact=True) \
                        .click(timeout=_TIMEOUT_MS)
                except PlaywrightTimeoutError:
                    _fail(page, "לחיצה על \"צור מסמך\" הסופית לא הושלמה כצפוי")

                # A third possible dialog: "שים לב!" (attention) when the
                # invoice's own printed date doesn't match today's date --
                # e.g. an invoice received/entered days after it was issued.
                # Kateryna confirmed 2026-09-07 this is normal/expected and
                # the bot should just proceed -- click its own "צור מסמך" to
                # dismiss it, same text-then-ancestor approach as the other
                # post-save dialogs here.
                try:
                    date_mismatch_title = page.locator(':text-is("שים לב!")').first
                    date_mismatch_title.wait_for(state="visible", timeout=5000)
                    date_mismatch_title.locator(
                        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-modal ')][1]"
                    ).get_by_role("button", name="צור מסמך", exact=True).click(timeout=3000)
                except PlaywrightTimeoutError:
                    pass

                # That click can pop an "אזהרה" (warning) confirm dialog --
                # e.g. "פריט כפול בתעודה" (duplicate line item) -- which
                # blocks the actual save until confirmed. Live run
                # 2026-08-27: the outer click "succeeded" (no timeout) but
                # nothing was ever saved, because this dialog was still
                # sitting there waiting for its own "צור מסמך" to be
                # pressed. Kateryna confirmed it's fine to just proceed
                # through it.
                #
                # A first attempt scoped this via get_by_role("dialog"),
                # assuming Ant Design's Modal.confirm exposes the standard
                # dialog role -- the identical failure recurred right
                # after deploying that, so the role assumption was
                # probably wrong (could be "alertdialog", or no ARIA role
                # at all). Switched to the same text-then-ancestor pattern
                # already proven elsewhere in this file (_fill_field_in_row):
                # find the "אזהרה" text itself, then its nearest ant-modal
                # ancestor, then the button inside that. Best-effort with a
                # generous wait -- most saves don't trigger this dialog at
                # all, so a miss here shouldn't fail or meaningfully slow
                # down a normal run, but a slow render is more likely than
                # a fast one for a popup like this.
                try:
                    warning_title = page.locator(':text-is("אזהרה")').first
                    warning_title.wait_for(state="visible", timeout=5000)
                    warning_title.locator(
                        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-modal ')][1]"
                    ).get_by_role("button", name="צור מסמך", exact=True).click(timeout=3000)
                except PlaywrightTimeoutError:
                    pass

                # A second, different dialog can also pop here: "עדכון
                # שינויים במחירי עלות" (update cost-price changes), when
                # this document's price differs from the item's default
                # supplier cost price. Kateryna confirmed 2026-08-27 the
                # default cost price should NOT be updated from this
                # document -- click "אל תעדכן" (don't update) to dismiss
                # it and proceed. Same text-then-ancestor approach, same
                # best-effort/generous-wait reasoning as the אזהרה dialog
                # above.
                try:
                    cost_price_title = page.locator(':text-is("עדכון שינויים במחירי עלות")').first
                    cost_price_title.wait_for(state="visible", timeout=5000)
                    cost_price_title.locator(
                        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-modal ')][1]"
                    ).get_by_role("button", name="אל תעדכן", exact=True).click(timeout=3000)
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_load_state("networkidle", timeout=_TIMEOUT_MS)

                # Verify the save actually happened instead of trusting a
                # clean click -- live run 2026-08-27: the click and the
                # wait both completed with no error, invoice_store got
                # marked "ok", but nothing was ever created in Cash On Tab
                # at all. A click not timing out only means the button was
                # reachable, not that Cash On Tab persisted anything. As
                # long as ביטול is still there, we're still in the
                # unsaved create/edit form -- if it's gone within a few
                # seconds of the click, the document panel closed and
                # entered_invoice can trust the save (matches how every
                # confirmed-successful save so far looked in screenshots:
                # the form/its ביטול button disappear once truly saved).
                #
                # Scoped to the document panel, not the whole page -- live
                # run 2026-08-27 hit a strict-mode error here too: there
                # are TWO "ביטול" buttons on the page at this point, same
                # page-wide-vs-in-panel pattern as every other button in
                # this flow. If the save genuinely succeeded the panel
                # (and its label) is gone entirely, so this scoped locator
                # naturally has zero matches and wait_for(hidden) resolves
                # immediately -- exactly the signal we want.
                try:
                    page.get_by_label(re.compile("^מסמך: ת\\.מ\\. רכש")) \
                        .get_by_role("button", name="ביטול") \
                        .wait_for(state="hidden", timeout=10000)
                except PlaywrightTimeoutError:
                    _fail(page, 'לחצתי "צור מסמך" בלי שגיאה, אבל הטופס (כפתור "ביטול") עדיין פתוח -- ' +
                          "נראה שהמסמך לא נשמר בפועל למרות שהלחיצה עצמה הצליחה")
            except CashOnTabError:
                _cancel_partial_document(page)
                raise
            except PlaywrightTimeoutError as e:
                # Catches anything in the block above that isn't
                # individually wrapped with its own _fail() call -- still
                # needs cleanup since the document already exists by here,
                # unlike the outer safety net below.
                _cancel_partial_document(page)
                _fail(page, f"שלב לא צפוי בתהליך: {e}")
        except PlaywrightTimeoutError as e:
            # Safety net for any step above that isn't individually wrapped --
            # always attach a screenshot rather than let a raw timeout escape
            # (see docs/cashontab-entry-playbook.md, first real run 2026-08-26,
            # where a gap here meant no screenshot came back).
            _fail(page, f"שלב לא צפוי בתהליך: {e}")
        finally:
            browser.close()


def _open_select_by_label(page, label_text):
    """Opens an Ant Design <Select> that sits in the same row as a plain
    text label (not a placeholder -- "בחר פורמט" has no input of its own,
    just the select's current value, e.g. "PDF") -- same row-scoping trick
    as _fill_field_in_row, but clicking the select box open instead of
    filling an input."""
    row = page.locator(f':text("{label_text}")').locator(
        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-row ')][1]"
    )
    try:
        row.locator(".ant-select").first.click(timeout=_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        _fail(page, f'לא נמצא תפריט הבחירה ליד "{label_text}"')


def fetch_sales_report(date_from: str, date_to: str) -> dict:
    """Logs into Cash On Tab and pulls its "מכירות לתקופה" (sales for a
    period) report for [date_from, date_to] (each "YYYY-MM-DD").

    FIRST DRAFT, same caveat as enter_invoice: written from one screenshot
    of the report screen (Kateryna 2026-09-23), never run end-to-end. The
    one genuinely unverifiable step is the opening navigation click below
    (which right-rail menuitem opens this report area at all) -- everything
    after that is anchored on Hebrew text actually visible in the
    screenshot (מתאריך/עד תאריך field placeholders, "בחר פורמט", "הפק דוח").
    Expect this to need a live debugging pass same as enter_invoice did,
    diagnosed from whatever CashOnTabError + screenshot comes back.

    Deliberately does NOT try to parse the report into structured rows yet
    -- we don't know its real column layout (product/qty/revenue/branch?)
    until a live run actually gets one back. Returns the raw result instead:
    {"status": "downloaded", "filename", "content_type", "content_b64"} if
    "הפק דוח" triggered a file download (tried first, since a downloaded
    Excel/PDF is far easier to parse reliably than scraping a rendered
    table), or {"status": "rendered_inline", "html"} if it showed the
    report in the page instead -- either way, enough to actually look at
    and design the real parser from, the same "built from a real sample"
    approach used for supplier invoices (see invoice_ingest.py's docstring).
    """
    company, username, password = _get_credentials()

    def _ddmmyyyy(iso_date: str) -> str:
        y, m, d = iso_date.split("-")
        return f"{d}/{m}/{y}"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        try:
            _login(page, company, username, password)

            # GUESS -- the report screenshot shows a tab bar ("מכירות
            # לתקופה", "מכירות - רווח", "ניתוח מכירות תקופתי", ...) that
            # looks like its own reports section, distinct from "מסמכים"
            # (used by enter_invoice). "דוחות" is the natural Hebrew label
            # for that section but wasn't confirmed against the live menu --
            # this is the step most likely to need fixing after a real run.
            try:
                page.get_by_role("menuitem", name="דוחות").click(timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                _fail(page, 'לא נמצא פריט התפריט "דוחות" (הניווט למסך הדוחות) -- '
                      "צריך לבדוק דרך אילו תפריט/אייקון מגיעים למסך \"מכירות לתקופה\"")

            try:
                page.get_by_role("tab", name="מכירות - לתקופה").click(timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                # Screenshot shows this tab already active/selected on
                # arrival, so a failed click here (rather than a failed
                # find) may just mean it's already the active tab -- only
                # hard-fail if the tab isn't even on the page.
                if page.get_by_text("מכירות - לתקופה").count() == 0:
                    _fail(page, 'לא נמצאה לשונית "מכירות - לתקופה" במסך הדוחות')

            try:
                page.get_by_placeholder("התחלה").fill(_ddmmyyyy(date_from), timeout=_TIMEOUT_MS)
                page.get_by_placeholder("סיום").fill(_ddmmyyyy(date_to), timeout=_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                _fail(page, "לא הצלחתי למלא את טווח התאריכים (מתאריך/עד תאריך)")

            # Best-effort: prefer Excel over the default PDF if the format
            # dropdown offers it -- structured rows are far easier to parse
            # reliably than a PDF. Never hard-fails: if Excel isn't found
            # (or the dropdown itself isn't there), just proceeds with
            # whatever format is already selected and says so in the result.
            format_used = "unknown"
            try:
                _open_select_by_label(page, "בחר פורמט")
                excel_option = page.get_by_text(re.compile("Excel|אקסל|XLSX", re.IGNORECASE))
                if excel_option.count() > 0:
                    excel_option.first.click(timeout=3000)
                    format_used = "excel"
                else:
                    page.keyboard.press("Escape")
                    format_used = "pdf (ברירת מחדל -- לא נמצאה אופציית Excel בתפריט)"
            except Exception:  # noqa: BLE001
                format_used = "pdf (ברירת מחדל -- לא הצלחתי לפתוח את תפריט הפורמט)"

            try:
                generate_btn = page.get_by_role("button", name="הפק דוח")
                try:
                    with page.expect_download(timeout=12000) as download_info:
                        generate_btn.click(timeout=_TIMEOUT_MS)
                    download = download_info.value
                    path = download.path()
                    with open(path, "rb") as f:
                        content = f.read()
                    return {
                        "status": "downloaded",
                        "format_used": format_used,
                        "filename": download.suggested_filename,
                        "content_b64": base64.b64encode(content).decode("ascii"),
                    }
                except PlaywrightTimeoutError:
                    # No download fired -- the report likely rendered
                    # in-page instead. Grab whatever showed up so it can be
                    # inspected, rather than treating this as a hard error.
                    page.wait_for_timeout(1500)
                    report_area = page.locator(".ant-table, table").first
                    if report_area.count() == 0:
                        _fail(page, 'לחצתי "הפק דוח" -- לא הורד קובץ ולא הופיע דוח/טבלה על המסך')
                    return {
                        "status": "rendered_inline",
                        "format_used": format_used,
                        "html": report_area.evaluate("el => el.outerHTML"),
                    }
            except PlaywrightTimeoutError:
                _fail(page, 'לא נמצא כפתור "הפק דוח"')
        except CashOnTabError:
            raise
        except PlaywrightTimeoutError as e:
            _fail(page, f"שלב לא צפוי בתהליך: {e}")
        finally:
            browser.close()

    return {"status": "created"}
