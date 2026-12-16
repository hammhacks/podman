"""Turn API responses into tables and write them as CSV or Excel (standard library only)."""
from __future__ import annotations

import csv
import json
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import escape

MAX_CELL, MAX_ROWS, MAX_COLS = 32767, 1_048_576, 16_384        # Excel's limits
_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
# Coupa sends money as text ("10.00"). In Excel these columns become real numbers so they can be summed;
# everything else stays text, so account codes and leading zeros survive.
_NUMERIC_COL = re.compile(r"(^|[-_. ])(total|subtotal|price|amount|quantity|qty|cost|rate|tax)$", re.I)
_DECIMAL = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?$")


# ------------------------------------------------------------------ response -> records
def _xml_value(el):
    kids = list(el)
    typ = el.get("type")
    if typ == "array":
        return [_xml_value(k) for k in kids]
    if kids:
        groups = {}
        for k in kids:
            groups.setdefault(k.tag, []).append(_xml_value(k))
        return {tag: vals if len(vals) > 1 else vals[0] for tag, vals in groups.items()}
    text = (el.text or "").strip()
    if el.get("nil") == "true" or text == "":
        return None
    if typ == "integer" and re.fullmatch(r"-?\d+", text):
        return int(text)
    if typ == "boolean" and text in ("true", "false"):
        return text == "true"
    return text


def parse(resp):
    """A JSON or XML response as Python data. Raises ValueError if it is neither."""
    try:
        return json.loads(resp.text)
    except ValueError:
        pass
    try:
        root = ET.fromstring(resp.body)
    except ET.ParseError:
        raise ValueError("the response is not JSON or XML") from None
    if root.tag.lower().endswith("html"):
        raise ValueError("the response is a web page, not data")
    kids = list(root)
    if len(kids) > 1 and len({k.tag for k in kids}) == 1:
        return [_xml_value(k) for k in kids]
    return _xml_value(root)


def records(resp):
    """Rows in a response: one per object of a list, or one for a single object. None if it isn't data."""
    try:
        data = parse(resp)
    except ValueError:
        return None
    if data is None:
        return []
    rows = data if isinstance(data, list) else [data]
    return [r if isinstance(r, dict) else {"value": r} for r in rows]


def _dig(rec, path):
    if path in rec:
        return rec[path], True
    for p in path.split("."):
        if not isinstance(rec, dict) or p not in rec:
            return None, False
        rec = rec[p]
    return rec, True


def expand(rows, path):
    """One row per entry of the nested list at path ("invoice-lines"), repeating the parent's columns.
    Records whose list is empty keep one row. Returns (rows, found)."""
    out, found = [], False
    for rec in rows:
        val, ok = _dig(rec, path)
        found |= ok
        if not ok or not isinstance(val, (list, dict)):
            out.append(rec)
            continue
        parent = flatten(rec, skip=path)
        for entry in (val if isinstance(val, list) else [val]) or [None]:
            row = dict(parent)
            if entry is not None:
                row[path] = entry
            out.append(row)
    return out, found


def flatten(rec, prefix="", skip=None) -> dict:
    """{"supplier": {"name": "x"}} -> {"supplier.name": "x"}. Nested lists of objects stay as JSON text."""
    out = {}
    for k, v in rec.items():
        key = f"{prefix}{k}"
        if key == skip:
            continue
        if isinstance(v, dict):
            out.update(flatten(v, key + ".", skip))
        elif isinstance(v, list):
            if any(isinstance(x, (dict, list)) for x in v):
                out[key] = json.dumps(v, ensure_ascii=False)
            else:
                out[key] = "; ".join("" if x is None else str(x) for x in v)
        else:
            out[key] = v
    return out


def collect(results, expand_path=None):
    """({request name: [flat rows]}, [warnings]) for every successful response with data in it."""
    tables, warns, found = {}, [], False
    for r in results:
        if r.response is None or r.response.code >= 400 or not r.response.body.strip():
            continue
        rows = records(r.response)
        if rows is None:
            warns.append(f"'{r.name}' did not return JSON or XML, so it has no rows")
            continue
        if expand_path:
            rows, ok = expand(rows, expand_path)
            found |= ok
        tables.setdefault(r.name, []).extend(flatten(x) for x in rows)
    if expand_path and not found and any(tables.values()):
        warns.append(f"no field named '{expand_path}' in the data, so nothing was expanded")
    return tables, warns


def _columns(rows):
    return list(dict.fromkeys(k for r in rows for k in r))


