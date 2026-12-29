"""The Google Sheets writer, against a stand-in for the gspread library."""

import sys
import types

import pytest

from engine import sheets

COLUMNS = ["name", "linkedin_url"]


class Worksheet:
    def __init__(self, rows):
        self.rows, self.raw = rows, None

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def update(self, *, range_name, values):
        assert range_name == "A1"
        self.rows[:1] = values

    def batch_update(self, updates):
        for u in updates:
            self.rows[int(u["range"][1:]) - 1] = u["values"][0]

    def append_rows(self, rows, value_input_option):
        self.raw = value_input_option
        self.rows += rows


@pytest.fixture
def sheet(monkeypatch):
    ws = Worksheet([])
    book = types.SimpleNamespace(worksheet=lambda title: ws)
    client = types.SimpleNamespace(open_by_key=lambda key: book)
    fake = types.SimpleNamespace(service_account=lambda filename: client, WorksheetNotFound=KeyError)
    monkeypatch.setitem(sys.modules, "gspread", fake)
    return ws


def push(*rows):
    return sheets.push([dict(zip(COLUMNS, r)) for r in rows], COLUMNS, "id", "creds.json")


def test_a_second_push_updates_people_instead_of_adding_them_again(sheet):
    assert push(("Ann", "in/ann"))["appended"] == 1
    result = push(("Ann Demo", "in/ann"), ("Bob", "in/bob"))
    assert (result["updated"], result["appended"]) == (1, 1)
    assert sheet.rows == [COLUMNS, ["Ann Demo", "in/ann"], ["Bob", "in/bob"]]
    assert sheet.raw == "RAW"                              # so a name like "=1+1" is never run as a formula


def test_a_sheet_with_other_columns_is_left_alone(sheet):
    sheet.rows += [["colour"], ["red"]]
    result = push(("Ann", "in/ann"))
    assert not result["ok"] and "different columns" in result["reason"]
    assert sheet.rows == [["colour"], ["red"]]
