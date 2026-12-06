"""
📊 תמונת מצב (Kateryna 2026-12-04): one picture of the office team for ליה.

build(d) gives, for every girl, her attendance today, today's tasks (done /
open), what is late, what is waiting on someone, the dates she moved (with
the reason) and her סגירת יום. The same snapshot is the live "עכשיו" tab and,
saved once at 16:00 every day (office_daily_reports), the daily report and
its archive -- frozen as it was at 16:00, even if tasks are closed later.
"""
import json
from datetime import date, datetime, timedelta

import office_notify
import office_store
from office_store import _get_conn


def init_db():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS office_daily_reports (
                    work_date DATE PRIMARY KEY,
                    data TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
        conn.commit()


def _hm(t) -> str:
    """"HH:MM" from a time or from text (attendance_for_month already gives "HH:MM")."""
    if not t:
        return ""
    return t.strftime("%H:%M") if hasattr(t, "strftime") else str(t)[:5]


def build(d: str) -> dict:
    staff = [s for s in office_store.list_staff() if s.get("name")]
    tasks = office_store.list_tasks()
    checks = {(c["task_id"], c["occ_date"]) for c in office_store.list_checks(d, d)}
    week_from = (date.fromisoformat(d) - timedelta(days=6)).isoformat()
    moves = office_store.postpones_between(week_from, d)
    closes = office_store.day_closes(d)
    att = {}
    for r in office_store.attendance_for_month(d[:7]):
        wd = r["work_date"].isoformat() if hasattr(r["work_date"], "isoformat") else str(r["work_date"])
        if wd == d:
            a = att.setdefault(r["staff_id"], {"in": "", "out": "", "open": False})
            a["in"] = a["in"] or _hm(r["time_in"])
            if r["time_out"]:
                a["out"] = _hm(r["time_out"])
            a["open"] = bool(r["time_in"] and not r["time_out"])

    people = []
    for s in staff:
        sid = s["id"]
        mine = [t for t in tasks if t.get("staff_id") == sid]
        today, done = [], 0
        for t in mine:
            o = office_notify.occurs_on(t, d, d)
            if not o or o.get("overdue") or (t.get("waiting_for") and not t.get("done_at")):
                continue
            rec = t.get("recurrence") or "once"
            is_done = bool(t.get("done_at")) if rec == "once" else (t["id"], d) in checks
            done += is_done
            if not is_done:
                today.append(t["title"])
        overdue = [{"title": t["title"], "due": t["due_date"], "moved": t.get("postponed", 0)} for t in mine
                   if (t.get("recurrence") or "once") == "once" and not t.get("done_at") and not t.get("waiting_for")
                   and t.get("due_date") and t["due_date"] < d]
        waiting = [{"title": t["title"], "from": t["waiting_for"], "until": t.get("waiting_until")} for t in mine
                   if t.get("waiting_for") and not t.get("done_at")]
        my_moves = [m for m in moves if m.get("owner") == sid]
        a = att.get(sid, {})
        c = closes.get(sid)
        people.append({
            "id": sid, "name": s["name"], "has_photo": s.get("has_photo"), "version": s.get("version"),
            "in": a.get("in", ""), "out": a.get("out", ""), "here": a.get("open", False),
            "total": done + len(today), "done": done, "open": today,
            "overdue": overdue, "waiting": waiting,
            "moved_today": [{"title": m["title"], "to": m["to_date"], "reason": m["reason"]}
                            for m in my_moves if m["created_at"][:10] == d],
            "moves_week": len(my_moves),
            "closed": None if not c else {"note": c["note"], "unresolved": c["unresolved_titles"], "at": c["closed_at"][11:16]},
        })
    return {"date": d, "made_at": office_notify.israel_now().strftime("%H:%M"), "people": people}


def save(d: str) -> dict:
    snap = build(d)
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO office_daily_reports (work_date, data) VALUES (%s, %s) "
                        "ON CONFLICT (work_date) DO NOTHING", (d, json.dumps(snap, ensure_ascii=False)))
        conn.commit()
    return snap


def get(d: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT data FROM office_daily_reports WHERE work_date=%s", (d,))
            row = cur.fetchone()
    return json.loads(row[0]) if row else None


def dates(limit: int = 120) -> list:
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT work_date FROM office_daily_reports ORDER BY work_date DESC LIMIT %s", (limit,))
            return [r[0].isoformat() for r in cur.fetchall()]
