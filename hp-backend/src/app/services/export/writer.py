"""Write export tables as one Excel workbook or a zip of CSV files."""

import csv
import io
import re
import zipfile

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_URL = re.compile(r"^https?://\S+$")
_MAX_COL_WIDTH = 60


def merge(tables) -> list:
    """Tables with the same title (one per account) stacked into one, in the
    order first seen: [(title, page, rows)]."""
    out: dict = {}
    for title, page, rows in tables:
        if title in out:
            out[title][1].extend(rows)
        else:
            out[title] = (page, list(rows))
    return [(t, page, rows) for t, (page, rows) in out.items()]


def _columns(rows) -> list:
    """Columns in first-seen order, "Account" first."""
    return list(dict.fromkeys(c for r in rows for c in r))


def _sheet_names(titles) -> list:
    """Excel sheet names: at most 31 characters, no []:*?/\\, unique."""
    names, used = [], set()
    for t in titles:
        base = _BAD_SHEET_CHARS.sub(" ", t).strip()[:31] or "Sheet"
        name, n = base, 2
        while name.lower() in used:
            suffix = f" ({n})"
            name, n = base[:31 - len(suffix)] + suffix, n + 1
        used.add(name.lower())
        names.append(name)
    return names


def _width(rows, col) -> int:
    longest = max([len(str(col))] + [len(str(r.get(col) or "")) for r in rows[:200]])
    return min(_MAX_COL_WIDTH, longest + 2)


def xlsx(tables, title: str, notes: list) -> bytes:
    """One workbook: a Contents sheet, then one sheet per table. Written in
    openpyxl's streaming mode, so a large export does not hold every cell
    object in memory at once."""
    tables = merge(tables)
    names = _sheet_names(t for t, _, _ in tables)
    wb = Workbook(write_only=True)
    bold = Font(bold=True)

    def styled(ws, value, font=None, link=False):
        c = WriteOnlyCell(ws, value=value)
        if font:
            c.font = font
        if link:
            c.hyperlink = value
            c.style = "Hyperlink"
        return c

    contents = wb.create_sheet("Contents")
    for col, width in zip("ABCD", (34, 28, 50, 10), strict=True):
        contents.column_dimensions[col].width = width
    contents.append([styled(contents, title, Font(bold=True, size=14))])
    for note in notes:
        contents.append([note])
    contents.append([])
    contents.append([styled(contents, h, bold) for h in ("Sheet", "Page", "Section", "Rows")])
    for name, (t, page, rows) in zip(names, tables, strict=True):
        contents.append([name, page, t, len(rows)])

    for name, (_, _, rows) in zip(names, tables, strict=True):
        ws = wb.create_sheet(name)
        cols = _columns(rows)
        for i, c in enumerate(cols, start=1):
            ws.column_dimensions[get_column_letter(i)].width = _width(rows, c)
        ws.freeze_panes = "B2"
        ws.append([styled(ws, c, bold) for c in cols])
        for r in rows:
            ws.append([styled(ws, v, link=True) if isinstance(v, str) and _URL.match(v) else v
                       for v in (r.get(c) for c in cols)])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def csv_zip(tables, title: str, notes: list) -> bytes:
    """A zip with one CSV per table (CSV holds one table) and a README."""
    tables = merge(tables)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", "\n".join([title, *notes, ""]))
        for name, (_, _, rows) in zip(_sheet_names(t for t, _, _ in tables), tables,
                                      strict=True):
            cols = _columns(rows)
            text = io.StringIO()
            w = csv.writer(text)
            w.writerow(cols)
            for r in rows:
                w.writerow(["" if r.get(c) is None else r.get(c) for c in cols])
            # utf-8-sig: Excel opens it with the right characters
            z.writestr(f"{name}.csv", text.getvalue().encode("utf-8-sig"))
    return buf.getvalue()
