"""
דוח שעון נוכחות (Kateryna 2026-12-03): the office girls' clock-in/out per
month, each day's hours split into 100% / 125% / 150% like the Cash On Tab
attendance report, downloadable as a PDF per girl or for everyone.

Overtime rule (her choice): up to 8.6 hours a day at 100%, the next 2 hours
at 125%, anything beyond that at 150%. Two shifts on the same day are added
together.
"""
import html

REGULAR_MINUTES = 516   # 8.6 hours
TIER1_MINUTES = 120     # the first two overtime hours -> 125%
DAY_LETTERS = ["ב", "ג", "ד", "ה", "ו", "ש", "א"]  # date.weekday(): Monday=0


def _minutes(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def shift_minutes(time_in, time_out) -> int:
    if not time_in or not time_out:
        return 0
    d = _minutes(time_out) - _minutes(time_in)
    return d + 24 * 60 if d < 0 else d  # past midnight


def split_tiers(minutes: int):
    r100 = min(minutes, REGULAR_MINUTES)
    r125 = min(max(minutes - REGULAR_MINUTES, 0), TIER1_MINUTES)
    r150 = max(minutes - REGULAR_MINUTES - TIER1_MINUTES, 0)
    return r100, r125, r150


def hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def build(staff: list, rows: list) -> list:
    """staff: office_store.list_staff(); rows: attendance_for_month().
    One entry per girl: her days (first in, last out, hours, tiers) and
    month totals, plus how much of her shift she worked."""
    from datetime import date
    by_staff = {}
    for r in rows:
        by_staff.setdefault(r["staff_id"], []).append(r)
    out = []
    for s in staff:
        days = {}
        for r in by_staff.get(s["id"], []):
            d = days.setdefault(r["work_date"], {"date": r["work_date"], "ins": [], "outs": [], "minutes": 0, "open": False})
            if r["time_in"]:
                d["ins"].append(r["time_in"])
            if r["time_out"]:
                d["outs"].append(r["time_out"])
            if r["time_in"] and not r["time_out"]:
                d["open"] = True
            d["minutes"] += shift_minutes(r["time_in"], r["time_out"])
        day_list = []
        totals = {"minutes": 0, "r100": 0, "r125": 0, "r150": 0, "days": 0}
        for key in sorted(days):
            d = days[key]
            r100, r125, r150 = split_tiers(d["minutes"])
            day_list.append({
                "date": key,
                "day": DAY_LETTERS[date.fromisoformat(key).weekday()],
                "time_in": min(d["ins"]) if d["ins"] else "",
                "time_out": max(d["outs"]) if d["outs"] else "",
                "open": d["open"],
                "minutes": d["minutes"], "r100": r100, "r125": r125, "r150": r150,
            })
            if d["minutes"]:
                totals["days"] += 1
            for k, v in (("minutes", d["minutes"]), ("r100", r100), ("r125", r125), ("r150", r150)):
                totals[k] += v
        shift = float(s.get("shift_hours") or 0)
        expected = totals["days"] * shift * 60
        out.append({
            "staff_id": s["id"], "name": s.get("name") or f"עובדת {s['slot'] + 1}",
            "shift_hours": shift, "days": day_list, "totals": totals,
            "utilization": round(100 * totals["minutes"] / expected) if expected else None,
        })
    return out


_CSS = """
  @page { size: A4; margin: 14mm 12mm; }
  body { font-family: "Arial", "Culmus", "DejaVu Sans", sans-serif; direction: rtl; color: #111; font-size: 12px; }
  .page { page-break-after: always; }
  .page:last-child { page-break-after: auto; }
  .head { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 18px; }
  .head h1 { font-size: 26px; margin: 0; font-weight: 500; }
  .head .meta { font-size: 12px; line-height: 1.7; }
  .who { display: flex; gap: 40px; font-weight: 700; font-size: 13px; margin-bottom: 12px; }
  table { width: 100%; border-collapse: collapse; }
  th { font-size: 11.5px; border-bottom: 1.5px solid #111; padding: 4px 3px; text-align: center; }
  td { padding: 4px 3px; text-align: center; font-variant-numeric: tabular-nums; border-bottom: 1px solid #e4e4e4; }
  td.open { color: #b05a00; }
  .sum { margin-top: 22px; width: 60%; }
  .sum h3 { font-size: 15px; margin: 0 0 8px; }
  .sum td, .sum th { border: none; text-align: right; padding: 3px 6px; }
  .sum th { border-bottom: 1px solid #111; }
  .sum tr.total td { font-weight: 700; border-top: 1px solid #111; }
  .foot { margin-top: 30px; font-size: 11px; color: #555; }
"""


def report_html(month: str, people: list, printed_at: str) -> str:
    y, m = month.split("-")
    import calendar
    last = calendar.monthrange(int(y), int(m))[1]
    pages = []
    for p in people:
        rows = "".join(
            f"<tr><td>{d['date'][8:]}/{m}/{y}</td><td>{d['day']}</td>"
            f"<td>{d['time_in']}</td><td class='{'open' if d['open'] else ''}'>{d['time_out'] or ('פתוח' if d['open'] else '')}</td>"
            f"<td>{hm(d['minutes'])}</td><td>{hm(d['r100'])}</td><td>{hm(d['r125'])}</td><td>{hm(d['r150'])}</td></tr>"
            for d in p["days"]
        ) or "<tr><td colspan='8'>אין רישומי נוכחות בחודש הזה</td></tr>"
        t = p["totals"]
        util_row = f"<tr><td>ניצול משמרת</td><td>{p['utilization']}%</td></tr>" if p["utilization"] is not None else ""
        shift_txt = f"<span>משמרת: {p['shift_hours']:g} שעות</span>" if p.get("shift_hours") else ""
        pages.append(f"""
<div class="page">
  <div class="head">
    <div class="meta">מתאריך 01/{m}/{y[2:]}<br>עד תאריך {last}/{m}/{y[2:]}</div>
    <h1>דו"ח נוכחות</h1>
    <div class="meta">{html.escape(printed_at)}</div>
  </div>
  <div class="who"><span>שם עובד: {html.escape(p['name'])}</span><span>משרד ראשי – סיטי וואש</span>
    {shift_txt}</div>
  <table>
    <thead><tr><th>תאריך</th><th>יום</th><th>כניסה</th><th>יציאה</th><th>סה"כ שעות</th>
      <th>100%</th><th>125%</th><th>150%</th></tr></thead>
    <tbody>{rows}</tbody>
  </table>
  <table class="sum">
    <tr><th colspan="2"><h3>סיכום לעובד</h3></th></tr>
    <tr><td>סה"כ ימי נוכחות</td><td>{t['days']}</td></tr>
    <tr><td>שעות 100%</td><td>{hm(t['r100'])}</td></tr>
    <tr><td>שעות 125%</td><td>{hm(t['r125'])}</td></tr>
    <tr><td>שעות 150%</td><td>{hm(t['r150'])}</td></tr>
    {util_row}
    <tr class="total"><td>סה"כ שעות</td><td>{hm(t['minutes'])}</td></tr>
  </table>
  <div class="foot">עד 8.6 שעות ביום – 100%, השעתיים הבאות – 125%, מעבר לכך – 150%.</div>
</div>""")
    return f"<!DOCTYPE html><html lang='he' dir='rtl'><head><meta charset='utf-8'><style>{_CSS}</style></head><body>{''.join(pages)}</body></html>"


def to_pdf(html_text: str) -> bytes:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.set_content(html_text, wait_until="load")
            return page.pdf(format="A4", print_background=True)
        finally:
            browser.close()
