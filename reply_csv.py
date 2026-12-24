"""
reply_csv.py — the bot replies as a CSV file (reply_texts.py).

The admin pages (Shopify custom app, WordPress plugin) offer the messages as
a file to fill in Excel or Google Sheets, then read it back. The file has
these columns:

    Message name      the message's name (reply_texts labels, unique)
    Default message   the default text from the code; for reference only
    Your message      the store's own text, pre-filled where the store edited it
    Guidelines        what each placeholder is filled in with; for reference only
    Edited by         who last changed the message; for reference only
    Edited on         when, in the store's time zone; for reference only

Reading an upload (check_upload) saves nothing. It returns the texts to put
in the page's boxes and anything to fix; the admin then saves as usual
(reply_texts.validate / apply_to_tenant). Rows are matched by
"Message name" only and "Default message" is never saved.

"Your message" on a row:
    empty                     no change
    same as the current text  no change
    same as the default       back to the default
    anything else             replaces the message (validate's rules)
    empty, but the default
    was edited                flagged: the text went in the wrong column
    changed, but someone else
    edited the message after
    the file was exported     flagged, so an old file doesn't undo their edit
                              (the row's "Edited on" isn't the current one)

A file saved without UTF-8 (Excel's plain "CSV" turns emojis into "?") is
refused as a whole, so "?" never replaces an emoji in a saved reply.

The same file can also be an Excel workbook (.xlsx): the WhatsApp admin chat
(channel_admin.py) sends one, because WhatsApp takes .xlsx documents and
phones edit them easily. check_upload reads either; the first sheet counts.
"""

import csv
import io
import re
from typing import Optional

import reply_texts

FILENAME = "miraq-reply-text.csv"
XLSX_FILENAME = "miraq-reply-text.xlsx"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
HEADERS = ("Message name", "Default message", "Your message")
# For reference only: what each placeholder is filled in with, and who last
# changed each message and when (store time zone). Ignored when a file comes back.
INFO_HEADERS = ("Guidelines", "Edited by", "Edited on")
MAX_BYTES = 1024 * 1024
MAX_ROWS = 2000

_WRONG_FILE = ("This doesn't look like the reply text file. Use the file exported from this "
               "page (.csv or .xlsx), with the \u201cYour message\u201d column filled in.")
_NOT_UTF8 = ("Some characters, like emojis, were lost when this file was saved. In Excel, use "
             "Save As and choose \u201cExcel Workbook (.xlsx)\u201d or \u201cCSV UTF-8 (Comma "
             "delimited)\u201d, then upload it again.")


class CsvError(ValueError):
    """The whole file is refused; the message is for the store admin. kind
    ("wrong_file", "not_utf8", "empty", "too_big") lets a chat word it its own way."""

    def __init__(self, message: str, kind: str = "wrong_file"):
        super().__init__(message)
        self.kind = kind


# How Excel writes a carriage return inside a cell. Apple Numbers (and some
# other apps) keep it as literal text when they save the file again.
_XLSX_CR_RE = re.compile(r"_x000D_", re.IGNORECASE)


def _norm(text) -> str:
    text = _XLSX_CR_RE.sub("", str(text or ""))
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _info(m, meta: dict, features: Optional[dict]) -> list:
    """[Guidelines, Edited by, Edited on] for message m."""
    info = reply_texts.edit_info(meta.get(m.key), features)
    return [reply_texts.guide_text(m.key), reply_texts.edited_by_label(info), info["on"] if info else ""]


# ── Download ─────────────────────────────────────────────────────────────────

def build(features: Optional[dict]) -> str:
    """The file's text. Starts with a byte order mark so Excel reads it as
    UTF-8 (otherwise emojis show garbled)."""
    edited = reply_texts.overrides_from(features)
    meta = reply_texts.meta_from(features)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(HEADERS + INFO_HEADERS)
    for m in reply_texts.all_messages():
        writer.writerow([m.label, m.default, edited.get(m.key, "")] + _info(m, meta, features))
    return "\ufeff" + out.getvalue()


def build_xlsx(features: Optional[dict]) -> bytes:
    """The same file as an Excel workbook: one sheet, header row in bold,
    texts kept as text (a reply starting with "=" is not a formula)."""
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font

    edited = reply_texts.overrides_from(features)
    meta = reply_texts.meta_from(features)
    wb = Workbook()
    ws = wb.active
    ws.title = "Reply text"
    ws.append(list(HEADERS + INFO_HEADERS))
    for m in reply_texts.all_messages():
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", v)
                   for v in [m.label, m.default, edited.get(m.key, "")] + _info(m, meta, features)])
    wrap = Alignment(wrap_text=True, vertical="top")
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
            cell.alignment = wrap
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for letter, width in (("A", 36), ("B", 60), ("C", 60), ("D", 60), ("E", 22), ("F", 26)):
        ws.column_dimensions[letter].width = width
    ws.freeze_panes = "A2"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ── Upload ───────────────────────────────────────────────────────────────────

def _is_xlsx(data: bytes) -> bool:
    """An .xlsx file is a zip archive."""
    return data[:4] == b"PK\x03\x04"


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _xlsx_rows(data: bytes) -> list:
    """The first sheet's rows as text, from row 1, so row numbers match Excel's."""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise CsvError(_WRONG_FILE)
    try:
        if not wb.worksheets:
            raise CsvError(_WRONG_FILE)
        rows = []
        for values in wb.worksheets[0].iter_rows(min_row=1, values_only=True):
            if len(rows) >= MAX_ROWS:
                raise CsvError(_WRONG_FILE)
            rows.append([_cell_text(v) for v in values])
        return rows
    finally:
        wb.close()


