"""Tests for money, missing data, and supplier names. All companies are made up."""
import json

import pandas as pd
import pytest

import fx
import main
from db import seed_prod, track_source
from db import seed_supplier_subsidary as rel


@pytest.fixture
def rates(db, monkeypatch):
    """A fake Yahoo with units per dollar. Change the dict to change the rates."""
    per_dollar = {"JPY": 160.0, "GBP": 0.8}

    def download(tickers, **_):
        found = {t: per_dollar[t[:3]] for t in tickers if t[:3] in per_dollar}
        return pd.DataFrame({(t, "Close"): [v, v] for t, v in found.items()})

    monkeypatch.setattr(fx.yf, "download", download)
    monkeypatch.setattr(main, "_fx_cache", {})
    cur = db.cursor()
    cur.execute("DROP TABLE IF EXISTS fx_rates")
    db.commit()
    return per_dollar


def entry(ticker, **fields):
    return {"ticker": ticker, "companyName": f"{ticker} Made Up", "currency": "USD", "price": 10.0,
            "marketCap": 1000, "sector": "Tech", "industry": "Chips", "country": "Japan",
            "trailingPE": 20.0, "trailingEPS": 0.5, "description": "Makes things", **fields}


def save(db, *entries):
    cur = db.cursor()
    seed_prod.save_companies(cur, list(entries))
    db.commit()


def row(db, ticker, *columns):
    cur = db.cursor()
    cur.execute(f"SELECT {', '.join(columns)} FROM companies WHERE ticker = %s", (ticker,))
    return cur.fetchone()


# ── US dollars ──────────────────────────────────────────────────────────


def test_sizes_are_in_dollars_and_prices_are_not_changed(db, rates):
    save(db, entry("US"), entry("YEN.T", currency="JPY", price=3200, marketCap=1600),
         entry("PENCE.L", currency="GBp", price=500, marketCap=800))
    assert row(db, "US", "market_cap", "price", "currency") == (1000, 10, "USD")
    assert row(db, "YEN.T", "market_cap", "price", "currency") == (10, 3200, "JPY")
    # Yahoo gives the price in pence but the size in pounds.
    assert row(db, "PENCE.L", "market_cap", "price", "currency") == (1000, 500, "GBp")


def test_companies_saved_before_this_change_are_converted_once(db, rates):
    db.cursor().execute("INSERT INTO companies (ticker, name, currency, market_cap) "
                        "VALUES ('OLD.T', 'Old', 'JPY', 16000), ('OLD', 'Old US', 'USD', 500)")
    save(db, entry("US"))
    save(db, entry("US"))  # a second night must not convert again
    assert row(db, "OLD.T", "market_cap") == (100,)
    assert row(db, "OLD", "market_cap") == (500,)


def test_when_rates_fail_the_last_ones_are_used(db, rates, monkeypatch):
    yen = entry("YEN.T", currency="JPY", marketCap=1600)
    save(db, yen)

    def down(**_):
        raise RuntimeError("made-up outage")

    monkeypatch.setattr(fx.yf, "download", down)
    save(db, {**yen, "marketCap": 3200})
    assert row(db, "YEN.T", "market_cap") == (20,)


def test_no_rate_means_no_size(db, rates):
    db.cursor().execute("INSERT INTO companies (ticker, name, currency, market_cap) VALUES ('OLD.X', 'Old', 'XXX', 9)")
    save(db, entry("NEW.X", currency="XXX"))
    assert row(db, "OLD.X", "market_cap") == row(db, "NEW.X", "market_cap") == (None,)


def test_pages_get_the_currency_and_dollar_sizes(db, rates, test_client, monkeypatch):
    save(db, entry("YEN.T", currency="JPY", price=3200, marketCap=1600 * 10**9), entry("NOSIZE", marketCap=None))
    nodes = {n["ticker"]: n for n in test_client.get("/nexus/api/graph").get_json()["nodes"]}
    assert (nodes["YEN.T"]["marketCap"], nodes["YEN.T"]["currency"]) == (10, "JPY")
    assert nodes["NOSIZE"]["marketCap"] is None

    class Ticker:
        info = {"quoteType": "EQUITY", "currency": "GBp", "currentPrice": 500, "marketCap": 800}

        def __init__(self, _):
            pass

    monkeypatch.setattr(main.yf, "Ticker", Ticker)
    live = test_client.get("/nexus/api/companies/PENCE.L/live").get_json()
    assert (live["marketCap"], live["price"], live["currency"]) == (1000, 500, "GBp")


# ── Gaps in Yahoo's data ────────────────────────────────────────────────


def test_missing_fields_do_not_replace_good_ones(db, rates):
    columns = ("name", "sector", "industry", "country", "currency", "price", "market_cap", "pe_ratio", "description")
    save(db, entry("US"))
    before = row(db, "US", *columns)
    save(db, {"ticker": "US", "currency": "", "companyName": ""})
    assert row(db, "US", *columns) == before
    save(db, entry("US", price=11.0, sector="Energy"))
    assert row(db, "US", "price", "sector") == (11, "Energy")


