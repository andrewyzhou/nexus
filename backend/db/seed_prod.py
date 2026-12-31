"""
Canonical production seed — pulls fresh data from Yahoo Finance on every run.

Sources:
  - ticker_track.json              : ticker -> investment-track mapping
                                     (full ~4300-ticker universe)
  - scraper/scraper.py             : StockScraper.get_bulk(...) — live Yahoo
                                     Finance fetch at ~80 stocks/sec
  - sec_pipeline/suppliers/ ,
    sec_pipeline/subsidiaries/     : SEC Exhibit 21.1 + 10-K extracts,
                                     ingested via seed_supplier_subsidary.py

Run:
    python backend/db/seed_prod.py
    NEXUS_SEED_LIMIT=200 python backend/db/seed_prod.py   # cap while iterating

Total runtime: ~60s for the full ~4300 tickers, ~5s for a 200-ticker cap.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import DATABASE_URL
from db.init import init_db
from db.seed import (
    create_tracks_tables,
    load_investment_tracks,
    safe_float,
    safe_int,
)
from fx import to_usd, update_usd_rates
from db.track_source import BadTracksFile, read_tracks, refresh_tracks_file
try:
    from db.seed_supplier_subsidary import seed_relationships
except ModuleNotFoundError:
    from seed_supplier_subsidary import seed_relationships
try:
    from db.load_track_descriptions import load_track_descriptions, DEFAULT_INPUT as TRACK_DESCRIPTIONS_PATH
except ModuleNotFoundError:
    from load_track_descriptions import load_track_descriptions, DEFAULT_INPUT as TRACK_DESCRIPTIONS_PATH

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))
from scraper.scraper import StockScraper  # noqa: E402

AI_JSON_DIR = REPO_ROOT / "task5" / "SeleniumAI_Task5" / "final_json"


def collect_universe(tracks_file: Path) -> list[str]:
    """Tickers we want priced: track file keys + AI anchors, deduped."""
    tickers: set[str] = set()
    try:
        tickers.update(read_tracks(tracks_file))
    except BadTracksFile as e:
        print(f"  ! {e}")
    if AI_JSON_DIR.exists():
        for path in AI_JSON_DIR.glob("*.json"):
            try:
                doc = json.loads(path.read_text())
            except Exception:
                continue
            if doc.get("ticker"):
                tickers.add(doc["ticker"])
            for rel in doc.get("related_stocks", []):
                if rel.get("ticker"):
                    tickers.add(rel["ticker"])
    return sorted(tickers)


def row_from_yahoo(entry: dict, usd_rates: dict[str, float]) -> tuple | None:
    ticker = entry.get("ticker")
    if not ticker:
        return None
    currency = entry.get("currency") or None
    return (
        ticker,
        entry.get("companyName") or ticker,
        entry.get("exchange") or None,
        entry.get("industry") or "Unknown",
        entry.get("sector") or None,
        entry.get("country") or "Unknown",
        currency,
        safe_float(entry.get("price")),
        safe_int(to_usd(entry.get("marketCap"), currency, usd_rates)),
        safe_int(to_usd(entry.get("enterpriseValue"), currency, usd_rates)),
        safe_float(entry.get("trailingPE")),
        safe_float(entry.get("trailingEPS")),
        safe_int(entry.get("fullTimeEmployees")),
        entry.get("website") or None,
        entry.get("description") or None,
    )


# Yahoo sometimes leaves fields out. A missing value never replaces a good one.
# P/E is different: a company that starts to lose money has earnings per share
# but no P/E, so then the old P/E must go.
INSERT_SQL = """
INSERT INTO companies (
    ticker, name, exchange, industry, sector, country, currency,
    price, market_cap, enterprise_value, pe_ratio, eps,
    employees, website, description
)
VALUES %s
ON CONFLICT (ticker) DO UPDATE SET
    name = COALESCE(NULLIF(EXCLUDED.name, EXCLUDED.ticker), companies.name),
    exchange = COALESCE(EXCLUDED.exchange, companies.exchange),
    industry = COALESCE(NULLIF(EXCLUDED.industry, 'Unknown'), companies.industry, 'Unknown'),
    sector = COALESCE(EXCLUDED.sector, companies.sector),
    country = COALESCE(NULLIF(EXCLUDED.country, 'Unknown'), companies.country, 'Unknown'),
    currency = COALESCE(EXCLUDED.currency, companies.currency),
    price = COALESCE(EXCLUDED.price, companies.price),
    market_cap = COALESCE(EXCLUDED.market_cap, companies.market_cap),
    enterprise_value = COALESCE(EXCLUDED.enterprise_value, companies.enterprise_value),
    pe_ratio = CASE WHEN EXCLUDED.eps IS NULL THEN COALESCE(EXCLUDED.pe_ratio, companies.pe_ratio)
                    ELSE EXCLUDED.pe_ratio END,
    eps = COALESCE(EXCLUDED.eps, companies.eps),
    employees = COALESCE(EXCLUDED.employees, companies.employees),
    website = COALESCE(EXCLUDED.website, companies.website),
    description = COALESCE(EXCLUDED.description, companies.description)
