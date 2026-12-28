"""
One-time fill of the א.ב.ת. salary reports for 01-11/2026 (Kateryna
2026-12-28). The prepared file is payroll data, so it is not in git: it waits
as an attachment in the mailbox the server already reads. Only a file with
exactly this SHA-256 is accepted, whoever sent it.

A month that already has a report gets the new סרגל and keeps its כוח אדם
lines and excluded employees. What was there before is kept in salary_sheets
under "backup-abt". Runs once: a marker row is written in the same
transaction as the data.

More files add outside-manpower lines to the כוח אדם of 01-04/2026 (Kateryna
2026-12-28). They only append, and only after the first fill is in: before it,
the fill would take these lines for her own and skip the prepared ones.
"""
import base64
import hashlib
import json
import threading
import time

import psycopg2.extras
import requests

import gmail_client
import salary_store

FILE_NAME = "ABT_salary_2026_import.json"
FILE_SHA256 = "e172a3463ccee434673cd037133ed4e8cf15e370848ae04899f43374891af9a7"
COMPANY = "abt"
_MARKER = ("import-abt", "2026-01-11")

# (run-once marker, file name, SHA-256)
ADDITIONS = [
    (("import-abt-add", "2026-01-04"), "ABT_salary_2026_additions.json",
     "f22a6ad6e3a6c9edda9d0dbe6562492c35a5115205abbf9d85e343a2281e7ff7"),
    (("import-abt-add", "2026-02"), "ABT_salary_2026_02_additions.json",
     "4fa971e2bc128718d62be29fb1254114fad9807e05fa4fd5914d171a70433c40"),
]

_UPSERT = """INSERT INTO salary_sheets (company, month, data) VALUES (%s, %s, %s)
             ON CONFLICT (company, month) DO UPDATE SET data=EXCLUDED.data, updated_at=now()"""


def _find_file(name, sha256):
    """The attachment's bytes, or None when no message holds that exact file."""
    resp = requests.get(f"{gmail_client.API_BASE}/messages", headers=gmail_client._headers(),
                        params={"q": f"filename:{name}", "maxResults": 20}, timeout=30)
    gmail_client._raise_with_body(resp)
    for ref in resp.json().get("messages", []):
        message = gmail_client.get_message(ref["id"])
        for part in gmail_client._walk_parts(message.get("payload", {})):
            if part.get("filename") != name:
                continue
            body = part.get("body", {})
            if body.get("attachmentId"):
                data = gmail_client.get_attachment_bytes(ref["id"], body["attachmentId"])
            else:
                raw = body.get("data", "")
                data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            if hashlib.sha256(data).hexdigest() == sha256:
                return data
    return None


def merge_month(saved, new):
    """The report to save: the new one, with her own edits of a saved month."""
    if not saved or not (saved.get("sargel") or saved.get("advances")):
        return new
    return {**new, "excluded": saved.get("excluded") or [],
            "advances": saved.get("advances") or [], "excelName": saved.get("excelName")}


def _claim(cur, marker, months):
    """Write the run-once marker; False when it is already there."""
    cur.execute("""INSERT INTO salary_sheets (company, month, data) VALUES (%s, %s, %s)
                   ON CONFLICT (company, month) DO NOTHING""",
                (*marker, psycopg2.extras.Json({"months": sorted(months)})))
    return cur.rowcount == 1


def _locked(cur, month):
    cur.execute("SELECT data FROM salary_sheets WHERE company=%s AND month=%s FOR UPDATE",
                (f"report-{COMPANY}", month))
    row = cur.fetchone()
    return row[0] if row else None


def _save_all(reports):
    """All months, their backups and the marker, in one transaction."""
    with salary_store._get_conn() as conn:
        with conn.cursor() as cur:
            if not _claim(cur, _MARKER, reports):
                return False  # another process has just done it
            for month, new in sorted(reports.items()):
                saved = _locked(cur, month)
                if saved:
                    cur.execute(_UPSERT, (f"backup-{COMPANY}", month, psycopg2.extras.Json(saved)))
                cur.execute(_UPSERT, (f"report-{COMPANY}", month, psycopg2.extras.Json(merge_month(saved, new))))
        conn.commit()
    return True


def _add_lines(marker, additions):
    """Append כוח אדם lines to saved months, with the marker, in one transaction."""
    with salary_store._get_conn() as conn:
        with conn.cursor() as cur:
            if not _claim(cur, marker, additions):
                return False
            for month, lines in sorted(additions.items()):
                saved = _locked(cur, month)
                if not saved:
                    raise RuntimeError(f"no saved report for {month}")  # rolls everything back
                data = {**saved, "advances": (saved.get("advances") or []) + lines}
                cur.execute(_UPSERT, (f"report-{COMPANY}", month, psycopg2.extras.Json(data)))
        conn.commit()
    return True


def _step(marker, name, sha256, save):
    """True once this file's data is in."""
    if salary_store.get_sheet(*marker):
        return True
    data = _find_file(name, sha256)
    if not data:
        print(f"[salary_import] {name} not found in the mailbox yet")
        return False
    if save(json.loads(data)):
        print(f"[salary_import] saved {name}")
    return True


def run(tries=6, wait_s=60):
    for i in range(tries):
        try:
            if _step(_MARKER, FILE_NAME, FILE_SHA256, lambda f: _save_all(f["reports"])):
                done = [_step(marker, name, sha256, lambda f, m=marker: _add_lines(m, f["additions"]))
                        for marker, name, sha256 in ADDITIONS]
                if all(done):
                    return
        except Exception as e:  # noqa: BLE001
            print(f"[salary_import] attempt {i + 1} failed: {e}")
        if i + 1 < tries:
            time.sleep(wait_s)


def start():
    threading.Thread(target=run, name="salary-import", daemon=True).start()
