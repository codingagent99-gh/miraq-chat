"""
reply_csv.py — the bot replies as a CSV file (reply_texts.py).

The admin pages (Shopify custom app, WordPress plugin) offer the messages as
a file to fill in Excel or Google Sheets, then read it back. The file has
three columns:

    Message name      the message's name (reply_texts labels, unique)
    Default message   the default text from the code; for reference only
    Your message      the store's own text, pre-filled where the store edited it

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

A file saved without UTF-8 (Excel's plain "CSV" turns emojis into "?") is
refused as a whole, so "?" never replaces an emoji in a saved reply.
"""

import csv
import io
from typing import Optional

import reply_texts

FILENAME = "miraq-bot-replies.csv"
HEADERS = ("Message name", "Default message", "Your message")
MAX_BYTES = 1024 * 1024
MAX_ROWS = 2000

_WRONG_FILE = ("This doesn't look like the bot replies file. Download the CSV from this page, "
               "fill in the \u201cYour message\u201d column and upload it again.")
_NOT_UTF8 = ("Some characters, like emojis, were lost when this file was saved. In Excel, use "
             "Save As and choose \u201cCSV UTF-8 (Comma delimited)\u201d, then upload it again.")


class CsvError(ValueError):
    """The whole file is refused; the message is for the store admin."""


def _norm(text) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


# ── Download ─────────────────────────────────────────────────────────────────

def build(features: Optional[dict]) -> str:
    """The file's text. Starts with a byte order mark so Excel reads it as
    UTF-8 (otherwise emojis show garbled)."""
    edited = reply_texts.overrides_from(features)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(HEADERS)
    for m in reply_texts.all_messages():
        writer.writerow([m.label, m.default, edited.get(m.key, "")])
    return "\ufeff" + out.getvalue()


# ── Upload ───────────────────────────────────────────────────────────────────

def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CsvError(_NOT_UTF8)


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


def check_upload(data: bytes, features: Optional[dict]) -> dict:
    """Read an uploaded file. Saves nothing.

    Returns {
        "texts":    {key: text}   the boxes to fill (only messages that change),
        "errors":   {key: message} texts that break the rules (shown under the box),
        "problems": [{"row", "name", "message"}]  everything to fix, by row,
        "changed":  number of messages that change,
    }
    Raises CsvError when the file as a whole can't be used.
    """
    if not data:
        raise CsvError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise CsvError("The file can be up to 1 MB.")
    text = _decode(data)
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text)))
    except csv.Error:
        raise CsvError(_WRONG_FILE)
    if len(rows) > MAX_ROWS:
        raise CsvError(_WRONG_FILE)

    # The header row: the first row that isn't empty.
    start = next((i for i, r in enumerate(rows) if any(c.strip() for c in r)), None)
    if start is None:
        raise CsvError("The file is empty.")
    names = [_norm(c).lower() for c in rows[start]]

    def column(title):
        return names.index(title.lower()) if title.lower() in names else None

    col_name, col_default, col_mine = (column(h) for h in HEADERS)
    if col_name is None or col_mine is None:
        raise CsvError(_WRONG_FILE)

    by_name = {_norm(m.label).lower(): m for m in reply_texts.all_messages()}
    edited = reply_texts.overrides_from(features)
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
        texts[m.key] = mine
        row_of[m.key] = number

    if lossy:
        raise CsvError(_NOT_UTF8)

    _, errors = reply_texts.validate(texts)
    for key, message in errors.items():
        problems.append({"row": row_of.get(key, 0), "name": reply_texts.get_message(key).label,
                         "message": message})
    problems.sort(key=lambda p: p["row"])
    return {"texts": texts, "errors": errors, "problems": problems, "changed": len(texts)}