def test_a_company_that_starts_losing_money_has_no_pe(db, rates):
    save(db, entry("US"))
    save(db, entry("US", trailingPE=None, trailingEPS=-2.0))
    assert row(db, "US", "pe_ratio", "eps") == (None, -2)


# ── Short supplier names ────────────────────────────────────────────────

COMPANIES = [
    ("NXP", "Nuveen Select Tax-Free Income Portfolio"), ("NXPI", "NXP Semiconductors N.V."),
    ("HP", "Helmerich & Payne, Inc."), ("HPQ", "HP Inc."), ("CMS", "CMS Energy Corporation"),
    ("IBM", "International Business Machines Corporation"), ("SAP", "SAP SE"), ("SAP.DE", "SAP SE"),
    ("YELP", "Yelp Inc."), ("LPL", "LG Display Co., Ltd."), ("GE", "GE Aerospace"), ("GEV", "GE Vernova Inc."),
    ("ST", "Sensata Technologies Holding plc"), ("MMM", "3M Company"), ("A", "Agilent Technologies, Inc."),
]


@pytest.mark.parametrize("short, ticker", [
    ("NXP", "NXPI"), ("HP", "HPQ"), ("3M", "MMM"), ("IBM", "IBM"), ("SAP", "SAP"), ("YELP", "YELP"), ("GE", "GE"),
    ("CMS", None), ("FDA", None), ("LG", None), ("ST", None), ("A", None), ("ZZZ", None),
])
def test_short_supplier_names(short, ticker):
    assert rel.match_short_name(short, COMPANIES) == ticker


# ── Links that leave the file ───────────────────────────────────────────


@pytest.fixture
def links(db, tmp_path, monkeypatch):
    cur = db.cursor()
    cur.execute("ALTER TABLE relationships DROP COLUMN IF EXISTS origin")
    names = [("CUST", "Cust Made Up"), ("NXP", "Nuveen Made Up"), ("NXPI", "NXP Semiconductors N.V."),
             *((f"S{i}", f"S{i} Inc.") for i in range(4))]
    cur.executemany("INSERT INTO companies (ticker, name) VALUES (%s, %s)", names)
    db.commit()
    monkeypatch.setattr(rel, "ensure_local", lambda kind, path: tmp_path / f"{kind}.json")

    def load(*suppliers):
        (tmp_path / "suppliers.json").write_text(json.dumps({"CUST": {"suppliers": suppliers}}))
        (tmp_path / "subsidiaries.json").write_text("{}")
        rel.seed_relationships()
        cur.execute("SELECT source_ticker FROM relationships WHERE target_ticker = 'CUST' ORDER BY 1")
        return [r[0] for r in cur.fetchall()]

    def add(source, target="CUST"):
        cur.execute("INSERT INTO relationships (source_ticker, target_ticker, relationship_type) "
                    "VALUES (%s, %s, 'supplier')", (source, target))
        db.commit()

    load.add, load.db = add, db
    return load


def test_a_link_that_left_the_file_is_removed_but_admin_links_stay(links):
    assert links("S0", "S1", "S2") == ["S0", "S1", "S2"]
    links.add("S3")
    links.db.commit()
    assert links("S0", "S1") == ["S0", "S1", "S3"]


def test_a_file_that_lost_most_links_removes_nothing(links):
    links("S0", "S1", "S2")
    links.db.commit()
    assert links("S0") == ["S0", "S1", "S2"]


def test_the_old_wrong_company_is_replaced(links):
    links.add("NXP")
    links.add("CUST", "NXP")
    assert links("NXP") == ["NXPI"]
    cur = links.db.cursor()
    cur.execute("SELECT count(*) FROM relationships")
    assert cur.fetchone() == (1,)


def test_subsidiary_file_is_refreshed_and_a_bad_one_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "subsidiaries.json"
    served = {}
    monkeypatch.setattr(rel, "download", lambda uri, dest: dest.write_text(served["text"]))
    for text, companies in ((json.dumps({str(i): {} for i in range(10)}), 10),
                            (json.dumps({str(i): {} for i in range(12)}), 12),
                            (json.dumps({"1": {}}), 12), ("not json", 12)):
        served["text"] = text
        assert len(json.loads(rel.ensure_local("subsidiaries", path).read_text())) == companies
    assert [p.name for p in tmp_path.iterdir()] == ["subsidiaries.json"]


def test_track_file_capitals_and_known_typos(tmp_path, monkeypatch):
    monkeypatch.setattr(track_source, "RENAMES", {"Made Upp": "Made Up"})
    path = tmp_path / "tracks.json"
    path.write_text(json.dumps({"abc": "Made Upp", "XYZ": "Other"}))
    assert track_source.read_tracks(path) == {"ABC": "Made Up", "XYZ": "Other"}
