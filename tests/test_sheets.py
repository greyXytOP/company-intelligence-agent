import base64

import pytest

from app.integrations.google_sheets import INPUT_COLUMNS, OUTPUT_COLUMNS, GoogleSheet, SheetError, parse_credentials


class Worksheet:
    """Behaves like the parts of gspread.Worksheet that are used."""

    def __init__(self, values):
        self.values, self.col_count = values, 40

    def get_all_values(self):
        width = max(len(r) for r in self.values)
        return [r + [""] * (width - len(r)) for r in self.values]

    def update(self, values, _range, value_input_option):
        self.values[0].extend(values[0])

    def batch_update(self, data, value_input_option):
        from gspread.utils import a1_to_rowcol

        assert str(value_input_option.value) == "RAW"
        for item in data:
            row, col = a1_to_rowcol(item["range"])
            cells = self.values[row - 1]
            cells.extend([""] * (col - len(cells)))
            cells[col - 1] = item["values"][0][0]


def sheet_with(*rows, header=None):
    sheet = GoogleSheet("", "id", "Companies")
    sheet._worksheet = Worksheet([list(header or INPUT_COLUMNS), *map(list, rows)])
    return sheet


def test_reads_rows_and_adds_missing_headers():
    sheet = sheet_with(["Acme", "acme.com", "", "", "Pending"], ["", "", "", "", ""], ["Beta", "beta.com"])
    rows = sheet.read_rows()
    assert [(r.number, r.name) for r in rows] == [(2, "Acme"), (4, "Beta")]
    assert sheet._worksheet.values[0] == INPUT_COLUMNS + OUTPUT_COLUMNS


def test_columns_are_found_by_name():
    row = sheet_with(["x", "acme.com", "Acme"], header=["Owner", " website", "COMPANY NAME"]).read_rows()[0]
    assert (row.name, row.website) == ("Acme", "acme.com")


def test_write_follows_a_moved_row_and_keeps_input():
    sheet = sheet_with(["Acme", "acme.com", "Freight", "Pune", "Pending"], ["Beta", "beta.com"])
    row = sheet.read_rows()[0]
    values = sheet._worksheet.values
    values[1], values[2] = values[2], values[1]
    sheet.write(row, {"Status": "Completed", "Qualification": "=1+1"})
    assert values[2][:6] == ["Acme", "acme.com", "Freight", "Pune", "Completed", "=1+1"]
    assert values[1] == ["Beta", "beta.com"]


def test_write_refuses_input_columns_and_removed_rows():
    sheet = sheet_with(["Acme", "acme.com"])
    row = sheet.read_rows()[0]
    with pytest.raises(ValueError, match="input columns"):
        sheet.write(row, {"Website": "x"})
    del sheet._worksheet.values[1]
    with pytest.raises(SheetError, match="removed"):
        sheet.write(row, {"Status": "Completed"})


def test_credentials_formats(tmp_path):
    raw = '{"type": "service_account"}'
    assert parse_credentials(raw) == parse_credentials(base64.b64encode(raw.encode()).decode())
    key_file = tmp_path / "key.json"
    key_file.write_text(raw)
    assert parse_credentials(str(key_file)) == parse_credentials(raw)
    for bad in ("", "%%%", "missing.json"):
        with pytest.raises(SheetError):
            parse_credentials(bad)
