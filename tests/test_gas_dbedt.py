"""gas-price-updater: DBEDT Monthly Energy Data fallback.

AAA put a Cloudflare challenge in front of gasprices.aaa.com (403 to scripts,
Dec 2026), so gas now comes from DBEDT's monthly averages of AAA's daily
prices. These tests build a tiny workbook shaped like DBEDT's.
"""
import importlib.util
import io
import sys
from datetime import datetime
from pathlib import Path

import openpyxl
import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_spec = importlib.util.spec_from_file_location("gas_updater", _ROOT / "gas-price-updater.py")
gas = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gas)

MONTHS = [datetime(2025, 10, 1), datetime(2026, 9, 1), datetime(2026, 10, 1), datetime(2026, 11, 1)]


def _sheet(wb, name, labels, base, last_month_missing=True):
    ws = wb.create_sheet(name)
    ws.append(["Series", "Unit", *MONTHS])
    ws.append(["Gasoline and Diesel Prices", None])
    for k, (label, unit) in enumerate(labels):
        vals = [base + k * 0.3 - 1.0, base + k * 0.3 - 0.1, base + k * 0.3, None if last_month_missing else 9.9]
        ws.append([label, unit, *vals])
    ws.append(["Gasoline", "Gallons", 1e6, 1e6, 1e6, 1e6])


def _workbook():
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    state = wb.create_sheet("State")
    state.append([48124733.93])
    state.append(["Series", "Unit", *MONTHS])
    state.append(["Gasoline - Regular, National", "$ per Gallon", 3.0, 4.0, 4.1, 4.2])
    state.append(["Gasoline - Regular, State", "$ per Gallon", 4.5, 5.5, 5.6, None])
    state.append(["Gasoline -Mid Grade, State ", "$ per Gallon", 4.8, 5.8, 5.9, None])
    state.append(["Gasoline -Premium, State", "$ per Gallon", 5.0, 6.0, 6.1, None])
    state.append(["Diesel, State", "$ per Gallon", 6.0, 7.0, 7.2, None])
    island = [("Gasoline - Regular", "$ per Gallon"), ("Gasoline - Mid Grade", "$ per Gallon"),
              ("Gasoline - Premium", "$ per Gallon"), ("Diesel", "$ per Gallon")]
    for name, base in (("Oahu", 5.5), ("Maui", 5.7), ("Hawaii", 5.6), ("Kauai", 5.8)):
        _sheet(wb, name, island, base)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parses_latest_common_month_with_changes():
    data, month = gas.parse_dbedt_workbook(_workbook())
    assert month == "2026-10"          # Nov has no State regular yet
    st = data["State"]
    assert (st["regular"], st["mid_grade"], st["premium"], st["diesel"]) == (5.6, 5.9, 6.1, 7.2)
    assert st["mom_change"] == pytest.approx(0.1)
    assert st["yoy_change"] == pytest.approx(1.1)
    assert data["Honolulu"]["regular"] == 5.5
    assert set(data) == {"State", "Honolulu", "Maui", "Hawaii", "Kauai"}


def test_national_rows_are_not_taken_for_the_state():
    data, _ = gas.parse_dbedt_workbook(_workbook())
    assert data["State"]["regular"] != 4.1


def test_finds_workbook_link_in_dated_folder():
    html = '<a href="https://dbedt.hawaii.gov/economic/files/2026/11/Monthly_Energy_Data.xlsx">x</a>'
    assert gas.find_dbedt_xlsx_url(html).endswith("/files/2026/11/Monthly_Energy_Data.xlsx")
    assert gas.find_dbedt_xlsx_url('<a href="/economic/files/2026/12/Monthly_Energy_Data.xlsx">') \
        == "https://dbedt.hawaii.gov/economic/files/2026/12/Monthly_Energy_Data.xlsx"


# ---- manual override (data/gas_manual.json) --------------------------------
import json  # noqa: E402
from datetime import date  # noqa: E402

AREAS = ("State", "Honolulu", "Maui", "Hawaii", "Kauai")


def _manual(tmp_path, when, prices=None):
    prices = prices if prices is not None else {
        a: {"regular": 5.50, "month_ago_regular": 5.40, "year_ago_regular": "$4.60"} for a in AREAS}
    p = tmp_path / "gas_manual.json"
    p.write_text(json.dumps({"date": when, "prices": prices}))
    return p


def test_empty_date_means_not_in_use(tmp_path):
    assert gas.load_manual(_manual(tmp_path, ""), today=date(2026, 12, 7)) is None


def test_reading_gives_changes_from_aaa_columns(tmp_path):
    data, when = gas.load_manual(_manual(tmp_path, "2026-12-05"), today=date(2026, 12, 7))
    assert when == "2026-12-05"
    assert data["Kauai"]["regular"] == 5.50
    assert data["Kauai"]["mom_change"] == pytest.approx(0.10)
    assert data["Kauai"]["yoy_change"] == pytest.approx(0.90)


def test_old_or_incomplete_readings_are_ignored(tmp_path, capsys):
    assert gas.load_manual(_manual(tmp_path, "2026-09-01"), today=date(2026, 12, 7)) is None
    partial = {a: {"regular": 5.5, "month_ago_regular": 5.4, "year_ago_regular": 4.6} for a in AREAS[:4]}
    assert gas.load_manual(_manual(tmp_path, "2026-12-05", partial), today=date(2026, 12, 7)) is None
    assert "Kauai" in capsys.readouterr().out


def test_newer_of_manual_and_dbedt_wins():
    manual = ({"State": {}}, "2026-12-05")
    dbedt = ({"State": {"regular": 5.6}}, "2026-10", "https://dbedt/x.xlsx")
    assert gas.choose_fallback(manual, dbedt)[1] == "2026-12-05"
    assert gas.choose_fallback(({"State": {}}, "2026-09-30"), dbedt)[1] == "2026-10"
    assert gas.choose_fallback(None, dbedt)[1] == "2026-10"
    assert gas.choose_fallback(manual, None)[2].startswith("manual:")
    assert gas.choose_fallback(None, None) is None


def test_template_in_repo_is_valid_and_unused():
    tpl = json.loads((_ROOT / "data" / "gas_manual.json").read_text())
    assert tpl["date"] == "" and set(tpl["prices"]) == set(AREAS)
