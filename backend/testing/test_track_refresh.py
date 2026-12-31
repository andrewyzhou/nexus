"""Track refresh tests. Every ticker, company and track here is made up."""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from db import seed
from scraper.scraper import StockScraper


def add_companies(cursor, *tickers):
    for ticker in tickers:
        cursor.execute(
            "INSERT INTO companies (ticker, name) VALUES (%s, %s)", (ticker, f"{ticker} Inc")
        )


def load(cursor, tmp_path, monkeypatch, mapping):
    path = tmp_path / "tracks.json"
    path.write_text(json.dumps(mapping), encoding="utf-8")
    monkeypatch.setattr(seed, "TRACKS_PATH", path)
    return seed.load_investment_tracks(cursor)


def links(cursor):
    cursor.execute(
        """SELECT c.ticker, t.name FROM company_tracks ct
           JOIN companies c ON c.id = ct.company_id
           JOIN investment_tracks t ON t.id = ct.track_id ORDER BY 1, 2"""
    )
    return cursor.fetchall()


def track_names(cursor):
    cursor.execute("SELECT name FROM investment_tracks ORDER BY name")
    return [row[0] for row in cursor.fetchall()]


def requested_symbol(ticker):
    """The symbol the bulk scraper really asks Yahoo for."""
    seen = []

    class Session:
        async def get(self, url, **_):
            seen.append(url.rsplit("/", 1)[1])
            return SimpleNamespace(status_code=404)

    class Limiter:
        async def acquire(self):
            return None

    async def run():
        return await StockScraper()._async_fetch_one(
            Session(), {"crumb": "x"}, asyncio.Semaphore(1), Limiter(), ticker
        )

    assert asyncio.run(run()) == (ticker, None)
    return seen[0]


def test_company_that_changes_track_leaves_the_old_one(db, tmp_path, monkeypatch):
    cur = db.cursor()
    add_companies(cur, "AAA", "BBB")
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up Robots", "BBB": "Made Up Robots"})
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up Boats", "BBB": "Made Up Robots"})
    assert links(cur) == [("AAA", "Made Up Boats"), ("BBB", "Made Up Robots")]


def test_track_that_left_the_file_is_removed(db, tmp_path, monkeypatch):
    cur = db.cursor()
    add_companies(cur, "AAA", "BBB")
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up Robots", "BBB": "Made Up Boats"})
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up Robots"})
    assert track_names(cur) == ["Made Up Robots"]
    assert links(cur) == [("AAA", "Made Up Robots")]


@pytest.mark.parametrize(
    "ticker, expected",
    [
        ("0001.HK", "0001.HK"),
        ("9999.T", "9999.T"),
        ("ZZZ.PA", "ZZZ.PA"),
        ("ZZZ.TWO", "ZZZ.TWO"),
        ("ZZZ.B", "ZZZ-B"),
        ("ZZZ.A", "ZZZ-A"),
        ("ZZZ", "ZZZ"),
    ],
)
def test_yahoo_is_asked_for_the_right_symbol(ticker, expected):
    assert requested_symbol(ticker) == expected


def test_respelled_track_keeps_its_row_and_description(db, tmp_path, monkeypatch):
    cur = db.cursor()
    add_companies(cur, "AAA")
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up - Robots"})
    cur.execute("UPDATE investment_tracks SET description = 'about robots' RETURNING id")
    track_id = cur.fetchone()[0]
    load(cur, tmp_path, monkeypatch, {"AAA": "made up - robots"})
    cur.execute("SELECT id, name, description FROM investment_tracks")
    assert cur.fetchall() == [(track_id, "made up - robots", "about robots")]


@pytest.mark.parametrize("bad", ["not json", "[]", "{}", '{"AAA": null}', '{"AAA": " - "}'])
def test_broken_file_leaves_the_tracks_alone(db, tmp_path, monkeypatch, bad):
    cur = db.cursor()
    add_companies(cur, "AAA")
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up Robots"})
    (tmp_path / "tracks.json").write_text(bad, encoding="utf-8")
    assert seed.load_investment_tracks(cur) == (0, 0, 0)
    assert links(cur) == [("AAA", "Made Up Robots")]


def test_file_with_only_unknown_companies_changes_nothing(db, tmp_path, monkeypatch):
    cur = db.cursor()
    add_companies(cur, "AAA")
    load(cur, tmp_path, monkeypatch, {"AAA": "Made Up Robots"})
    assert load(cur, tmp_path, monkeypatch, {"QQQQ": "Made Up Boats"}) == (0, 0, 1)
    assert links(cur) == [("AAA", "Made Up Robots")]


# ── The nightly download ────────────────────────────────────────────────


def made_up(count, track="Made Up Robots"):
    return {f"TK{i}": track for i in range(count)}


@pytest.fixture
def source(tmp_path, monkeypatch):
    """track_source with every path in a temp folder and a fake S3 download."""
    from db import track_source as ts

    old = tmp_path / "ticker_track_cleaned.json"
    monkeypatch.setattr(ts, "TRACKS_FILE", tmp_path / "ticker_track.json")
    monkeypatch.setattr(ts, "OLD_TRACKS_FILES", [old])
    for name in ("NEXUS_TRACKS_FILE", "NEXUS_TRACKS_ALLOW_SHRINK"):
        monkeypatch.delenv(name, raising=False)

    def serve(content):
        def fake(uri, dest):
            if isinstance(content, Exception):
                raise content
            dest.write_text(content if isinstance(content, str) else json.dumps(content))
        monkeypatch.setattr(ts, "download", fake)

    return SimpleNamespace(ts=ts, old=old, serve=serve, folder=tmp_path)


def test_new_file_replaces_the_old_committed_copy(source):
    source.old.write_text(json.dumps(made_up(10, "April")))
    source.serve(made_up(12, "December"))
    path = source.ts.refresh_tracks_file()
    assert path == source.ts.TRACKS_FILE
    assert source.ts.read_tracks(path) == made_up(12, "December")


def test_it_downloads_again_every_time(source):
    source.serve(made_up(10, "Monday"))
    source.ts.refresh_tracks_file()
    source.serve(made_up(10, "Tuesday"))
    assert source.ts.read_tracks(source.ts.refresh_tracks_file()) == made_up(10, "Tuesday")


@pytest.mark.parametrize(
    "bad", [RuntimeError("no access"), "half a fi", "[]", made_up(7)],
    ids=["download fails", "cut off", "wrong shape", "lost 30%"],
)
def test_bad_download_keeps_the_last_good_file(source, bad):
    source.serve(made_up(10))
    source.ts.refresh_tracks_file()
    source.serve(bad)
    assert source.ts.read_tracks(source.ts.refresh_tracks_file()) == made_up(10)
    assert [p.name for p in source.folder.iterdir()] == ["ticker_track.json"]


def test_shrinking_is_allowed_when_asked(source, monkeypatch):
    source.serve(made_up(10))
    source.ts.refresh_tracks_file()
    source.serve(made_up(3))
    monkeypatch.setenv("NEXUS_TRACKS_ALLOW_SHRINK", "1")
    assert source.ts.read_tracks(source.ts.refresh_tracks_file()) == made_up(3)


def test_own_file_is_used_without_a_download(source, monkeypatch):
    mine = source.folder / "mine.json"
    mine.write_text(json.dumps(made_up(2)))
    monkeypatch.setenv("NEXUS_TRACKS_FILE", str(mine))
    source.serve(AssertionError("must not download"))
    assert source.ts.refresh_tracks_file() == mine
