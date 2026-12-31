import json
import psycopg2
from psycopg2.extras import execute_values
from pathlib import Path
import yfinance as yf
import pandas as pd
import requests
from io import StringIO
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import DATABASE_URL
try:
    from db.seed_supplier_subsidary import seed_relationships
except ModuleNotFoundError:
    from seed_supplier_subsidary import seed_relationships
try:
    from db.track_source import BadTracksFile, current_tracks_file, read_tracks
except ModuleNotFoundError:
    from track_source import BadTracksFile, current_tracks_file, read_tracks

REPO_ROOT = Path(__file__).resolve().parents[2]
# None means "the current track file", see track_source.py.
TRACKS_PATH = None

import os
SEED_LIMIT = int(os.getenv("NEXUS_SEED_LIMIT", "0")) or None  # 0 / unset = no cap


def safe_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def safe_int(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def create_tracks_tables(cursor):
    """Create tracks tables if they don't exist yet (idempotent)."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS investment_tracks (
            id          SERIAL PRIMARY KEY,
            name        TEXT UNIQUE NOT NULL,
            description TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS company_tracks (
            track_id    INTEGER NOT NULL REFERENCES investment_tracks(id) ON DELETE CASCADE,
            company_id  INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            UNIQUE(track_id, company_id)
        )
    """)
    print("Tracks tables ready")


def seed():
    conn = psycopg2.connect(DATABASE_URL)
    cursor = conn.cursor()

    # Ensure tracks tables exist before we need them
    create_tracks_tables(cursor)

    # Fetch full S&P 500 ticker list from Wikipedia
    print("Fetching S&P 500 ticker list from Wikipedia...")
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
        url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
        html = requests.get(url, headers=headers).text
        tickers = pd.read_html(StringIO(html))[0]["Symbol"].tolist()
        tickers = [t.replace(".", "-") for t in tickers]
        print(f"Found {len(tickers)} tickers")
    except Exception as e:
        print(f"Failed to fetch from Wikipedia: {e} — falling back to hardcoded list")
        tickers = [...]

    if SEED_LIMIT and len(tickers) > SEED_LIMIT:
        tickers = tickers[:SEED_LIMIT]
        print(f"NEXUS_SEED_LIMIT={SEED_LIMIT} — capping to first {len(tickers)} tickers")

    print(f"Fetching data for {len(tickers)} companies from Yahoo Finance...\n")

    success_count = 0
    error_count = 0

    for i, ticker in enumerate(tickers, 1):
        try:
            info = yf.Ticker(ticker).info

            # NOT NULL columns get a fallback so we never crash on missing data
            industry = info.get("industry") or "Unknown"
            country  = info.get("country")  or "Unknown"
            currency = info.get("currency") or "USD"
            name     = info.get("longName") or info.get("shortName") or ticker

            cursor.execute("""
                INSERT INTO companies (
                    ticker, name, exchange, industry, sector, country, currency,
                    price, market_cap, enterprise_value, pe_ratio, eps,
                    employees, website, description
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (ticker) DO UPDATE SET
                    name             = EXCLUDED.name,
                    exchange         = EXCLUDED.exchange,
                    industry         = EXCLUDED.industry,
                    sector           = EXCLUDED.sector,
                    country          = EXCLUDED.country,
                    currency         = EXCLUDED.currency,
                    price            = EXCLUDED.price,
                    market_cap       = EXCLUDED.market_cap,
                    enterprise_value = EXCLUDED.enterprise_value,
                    pe_ratio         = EXCLUDED.pe_ratio,
                    eps              = EXCLUDED.eps,
                    employees        = EXCLUDED.employees,
                    website          = EXCLUDED.website,
                    description      = EXCLUDED.description
            """, (
                ticker,
                name,
                info.get("exchange"),
                industry,
                info.get("sector"),
                country,
                currency,
                safe_float(info.get("currentPrice")),
                safe_int(info.get("marketCap")),
                safe_int(info.get("enterpriseValue")),
                safe_float(info.get("trailingPE")),
                safe_float(info.get("trailingEps")),
                safe_int(info.get("fullTimeEmployees")),
                info.get("website"),
                info.get("longBusinessSummary"),
            ))

            success_count += 1
            print(f"[{i}/{len(tickers)}] ✓ {ticker} — {name}")

        except Exception as e:
            error_count += 1
            print(f"[{i}/{len(tickers)}] ✗ Skipping {ticker}: {e}")

    print(f"\nCompanies done — {success_count} seeded, {error_count} skipped\n")

    unique_track_count, linked_count, skipped_count = load_investment_tracks(cursor)

    conn.commit()
    conn.close()

    print("\nStarting relationship seeding...")
    seed_relationships()

    print("\n" + "=" * 50)
    print("SEED COMPLETE")
    print("=" * 50)
    print(f"  Companies seeded:       {success_count}")
    print(f"  Companies skipped:      {error_count}")
    print(f"  Unique tracks inserted: {unique_track_count}")
    print(f"  Company-track links:    {linked_count}")
    print(f"  Tickers not in DB:      {skipped_count}")
    print("=" * 50)


