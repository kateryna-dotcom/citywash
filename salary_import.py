"""
One-time fill of the א.ב.ת. salary reports for 01-11/2026 (Kateryna
2026-12-28). The prepared file is payroll data, so it is not in git: it waits
as an attachment in the mailbox the server already reads. Only a file with
exactly this SHA-256 is accepted, whoever sent it.

A month that already has a report gets the new סרגל and keeps its כוח אדם
lines and excluded employees. What was there before is kept in salary_sheets
under "backup-abt". Runs once: a marker row is written in the same
transaction as the data.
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


def _find_file():
    """The attachment's bytes, or None when no message holds that exact file."""
    resp = requests.get(f"{gmail_client.API_BASE}/messages", headers=gmail_client._headers(),
                        params={"q": f"filename:{FILE_NAME}", "maxResults": 20}, timeout=30)
    gmail_client._raise_with_body(resp)
    for ref in resp.json().get("messages", []):
        message = gmail_client.get_message(ref["id"])
        for part in gmail_client._walk_parts(message.get("payload", {})):
            if part.get("filename") != FILE_NAME:
                continue
            body = part.get("body", {})
            if body.get("attachmentId"):
                data = gmail_client.get_attachment_bytes(ref["id"], body["attachmentId"])
            else:
                raw = body.get("data", "")
                data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            if hashlib.sha256(data).hexdigest() == FILE_SHA256:
                return data
    return None


def merge_month(saved, new):
    """The report to save: the new one, with her own edits of a saved month."""
    if not saved or not (saved.get("sargel") or saved.get("advances")):
        return new
    return {**new, "excluded": saved.get("excluded") or [],
            "advances": saved.get("advances") or [], "excelName": saved.get("excelName")}


def _save_all(reports):
    """All months, their backups and the marker, in one transaction."""
    key = f"report-{COMPANY}"
    upsert = """INSERT INTO salary_sheets (company, month, data) VALUES (%s, %s, %s)
                ON CONFLICT (company, month) DO UPDATE SET data=EXCLUDED.data, updated_at=now()"""
    with salary_store._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO salary_sheets (company, month, data) VALUES (%s, %s, %s)
                           ON CONFLICT (company, month) DO NOTHING""",
                        (*_MARKER, psycopg2.extras.Json({"months": sorted(reports)})))
            if cur.rowcount != 1:
                return False  # another process has just done it
            for month, new in sorted(reports.items()):
                cur.execute("SELECT data FROM salary_sheets WHERE company=%s AND month=%s FOR UPDATE", (key, month))
                row = cur.fetchone()
                saved = row[0] if row else None
                if saved:
                    cur.execute(upsert, (f"backup-{COMPANY}", month, psycopg2.extras.Json(saved)))
                cur.execute(upsert, (key, month, psycopg2.extras.Json(merge_month(saved, new))))
        conn.commit()
    return True


def run(tries=6, wait_s=60):
    for i in range(tries):
        try:
            if salary_store.get_sheet(*_MARKER):
                return
            data = _find_file()
            if data:
                if _save_all(json.loads(data)["reports"]):
                    print("[salary_import] filled the א.ב.ת. reports of 2026")
                return
            print("[salary_import] file not found in the mailbox yet")
        except Exception as e:  # noqa: BLE001
            print(f"[salary_import] attempt {i + 1} failed: {e}")
        if i + 1 < tries:
            time.sleep(wait_s)


def start():
    threading.Thread(target=run, name="salary-import", daemon=True).start()
