"""Keep the Google Sheet in sync with the database.

The tool only writes the columns in `column_map`; any other columns (notes etc.)
are never touched. Rows are located by the Tracker ID column.
"""

import sqlite3
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import status
from .digest import gmail_link
from .issues import log_issue
from .timeutil import to_local
from .tracker import new_id
from .urls import PLATFORM_NAMES, detect_ats, normalize_url

EMAIL_CATEGORIES = ["confirmation", "assessment", "interview", "offer", "rejection"]
FIELDS = [
    "company",
    "role",
    "job_url",
    "platform",
    "status",
    "applied_at",
    "last_updated",
    "tracker_id",
    "easy_apply",
    "linkedin_url",
] + [f for c in EMAIL_CATEGORIES for f in (f"dates_{c}", f"emails_{c}")]
LINK_LABEL = "Open email"


class Links(list):
    """A cell of clickable links, one (label, url) per line. Written as rich text."""


class SheetDate(str):
    """A date cell: written as a real date (so the column sorts and filters by date), shown in
    the sheet's date_format. Text that isn't a date in that format is written as text."""


# strftime -> Sheets number-format pattern, for the parts date_format uses.
_PATTERN = [("%d", "dd"), ("%B", "mmmm"), ("%b", "mmm"), ("%m", "mm"), ("%Y", "yyyy"), ("%y", "yy")]


def sheet_date_pattern(date_format: str) -> str:
    for a, b in _PATTERN:
        date_format = date_format.replace(a, b)
    return date_format


def date_serial(text: str, date_format: str) -> int | None:
    """'24-Oct-2026' -> the Sheets serial day number (days-1899), or None."""
    try:
        d = datetime.strptime(text.strip(), date_format).date()
    except ValueError:
        return None
    return (d - date(1899, 12, 30)).days


def iso_from_sheet_date(text: str, date_format: str, tz: str) -> str | None:
    """A Date cell's text -> ISO 8601 at local midnight, how the database stores applied_at."""
    try:
        return datetime.strptime(text.strip(), date_format).replace(tzinfo=ZoneInfo(tz)).isoformat()
    except ValueError:
        return None


