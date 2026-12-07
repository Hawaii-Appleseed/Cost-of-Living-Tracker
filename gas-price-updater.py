#!/usr/bin/env python3
"""
gas-price-updater.py
--------------------
Patches the gasData block in both squarespace-single-file.html and index.html
with Hawaiʻi gas prices, from one of two sources:

1. AAA Hawaiʻi (https://gasprices.aaa.com/?state=HI): the day's prices. Since
   Dec 2026 AAA puts a Cloudflare bot challenge in front of the page and
   answers 403 to scripted requests, so this normally fails; it is still tried
   first so the dashboard goes back to daily figures if access returns. Do
   not try to get around the challenge.
2. Hawaiʻi DBEDT Monthly Energy Data (Monthly_Energy_Data.xlsx, linked from
   https://dbedt.hawaii.gov/economic/energy-trends-2/): DBEDT's monthly
   averages of AAA's daily prices, per island, every grade. Same five areas:
   State, Oʻahu (Honolulu), Maui (Wailuku), Hawaiʻi (Hilo), Kauaʻi (Līhuʻe).
   Published about four weeks after the month ends. asOf is then "YYYY-MM".

Manual override: data/gas_manual.json. When AAA blocks scripts, someone can
read AAA's page in a normal browser and type the numbers in. A filled-in file
dated within the last MANUAL_MAX_AGE_DAYS days, and newer than DBEDT's latest
month, wins over DBEDT; otherwise it is ignored (with a note in the log). An
empty "date" means "not in use". asOf is then the reading's date.

Also appends a snapshot row to data/gas_prices_history.csv for time-series tracking.

Data pulled per county (regular grade only per user request):
    State, Honolulu, Maui, Hawaii, Kauai

Metro → county mapping:
    Hawaii (statewide) → State
    Honolulu            → Honolulu
    Kahului             → Maui      (same island as Wailuku; Kahului is the primary AAA label)
    Hilo                → Hawaii
    Lihue (Kauai)       → Kauai

Run:
    python3 gas-price-updater.py
    python3 gas-price-updater.py --dry-run
    python3 gas-price-updater.py --file squarespace-single-file.html
"""
from __future__ import annotations

import csv
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
from ha_common.html_patcher import patch_html_files  # noqa: E402
from ha_common.http_client import fetch_bytes, fetch_text  # noqa: E402
from ha_common.js_lit import js_lit as _js_lit  # noqa: E402
from ha_common.sanity import GAS_BOUNDS, scan_record  # noqa: E402
SOURCE_URL   = "https://gasprices.aaa.com/?state=HI"
DBEDT_PAGE   = "https://dbedt.hawaii.gov/economic/energy-trends-2/"
MANUAL_JSON  = PROJECT_ROOT / "data" / "gas_manual.json"
MANUAL_MAX_AGE_DAYS = 45
AREAS = ("State", "Honolulu", "Maui", "Hawaii", "Kauai")
HISTORY_CSV  = PROJECT_ROOT / "data" / "gas_prices_history.csv"

DEFAULT_FILES = [
    PROJECT_ROOT / "squarespace-single-file.html",
    PROJECT_ROOT / "index.html",
]

HISTORY_FIELDS = [
    "date", "region", "regular", "mid_grade", "premium", "diesel",
    "mom_change", "yoy_change", "source_url", "fetched_at",
]

# AAA metro name → HTML county key
METRO_MAP = {
    "Honolulu":       "Honolulu",
    "Kahului":        "Maui",
    "Wailuku":        "Maui",       # same island, keep as secondary check
    "Hilo":           "Hawaii",
    "Lihue (Kauai)":  "Kauai",
    "Lihue":          "Kauai",
}

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"

# ------------------------------------------------------------------
# Fetch
# ------------------------------------------------------------------
def fetch_html(url: str) -> str:
    # Keep the browser-like UA — AAA serves the metro tables to browsers.
    return fetch_text(url, headers={"User-Agent": UA}, timeout=30)


# ------------------------------------------------------------------
# Parse
# ------------------------------------------------------------------
TABLE_RE  = re.compile(r'<table[^>]*class="table-mob"[^>]*>(.*?)</table>', re.S)
H3_RE     = re.compile(r'<h3[^>]*>([^<]+)</h3>', re.S)
PRICE_RE  = re.compile(r'\$(\d+\.\d+)')

