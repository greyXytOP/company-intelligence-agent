"""Google Sheets as the input and output surface.

Columns are found by header name, so their order can change and extra columns are left alone.
Only the Status column and the output columns are ever written.
"""

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import gspread
from google.auth.exceptions import TransportError
from gspread.utils import ValueInputOption, rowcol_to_a1
from requests.exceptions import RequestException

from app.utils.logger import get_logger
from app.utils.retry import with_retry

log = get_logger(__name__)

INPUT_COLUMNS = ["Company Name", "Website", "Industry", "Location", "Status"]
OUTPUT_COLUMNS = ["Qualification", "Confidence", "Key Finding", "Company Overview", "Detected Industry",
                  "AI Automation Fit", "B2B SaaS Fit", "Business Opportunities", "AI Reasoning",
                  "Missing Information", "Evidence URLs", "Follow Up Question", "Last Researched",
                  "Error Details"]
_CELL_LIMIT = 45_000


class SheetError(Exception):
    """The spreadsheet could not be read or written."""


@dataclass(slots=True)
class SheetRow:
    number: int
    name: str
    website: str
    industry: str
    location: str
    status: str
    error: str = ""

    @property
    def identity(self) -> tuple[str, str]:
        return self.name.lower(), self.website.lower()


def parse_credentials(value: str) -> dict:
    """Accept the service account key as a path to the JSON file, as raw JSON or as base64 encoded JSON."""
    value = value.strip()
    if not value:
        raise SheetError("GOOGLE_SERVICE_ACCOUNT_JSON is not set")
    try:
        if value.endswith(".json"):
            value = Path(value).read_text("utf-8")
        elif not value.startswith("{"):
            value = base64.b64decode(value).decode()
        return json.loads(value)
    except ValueError as exc:
        raise SheetError("GOOGLE_SERVICE_ACCOUNT_JSON is neither JSON nor base64 encoded JSON") from exc
    except OSError as exc:
        raise SheetError(f"The service account key file cannot be read: {value}") from exc


def _temporary(exc: Exception) -> bool:
    if isinstance(exc, gspread.exceptions.APIError):
        return exc.code in (408, 429) or exc.code >= 500
    return isinstance(exc, (RequestException, TransportError))


class GoogleSheet:
    def __init__(self, credentials: str, sheet_id: str, tab: str):
        self._credentials, self._sheet_id, self._tab = credentials, sheet_id, tab
        self._worksheet: gspread.Worksheet | None = None
        self._columns: dict[str, int] = {}

    def _retry[T](self, call: Callable[[], T], label: str) -> T:
        try:
            return with_retry(call, attempts=5, base_delay=3, should_retry=_temporary, label=label,
                              retry_on=(gspread.exceptions.GSpreadException, RequestException, TransportError))
        except (gspread.exceptions.GSpreadException, RequestException, TransportError, PermissionError) as exc:
            raise SheetError(f"Google Sheets {label} failed: {type(exc).__name__}: {exc}") from exc

    def _sheet(self) -> gspread.Worksheet:
        if self._worksheet is None:
            if not self._sheet_id:
                raise SheetError("GOOGLE_SHEET_ID is not set")
            info = parse_credentials(self._credentials)

            def connect() -> gspread.Worksheet:
                client = gspread.service_account_from_dict(
                    info, scopes=["https://www.googleapis.com/auth/spreadsheets"])
                client.set_timeout(30)
                return client.open_by_key(self._sheet_id).worksheet(self._tab)

            self._worksheet = self._retry(connect, "connection")
        return self._worksheet

    def read_rows(self) -> list[SheetRow]:
        """All rows that have a company name or a website."""
        sheet = self._sheet()
        values = self._retry(sheet.get_all_values, "read")
        self._columns = self._ensure_headers(sheet, values[0] if values else [])
        rows = []
        for number, cells in enumerate(values[1:], start=2):
            def cell(title: str, cells: list[str] = cells) -> str:
                index = self._columns[title] - 1
                return cells[index].strip() if index < len(cells) else ""

            if cell("Company Name") or cell("Website"):
                rows.append(SheetRow(number, cell("Company Name"), cell("Website"), cell("Industry"),
                                     cell("Location"), cell("Status"), cell("Error Details")))
        return rows

    def _ensure_headers(self, sheet: gspread.Worksheet, header: list[str]) -> dict[str, int]:
        columns: dict[str, int] = {}
        for index, title in enumerate(header, start=1):
            columns.setdefault(title.strip().lower(), index)
        missing = [t for t in INPUT_COLUMNS + OUTPUT_COLUMNS if t.lower() not in columns]
        if missing:
            start = len(header) + 1
            end = start + len(missing) - 1
            if end > sheet.col_count:
                self._retry(lambda: sheet.add_cols(end - sheet.col_count), "resize")
            self._retry(lambda: sheet.update([missing], f"{rowcol_to_a1(1, start)}:{rowcol_to_a1(1, end)}",
                                             value_input_option=ValueInputOption.raw), "header update")
            columns |= {title.lower(): start + i for i, title in enumerate(missing)}
        return {title: columns[title.lower()] for title in INPUT_COLUMNS + OUTPUT_COLUMNS}

    def write(self, row: SheetRow, values: dict[str, str]) -> None:
        """Update one row. Input columns other than Status are never accepted here.

        People may sort or delete rows while research is running, so the row is located again by its
        company name and website right before writing.
        """
        allowed = {"Status", *OUTPUT_COLUMNS}
        if not values.keys() <= allowed:
            raise ValueError(f"Refusing to overwrite input columns: {values.keys() - allowed}")
        current = self.read_rows()
        same = [r for r in current if r.identity == row.identity]
        if not same:
            raise SheetError(f"The row for {row.name or row.website} was changed or removed during research")
        row.number = min(same, key=lambda r: abs(r.number - row.number)).number
        data = [{"range": rowcol_to_a1(row.number, self._columns[title]), "values": [[text[:_CELL_LIMIT]]]}
                for title, text in values.items()]
        sheet = self._sheet()
        # RAW input stops text that starts with an equals sign from being run as a formula.
        self._retry(lambda: sheet.batch_update(data, value_input_option=ValueInputOption.raw), "update")
