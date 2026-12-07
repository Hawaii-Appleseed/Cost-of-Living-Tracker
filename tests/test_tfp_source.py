"""tfp-updater: USDA's Oct-2026 move to www.fna.usda.gov and the new file names
(CostofFood<Mon><yyyy>AKHI.pdf / ...Thrifty.pdf), plus both reference-row layouts.
The monthly update wrote a null TFP block on 2026-12-07 because neither was handled.
"""
import importlib.util
import sys
import types
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
for _name in ("pdfplumber", "requests"):
    if _name not in sys.modules:
        sys.modules[_name] = types.ModuleType(_name)
if not hasattr(sys.modules["requests"], "RequestException"):
    sys.modules["requests"].RequestException = Exception  # type: ignore[attr-defined]

_spec = importlib.util.spec_from_file_location("tfp_updater_src", _ROOT / "tfp-updater.py")
tfp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tfp)

AKHI_TEXT = ("Official USDA Thrifty Food Plan Costs:\nAlaska and Hawaii, October 2026 1\n"
             "Reference Family:5\nMale and Female, 20–50 years\n"
             "and Two Children, 6–8 and 9–11 years $1,303.90 $1,582.80\n1 The Thrifty Food Plan")
US_TEXT = ("Official USDA Thrifty Food Plan:\nU.S. Average, October 2026 1\n"
           "20-50 years $73.70 $319.10\nReference Family:4\nMale and Female, 20–50 years\n"
           "$236.50 $1,024.60\nand Two Children, 6–8 and 9–11 years\n1 The Thrifty Food Plan")


def test_akhi_row_figures_after_label():
    assert tfp.parse_values(AKHI_TEXT) == (1303.90, 1582.80)
    assert tfp.parse_period(AKHI_TEXT) == "2026-10"


def test_national_row_figures_between_label_lines():
    assert tfp.parse_values(US_TEXT) == (236.50, 1024.60)


def test_new_style_walks_back_to_latest_published_month(monkeypatch):
    tried = []

    def fake_fetch(url, timeout=30):
        tried.append(url)
        return b"%PDF-1.7 ..." if url.endswith("CostofFoodOct2026AKHI.pdf") else None

    monkeypatch.setattr(tfp, "try_fetch", fake_fetch)
    body, url = tfp.fetch_pdf_new_style("AKHI", today=date(2026, 12, 7))
    assert url == "https://www.fna.usda.gov/sites/default/files/resource-files/CostofFoodOct2026AKHI.pdf"
    assert tried[0].endswith("CostofFoodDec2026AKHI.pdf")


def test_new_style_index_fallback_picks_newest(monkeypatch):
    index = ('<a href="/sites/default/files/resource-files/CostofFoodSep2026Thrifty.pdf">'
             '<a href="/sites/default/files/resource-files/CostofFoodOct2026Thrifty.pdf">'
             '<a href="/sites/default/files/resource-files/CostofFoodOct2026AKHI.pdf">')

    def fake_fetch(url, timeout=30):
        if url == tfp.INDEX_URL:
            return index.encode()
        return b"%PDF-1.7" if url.endswith(".pdf") else None

    monkeypatch.setattr(tfp, "try_fetch", fake_fetch)
    _, url = tfp.fetch_pdf_new_style_via_index("Thrifty")
    assert url.endswith("/CostofFoodOct2026Thrifty.pdf")
    assert url.startswith("https://www.fna.usda.gov/")
