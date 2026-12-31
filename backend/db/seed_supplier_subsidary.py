import json
import re
import psycopg2
from psycopg2.extras import execute_values
from pathlib import Path
import sys
import os

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import DATABASE_URL
from db.track_source import MIN_SHARE_KEPT, download

# Corporate suffixes to strip during normalization (order matters — longer
# multi-word forms before single-word ones to avoid partial stripping).
_CORP_SUFFIXES = re.compile(
    r'\b(?:incorporated|corporation|holdings|limited|company|group|'
    r'inc|corp|co|ltd|llc|lp|plc|ag|nv|sa|spa|pty|holding)\b',
    re.IGNORECASE,
)
# Dotted abbreviations like "n.v.", "s.a.", "s.p.a." — collapse before punct strip.
_DOTTED_ABBREV = re.compile(r'\b((?:[a-z]\.){2,})', re.IGNORECASE)
_PUNCT = re.compile(r'[.,&\'()]')
_WS    = re.compile(r'\s+')


def _normalize(name: str) -> str:
    """Lowercase, strip punctuation, remove corporate suffixes, collapse whitespace."""
    s = name.lower()
    # Collapse dotted abbreviations (e.g. "n.v." → "nv", "s.p.a." → "spa")
    # before the general punctuation pass so they match suffix patterns.
    s = _DOTTED_ABBREV.sub(lambda m: m.group(1).replace('.', ''), s)
    s = _PUNCT.sub(' ', s)
    s = _CORP_SUFFIXES.sub(' ', s)
    s = _WS.sub(' ', s).strip()
    return s

REPO_ROOT = Path(__file__).resolve().parents[2]

# The output JSONs live in S3, not the repo. We sync them down lazily on
# first use so the repo stays ~50MB instead of ~310MB. The extractor
# scripts under sec_pipeline/**/*.py regenerate them and the S3 copies
# should be refreshed from whoever runs the pipeline.
S3_URIS = {
    "suppliers":    "s3://ipickai-storage/metadata/suppliers.json",
    "subsidiaries": "s3://ipickai-storage/metadata/subsidiaries.json",
}


# Downloaded again on every run. The supplier file is not in this list: its
# newest version is in the repo, with mistakes removed by hand.
REFRESHED = {"subsidiaries"}