# ------------------------------------------------------------------ files
def _replace_write(path, write):
    """Write to a temporary file, then swap it in. If path is locked (open in Excel), keep a timestamped copy."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        write(tmp)
        try:
            os.replace(tmp, path)
        except PermissionError:
            base, ext = os.path.splitext(path)
            path = f"{base}-{time.strftime('%Y%m%d-%H%M%S')}{ext}"
            os.replace(tmp, path)
        return path
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def write_csv(path, tables) -> str:
    """One table. When several different requests returned data, a first column says which one each row is from."""
    many = len(tables) > 1
    rows = [({"request": name, **r} if many else r) for name, rs in tables.items() for r in rs]

    def write(p):
        with open(p, "w", newline="", encoding="utf-8-sig", errors="replace") as fh:
            if rows:
                w = csv.DictWriter(fh, _columns(rows), restval="")
                w.writeheader()
                w.writerows(rows)
    return _replace_write(path, write)


def _col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref, v, column, style=""):
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        return f'<c r="{ref}" t="b"><v>{int(v)}</v></c>'
    s = str(v)
    # Excel keeps 15 digits, so longer numbers (some ids) go in as text to stay exact
    short = sum(ch.isdigit() for ch in s) <= 15
    if short and ((isinstance(v, (int, float)) and s.lower() not in ("nan", "inf", "-inf"))
                  or (_NUMERIC_COL.search(column) and _DECIMAL.match(s))):
        return f'<c r="{ref}"><v>{s}</v></c>'
    s = escape(_ILLEGAL.sub("", s)[:MAX_CELL])
    return f'<c r="{ref}"{style} t="inlineStr"><is><t xml:space="preserve">{s}</t></is></c>'


def _sheet_names(names):
    used, out = set(), []
    for n in names:
        base = re.sub(r"[\[\]:*?/\\\x00-\x1f]", " ", n).strip(" '")[:31].strip(" '") or "Sheet"
        if base.lower() == "history":       # reserved by Excel
            base = "History data"
        name, i = base, 2
        while name.lower() in used:
            suffix = f" ({i})"
            name, i = base[:31 - len(suffix)] + suffix, i + 1
        used.add(name.lower())
        out.append(name)
    return out


_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_STYLES = (f'{_HEAD}<styleSheet {_NS}>'
           '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
           '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
           '<fills count="2"><fill><patternFill patternType="none"/></fill>'
           '<fill><patternFill patternType="gray125"/></fill></fills>'
           '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
           '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
           '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
           '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs></styleSheet>')


def _write_sheet(fh, rows):
    cols = _columns(rows)

    def w(s):
        fh.write(s.encode("utf-8"))

    w(f"{_HEAD}<worksheet {_NS}>")
    if cols:
        w('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
          'state="frozen"/></sheetView></sheetViews><cols>')
        for i, c in enumerate(cols, 1):
            width = max([len(c)] + [len(str(r.get(c) or "")) for r in rows[:200]])
            w(f'<col min="{i}" max="{i}" width="{min(width, 50) + 3}" customWidth="1"/>')
        w("</cols>")
    w("<sheetData>")
    if cols:
        letters = [(_col(i), c) for i, c in enumerate(cols, 1)]
        w('<row r="1">' + "".join(_cell(f"{L}1", c, "", ' s="1"') for L, c in letters) + "</row>")
        for n, r in enumerate(rows, 2):
            w(f'<row r="{n}">' + "".join(_cell(f"{L}{n}", r.get(c), c) for L, c in letters) + "</row>")
    w("</sheetData>")
    if cols:
        w(f'<autoFilter ref="A1:{_col(len(cols))}{len(rows) + 1}"/>')
    w("</worksheet>")


def write_xlsx(path, tables) -> tuple:
    """One sheet per table. Returns (path written, [warnings])."""
    warns, sheets = [], []
    for name, rows in tables.items():
        if len(_columns(rows)) > MAX_COLS:
            raise ValueError(f"'{name}' has more than {MAX_COLS:,} columns, which Excel can't hold; use --csv")
        if any(isinstance(v, str) and len(v) > MAX_CELL for r in rows for v in r.values()):
            warns.append(f"'{name}': some cells were cut to Excel's {MAX_CELL:,}-character limit. "
                         "Use --expand for nested lists, or --csv or --report for the full text")
        for i in range(0, len(rows) or 1, MAX_ROWS - 1):
            sheets.append((name, rows[i:i + MAX_ROWS - 1]))
    names = _sheet_names([n for n, _ in sheets])
    ids = range(1, len(sheets) + 1)

    def write(p):
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", _HEAD +
                       '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default '
                       'Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                       '<Default Extension="xml" ContentType="application/xml"/>'
                       f'<Override PartName="/xl/workbook.xml" ContentType="{_CT}.sheet.main+xml"/>'
                       f'<Override PartName="/xl/styles.xml" ContentType="{_CT}.styles+xml"/>'
                       + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                                 f'ContentType="{_CT}.worksheet+xml"/>' for i in ids) + "</Types>")
            z.writestr("_rels/.rels", f'{_HEAD}{_PKG}<Relationship Id="rId1" Type="{_REL}/officeDocument" '
                                      'Target="xl/workbook.xml"/></Relationships>')
            z.writestr("xl/_rels/workbook.xml.rels", _HEAD + _PKG + "".join(
                f'<Relationship Id="rId{i}" Type="{_REL}/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in ids)
                + f'<Relationship Id="rId{len(sheets) + 1}" Type="{_REL}/styles" Target="styles.xml"/></Relationships>')
            z.writestr("xl/workbook.xml", f'{_HEAD}<workbook {_NS} xmlns:r="{_REL}"><sheets>' + "".join(
                f'<sheet name="{escape(n, {chr(34): "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>'
                for i, n in zip(ids, names)) + "</sheets></workbook>")
            z.writestr("xl/styles.xml", _STYLES)
            for i, (_, rows) in zip(ids, sheets):
                with z.open(f"xl/worksheets/sheet{i}.xml", "w", force_zip64=True) as fh:
                    _write_sheet(fh, rows)
    return _replace_write(path, write), warns
