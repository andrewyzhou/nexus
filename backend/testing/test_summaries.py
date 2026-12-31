"""Tests for news and AI summaries. Claude and the news sites are fakes, so this costs nothing."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

import main
import news_fetch
import summarize


def article(ticker, n):
    return {"title": f"{ticker} story {n}", "url": f"https://news.test/{ticker}/{n}", "ticker": ticker,
            "publisher": "Made Up News", "published": "2026-12-30T12:00:00Z", "body": f"{ticker} body {n}",
            "body_status": "ok", "blurb": ""}


@pytest.fixture
def claude(monkeypatch):
    """A fake Claude. `calls` has every request; change `stop` or `wait` to change its answers."""
    fake = SimpleNamespace(calls=[], stop="tool_use", wait=0)

    def create(**request):
        fake.calls.append(request)
        time.sleep(fake.wait)
        answer = {"headline": f"Headline {len(fake.calls)}.", "bullets": [
            {"tickers": ["BIG", "NOTHERE"], "text": "Something happened", "source_indices": [1, 99]}]}
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=answer)], stop_reason=fake.stop,
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))

    monkeypatch.setattr(summarize, "_anthropic", SimpleNamespace(messages=SimpleNamespace(create=create)))
    return fake


@pytest.fixture
def news(monkeypatch):
    """Fake news. `searches` has every company that was searched."""
    fake = SimpleNamespace(searches=[], wait={})

    def search(conn, ticker, name, top_k):
        fake.searches.append(ticker)
        time.sleep(fake.wait.get(ticker, 0))
        found = [article(ticker, n) for n in range(top_k)]
        return found, {a["url"] for a in found}, {news_fetch.normalize_title(a["title"]) for a in found}

    monkeypatch.setattr(main, "get_articles_for_ticker", search)
    monkeypatch.setattr(main, "_articles_cache", {})
    return fake


@pytest.fixture
def track(db):
    cur = db.cursor()
    cur.execute("TRUNCATE news_summaries")
    cur.execute("INSERT INTO investment_tracks (name) VALUES ('Made Up') RETURNING id")
    track_id = cur.fetchone()[0]
    for size, ticker in enumerate(["T1", "T2", "T3", "T4", "T5", "T6", "BIG"], 1):
        cur.execute("INSERT INTO companies (ticker, name, market_cap) VALUES (%s, %s, %s) RETURNING id",
                    (ticker, f"{ticker} Inc.", size))
        cur.execute("INSERT INTO company_tracks (track_id, company_id) VALUES (%s, %s)", (track_id, cur.fetchone()[0]))
    db.commit()

    def age(key, hours):
        cur.execute("UPDATE news_summaries SET generated_at = NOW() - %s * INTERVAL '1 hour' WHERE ticker = %s",
                    (hours, key))
        db.commit()

    return age


def company(client, query=""):
    return client.post(f"/nexus/api/companies/BIG/summary{query}").get_json()


def stream(client, query="?stream=1"):
    return [json.loads(x) for x in client.post(f"/nexus/api/tracks/made-up/summary{query}").text.splitlines()]


# ── Company summaries ───────────────────────────────────────────────────


def test_a_saved_summary_needs_no_news_search(track, claude, news, test_client):
    first = company(test_client)
    news.searches.clear()
    main._articles_cache.clear()
    second = company(test_client)
    assert (first["cached"], second["cached"]) == (False, True)
    assert second["headline"] == first["headline"] == "Headline 1."
    assert second["bullets"] == [{"text": "Something happened", "source_indices": [1]}]
    assert news.searches == [] and len(claude.calls) == 1


def test_refresh_costs_money_only_after_15_minutes(track, claude, news, test_client):
    company(test_client)
    assert company(test_client, "?force=1")["cached"] is True
    track("BIG", 1)
    assert company(test_client, "?force=1")["headline"] == "Headline 2."


def test_a_cut_off_answer_is_shown_but_not_saved(track, claude, news, test_client):
    claude.stop = "max_tokens"
    assert company(test_client)["headline"] == "Headline 1."
    claude.stop = "tool_use"
    assert company(test_client)["cached"] is False
    assert company(test_client)["headline"] == "Headline 2."


def test_two_people_at_once_pay_for_one_summary(track, claude, news):
    claude.wait = 0.2
    answers = []

    def ask():
        answers.append(company(main.app.test_client())["headline"])

    threads = [threading.Thread(target=ask) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert answers == ["Headline 1."] * 3 and len(claude.calls) == 1


# ── Track summaries ─────────────────────────────────────────────────────


def test_a_track_summary_is_one_ai_call_with_news_from_every_company(track, claude, news, test_client):
    news.wait["BIG"] = 0.2  # the largest company answers last
    events = stream(test_client)
    assert len(claude.calls) == 1
    cards = next(e for e in events if e["type"] == "synth")["articles"]
    done = events[-1]["data"]
    assert {c["ticker"] for c in cards} == {"T1", "T2", "T3", "T4", "T5", "T6", "BIG"}
    assert cards[0]["ticker"] == "BIG"
    assert [c["title"] for c in cards] == [s["title"] for s in done["sources"]]
    assert done["bullets"] == [{"tickers": ["BIG"], "text": "Something happened", "source_indices": [1]}]
    assert stream(test_client)[-1]["data"]["cached"] is True


def test_only_todays_company_headlines_are_used(track, claude, news, test_client):
    company(test_client)
    stream(test_client)
    assert "BIG — Headline 1." in claude.calls[-1]["messages"][0]["content"]
    track("BIG", 30)
    track("track:made-up", 30)
    stream(test_client, "?stream=1&force=1")
    assert "BIG — BIG story 0; BIG story 1" in claude.calls[-1]["messages"][0]["content"]


def test_slow_answers_send_pings(track, claude, news, test_client, monkeypatch):
    monkeypatch.setattr(main, "PING_EVERY_S", 0.05)
    news.wait["BIG"] = claude.wait = 0.2
    kinds = [e["type"] for e in stream(test_client)]
    assert kinds.count("ping") >= 4 and kinds[-1] == "done"
    assert "ping" in kinds[kinds.index("synth"):]


def test_an_ai_failure_ends_with_an_error(track, claude, news, test_client):
    claude.stop = None
    claude.wait = "broken"  # time.sleep raises
    assert stream(test_client)[-1] == {"type": "error", "message": "the AI service did not answer"}


# ── News ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("ticker, name, text, expected", [
    ("TSLA", "Tesla, Inc.", "Tesla recalls 100,000 cars", True),
    ("ON", "ON Semiconductor Corporation", "Rain moves on to the coast", False),
    ("ON", "ON Semiconductor Corporation", "ON Semiconductor beats estimates", True),
    ("A", "Agilent Technologies, Inc.", "A new plan for taxes", False),
    ("F", "Ford Motor Company", "Shares of carmakers (NYSE: F) fell", True),
    ("KO", "The Coca-Cola Company", "Coca-Cola raises its outlook", True),
    ("AAL", "American Airlines Group Inc.", "American shoppers spend more", False),
    ("AAL", "American Airlines Group Inc.", "American Airlines adds routes", True),
    ("COST", "Costco Wholesale Corporation", "The cost of eggs", False),
    ("BRK.B", "Berkshire Hathaway Inc.", "Why BRK.B rose", True),
])
def test_news_must_name_the_company(ticker, name, text, expected):
    assert news_fetch.mentions_company(text, ticker, name) is expected


def test_blocked_sites():
    assert news_fetch._is_blacklisted("https://www.wsj.com/articles/1")
    assert not news_fetch._is_blacklisted("https://www.reuters.com/1")


def test_only_the_best_articles_are_downloaded(monkeypatch):
    found = [{**article("BIG", n), "body": "", "blurb": "x" * 80} for n in range(60)]
    downloaded = []
    monkeypatch.setattr(news_fetch, "fetch_yfinance", lambda t: found)
    monkeypatch.setattr(news_fetch, "fetch_finnhub", lambda t: [])
    monkeypatch.setattr(news_fetch, "fetch_bodies", lambda conn, items: downloaded.extend(items) or items)
    kept, _, titles = news_fetch.get_articles_for_ticker(None, "BIG", "Big Inc.")
    assert (len(downloaded), len(kept), len(titles)) == (24, 12, 60)