def col_letter(idx: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    out = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        out = chr(65 + rem) + out
    return out


def plan_columns(header: list[str], column_map: dict[str, str]) -> tuple[dict[str, int], list[str]]:
    """Map each field to a column index, appending missing headers at the end.

    Returns (field -> index, header names to append).
    """
    lookup = {h.strip().lower(): i for i, h in enumerate(header) if h and h.strip()}
    width = len(header)
    index, to_append = {}, []
    for field in FIELDS:
        name = column_map.get(field)
        if not name:
            continue
        if name.strip().lower() in lookup:
            index[field] = lookup[name.strip().lower()]
        else:
            index[field] = width + len(to_append)
            to_append.append(name)
    return index, to_append


def email_cells(emails: list[dict], tz: str, date_format: str, gmail_account: int = 0) -> dict:
    """Per kind of email: dates (one line each, oldest first) and matching clickable links."""
    out = {}
    for c in EMAIL_CATEGORIES:
        mine = [e for e in emails if e["category"] == c]
        out[f"dates_{c}"] = "\n".join(
            to_local(e["received_at"], tz, date_only=True, date_format=date_format) for e in mine
        )
        out[f"emails_{c}"] = Links(
            (LINK_LABEL, gmail_link(e["gmail_id"], gmail_account)) for e in mine
        )
    return out


def rich_links(links: Links) -> dict:
    """CellData for updateCells: the labels joined by newlines, each linked to its URL."""
    text, runs = "", []
    for label, url in links:
        if text:
            runs.append({"startIndex": len(text), "format": {}})  # the newline isn't part of a link
            text += "\n"
        runs.append({"startIndex": len(text), "format": {"link": {"uri": url}}})
        text += label
    cell = {"userEnteredValue": {"stringValue": text}}
    if runs:
        cell["textFormatRuns"] = runs
    return cell


def cell_values(
    app: dict, tz: str, date_format: str = "%Y-%m-%d", gmail_account: int = 0
) -> dict[str, str]:
    return {
        "company": app["company"] or "",
        "role": app["role"] or "",
        "job_url": app["job_url"] or "",
        # ats holds a detected ATS key, or the user's own Platform text from backfill.
        "platform": PLATFORM_NAMES.get(app["ats"], app["ats"] or ""),
        "status": app["status"] or "",
        "applied_at": SheetDate(
            to_local(app["applied_at"], tz, date_only=True, date_format=date_format)
        ),
        "last_updated": to_local(app["last_updated"], tz, date_format=date_format),
        "tracker_id": app["id"],
        "easy_apply": "Yes" if app.get("easy_apply") else "No",
        "linkedin_url": app.get("linkedin_url") or "",
        **email_cells(app.get("emails") or [], tz, date_format, gmail_account),
    }


class SheetSync:
    def __init__(
        self,
        service,
        spreadsheet_id: str,
        gid: int,
        column_map: dict[str, str],
        tz: str,
        header_row: int = 1,
        date_format: str = "%Y-%m-%d",
        gmail_account: int = 0,
    ):
        self.api = service.spreadsheets()
        self.sid = spreadsheet_id
        self.gid = int(gid)
        self.column_map = column_map
        self.tz = tz
        self.header_row = header_row
        self.date_format = date_format
        self.gmail_account = gmail_account
        self._tab = None

    # -- sheet access --------------------------------------------------------

    def _props(self) -> dict:
        meta = self.api.get(spreadsheetId=self.sid, fields="sheets.properties").execute()
        for sheet in meta["sheets"]:
            if sheet["properties"]["sheetId"] == self.gid:
                return sheet["properties"]
        raise SystemExit(f"No tab with gid {self.gid} in spreadsheet {self.sid}")

    @property
    def tab(self) -> str:
        if self._tab is None:
            self._tab = self._props()["title"]
        return self._tab

    def _a1(self, rng: str) -> str:
        return f"'{self.tab.replace(chr(39), chr(39) * 2)}'!{rng}"

    def read(self) -> list[list[str]]:
        resp = self.api.values().get(spreadsheetId=self.sid, range=self._a1("A:ZZ")).execute()
        return resp.get("values", [])

    def _ensure_grid(self, rows: int, cols: int) -> None:
        grid = self._props()["gridProperties"]
        requests = []
        if cols > grid["columnCount"]:
            requests.append(
                {
                    "appendDimension": {
                        "sheetId": self.gid,
                        "dimension": "COLUMNS",
                        "length": cols - grid["columnCount"],
                    }
                }
            )
        if rows > grid["rowCount"]:
            # Inserted just above the last row, not appended after it: a filter view or filter that
            # reaches the last row then grows to cover the new rows (the user's filter view).
            n, last = rows - grid["rowCount"] + 50, grid["rowCount"] - 1
            requests.append(
                {
                    "insertDimension": {
                        "range": {
                            "sheetId": self.gid,
                            "dimension": "ROWS",
                            "startIndex": last,
                            "endIndex": last + n,
                        },
                        "inheritFromBefore": True,
                    }
                }
            )
        if requests:
            self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": requests}).execute()

    def _write(self, cells: list[tuple[str, str]]) -> None:
        for start in range(0, len(cells), 500):
            chunk = cells[start : start + 500]
            body = {
                "valueInputOption": "RAW",
                "data": [{"range": self._a1(r), "values": [[v]]} for r, v in chunk],
            }
            self.api.values().batchUpdate(spreadsheetId=self.sid, body=body).execute()

    def _write_links(self, cells: list[tuple[int, int, Links]]) -> None:
        """(row number, column index, links) -> rich-text cells with clickable links."""
        requests = [
            {
                "updateCells": {
                    "range": {
                        "sheetId": self.gid,
                        "startRowIndex": row - 1,
                        "endRowIndex": row,
                        "startColumnIndex": col,
                        "endColumnIndex": col + 1,
                    },
                    "rows": [{"values": [rich_links(links)]}],
                    "fields": "userEnteredValue,textFormatRuns",
                }
            }
            for row, col, links in cells
        ]
        for start in range(0, len(requests), 500):
            self.api.batchUpdate(
                spreadsheetId=self.sid, body={"requests": requests[start : start + 500]}
            ).execute()

    def _write_dates(self, cells: list[tuple[int, int, str]]) -> None:
        """(row number, column index, text) -> real date cells in date_format; non-dates as text."""
        pattern = sheet_date_pattern(self.date_format)
        requests = []
        for row, col, text in cells:
            serial = date_serial(text, self.date_format) if text else None
            value = (
                {
                    "userEnteredValue": {"numberValue": serial},
                    "userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": pattern}},
                }
                if serial is not None
                else {"userEnteredValue": {"stringValue": text}}
            )
            requests.append(
                {
                    "updateCells": {
                        "range": {
                            "sheetId": self.gid,
                            "startRowIndex": row - 1,
                            "endRowIndex": row,
                            "startColumnIndex": col,
                            "endColumnIndex": col + 1,
                        },
                        "rows": [{"values": [value]}],
                        "fields": "userEnteredValue,userEnteredFormat.numberFormat",
                    }
                }
            )
        for start in range(0, len(requests), 500):
            self.api.batchUpdate(
                spreadsheetId=self.sid, body={"requests": requests[start : start + 500]}
            ).execute()

    def fix_dates(self) -> int:
        """Rewrite the Date column's text dates as real dates, keeping what each one says."""
        values, index = self._layout()
        col = index.get("applied_at")
        if col is None:
            return 0
        cells = [
            (n, col, row[col])
            for n, row in enumerate(values, start=1)
            if n > self.header_row
            and col < len(row)
            and date_serial(row[col], self.date_format) is not None
        ]
        self._write_dates(cells)
        return len(cells)

    def _layout(self) -> tuple[list[list[str]], dict[str, int]]:
        """Read the sheet, appending any missing header columns."""
        values = self.read()
        while len(values) < self.header_row:
            values.append([])
        header = values[self.header_row - 1]
        index, to_append = plan_columns(header, self.column_map)
        if to_append:
            self._ensure_grid(len(values), len(header) + len(to_append))
            self._write(
                [
                    (f"{col_letter(len(header) + i)}{self.header_row}", name)
                    for i, name in enumerate(to_append)
                ]
            )
            values[self.header_row - 1] = header + to_append
        return values, index

    # -- operations ----------------------------------------------------------

    def backfill(self, conn: sqlite3.Connection) -> tuple[int, list[str]]:
        """Import sheet rows that have no Tracker ID.

        Returns (count imported, warnings). A row whose link is already tracked is still
        imported, without the link, and reported so the user can fix it.
        """
        values, index = self._layout()

        def get(row: list[str], field: str) -> str:
            i = index.get(field)
            return row[i].strip() if i is not None and i < len(row) and row[i] else ""

        cells, warnings, imported = [], [], 0
        for offset, row in enumerate(values[self.header_row :], start=self.header_row + 1):
            company = get(row, "company")
            if not company or get(row, "tracker_id"):
                continue
            url = get(row, "job_url")
            job_url = normalize_url(url) if url else None
            raw_status = get(row, "status")
            if job_url:
                dup = conn.execute(
                    "SELECT company, role FROM applications WHERE job_url = ?", (job_url,)
                ).fetchone()
                if dup:
                    warnings.append(
                        f"row {offset} ({company}, {get(row, 'role') or '?'}) has the same link as "
                        f"{dup['company']}, {dup['role'] or '?'}; imported without the link, please fix it in the sheet"
                    )
                    log_issue(
                        "tracking",
                        "duplicate_link",
                        url=url,
                        note=warnings[-1],
                        context={"row": offset},
                    )
                    job_url = None
            app_id = new_id()
            conn.execute(
                "INSERT INTO applications(id, company, role, job_url, ats, source, status, applied_at, dirty) "
                "VALUES(?, ?, ?, ?, ?, 'sheet', ?, ?, 0)",
                (
                    app_id,
                    company,
                    get(row, "role") or None,
                    job_url,
                    get(row, "platform") or (detect_ats(url) if url else None),
                    status.normalize(raw_status) or raw_status or status.APPLIED,
                    iso_from_sheet_date(get(row, "applied_at"), self.date_format, self.tz)
                    or get(row, "applied_at")
                    or None,
                ),
            )
            cells.append((f"{col_letter(index['tracker_id'])}{offset}", app_id))
            imported += 1
        self._write(cells)
        return imported, warnings

    def push(self, conn: sqlite3.Connection) -> int:
        """Write every dirty application to its row (appending new rows). Returns count pushed."""
        dirty = [
            dict(r)
            for r in conn.execute("SELECT * FROM applications WHERE dirty = 1 ORDER BY applied_at")
        ]
        if not dirty:
            return 0
        values, index = self._layout()
        tid_col = index["tracker_id"]
        row_of = {
            row[tid_col].strip(): n
            for n, row in enumerate(values, start=1)
            if n > self.header_row and tid_col < len(row) and row[tid_col]
        }
        next_row = len(values) + 1
        cells, link_cells, date_cells = [], [], []
        for app in dirty:
            app["emails"] = [
                dict(e)
                for e in conn.execute(
                    "SELECT gmail_id, category, received_at FROM email_events WHERE application_id = ? ORDER BY received_at",
                    (app["id"],),
                )
            ]
            row = row_of.get(app["id"])
            if row is None:
                row, next_row = next_row, next_row + 1
            for field, value in cell_values(
                app, self.tz, self.date_format, self.gmail_account
            ).items():
                if field not in index:
                    continue
                if isinstance(value, Links):
                    link_cells.append((row, index[field], value))
                elif isinstance(value, SheetDate):
                    date_cells.append((row, index[field], str(value)))
                else:
                    cells.append((f"{col_letter(index[field])}{row}", value))
        self._ensure_grid(next_row, max(index.values()) + 1)
        self._write(cells)
        self._write_links(link_cells)
        self._write_dates(date_cells)
        conn.executemany(
            "UPDATE applications SET dirty = 0 WHERE id = ?", [(a["id"],) for a in dirty]
        )
        return len(dirty)
