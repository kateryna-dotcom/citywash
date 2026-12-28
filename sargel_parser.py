"""Parse a payroll "סרגל" PDF (מיכפל) into per-department employer cost.

The סרגל the accountant sends is one PDF with many reports. Two of them are
used here:

* "תמחיר חודשי/כל העובדים": every employee with his employer cost, grouped
  by department (מחלקה, i.e. station), each group closed by a
  "סך למחל. <name>" line.
* "דוח לקופות גמל" for the fund "פקדון עובדים זרים" (usually the last page):
  the deposit for foreign workers, per employee. Kateryna wants that amount
  taken out of the cost.

pypdf yields one value per line there: an employee row is his number
(4 digits), his name and 9 values, a blank cell being a lone space.
"""
import io
import re

import pypdf

# The 9 values of a cost row, in the order the report prints them.
COST_FIELDS = ("payments", "pension", "study", "severance", "other",
               "bl", "tax", "reduction", "total")

_NUM = re.compile(r"^-?[\d,]+\.\d\d-?$")
_EMP_NUM = re.compile(r"^\d{4}$")

# The line closing a department. For "W.P - קיבוץ סער" pypdf puts the ".P - "
# before it, so it is looked for anywhere in the line; missing it moved that
# department's employees into the next one (or lost them).
_DEPT_TOTAL = "סך למחל."

# Departments Kateryna knows by another name (2026-12-28).
DEPT_ALIASES = {"קיבוץ סער": "וואש פוינט (קיבוץ סער)"}


def _num(s):
    s = s.strip()
    if not s or not _NUM.match(s):
        return None
    neg = s.startswith("-") or s.endswith("-")
    v = float(s.strip("-").replace(",", ""))
    return -v if neg else v


def _is_value(line):
    s = line.strip()
    return s == "" or bool(_NUM.match(s))


def _row(values):
    return {k: round(_num(v) or 0.0, 2) for k, v in zip(COST_FIELDS, values)}


def _parse_cost_pages(lines):
    """Departments with their employees, in report order."""
    depts, pending, company_total = [], [], None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i].strip()
        if _DEPT_TOTAL in line:
            name = line.split(_DEPT_TOTAL, 1)[1].strip()
            name = DEPT_ALIASES.get(name, name)
            vals = lines[i + 1:i + 10]
            depts.append({"name": name, **_row(vals), "employees": pending})
            pending = []
            i += 10
            continue
        if line.startswith('סה"כ לחברה'):
            company_total = _row(lines[i + 1:i + 10])
            i += 10
            continue
        if (_EMP_NUM.match(line) and i + 10 < n and lines[i + 1].strip()
                and not _is_value(lines[i + 1])
                and all(_is_value(v) for v in lines[i + 2:i + 11])):
            pending.append({"num": line, "name": lines[i + 1].strip(),
                            **_row(lines[i + 2:i + 11])})
            i += 11
            continue
        i += 1
    return depts, company_total


def _parse_deposit_pages(lines):
    """{employee number: deposit} from the foreign-worker deposit report."""
    out, total = {}, None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i].strip()
        nxt = lines[i + 1].strip() if i + 1 < n else ""
        if _EMP_NUM.match(line) and nxt and not _is_value(nxt):
            j, last = i + 2, None
            while j < n and _is_value(lines[j]):
                v = _num(lines[j])
                if v is not None:
                    last = v
                j += 1
            if last is not None:
                out[line] = round(out.get(line, 0.0) + last, 2)
            i = j
            continue
        if _EMP_NUM.match(line) and nxt == "":
            # The closing count line: its last value is the report total.
            j = i + 1
            while j < n and _is_value(lines[j]):
                v = _num(lines[j])
                if v is not None:
                    total = v
                j += 1
            i = j
            continue
        i += 1
    return out, total


def parse(pdf_bytes):
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    cost_lines, dep_lines = [], []
    for page in reader.pages:
        text = page.extract_text() or ""
        if "תמחיר חודשי" in text:
            cost_lines += text.split("\n")
        elif "דוח לקופות גמל" in text and "פקדון" in text and "זרים" in text:
            dep_lines += text.split("\n")
    if not cost_lines:
        raise ValueError('לא נמצא בקובץ דוח "תמחיר חודשי/כל העובדים" — האם זה סרגל?')
    depts, company_total = _parse_cost_pages(cost_lines)
    if not depts:
        raise ValueError("לא נמצאו מחלקות בדוח התמחיר")
    deposits, deposit_total = _parse_deposit_pages(dep_lines)
    for d in depts:
        for e in d["employees"]:
            e["deposit"] = deposits.get(e["num"], 0.0)
        d["deposit"] = round(sum(e["deposit"] for e in d["employees"]), 2)
    return {
        "departments": depts,
        "company_total": company_total,
        "deposit_total": deposit_total if deposit_total is not None
        else round(sum(deposits.values()), 2),
        "deposits_found": len(deposits),
    }
