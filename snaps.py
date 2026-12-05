"""Snap share from nflverse: how much of each game a player is on the field.

ESPN doesn't publish snap counts, and they're the earliest sign of a role change: a receiver
who goes from 40% to 80% of snaps shows it before the fantasy points do.

nflverse keys players by Pro Football Reference id, and its player table maps those to ESPN
ids. Both files are cached in cache/ and refreshed when stale; if a download fails, a stale
copy is used rather than nothing.
"""
import csv
import io
import math
import os
import tempfile
import time
from pathlib import Path

import requests

BASE = "https://github.com/nflverse/nflverse-data/releases/download"
CACHE = Path(__file__).with_name("cache")
SNAPS_MAX_AGE = 6 * 3600          # updated after each game
PLAYERS_MAX_AGE = 7 * 86400       # the id table barely changes, and it's 7 MB
TREND_POINTS = 15                 # percentage points of snap share that count as a real change
FETCH_TRIES = 3
FETCH_WAITS = (1, 4)


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fetch(url, path, max_age, sleep=None):
    """The file's text, from cache when fresh, from the network otherwise, stale if it must."""
    if path.exists() and time.time() - path.stat().st_mtime < max_age:
        return path.read_text()
    sleep = sleep or time.sleep
    last_error = None
    resp = None
    for attempt in range(FETCH_TRIES):
        try:
            resp = requests.get(url, timeout=60)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < FETCH_TRIES:
                sleep(FETCH_WAITS[min(attempt, len(FETCH_WAITS) - 1)])
                continue
            resp.raise_for_status()
            break
        except requests.exceptions.RequestException as err:
            last_error = err
            if attempt + 1 < FETCH_TRIES and not (
                isinstance(err, requests.exceptions.HTTPError)
                and getattr(err.response, "status_code", 0) < 500
                and getattr(err.response, "status_code", 0) != 429
            ):
                sleep(FETCH_WAITS[min(attempt, len(FETCH_WAITS) - 1)])
                continue
            if path.exists():
                return path.read_text()   # yesterday's snaps beat no snaps
            raise
    else:
        if path.exists():
            return path.read_text()
        raise last_error
    _atomic_write(path, resp.text)
    return resp.text


def load(season):
    """({espn_id: {week: snap %}}, latest week with data) for this season."""
    players = _fetch(f"{BASE}/players/players.csv", CACHE / "players.csv", PLAYERS_MAX_AGE)
    snaps = _fetch(f"{BASE}/snap_counts/snap_counts_{season}.csv",
                   CACHE / f"snap_counts_{season}.csv", SNAPS_MAX_AGE)
    return join(players, snaps)


def _espn_id(value):
    """ESPN ids arrive as '4258173', or '4258173.0' depending on what wrote the file."""
    try:
        parsed = float(value)
        return int(parsed) if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _snap_percent(value):
    if value in (None, "", "NA"):
        return 0
    try:
        parsed = float(value)
        return round(parsed * 100) if math.isfinite(parsed) else 0
    except (TypeError, ValueError):
        return 0


def join(players_text, snaps_text):
    to_espn = {}
    for row in csv.DictReader(io.StringIO(players_text)):
        espn_id = _espn_id(row.get("espn_id"))
        if espn_id and row.get("pfr_id"):
            to_espn[row["pfr_id"]] = espn_id

    shares, latest = {}, 0
    for row in csv.DictReader(io.StringIO(snaps_text)):
        if row.get("game_type", "REG") != "REG":
            continue
        try:
            raw_week = float(row.get("week") or "")
            if not math.isfinite(raw_week):
                continue
            week = int(raw_week)
        except (TypeError, ValueError):
            continue
        if week <= 0:
            continue
        latest = max(latest, week)
        espn_id = to_espn.get(row.get("pfr_player_id"))
        if espn_id is None:
            continue
        percent = _snap_percent(row.get("offense_pct"))
        weeks = shares.setdefault(espn_id, {})
        weeks[week] = max(percent, weeks.get(week, 0))
    return shares, latest


def summary(weeks, through_week):
    """Snap share by week, with None where he didn't play, and the trend over games he did.

    A missed game isn't a shrinking role, so it's shown but kept out of the trend.
    """
    if not weeks or not through_week:
        return None
    by_week = [weeks.get(week) for week in range(1, through_week + 1)]
    played = [pct for pct in by_week if pct is not None]
    if not played:
        return None
    if len(played) < 2:
        trend = "one game so far"
    else:
        change = played[-1] - sum(played[:-1]) / len(played[:-1])
        trend = "rising" if change >= TREND_POINTS else "falling" if change <= -TREND_POINTS else "steady"
    return {"by_week": by_week, "latest": played[-1], "trend": trend,
            "missed_last_game": by_week[-1] is None}


def label(snaps):
    """The last two weeks, compact enough for a table cell: 40→78, 72→out, 65."""
    if not snaps:
        return "-"
    recent = snaps["by_week"][-2:]
    shown = ["out" if pct is None else str(pct) for pct in recent]
    return "→".join(shown) if len(shown) == 2 else shown[0]
