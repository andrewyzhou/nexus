"""
Turn money into US dollars.

Yahoo gives a company's size in the currency of its stock exchange, so Toyota's
is in yen. We store sizes in US dollars, so companies can be compared.
"""
from __future__ import annotations

import yfinance as yf

# Yahoo quotes some prices in a smaller unit, such as British pence. Company
# sizes on those exchanges are still in the main currency (pounds).
MINOR_UNITS = {"GBp": "GBP", "GBX": "GBP", "ZAc": "ZAR", "ILA": "ILS", "KWF": "KWD"}

CREATE_FX_TABLE = """
CREATE TABLE IF NOT EXISTS fx_rates (
    currency   TEXT PRIMARY KEY,
    usd_rate   DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def main_currency(currency: str) -> str:
    """GBp (pence) becomes GBP (pounds)."""
    return MINOR_UNITS.get(currency, currency)


def to_usd(amount, currency: str | None, rates: dict[str, float]) -> float | None:
    """The amount in US dollars, or None when the currency or its rate is unknown."""
    if amount is None or not currency:
        return None
    rate = rates.get(main_currency(currency))
    return amount * rate if rate else None


def download_usd_rates(currencies) -> dict[str, float]:
    """{currency: US dollars for one unit}. Leaves out currencies Yahoo has no rate for."""
    rates = {"USD": 1.0}
    symbols = {f"{c}=X": c for c in map(main_currency, currencies) if c != "USD"}
    if not symbols:
        return rates
    df = yf.download(tickers=sorted(symbols), period="5d", interval="1d", group_by="ticker",
                     progress=False, auto_adjust=False)
    if df is None or df.empty:
        return rates
    found = set(df.columns.get_level_values(0))
    for symbol, currency in symbols.items():
        # "JPY=X" is the number of yen for one dollar.
        per_dollar = df[symbol]["Close"].dropna() if symbol in found else ()
        if len(per_dollar) and per_dollar.iloc[-1] > 0:
            rates[currency] = 1 / float(per_dollar.iloc[-1])
    return rates


def update_usd_rates(cursor, currencies) -> dict[str, float]:
    """
    Save today's rates and return them. A rate we can't get keeps its last value.

    Companies saved before this table existed have sizes in their own currency.
    They are converted once, when their currency gets its first rate.
    """
    cursor.execute(CREATE_FX_TABLE)
    cursor.execute("SELECT currency, usd_rate FROM fx_rates")
    saved = dict(cursor.fetchall())
    cursor.execute("SELECT DISTINCT currency FROM companies WHERE currency <> ''")
    in_use = {r[0] for r in cursor.fetchall()} | {c for c in currencies if c}
    needed = {main_currency(c) for c in in_use}

    try:
        fresh = download_usd_rates(needed)
    except Exception as e:
        print(f"  ! exchange rates failed: {e}")
        fresh = {"USD": 1.0}
    rates = {**saved, **fresh}

    for currency, rate in fresh.items():
        cursor.execute("""
            INSERT INTO fx_rates (currency, usd_rate) VALUES (%s, %s)
            ON CONFLICT (currency) DO UPDATE
            SET usd_rate = EXCLUDED.usd_rate, updated_at = CURRENT_TIMESTAMP
        """, (currency, rate))
        if currency not in saved and currency != "USD":
            cursor.execute("""
                UPDATE companies SET market_cap = market_cap * %s, enterprise_value = enterprise_value * %s
                WHERE currency = ANY(%s)
            """, (rate, rate, [c for c in in_use if main_currency(c) == currency]))

    unknown = sorted(needed - set(rates))
    if unknown:
        # Better no size than yen shown as dollars.
        print(f"  ! no exchange rate for {', '.join(unknown)}. These companies get no size")
        cursor.execute("UPDATE companies SET market_cap = NULL, enterprise_value = NULL WHERE currency = ANY(%s)",
                       ([c for c in in_use if main_currency(c) in unknown],))
    return rates
