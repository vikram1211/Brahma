"""football-data.co.uk (free CSVs): results with xG and closing odds, and upcoming fixtures with
prices from several bookmakers plus Betfair Exchange.

  https://www.football-data.co.uk/mmz4281/{season}/{div}.csv   results, e.g. season 2627, div E0
  https://www.football-data.co.uk/fixtures.csv                 upcoming, main leagues
  https://www.football-data.co.uk/new_league_fixtures.csv      upcoming, extra leagues (1X2 only)

The fixtures file is refreshed a few times a week, so its prices are a snapshot, not live.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from ..apifootball import OddsBook

log = logging.getLogger(__name__)
BASE = "https://www.football-data.co.uk"
UK = ZoneInfo("Europe/London")

# column prefix -> bookmaker name
BOOKS_1X2 = {"B365": "Bet365", "BFD": "Betfred", "BV": "BetVictor", "BW": "Bet&Win", "PP": "Paddy Power",
             "SKB": "Sky Bet", "PS": "Pinnacle", "BFE": "Betfair Exchange", "Max": "Best price (market max)"}
BOOKS_OU = {"B365": "Bet365", "P": "Pinnacle", "BFE": "Betfair Exchange", "Max": "Best price (market max)"}
BOOKS_AH = {"B365": "Bet365", "P": "Pinnacle", "BFE": "Betfair Exchange", "Max": "Best price (market max)"}
SHARP = ("pinnacle", "betfair exchange")

DIV_NAMES = {
    "E0": "Premier League", "E1": "Championship", "E2": "League One", "E3": "League Two", "EC": "National League",
    "SC0": "Scottish Premiership", "SC1": "Scottish Championship", "SC2": "Scottish League One", "SC3": "Scottish League Two",
    "D1": "Bundesliga", "D2": "2. Bundesliga", "I1": "Serie A", "I2": "Serie B", "SP1": "La Liga", "SP2": "La Liga 2",
    "F1": "Ligue 1", "F2": "Ligue 2", "N1": "Eredivisie", "B1": "Belgian Pro League", "P1": "Primeira Liga",
    "T1": "Super Lig", "G1": "Greek Super League",
}


def season_code(d: datetime | None = None) -> str:
    d = d or datetime.now(timezone.utc)
    y = d.year if d.month >= 7 else d.year - 1
    return f"{y % 100:02d}{(y + 1) % 100:02d}"


def previous_seasons(n: int, d: datetime | None = None) -> list[str]:
    cur = season_code(d)
    y = 2000 + int(cur[:2])
    return [f"{(y - i) % 100:02d}{(y - i + 1) % 100:02d}" for i in range(n)]


def _f(v):
    try:
        x = float(v)
        return x if x > 1.0 else None
    except (TypeError, ValueError):
        return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _date(s: str) -> str | None:
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except (ValueError, AttributeError):
            continue
    return None


def _kickoff(d: str, t: str) -> str:
    """football-data times are UK local time -> ISO UTC."""
    day = _date(d)
    if not day:
        return ""
    try:
        hh, mm = (t or "15:00").split(":")[:2]
        local = datetime.fromisoformat(f"{day}T{int(hh):02d}:{int(mm):02d}").replace(tzinfo=UK)
        return local.astimezone(timezone.utc).isoformat()
    except ValueError:
        return day + "T15:00:00+00:00"


def odds_from_row(row: dict, fixture_id: int = 0) -> OddsBook:
    ob = OddsBook(fixture_id=fixture_id)
    for p, book in BOOKS_1X2.items():
        for side, suf in (("home", "H"), ("draw", "D"), ("away", "A")):
            ob.add(side, book, _f(row.get(f"{p}{suf}")))
    for p, book in BOOKS_OU.items():
        ob.add("over2.5", book, _f(row.get(f"{p}>2.5")))
        ob.add("under2.5", book, _f(row.get(f"{p}<2.5")))
    line = _num(row.get("AHh"))
    if line is not None:
        hk = f"ah_home{line:+g}" if line != 0 else "ah_home+0"
        ak = f"ah_away{-line:+g}" if line != 0 else "ah_away+0"
        for p, book in BOOKS_AH.items():
            ob.add(hk, book, _f(row.get(f"{p}AHH")))
            ob.add(ak, book, _f(row.get(f"{p}AHA")))
    return ob


@dataclass
class FdFixture:
    div: str
    kickoff: str          # ISO UTC
    home: str
    away: str
    odds: OddsBook
    matched: bool = False  # set when joined to an ESPN event


class FootballData:
    def __init__(self, cache_dir: str = "data/cache/footballdata", transport: httpx.BaseTransport | None = None):
        self.cache_dir = cache_dir
        self.calls = 0
        self._c = httpx.Client(timeout=40, follow_redirects=True, transport=transport,
                               headers={"User-Agent": "Mozilla/5.0 (football-value-alerts)"})

    def _csv(self, path: str, max_age_hours: float | None) -> list[dict]:
        local = os.path.join(self.cache_dir, path.replace("/", "_"))
        fresh = os.path.exists(local) and (max_age_hours is None or time.time() - os.path.getmtime(local) < max_age_hours * 3600)
        if not fresh:
            self.calls += 1
            r = self._c.get(f"{BASE}/{path}")
            if r.status_code == 404:
                return []
            r.raise_for_status()
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(local, "wb") as fh:
                fh.write(r.content)
        with open(local, encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
        if text.lstrip().startswith("<"):
            return []  # HTML error page
        return [r for r in csv.DictReader(io.StringIO(text)) if any(r.values())]

    # ---- results
    def results(self, div: str, seasons: list[str]) -> list[dict]:
        cur = season_code()
        out = []
        for s in seasons:
            try:
                rows = self._csv(f"mmz4281/{s}/{div}.csv", 6 if s == cur else None)
            except httpx.HTTPError as e:
                log.warning("football-data %s %s failed: %s", div, s, e)
                continue
            for r in rows:
                d = _date(r.get("Date", ""))
                hg, ag = _num(r.get("FTHG")), _num(r.get("FTAG"))
                if not d or hg is None or ag is None:
                    continue
                out.append({
                    "date": d, "home": r["HomeTeam"], "away": r["AwayTeam"], "hg": int(hg), "ag": int(ag),
                    "hxg": _num(r.get("HxG")), "axg": _num(r.get("AxG")), "season": s, "div": div,
                    "raw": r,
                })
        return out

    # ---- upcoming fixtures
    def fixtures(self, max_age_hours: float = 2) -> list[FdFixture]:
        out = []
        for r in self._csv("fixtures.csv", max_age_hours):
            ko = _kickoff(r.get("Date", ""), r.get("Time", ""))
            if ko and r.get("HomeTeam"):
                out.append(FdFixture(r.get("Div", ""), ko, r["HomeTeam"], r["AwayTeam"], odds_from_row(r)))
        for r in self._csv("new_league_fixtures.csv", max_age_hours):
            ko = _kickoff(r.get("Date", ""), r.get("Time", ""))
            if ko and r.get("Home"):
                out.append(FdFixture(f"{r.get('Country', '')}/{r.get('League', '')}", ko, r["Home"], r["Away"],
                                     odds_from_row(r)))
        return out
