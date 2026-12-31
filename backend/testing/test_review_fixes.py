"""Tests for bugs found in the 12/30 code review. All companies are made up."""
import json
import threading
import time

import pandas as pd
import pytest

import main
from db import seed_supplier_subsidary as rel
from scraper import scraper as scraper_module
from scraper.scraper import StockScraper


# ── Supplier direction ──────────────────────────────────────────────────


def supplier_edges(db, tmp_path, monkeypatch, suppliers, existing=()):
    cur = db.cursor()
    for t in ("CUST", "SUPL", "PEER"):
        cur.execute("INSERT INTO companies (ticker, name) VALUES (%s, %s)", (t, f"{t} Made Up"))
    for s, t in existing:
        cur.execute("INSERT INTO relationships (source_ticker, target_ticker, relationship_type) "
                    "VALUES (%s, %s, 'supplier')", (s, t))
    db.commit()
    files = {"suppliers": {c: {"suppliers": s} for c, s in suppliers.items()},
             "subsidiaries": {"CUST": {"subsidiaries": ["PEER Made Up"]}}}
    for kind, data in files.items():
        (tmp_path / f"{kind}.json").write_text(json.dumps(data))
    monkeypatch.setattr(rel, "ensure_local", lambda kind, path: tmp_path / f"{kind}.json")
    cur.execute("ALTER TABLE relationships DROP COLUMN IF EXISTS origin")  # as on the live site today
    db.commit()
    rel.seed_relationships()
    rel.seed_relationships()  # a second night must change nothing
    cur.execute("SELECT source_ticker, target_ticker, relationship_type FROM relationships ORDER BY 3, 1, 2")
    return cur.fetchall()


def test_supplier_edge_points_from_supplier_to_customer(db, tmp_path, monkeypatch):
    edges = supplier_edges(db, tmp_path, monkeypatch, {"CUST": ["SUPL"]})
    assert edges == [("CUST", "PEER", "ownership"), ("SUPL", "CUST", "supplier")]


def test_old_backwards_edge_is_turned_around_and_others_stay(db, tmp_path, monkeypatch):
    edges = supplier_edges(db, tmp_path, monkeypatch, {"CUST": ["SUPL"]},
                           existing=[("CUST", "SUPL"), ("PEER", "SUPL")])
    assert [e[:2] for e in edges if e[2] == "supplier"] == [("PEER", "SUPL"), ("SUPL", "CUST")]


def test_two_companies_that_supply_each_other_keep_both_edges(db, tmp_path, monkeypatch):
    edges = supplier_edges(db, tmp_path, monkeypatch, {"CUST": ["SUPL"], "SUPL": ["CUST"]})
    assert [e[:2] for e in edges if e[2] == "supplier"] == [("CUST", "SUPL"), ("SUPL", "CUST")]


# ── Nightly fetch ───────────────────────────────────────────────────────


def test_a_refused_batch_is_retried_and_the_rest_is_kept(monkeypatch):
    sessions = []

    async def auth(self, session, retries=5):
        sessions.append(1)
        if len(sessions) == 3:
            raise RuntimeError("crumb auth failed")
        return "crumb"

    async def fetch(self, session, state, sem, limiter, ticker, retries=2):
        return ticker, {"ticker": ticker}

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(StockScraper, "_async_auth", auth)
    monkeypatch.setattr(StockScraper, "_async_fetch_one", fetch)
    monkeypatch.setattr(scraper_module.asyncio, "sleep", no_wait)
    tickers = [f"TK{i}" for i in range(1500)]
    got = StockScraper().get_bulk(tickers)
    assert sorted(r["ticker"] for r in got) == sorted(tickers)


# ── Prices ──────────────────────────────────────────────────────────────


@pytest.fixture
def yahoo(monkeypatch):
    """A fake yf.download shaped like the real one. Unknown tickers are left out."""
    state = {"prices": {}, "calls": [], "busy": 0, "overlap": False}

    def download(tickers, **kwargs):
        state["calls"].append(list(tickers))
        state["busy"] += 1
        state["overlap"] |= state["busy"] > 1
        time.sleep(0.02)
        state["busy"] -= 1
        frames = {t: pd.DataFrame({"Close": state["prices"][t]}) for t in tickers if t in state["prices"]}
        return pd.concat(frames, axis=1) if frames else pd.DataFrame()

    monkeypatch.setattr(main.yf, "download", download)
    monkeypatch.setattr(main, "_quotes_cache", {})
    monkeypatch.setattr(main, "_track_mkt_cache", {})
    return state


def test_track_with_one_company_gets_live_data(yahoo):
    yahoo["prices"] = {"AAA": [10.0, 11.0]}
    row = main._fetch_track_market_data(("AAA",))["AAA"]
    assert row["price"] == 11.0
    assert row["change_pct"] == pytest.approx(10.0)
    assert (row["week52_low"], row["week52_high"]) == (10.0, 11.0)


def test_one_ticker_quote_and_share_class_symbol(yahoo, test_client):
    yahoo["prices"] = {"ZZZ-B": [20.0, 19.0]}
    got = test_client.get("/nexus/api/quotes?tickers=ZZZ.B").get_json()
    assert got == {"ZZZ.B": {"price": 19.0, "change_pct": pytest.approx(-5.0)}}
    assert yahoo["calls"] == [["ZZZ-B"]]


def test_downloads_never_overlap(yahoo):
    yahoo["prices"] = {"AAA": [1.0, 2.0], "BBB": [3.0, 4.0]}
    threads = [threading.Thread(target=main._fetch_quotes, args=([t],)) for t in ("AAA", "BBB") * 4]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(yahoo["calls"]) == 8 and not yahoo["overlap"]


def test_unknown_ticker_is_not_asked_for_twice(yahoo, test_client):
    yahoo["prices"] = {"AAA": [1.0, 2.0]}
    for _ in range(3):
        assert list(test_client.get("/nexus/api/quotes?tickers=AAA,NOPE").get_json()) == ["AAA"]
    assert len(yahoo["calls"]) == 1


def test_an_outage_is_not_remembered(yahoo, test_client):
    assert test_client.get("/nexus/api/quotes?tickers=AAA").get_json() == {}
    assert main._fetch_track_market_data(("AAA",)) == {}
    yahoo["prices"] = {"AAA": [1.0, 2.0]}
    assert test_client.get("/nexus/api/quotes?tickers=AAA").get_json()["AAA"]["price"] == 2.0
    assert main._fetch_track_market_data(("AAA",))["AAA"]["price"] == 2.0
