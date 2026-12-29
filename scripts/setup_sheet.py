"""Prepare the spreadsheet: tab, headers, status menu and readable formatting.

Safe to run again. Existing company rows are never changed, and sample companies are only added to an
empty sheet when asked for.

Usage: python -m scripts.setup_sheet [samples]
"""

import sys

import gspread
from gspread.utils import ValueInputOption

from app.config import get_settings
from app.integrations.google_sheets import INPUT_COLUMNS, OUTPUT_COLUMNS, parse_credentials

HEADERS = INPUT_COLUMNS + OUTPUT_COLUMNS
STATUSES = ["Pending", "Processing", "Completed", "Failed", "Refresh"]
SAMPLES = [
    ["Delhivery", "delhivery.com", "Logistics", "Gurugram, India", "Pending"],
    ["Flexport", "flexport.com", "Logistics", "San Francisco, USA", "Pending"],
    ["Basecamp", "basecamp.com", "SaaS", "Chicago, USA", "Pending"],
    ["Broken Example", "not a website", "", "", "Pending"],
]
WIDTHS = {"Company Name": 170, "Website": 170, "Industry": 120, "Location": 150, "Status": 110,
          "Qualification": 140, "Confidence": 90, "Last Researched": 150}
COLOURS = {"Completed": (0.85, 0.94, 0.86), "Processing": (0.86, 0.91, 0.98), "Failed": (0.98, 0.87, 0.85),
           "Pending": (0.99, 0.95, 0.80), "High": (0.85, 0.94, 0.86), "Medium": (0.99, 0.95, 0.80),
           "Low": (0.98, 0.87, 0.85), "Insufficient Evidence": (0.91, 0.91, 0.91)}


def colour(rgb: tuple[float, float, float]) -> dict:
    return dict(zip(("red", "green", "blue"), rgb, strict=True))


def main() -> int:
    settings = get_settings()
    book = gspread.service_account_from_dict(
        parse_credentials(settings.google_service_account_json),
        scopes=["https://www.googleapis.com/auth/spreadsheets"]).open_by_key(settings.google_sheet_id)
    tabs = {tab.title: tab for tab in book.worksheets()}
    sheet = tabs.get(settings.google_sheet_tab)
    if sheet is None:
        only = next(iter(tabs.values()))
        if len(tabs) == 1 and not any(any(row) for row in only.get_all_values()):
            only.update_title(settings.google_sheet_tab)
            sheet = only
        else:
            sheet = book.add_worksheet(settings.google_sheet_tab, rows=500, cols=len(HEADERS))
    if not any(sheet.row_values(1)):
        sheet.update([HEADERS], "A1", value_input_option=ValueInputOption.raw)
    if sheet.row_values(1) != HEADERS:
        print("The header row was customised, so formatting was skipped. The application still works.")
        return 0

    grid = {"sheetId": sheet.id}
    body = grid | {"startRowIndex": 1}
    status, verdict = HEADERS.index("Status"), HEADERS.index("Qualification")
    evidence = HEADERS.index("Evidence URLs")
    requests = [
        {"updateSheetProperties": {"properties": grid | {"gridProperties": {
            "frozenRowCount": 1, "frozenColumnCount": 1}},
            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount"}},
        {"repeatCell": {"range": grid | {"endRowIndex": 1}, "cell": {"userEnteredFormat": {
            "textFormat": {"bold": True}, "backgroundColor": colour((0.90, 0.92, 0.95))}},
            "fields": "userEnteredFormat(textFormat,backgroundColor)"}},
        {"repeatCell": {"range": body, "cell": {"userEnteredFormat": {
            "wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
            "fields": "userEnteredFormat(wrapStrategy,verticalAlignment)"}},
        # Long links would make every row very tall if they were wrapped.
        {"repeatCell": {
            "range": body | {"startColumnIndex": evidence, "endColumnIndex": evidence + 1},
            "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP"}}, "fields": "userEnteredFormat.wrapStrategy"}},
        {"setDataValidation": {
            "range": body | {"startColumnIndex": status, "endColumnIndex": status + 1},
            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": s} for s in STATUSES]},
                     "showCustomUi": True, "strict": False}}},
    ]
    requests += [
        {"updateDimensionProperties": {
            "range": {"sheetId": sheet.id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": WIDTHS.get(title, 300)}, "fields": "pixelSize"}}
        for i, title in enumerate(HEADERS)]
    metadata = book.fetch_sheet_metadata({"fields": "sheets(properties.sheetId,conditionalFormats)"})
    has_rules = any(s.get("conditionalFormats") for s in metadata["sheets"]
                    if s["properties"]["sheetId"] == sheet.id)
    if not has_rules:
        requests += [
            {"addConditionalFormatRule": {"index": 0, "rule": {
                "ranges": [body | {"startColumnIndex": c, "endColumnIndex": c + 1} for c in (status, verdict)],
                "booleanRule": {"condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": text}]},
                                "format": {"backgroundColor": colour(rgb)}}}}}
            for text, rgb in COLOURS.items()]
    requests.append({"autoResizeDimensions": {"dimensions": {
        "sheetId": sheet.id, "dimension": "ROWS", "startIndex": 1, "endIndex": sheet.row_count}}})
    book.batch_update({"requests": requests})

    if "samples" in sys.argv[1:] and len(sheet.get_all_values()) == 1:
        sheet.update(SAMPLES, "A2", value_input_option=ValueInputOption.raw)
        print("Added sample companies")
    print(f"Ready: https://docs.google.com/spreadsheets/d/{book.id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