"""


def save_companies(cursor, results: list[dict]) -> int:
    """Save Yahoo's answers, with company sizes in US dollars. Returns the row count."""
    usd_rates = update_usd_rates(cursor, {e.get("currency") for e in results})
    rows = [r for r in (row_from_yahoo(e, usd_rates) for e in results) if r]
    psycopg2.extras.execute_values(cursor, INSERT_SQL, rows, page_size=500)
    return len(rows)


def main() -> None:
    print("== Nexus live seed (Yahoo Finance, fresh fetch) ==")
    init_db()

    conn = psycopg2.connect(DATABASE_URL)
    cursor = conn.cursor()
    create_tracks_tables(cursor)

    print("Checking for a newer track file...")
    tracks_file = refresh_tracks_file()
    tickers = collect_universe(tracks_file)
    cap = int(os.getenv("NEXUS_SEED_LIMIT", "0")) or None
    if cap and len(tickers) > cap:
        print(f"NEXUS_SEED_LIMIT={cap} — capping {len(tickers)} → {cap}")
        tickers = tickers[:cap]

    print(f"Fetching {len(tickers)} tickers from Yahoo Finance (live)...")
    scraper = StockScraper()

    def progress(done, total, batch_num, total_batches, ok, fail):
        print(f"  batch {batch_num}/{total_batches}: {ok} ok, {fail} failed  ({done}/{total} total)")

    results = scraper.get_bulk(tickers, on_progress=progress)
    print(f"  fetched {len(results)} / {len(tickers)} tickers")

    print(f"  saved {save_companies(cursor, results)} companies")
    conn.commit()

    print(f"Linking tracks from {tracks_file.name}...")
    unique, linked, missing = load_investment_tracks(cursor)
    conn.commit()
    print(f"  tracks={unique}  links={linked}  unmatched={missing}")

    print(f"Applying track descriptions from {TRACK_DESCRIPTIONS_PATH.name}...")
    desc_upd, desc_miss, desc_total = load_track_descriptions(cursor, TRACK_DESCRIPTIONS_PATH)
    conn.commit()
    print(f"  descriptions: total={desc_total}  updated={desc_upd}  missing-from-db={desc_miss}")

    # seed_supplier_subsidary.seed_relationships opens its own connection,
    # so commit + close ours first to avoid it seeing in-flight state.
    conn.commit()
    conn.close()

    print("\nSeeding supplier + subsidiary edges from SEC filings...")
    seed_relationships()

    if len(results) < len(tickers) / 2:
        raise SystemExit(f"\nPARTIAL: Yahoo returned only {len(results)} of {len(tickers)} tickers. "
                         "The others keep their last values.")
    print("\nDone. Backend is ready to serve live data.")


if __name__ == "__main__":
    main()