# Match all <td> cell texts in a table chunk
TD_RE = re.compile(r'<td[^>]*>\s*([^<]*?)\s*</td>', re.S)


def _parse_price(text: str) -> float | None:
    m = PRICE_RE.search(text)
    return float(m.group(1)) if m else None


def _parse_table(table_html: str) -> dict | None:
    """
    Rows: Current Avg, Yesterday Avg, Week Ago Avg, Month Ago Avg, Year Ago Avg
    Cols: label, Regular, Mid-Grade, Premium, Diesel
    Returns dict of { current, yesterday, week_ago, month_ago, year_ago }
    each containing { regular, mid_grade, premium, diesel }.
    """
    tds = [t.strip() for t in TD_RE.findall(table_html)]
    if len(tds) < 5:
        return None

    # Each row has 5 cells: label + 4 grades
    def get_row(label_substr: str) -> dict | None:
        for i, td in enumerate(tds):
            if label_substr.lower() in td.lower():
                chunk = tds[i:i + 5]
                if len(chunk) == 5:
                    return {
                        "regular":   _parse_price(chunk[1]),
                        "mid_grade": _parse_price(chunk[2]),
                        "premium":   _parse_price(chunk[3]),
                        "diesel":    _parse_price(chunk[4]),
                    }
        return None

    return {
        "current":    get_row("Current"),
        "yesterday":  get_row("Yesterday"),
        "week_ago":   get_row("Week Ago"),
        "month_ago":  get_row("Month Ago"),
        "year_ago":   get_row("Year Ago"),
    }


def parse_aaa_page(html: str) -> dict:
    """
    Returns: {
      "State":    { regular, mom_change, yoy_change, all_grades: {current, yesterday, ...} },
      "Honolulu": {...}, "Maui": {...}, "Hawaii": {...}, "Kauai": {...},
    }
    """
    # Split on each <h3> to find metro sections; state section is everything before first <h3>
    tables = TABLE_RE.findall(html)
    h3s    = H3_RE.findall(html)

    # Positions of tables and h3 headings in the raw html for ordering
    table_spans = [(m.start(), m.end(), m.group(1)) for m in TABLE_RE.finditer(html)]
    h3_spans    = [(m.start(), m.end(), m.group(1).strip()) for m in H3_RE.finditer(html)]

    # State table: the very first table-mob in the page
    if not table_spans:
        raise ValueError("No table.table-mob found — page structure may have changed")
    state_table_html = table_spans[0][2]
    state_rows = _parse_table(state_table_html)

    result: dict = {}

    if state_rows and state_rows["current"]:
        cur = state_rows["current"]
        mo  = state_rows["month_ago"]
        yr  = state_rows["year_ago"]
        mom = round(cur["regular"] - (mo["regular"] or 0), 3) if mo else 0.0
        yoy = round(cur["regular"] - (yr["regular"] or 0), 3) if yr else 0.0
        result["State"] = {
            "regular":     cur["regular"],
            "mid_grade":   cur["mid_grade"],
            "premium":     cur["premium"],
            "diesel":      cur["diesel"],
            "mom_change":  mom,
            "yoy_change":  yoy,
            "all_grades":  state_rows,
        }

    # Metro tables: match each <h3> to the next table-mob after it
    seen_counties: set[str] = set()
    for h3_pos, _, metro_name in h3_spans:
        county = METRO_MAP.get(metro_name.strip())
        if not county:
            continue
        if county in seen_counties:
            continue  # Kahului + Wailuku are both Maui — take first
        # Find the first table-mob that starts after this <h3>
        for t_pos, _, t_html in table_spans:
            if t_pos > h3_pos:
                rows = _parse_table(t_html)
                if rows and rows["current"]:
                    cur = rows["current"]
                    mo  = rows["month_ago"]
                    yr  = rows["year_ago"]
                    mom = round(cur["regular"] - (mo["regular"] or 0), 3) if mo else 0.0
                    yoy = round(cur["regular"] - (yr["regular"] or 0), 3) if yr else 0.0
                    result[county] = {
                        "regular":    cur["regular"],
                        "mid_grade":  cur["mid_grade"],
                        "premium":    cur["premium"],
                        "diesel":     cur["diesel"],
                        "mom_change": mom,
                        "yoy_change": yoy,
                        "all_grades": rows,
                    }
                    seen_counties.add(county)
                break

    return result