def _csv_rows(data: bytes) -> list:
    text = _decode(data)
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text)))
    except csv.Error:
        raise CsvError(_WRONG_FILE)
    if len(rows) > MAX_ROWS:
        raise CsvError(_WRONG_FILE)
    return rows


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CsvError(_NOT_UTF8, "not_utf8")


def _delimiter(text: str) -> str:
    """"," normally; ";" or tab where a spreadsheet's region setting used one."""
    first = text.split("\n", 1)[0]
    counts = {d: first.count(d) for d in (",", ";", "\t")}
    best = max(counts, key=counts.get)
    return best if counts[best] else ","


def _cp1252_lossy(text: str) -> str:
    """text as Excel's plain CSV would save it: characters outside the
    Windows code page become "?"."""
    return text.encode("cp1252", errors="replace").decode("cp1252")


def _edited_since(sheet_on: Optional[str], info: Optional[dict], editor_name: str) -> str:
    """What to tell the admin when someone else changed this message after the
    file was exported, else "". sheet_on is the row's "Edited on" cell, None in
    a file without that column (nothing to compare)."""
    if sheet_on is None or info is None or sheet_on == info["on"]:
        return ""
    if info["by"] and info["by"].lower() == " ".join(editor_name.split()).lower():
        return ""
    who = reply_texts.edited_by_label(info)
    return (f"Changed{f' by {who}' if who else ''} on {info['on']}, after this file was exported. "
            "Export the file again.")


def check_upload(data: bytes, features: Optional[dict], editor_name: str = "") -> dict:
    """Read an uploaded file (.csv, or .xlsx). Saves nothing. editor_name is
    the person uploading it: their own later edits don't make the file old.

    Returns {
        "texts":    {key: text}   the boxes to fill (only messages that change),
        "errors":   {key: message} texts that break the rules (shown under the box),
        "problems": [{"row", "name", "message"}]  everything to fix, by row,
        "changed":  number of messages that change,
    }
    Raises CsvError when the file as a whole can't be used.
    """
    if not data:
        raise CsvError("The file is empty.", "empty")
    if len(data) > MAX_BYTES:
        raise CsvError("The file can be up to 1 MB.", "too_big")
    rows = _xlsx_rows(data) if _is_xlsx(data) else _csv_rows(data)

    # The header row: the first row that isn't empty.
    start = next((i for i, r in enumerate(rows) if any(c.strip() for c in r)), None)
    if start is None:
        raise CsvError("The file is empty.", "empty")
    names = [_norm(c).lower() for c in rows[start]]

    def column(title):
        return names.index(title.lower()) if title.lower() in names else None

    col_name, col_default, col_mine = (column(h) for h in HEADERS)
    col_on = column(INFO_HEADERS[2])
    if col_name is None or col_mine is None:
        raise CsvError(_WRONG_FILE)

    by_name = {_norm(m.label).lower(): m for m in reply_texts.all_messages()}
    edited = reply_texts.overrides_from(features)
    meta = reply_texts.meta_from(features)
    seen, row_of, texts, problems = {}, {}, {}, []
    lossy = False

    def cell(r, i):
        return r[i] if i is not None and i < len(r) else ""

    for number, r in enumerate(rows[start + 1:], start=start + 2):
        if not any(c.strip() for c in r):
            continue
        name, mine = _norm(cell(r, col_name)), _norm(cell(r, col_mine))
        if not name:
            if mine:
                problems.append({"row": number, "name": "",
                                 "message": "The message name is empty, so this text can't be matched to a message."})
            continue
        m = by_name.get(name.lower())
        if m is None:
            problems.append({"row": number, "name": name,
                             "message": "There's no message with this name. Download the CSV again to get the current names."})
            continue
        if m.key in seen:
            problems.append({"row": number, "name": name,
                             "message": f"This message is also on row {seen[m.key]}. Only that row is used."})
            continue
        seen[m.key] = number

        default_cell = _norm(cell(r, col_default)) if col_default is not None else None
        default = _norm(m.default)
        if default_cell is not None and default_cell != default:
            if default_cell == _norm(_cp1252_lossy(m.default)):
                lossy = True
                continue
            if not mine:
                problems.append({"row": number, "name": m.label,
                                 "message": "\u201cDefault message\u201d isn't saved. "
                                            "Put your text in \u201cYour message\u201d."})
                continue
        if not mine or mine == _norm(edited.get(m.key, m.default)):
            continue
        since = _edited_since(_norm(cell(r, col_on)) if col_on is not None else None,
                              reply_texts.edit_info(meta.get(m.key), features), editor_name or "")
        if since:
            problems.append({"row": number, "name": m.label, "message": since})
            continue
        texts[m.key] = mine
        row_of[m.key] = number

    if lossy:
        raise CsvError(_NOT_UTF8, "not_utf8")

    _, errors = reply_texts.validate(texts)
    for key, message in errors.items():
        problems.append({"row": row_of.get(key, 0), "name": reply_texts.get_message(key).label,
                         "message": message})
    problems.sort(key=lambda p: p["row"])
    return {"texts": texts, "errors": errors, "problems": problems, "changed": len(texts)}