def track_slug(name: str) -> str:
    return "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")


def load_investment_tracks(cursor):
    """
    Make the track tables match the track file. Returns (tracks, links, missing).

    The file is the only source: a company that changed track leaves its old
    one, and a track that left the file is removed. The caller commits, so
    users see either the old tracks or the new ones, never a mix.
    """
    path = TRACKS_PATH or current_tracks_file()
    try:
        ticker_tracks = read_tracks(path)
    except BadTracksFile as e:
        print(f"Warning: {e}. Tracks were left as they are.")
        return 0, 0, 0
    print(f"Loaded {len(ticker_tracks)} ticker-track mappings from {path.name}")

    cursor.execute("SELECT ticker, id FROM companies")
    company_ids = dict(cursor.fetchall())
    known = {t: name for t, name in ticker_tracks.items() if t in company_ids}
    missing = len(ticker_tracks) - len(known)
    if not known:
        print("Warning: none of these tickers are in the database. Tracks were left as they are.")
        return 0, 0, missing

    # Names that differ only in case or punctuation are one track. The first wins.
    names = {}
    for name in known.values():
        names.setdefault(track_slug(name), name)

    # Reuse a track's row when only its spelling changed, so it keeps its description.
    cursor.execute("SELECT id, name FROM investment_tracks ORDER BY id")
    rows = cursor.fetchall()
    exact = {name: track_id for track_id, name in rows}
    by_slug = {}
    for track_id, name in rows:
        by_slug.setdefault(track_slug(name), track_id)
    track_ids = {}
    for slug, name in names.items():
        track_id = exact.get(name) or by_slug.get(slug)
        if track_id is None:
            cursor.execute("INSERT INTO investment_tracks (name) VALUES (%s) RETURNING id", (name,))
            track_id = cursor.fetchone()[0]
        elif name not in exact:
            cursor.execute("UPDATE investment_tracks SET name = %s WHERE id = %s", (name, track_id))
        track_ids[slug] = track_id

    links = [(track_ids[track_slug(name)], company_ids[t]) for t, name in known.items()]
    cursor.execute("DELETE FROM company_tracks")
    execute_values(cursor, "INSERT INTO company_tracks (track_id, company_id) VALUES %s", links, page_size=1000)
    cursor.execute("DELETE FROM investment_tracks WHERE NOT (id = ANY(%s))", (list(track_ids.values()),))
    removed = cursor.rowcount

    print(f"Linked {len(links)} companies to {len(track_ids)} tracks "
          f"({missing} tickers not in the database, {removed} old tracks removed)")
    return len(track_ids), len(links), missing


if __name__ == "__main__":
    seed()