# ------------------------------------------------------------------
# DBEDT fallback (monthly averages of AAA's daily prices)
# ------------------------------------------------------------------
# workbook sheet → dashboard county key
DBEDT_SHEETS = {"State": "State", "Oahu": "Honolulu", "Maui": "Maui",
                "Hawaii": "Hawaii", "Kauai": "Kauai"}
# normalised row label → grade. The State sheet also carries national rows
# ("Gasoline - Regular, National"), which _norm_label leaves unmatched.
DBEDT_GRADES = {"gasoline-regular": "regular", "gasoline-midgrade": "mid_grade",
                "gasoline-premium": "premium", "diesel": "diesel"}
DBEDT_XLSX_RE = re.compile(r'href="([^"]*Monthly_Energy_Data[^"]*\.xlsx)"', re.I)


def _norm_label(label: str) -> str:
    s = re.sub(r"\s+", "", str(label or "")).lower()
    s = s.removesuffix(",state")
    return s


def find_dbedt_xlsx_url(page_html: str) -> str | None:
    """The workbook sits in a dated upload folder (/files/2026/11/…), so read
    its current link from the DBEDT page rather than building the URL."""
    m = DBEDT_XLSX_RE.search(page_html)
    if not m:
        return None
    href = m.group(1)
    return href if href.startswith("http") else "https://dbedt.hawaii.gov" + href


def parse_dbedt_workbook(xlsx_bytes: bytes) -> tuple[dict, str]:
    """Return (data, "YYYY-MM") for the newest month every area has a regular price for.

    data has the same shape parse_aaa_page returns, so the rest of the
    pipeline (sanity check, history CSV, HTML block) is unchanged.
    """
    import io
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    series: dict[str, dict[str, dict[str, float]]] = {}
    for sheet, county in DBEDT_SHEETS.items():
        if sheet not in wb.sheetnames:
            raise ValueError(f"DBEDT workbook has no '{sheet}' sheet")
        rows = list(wb[sheet].iter_rows(values_only=True))
        hdr_i = next((i for i, r in enumerate(rows) if "Series" in r), None)
        if hdr_i is None:
            raise ValueError(f"DBEDT '{sheet}' sheet: no 'Series' header row")
        hdr = rows[hdr_i]
        label_col = hdr.index("Series")
        months = {j: v.strftime("%Y-%m") for j, v in enumerate(hdr) if hasattr(v, "strftime")}
        grades: dict[str, dict[str, float]] = {}
        for r in rows[hdr_i + 1:]:
            grade = DBEDT_GRADES.get(_norm_label(r[label_col]))
            unit = str(r[label_col + 1] or "") if label_col + 1 < len(r) else ""
            if not grade or grade in grades or "gallon" not in unit.lower():
                continue
            grades[grade] = {months[j]: float(r[j]) for j in months
                             if j < len(r) and isinstance(r[j], (int, float))}
        series[county] = grades

    with_regular = [set(g.get("regular", {})) for g in series.values()]
    common = set.intersection(*with_regular) if with_regular else set()
    if not common:
        raise ValueError("DBEDT workbook: no month with a regular price for every area")
    latest = max(common)
    y, m = int(latest[:4]), int(latest[5:])
    prev = f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
    year_ago = f"{y - 1}-{m:02d}"

    def snap(grades: dict, month: str) -> dict | None:
        vals = {g: round(grades.get(g, {}).get(month), 3) if month in grades.get(g, {}) else None
                for g in ("regular", "mid_grade", "premium", "diesel")}
        return vals if vals["regular"] is not None else None

    data: dict = {}
    for county, grades in series.items():
        cur, mo, yr = snap(grades, latest), snap(grades, prev), snap(grades, year_ago)
        data[county] = {
            **cur,
            "mom_change": round(cur["regular"] - mo["regular"], 3) if mo else 0.0,
            "yoy_change": round(cur["regular"] - yr["regular"], 3) if yr else 0.0,
            "all_grades": {"current": cur, "month_ago": mo, "year_ago": yr},
        }
    return data, latest