def _record_count(path: Path) -> int:
    """Number of companies in the file. Raises when it is not a usable file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, (dict, list)) or not data:
        raise ValueError("no companies in the file")
    return len(data)


def ensure_local(kind: str, local_path: Path) -> Path:
    """Return the file to load. If a download fails or looks wrong, the last good file stays."""
    if local_path.exists() and kind not in REFRESHED:
        return local_path

    local_path.parent.mkdir(parents=True, exist_ok=True)
    new_file = local_path.with_name(f".{local_path.name}.tmp")
    try:
        download(S3_URIS[kind], new_file)
        new = _record_count(new_file)
        old = _record_count(local_path) if local_path.exists() else 0
        if new < old * MIN_SHARE_KEPT:
            raise ValueError(f"it has {new} companies and the last one had {old}")
        os.replace(new_file, local_path)
        print(f"  {local_path.name} updated: {new} companies")
    except Exception as e:
        if not local_path.exists():
            raise SystemExit(
                f"Could not fetch {S3_URIS[kind]}: {e}\n"
                f"    Set up AWS credentials (`aws configure`) or re-run the\n"
                f"    sec_pipeline/{kind}/extractor.py to regenerate locally."
            )
        print(f"  ! NOT using a new {local_path.name}: {e}")
    finally:
        new_file.unlink(missing_ok=True)
    return local_path


# ── Short supplier names ────────────────────────────────────────────────
# Filings use short names such as "NXP" and "HP". Those are also the tickers of
# other companies (a bond fund, and Helmerich & Payne), so the letters alone
# are not enough.

_SHORT_NAME = re.compile(r"[A-Z0-9&.-]{1,6}")

# Regulators, places and trade groups that share their letters with a company.
NOT_COMPANIES = frozenset(
    "AAR ACC ATF CISA CMS CNC DOE DOT EMA EPA EU FAA FCC FDA FDIC FERC FHA FHLB FINRA HUD "
    "LLC NAIC NAR NASA NIST NOAA NRC OCC OFAC OPEC OSHA PCI SEC STB TBD TSA US U.S. USDA VA".split()
)
# Tickers people use as the company's name, where the name doesn't show it.
KNOWN_BY_TICKER = frozenset("ADI BMO BWXT GE GM HON JNJ JPM UMC".split())

_GENERIC_WORDS = frozenset(["international", "semiconductors", "technologies", "technology", "the"])
_LEGAL_ENDING = re.compile(r"\b(?:incorporated|inc|corporation|corp|limited|ltd|plc|and|of|the)\b")


def _words(name: str) -> list[str]:
    return _PUNCT.sub(" ", name).split()


def match_short_name(short: str, companies: list[tuple[str, str]]) -> str | None:
    """
    The ticker of the company a filing means by a short name, or None.
    companies: (ticker, name) pairs.
    """
    if short in NOT_COMPANIES or len(short) < 2:
        return None
    # It is the company's ticker, and the name agrees: Yelp Inc. (YELP), or
    # International Business Machines (IBM).
    name = next((name for t, name in companies if t == short), None)
    if name is not None:
        words = _words(_LEGAL_ENDING.sub(" ", name.lower()))
        initials = "".join(w[0] for w in words)
        if (short in KNOWN_BY_TICKER or words[:1] == [short.lower()]
                or (len(short) >= 3 and initials.startswith(short.lower()))):
            return short
    # Or it is the whole name of one company, apart from words like "Inc.":
    # "HP Inc.", "NXP Semiconductors N.V.". Not "LG Display", one of many LG companies.
    named = []
    for ticker, name in companies:
        first, *rest = name.replace(",", " ").split() or [""]
        if first == short and not set(_normalize(" ".join(rest)).split()) - _GENERIC_WORDS:
            named.append(ticker)
    return named[0] if len(named) == 1 else None


def save_edges(cursor, rel_type: str, edges: set, wrong: set, first_run: bool) -> int:
    """
    Make the links that came from the files match the files. Returns the number added.

    `origin` is 'sec' for links from the files. Links added on the admin page
    have no origin, and stay. On the first run nothing is marked yet, so only
    links we know to be wrong are removed.
    """
    if not edges:
        return 0
    if first_run:
        if rel_type == "supplier":
            # Older loads stored these backwards. Keep pairs where each company
            # really supplies the other.
            wrong = wrong | {(t, s) for s, t in edges}
        wrong = [e for e in wrong if e not in edges]
        if wrong:
            execute_values(cursor, """
                DELETE FROM relationships r USING (VALUES %s) AS v(s, t)
                WHERE r.source_ticker = v.s AND r.target_ticker = v.t AND r.relationship_type = '""" + rel_type + """'
            """, wrong, page_size=len(wrong))
            print(f"  Removed {cursor.rowcount} wrong or backwards {rel_type} links")
    else:
        cursor.execute("SELECT source_ticker, target_ticker FROM relationships "
                       "WHERE relationship_type = %s AND origin = 'sec'", (rel_type,))
        saved = set(cursor.fetchall())
        gone = [e for e in saved if e not in edges]
        if len(gone) > len(saved) / 2:
            print(f"  ! {len(gone)} of {len(saved)} {rel_type} links are not in the new file. Keeping them, please check")
        elif gone:
            execute_values(cursor, """
                DELETE FROM relationships r USING (VALUES %s) AS v(s, t)
                WHERE r.source_ticker = v.s AND r.target_ticker = v.t
                  AND r.relationship_type = '""" + rel_type + """' AND r.origin = 'sec'
            """, gone, page_size=len(gone))
            print(f"  Removed {cursor.rowcount} {rel_type} links that left the file")
    conflict = "DO UPDATE SET origin = 'sec'" if first_run else "DO NOTHING"
    added = execute_values(cursor, f"""
        INSERT INTO relationships (source_ticker, target_ticker, relationship_type, origin)
        VALUES %s
        ON CONFLICT (source_ticker, target_ticker, relationship_type) {conflict}
        RETURNING xmax = 0
    """, [(s, t, rel_type, "sec") for s, t in sorted(edges)], fetch=True)
    return sum(new for (new,) in added)


def seed_relationships():
    conn = psycopg2.connect(DATABASE_URL)
    cursor = conn.cursor()

    # Load companies to resolve tickers and names
    cursor.execute("SELECT ticker, name FROM companies")
    companies = cursor.fetchall()

    ticker_set = {row[0] for row in companies}
    name_to_ticker = {row[1].lower(): row[0] for row in companies}

    # Normalized name index: normalized_name → ticker.
    # When multiple companies normalize to the same string, store None to
    # mark the collision so we never silently pick the wrong one.
    norm_to_ticker: dict[str, str | None] = {}
    for ticker, name in companies:
        norm = _normalize(name)
        if not norm:
            continue
        if norm in norm_to_ticker:
            norm_to_ticker[norm] = None   # collision — mark ambiguous
        else:
            norm_to_ticker[norm] = ticker

    # Resolution counters (one list so the nested closure can mutate them).
    _counts = [0, 0, 0, 0]  # [exact_ticker, exact_name, norm_name, short_name]

    def resolve_target(target, skip_ticker_match=False):
        # 1. Exact ticker match — skip when processing subsidiary names
        #    since those are company names ("Crown Holding"), not ticker
        #    symbols, and short names like "BAC" or "KEY" collide.
        if not skip_ticker_match and target in ticker_set:
            _counts[0] += 1
            return target

        target_lower = target.lower()

        # 2. Exact lowercase name match (full company name, e.g. "Apple Inc.")
        if target_lower in name_to_ticker:
            _counts[1] += 1
            return name_to_ticker[target_lower]

        target_norm = _normalize(target)
        if not target_norm:
            return None

        # 3. Normalized-name exact match — require at least 2 words to
        #    prevent single-word internal entities ("Crown", "Arm") from
        #    colliding with real companies.
        words = target_norm.split()
        if len(words) >= 2 and target_norm in norm_to_ticker and norm_to_ticker[target_norm] is not None:
            _counts[2] += 1
            return norm_to_ticker[target_norm]

        return None

    suppliers_path = ensure_local(
        "suppliers",
        REPO_ROOT / "sec_pipeline" / "suppliers" / "suppliers.json",
    )
    subsidiaries_path = ensure_local(
        "subsidiaries",
        REPO_ROOT / "sec_pipeline" / "subsidiaries" / "subsidiaries.json",
    )

    skipped_unresolved = 0
    skipped_missing_source = 0
    short_names: dict[str, str | None] = {}

    def process_file(filepath, relation_key, rel_type):
        nonlocal skipped_unresolved, skipped_missing_source
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"Skipping {filepath} due to error: {e}")
            return set(), set()

        # Support both list format [{"ticker": ..., "suppliers": [...]}]
        # and dict format {"AAPL": {"suppliers": [...]}}
        if isinstance(data, dict):
            records = [{"ticker": k, **v} for k, v in data.items()]
        else:
            records = data

        edges, wrong = set(), set()
        for record in records:
            source_ticker = record.get("ticker")
            if not source_ticker:
                continue

            actual_source = resolve_target(source_ticker)
            if not actual_source:
                skipped_missing_source += 1
                continue

            targets = record.get(relation_key, [])
            for target in targets:
                if target == "NONE":
                    continue

                if rel_type == "supplier" and _SHORT_NAME.fullmatch(target):
                    if target not in short_names:
                        short_names[target] = match_short_name(target, companies)
                    actual_target = short_names[target]
                    _counts[3] += actual_target is not None
                    if target in ticker_set and actual_target != target:
                        # Older loads linked the company with this ticker.
                        wrong |= {(target, actual_source), (actual_source, target)}
                else:
                    actual_target = resolve_target(target, skip_ticker_match=(rel_type == "ownership"))
                if not actual_target:
                    # Most subsidiary entries are legal entity names, not
                    # tickers — printing every unresolved target swamps
                    # stdout. Just count them and summarize at the end.
                    skipped_unresolved += 1
                    continue

                if actual_target == actual_source:
                    continue

                # Edges point supplier -> customer and parent -> subsidiary.
                # The supplier file is keyed by the customer, so flip those.
                if rel_type == "supplier":
                    edges.add((actual_target, actual_source))
                else:
                    edges.add((actual_source, actual_target))

        return edges, wrong

    print("Reading suppliers...")
    suppliers, wrong_suppliers = process_file(suppliers_path, "suppliers", "supplier")

    print("Reading subsidiaries...")
    # 'ownership' (renamed from 'subsidiary') covers both majority and
    # minority stakes — Wikidata P355 returns both, percentages are only
    # present on ~20% of edges so we can't reliably threshold.
    subsidiaries, _ = process_file(subsidiaries_path, "subsidiaries", "ownership")

    # From here on the table can be locked, so everything slow is done above.
    cursor.execute("""
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'relationships' AND column_name = 'origin'
    """)
    first_run = cursor.fetchone() is None
    if first_run:
        cursor.execute("ALTER TABLE relationships ADD COLUMN origin TEXT")

    inserted_suppliers = save_edges(cursor, "supplier", suppliers, wrong_suppliers, first_run)
    inserted_subsidiaries = save_edges(cursor, "ownership", subsidiaries, set(), first_run)
    conn.commit()
    cursor.close()
    conn.close()

    print("\n" + "=" * 54)
    print("SEED COMPLETE")
    print("=" * 54)
    print(f"Inserted {inserted_suppliers} supplier edges, {inserted_subsidiaries} ownership edges")
    print(f"\nResolution breakdown:")
    print(f"  Resolved by exact ticker:        {_counts[0]}")
    print(f"  Resolved by exact name:          {_counts[1]}")
    print(f"  Resolved by normalized name:     {_counts[2]}")
    print(f"  Resolved by short name:          {_counts[3]}")
    print(f"  Skipped unresolved:              {skipped_unresolved}")
    print(f"  Skipped missing source ticker:   {skipped_missing_source}")
    print("=" * 54)

if __name__ == "__main__":
    seed_relationships()
