"""Google Sheets, signed in as a service account.

People own the Company and Website columns. The agent owns every column in AGENT_COLUMNS.
"""

import time
from dataclasses import dataclass
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from app import config

AGENT_COLUMNS = [
    "Status", "LH2 Domain", "Data Asset", "Ownership", "Verdict", "Score /12", "Confidence /100",
    "Evidence", "Biggest Risk", "Unknowns", "Follow-up Question", "Updated At",
]  # fmt: skip


@dataclass
class Row:
    number: int
    company: str
    website: str
    cells: dict[str, str]


class SheetError(Exception):
    pass


def column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


class Sheet:
    def __init__(self, session=None, sheet_id: str | None = None):
        self.session = session or AuthorizedSession(
            Credentials.from_service_account_info(
                config.service_account_info(), scopes=["https://www.googleapis.com/auth/spreadsheets"]
            )
        )
        self.base = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id or config.required('SHEET_ID')}"
        self.columns: dict[str, int] = {}
        self._tab: str | None = None

    def _call(self, method: str, path: str, **kwargs) -> dict:
        for attempt in range(4):
            response = self.session.request(method, self.base + path, timeout=30, **kwargs)
            if response.status_code not in (429, 500, 502, 503, 504):
                break
            time.sleep(2**attempt)
        if response.status_code >= 400:
            raise SheetError(f"Google Sheets returned HTTP {response.status_code}")
        return response.json()

    @property
    def tab(self) -> str:
        if self._tab is None:
            first = self._call("GET", "?fields=sheets.properties.title")["sheets"][0]
            self._tab = "'" + first["properties"]["title"].replace("'", "''") + "'"
        return self._tab

    def read_rows(self) -> list[Row]:
        path = f"/values/{quote(self.tab)}?valueRenderOption=UNFORMATTED_VALUE"
        values = self._call("GET", path).get("values", [])
        header = [str(v).strip() for v in (values[0] if values else [])]
        self.columns = {}
        for index, title in enumerate(header):
            self.columns.setdefault(title.lower(), index)
        if "company" not in self.columns or "website" not in self.columns:
            raise SheetError("The first row must contain Company and Website columns")
        missing = [c for c in AGENT_COLUMNS if c.lower() not in self.columns]
        if missing:
            for offset, title in enumerate(missing):
                self.columns[title.lower()] = len(header) + offset
            self._write([(1, title, title) for title in missing])
        rows = []
        for number, raw in enumerate(values[1:], 2):
            cell = lambda title, raw=raw: (  # noqa: E731
                str(raw[self.columns[title.lower()]]).strip()
                if self.columns[title.lower()] < len(raw)
                else ""
            )
            company, website = cell("Company"), cell("Website")
            cells = {c: cell(c) for c in AGENT_COLUMNS}
            if company or website or any(cells.values()):
                rows.append(Row(number, company[:200], website[:500], cells))
        return rows

    def _write(self, cells: list[tuple[int, str, object]]) -> None:
        if not cells:
            return
        # RAW stores text literally, so scraped content can never run as a formula.
        data = [
            {"range": f"{self.tab}!{column_letter(self.columns[title.lower()])}{row}", "values": [[value]]}
            for row, title, value in cells
        ]
        self._call("POST", "/values:batchUpdate", json={"valueInputOption": "RAW", "data": data})

    def append(self, companies: list[tuple[str, str]]) -> None:
        """Add rows below the table. INSERT_ROWS means a row someone is typing is never overwritten."""
        company, website = self.columns["company"], self.columns["website"]
        first, width = min(company, website), abs(company - website) + 1
        rows = []
        for name, url in companies:
            row: list = [None] * width
            row[company - first], row[website - first] = name, url
            rows.append(row)
        start = f"{self.tab}!{column_letter(first)}1"
        self._call(
            "POST",
            f"/values/{quote(start)}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS",
            json={"values": rows},
        )

    def reconcile(self, expected_for) -> int:
        """Rewrite every agent cell that differs from the database.

        This single rule covers new verdicts, failed writes, sorted rows and accidental edits.
        """
        changes = []
        rows = self.read_rows()
        for row, expected in zip(rows, expected_for(rows), strict=True):
            changes += [
                (row.number, title, value)
                for title, value in expected.items()
                if row.cells[title] != str(value)
            ]
        self._write(changes)
        return len(changes)