def fetch_dbedt() -> tuple[dict, str, str]:
    """Return (data, "YYYY-MM", workbook_url) from DBEDT's Monthly Energy Data."""
    page = fetch_text(DBEDT_PAGE, headers={"User-Agent": UA}, timeout=30)
    url = find_dbedt_xlsx_url(page)
    if not url:
        raise ValueError(f"no Monthly_Energy_Data.xlsx link on {DBEDT_PAGE}")
    data, month = parse_dbedt_workbook(fetch_bytes(url, headers={"User-Agent": UA}, timeout=60))
    return data, month, url


# ------------------------------------------------------------------
# Manual override (numbers read off AAA's page by a person)
# ------------------------------------------------------------------
def _num(v):
    if v is None or v == "":
        return None
    return float(str(v).replace("$", "").strip())


def load_manual(path: Path = MANUAL_JSON, today: date | None = None) -> tuple[dict, str] | None:
    """Return (data, "YYYY-MM-DD") from the override file, or None when it is
    not in use, too old, or incomplete (the reason is printed)."""
    if not path.exists():
        return None
    j = json.loads(path.read_text())
    when = (j.get("date") or "").strip()
    if not when:
        return None
    today = today or date.today()
    try:
        read_on = date.fromisoformat(when)
    except ValueError:
        print(f"  manual override ignored: date {when!r} is not YYYY-MM-DD")
        return None
    age = (today - read_on).days
    if age < 0 or age > MANUAL_MAX_AGE_DAYS:
        print(f"  manual override ignored: dated {when}, {age} days old (limit {MANUAL_MAX_AGE_DAYS})")
        return None
    prices = j.get("prices") or {}
    data: dict = {}
    missing: list[str] = []
    for area in AREAS:
        rec = prices.get(area) or {}
        try:
            cur, mo, yr = (_num(rec.get(k)) for k in ("regular", "month_ago_regular", "year_ago_regular"))
            extra = {g: _num(rec.get(g)) for g in ("mid_grade", "premium", "diesel")}
        except ValueError:
            missing.append(f"{area} (not a number)")
            continue
        if cur is None or mo is None or yr is None:
            missing.append(area)
            continue
        current = {"regular": cur, **extra}
        data[area] = {
            **current,
            "mom_change": round(cur - mo, 3),
            "yoy_change": round(cur - yr, 3),
            "all_grades": {"current": current, "month_ago": {"regular": mo}, "year_ago": {"regular": yr}},
        }
    if missing:
        print(f"  manual override ignored: regular, month_ago_regular and year_ago_regular "
              f"are needed for every area; missing for {', '.join(missing)}")
        return None
    return data, when


def choose_fallback(manual: tuple[dict, str] | None,
                    dbedt: tuple[dict, str, str] | None) -> tuple[dict, str, str] | None:
    """Pick between the manual reading and DBEDT: the newer one wins.

    A manual reading in the same month as DBEDT's latest average or later
    counts as newer (a day's price vs an older monthly average)."""
    if manual and (not dbedt or manual[1][:7] >= dbedt[1]):
        data, when = manual
        return data, when, f"manual: {SOURCE_URL} read {when}"
    if dbedt:
        return dbedt
    return None


# ------------------------------------------------------------------
# History CSV
# ------------------------------------------------------------------
def append_history(data: dict, fetched_at: str, source_url: str = SOURCE_URL) -> None:
    HISTORY_CSV.parent.mkdir(parents=True, exist_ok=True)
    new_file = not HISTORY_CSV.exists()
    today = date.today().isoformat()
    with HISTORY_CSV.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        if new_file:
            writer.writeheader()
        for region, vals in data.items():
            cur = vals.get("all_grades", {}).get("current") or {}
            mo  = vals.get("all_grades", {}).get("month_ago") or {}
            yr  = vals.get("all_grades", {}).get("year_ago") or {}
            writer.writerow({
                "date":        today,
                "region":      region,
                "regular":     cur.get("regular", ""),
                "mid_grade":   cur.get("mid_grade", ""),
                "premium":     cur.get("premium", ""),
                "diesel":      cur.get("diesel", ""),
                "mom_change":  vals.get("mom_change", ""),
                "yoy_change":  vals.get("yoy_change", ""),
                "source_url":  source_url,
                "fetched_at":  fetched_at,
            })


