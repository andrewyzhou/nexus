"""
Get the newest ticker -> investment-track file from S3 and check it before use.

The file is iPick's private data. It lives in ticker_track.json at the repo
root, which git ignores. Never commit it.

If the download fails, or the new file looks wrong, the last good file stays.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(REPO_ROOT))
from scripts.apply_track_cleanup import RENAMES  # noqa: E402  (typos and duplicates, fixed by hand)

TRACKS_FILE = REPO_ROOT / "ticker_track.json"
TRACKS_S3_URI = os.getenv(
    "NEXUS_TRACKS_S3_URI", "s3://ipickai-storage/metadata/ticker_track.json"
)

# Older copies, used only when there is no ticker_track.json.
OLD_TRACKS_FILES = [
    REPO_ROOT / "ticker_track_cleaned.json",
    REPO_ROOT / "investment_tracks.json",
    REPO_ROOT / "frontend" / "investment_tracks.json",
]

# Refuse a new file with fewer than this share of the last file's tickers.
MIN_SHARE_KEPT = 0.8


class BadTracksFile(ValueError):
    """The track file can't be used."""


def read_tracks(path: Path) -> dict[str, str]:
    """Read a {ticker: track name} file. Drops blank entries."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BadTracksFile(f"can't read {Path(path).name}: {e}") from e
    if not isinstance(data, dict):
        raise BadTracksFile("expected {ticker: track name}")
    tracks = {}
    for ticker, name in data.items():
        if not isinstance(name, str):
            raise BadTracksFile("a track name is not text")
        # A name of only dashes means "no track yet".
        if ticker.strip() and name.strip().strip("-").strip():
            tracks[ticker.strip().upper()] = RENAMES.get(name.strip(), name.strip())
    if not tracks:
        raise BadTracksFile("no tickers with a track")
    return tracks


def download(uri: str, dest: Path) -> None:
    """Copy one S3 object to dest, with the AWS CLI or boto3. Raises on failure."""
    if shutil.which("aws"):
        done = subprocess.run(
            ["aws", "s3", "cp", uri, str(dest), "--only-show-errors"],
            capture_output=True, text=True, timeout=120,
        )
        if done.returncode == 0:
            return
        print(f"  aws cli failed: {done.stderr.strip()[:200]}. Trying boto3")
    import boto3  # type: ignore

    bucket, key = uri.removeprefix("s3://").split("/", 1)
    boto3.client("s3").download_file(bucket, key, str(dest))


def current_tracks_file() -> Path:
    """The file to load: an override, else the newest download, else an old copy."""
    override = os.getenv("NEXUS_TRACKS_FILE")
    if override:
        return Path(override)
    return next((p for p in [TRACKS_FILE, *OLD_TRACKS_FILES] if p.exists()), TRACKS_FILE)


def refresh_tracks_file(allow_shrink: bool | None = None) -> Path:
    """Download the newest track file and return the file to load."""
    if os.getenv("NEXUS_TRACKS_FILE"):
        path = current_tracks_file()
        print(f"  using NEXUS_TRACKS_FILE ({path.name}), no download")
        return path
    if allow_shrink is None:
        allow_shrink = os.getenv("NEXUS_TRACKS_ALLOW_SHRINK") == "1"

    fd, name = tempfile.mkstemp(dir=TRACKS_FILE.parent, prefix=".ticker_track.", suffix=".tmp")
    os.close(fd)
    new_file = Path(name)
    try:
        download(TRACKS_S3_URI, new_file)
        new = read_tracks(new_file)
        old_path = current_tracks_file()
        old_count = 0
        if old_path.exists():
            try:
                old_count = len(read_tracks(old_path))
            except BadTracksFile as e:
                print(f"  ! the saved track file is broken, so it can't be compared: {e}")
        if len(new) < old_count * MIN_SHARE_KEPT and not allow_shrink:
            raise BadTracksFile(
                f"it has {len(new)} tickers and the last one had {old_count}. "
                "Set NEXUS_TRACKS_ALLOW_SHRINK=1 if that is right"
            )
        os.replace(new_file, TRACKS_FILE)
        print(f"  track file updated: {len(new)} tickers, {len(set(new.values()))} tracks")
    except Exception as e:
        print(f"  ! NOT using a new track file: {e}")
        print(f"  ! keeping {current_tracks_file().name}")
    finally:
        new_file.unlink(missing_ok=True)
    return current_tracks_file()
