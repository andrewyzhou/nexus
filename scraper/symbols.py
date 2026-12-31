"""Turn a ticker into the symbol Yahoo Finance expects."""

# Exchange suffixes Yahoo uses for listings outside the US. The dot stays.
EXCHANGE_SUFFIXES = frozenset(
    "AE AS AT AX BA BD BK BO BR CN CO DE F HE HK HM IC IL IR IS JK JO KL KQ KS KW L LS MC ME MI "
    "MU MX NE NS NZ OL PA PK PR QA RG RO SA SG SI SN SR SS ST SW SZ T TA TL TO TW TWO V VI VN VS WA".split()
)


def to_yahoo_symbol(ticker: str) -> str:
    """BRK.B becomes BRK-B (share class). 0700.HK stays 0700.HK (exchange)."""
    ticker = ticker.strip().upper()
    _, dot, suffix = ticker.rpartition(".")
    if dot and suffix in EXCHANGE_SUFFIXES:
        return ticker
    return ticker.replace(".", "-")