# ------------------------------------------------------------------
# HTML patch
# ------------------------------------------------------------------
def render_gas_data_block(data: dict, as_of: str) -> str:
    lines = ["/* GAS_DATA_START */", "const gasData = {"]
    order = ("State", "Honolulu", "Maui", "Hawaii", "Kauai")
    pad = max(len(c) for c in order)
    for cty in order:
        d = data.get(cty, {})
        rec = {
            "regular":    d.get("regular")    or 0.0,
            "mid_grade":  d.get("mid_grade")  or 0.0,
            "premium":    d.get("premium")     or 0.0,
            "diesel":     d.get("diesel")      or 0.0,
            "mom_change": d.get("mom_change")  or 0.0,
            "yoy_change": d.get("yoy_change")  or 0.0,
            "asOf":       as_of,
        }
        key = (cty + ":").ljust(pad + 2)
        lines.append(f"  {key}{_js_lit(rec)},")
    lines.append("};")
    lines.append("/* GAS_DATA_END */")
    return "\n".join(lines)


_DATA_TAG = "GAS"

# ------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------
def main() -> int:
    dry_run  = "--dry-run" in sys.argv
    file_arg = sys.argv[sys.argv.index("--file") + 1] if "--file" in sys.argv else None
    files: list[Path] = [Path(file_arg)] if file_arg else DEFAULT_FILES

    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data: dict = {}
    source_url = SOURCE_URL
    as_of = date.today().isoformat()

    print("Fetching Hawaii gas prices from AAA…")
    try:
        data = parse_aaa_page(fetch_html(SOURCE_URL))
    except Exception as exc:
        print(f"  AAA unavailable ({exc}); falling back to DBEDT monthly averages.")
    if not data:
        dbedt = None
        try:
            dbedt = fetch_dbedt()
            print(f"  DBEDT Monthly Energy Data, {dbedt[1]}: {dbedt[2]}")
        except Exception as exc:
            print(f"  DBEDT unavailable: {exc}", file=sys.stderr)
        manual = load_manual()
        chosen = choose_fallback(manual, dbedt)
        if not chosen:
            print("  ERROR: no gas source worked (AAA blocked, DBEDT failed, no usable manual reading)",
                  file=sys.stderr)
            return 1
        data, as_of, source_url = chosen
        print(f"  using: {source_url}")

    if not data:
        print("  ERROR: no price data extracted — page structure may have changed.", file=sys.stderr)
        return 1

    # Refuse to publish implausible or incomplete data — a missing county
    # previously shipped silent $0.00 rows; a mis-parsed cell would ship a
    # wrong price under a fresh "As of" label. Last-good HTML stays instead.
    problems: list[str] = []
    for cty in ("State", "Honolulu", "Maui", "Hawaii", "Kauai"):
        d = data.get(cty)
        if not d or d.get("regular") is None:
            problems.append(f"gas.{cty}: no regular price parsed — source layout may have changed")
        else:
            problems += scan_record(f"gas.{cty}", d, GAS_BOUNDS)
    if problems:
        print("  ERROR: sanity check failed — refusing to patch:", file=sys.stderr)
        for p in problems:
            print(f"    ✗ {p}", file=sys.stderr)
        return 1

    for cty in ("State", "Honolulu", "Maui", "Hawaii", "Kauai"):
        d = data.get(cty, {})
        reg = d.get("regular")
        mom = d.get("mom_change", 0)
        print(f"  {cty:9s} regular=${reg or 'N/A'}  "
              f"MoM={'+' if mom >= 0 else ''}{mom:.3f}  "
              f"YoY={'+' if d.get('yoy_change',0)>=0 else ''}{d.get('yoy_change',0):.3f}")

    new_block = render_gas_data_block(data, as_of)

    if dry_run:
        print("\n--- DRY RUN: block to be written ---")
        print(new_block)
        return 0

    # Append to history
    append_history(data, fetched_at, source_url)
    print(f"  History appended → {HISTORY_CSV.relative_to(PROJECT_ROOT)}")

    # Patch HTML files
    patch_html_files(files, _DATA_TAG, new_block)

    print("\nDone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
