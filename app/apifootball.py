"""API-Football (api-sports.io v3) client and response normalisers.

Docs: https://www.api-football.com/documentation-v3
Every call costs one request from the daily quota; the client tracks the
remaining count from the x-ratelimit-requests-remaining header.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

LIVE_STATUSES = {"1H", "HT", "2H", "ET", "BT", "P", "LIVE", "INT"}
NOT_STARTED = {"NS", "TBD"}


class QuotaExhausted(RuntimeError):
    pass


class AccountBlocked(RuntimeError):
    """API-Football refused the account itself (suspended, invalid key, plan problem)."""


class ApiFootball:
    def __init__(self, key: str, base: str, timezone: str = "UTC", reserve: int = 10,
                 transport: httpx.BaseTransport | None = None):
        self.key = key
        self.base = base.rstrip("/")
        self.timezone = timezone
        self.reserve = reserve
        self.remaining: int | None = None
        self.calls = 0
        self._client = httpx.Client(timeout=20, transport=transport,
                                    headers={"x-apisports-key": key})

    def get(self, path: str, **params) -> list:
        if self.remaining is not None and self.remaining <= self.reserve:
            raise QuotaExhausted(f"only {self.remaining} API requests left today")
        r = self._client.get(f"{self.base}{path}", params={k: v for k, v in params.items() if v is not None})
        self.calls += 1
        rem = r.headers.get("x-ratelimit-requests-remaining")
        if rem is not None and rem.lstrip("-").isdigit():
            self.remaining = int(rem)
        r.raise_for_status()
        body = r.json()
        errors = body.get("errors")
        if errors:
            if isinstance(errors, dict) and ({"access", "token", "requests"} & set(errors)):
                raise AccountBlocked(f"API-Football refused the account: {errors}")
            raise RuntimeError(f"API-Football error on {path}: {errors}")
        return body

    # ---- endpoints
    def fixtures_by_date(self, date: str) -> list[dict]:
        return self.get("/fixtures", date=date, timezone=self.timezone).get("response", [])

    def live_fixtures(self) -> list[dict]:
        return self.get("/fixtures", live="all", timezone=self.timezone).get("response", [])

    def fixture_statistics(self, fixture_id: int) -> list[dict]:
        return self.get("/fixtures/statistics", fixture=fixture_id).get("response", [])

    def prematch_odds_by_date(self, date: str, max_pages: int) -> list[dict]:
        out, page = [], 1
        while page <= max_pages:
            body = self.get("/odds", date=date, page=page, timezone=self.timezone)
            out += body.get("response", [])
            total = (body.get("paging") or {}).get("total", 1)
            if page >= total:
                break
            page += 1
        return out

    def prematch_odds(self, fixture_id: int) -> list[dict]:
        return self.get("/odds", fixture=fixture_id).get("response", [])

    def live_odds(self) -> list[dict]:
        return self.get("/odds/live").get("response", [])

    def team_statistics(self, team_id: int, league_id: int, season: int) -> dict:
        return self.get("/teams/statistics", team=team_id, league=league_id, season=season).get("response", {}) or {}


# ------------------------------------------------------------------ fixtures
@dataclass
class Fixture:
    id: int
    kickoff: str
    status: str
    minute: int | None
    league_id: int
    league: str
    country: str
    season: int | None
    home_id: int
    home: str
    away_id: int
    away: str
    home_goals: int
    away_goals: int
    red_home: int = 0
    red_away: int = 0

    @property
    def is_live(self) -> bool:
        return self.status in LIVE_STATUSES

    @property
    def label(self) -> str:
        return f"{self.home} v {self.away}"


def parse_fixture(item: dict) -> Fixture:
    fx, lg, tm, gl = item["fixture"], item["league"], item["teams"], item.get("goals") or {}
    red_h = red_a = 0
    for ev in item.get("events") or []:
        if ev.get("type") == "Card" and "red" in (ev.get("detail") or "").lower():
            if (ev.get("team") or {}).get("id") == tm["home"]["id"]:
                red_h += 1
            else:
                red_a += 1
    return Fixture(
        id=fx["id"], kickoff=fx.get("date", ""), status=(fx.get("status") or {}).get("short", ""),
        minute=(fx.get("status") or {}).get("elapsed"),
        league_id=lg["id"], league=lg.get("name", ""), country=lg.get("country", ""), season=lg.get("season"),
        home_id=tm["home"]["id"], home=tm["home"]["name"], away_id=tm["away"]["id"], away=tm["away"]["name"],
        home_goals=gl.get("home") or 0, away_goals=gl.get("away") or 0, red_home=red_h, red_away=red_a,
    )


# ------------------------------------------------------------------ statistics
@dataclass
class LiveStats:
    xg_home: float | None = None
    xg_away: float | None = None
    xg_is_proxy: bool = False
    red_home: int | None = None
    red_away: int | None = None
    shots_home: int | None = None
    shots_away: int | None = None


def _num(v) -> float:
    if v in (None, ""):
        return 0.0
    if isinstance(v, str):
        v = v.replace("%", "").strip()
    try:
        return float(v)
    except ValueError:
        return 0.0


def parse_statistics(resp: list[dict], home_id: int) -> LiveStats:
    """Turn /fixtures/statistics into live xG (or a shots-based proxy) and red cards."""
    s = LiveStats()
    per = {}
    for team in resp:
        stats = {x["type"].lower(): x.get("value") for x in team.get("statistics", [])}
        per["home" if team["team"]["id"] == home_id else "away"] = stats
    if len(per) < 2:
        return s
    h, a = per["home"], per["away"]
    if h.get("expected_goals") not in (None, "") and a.get("expected_goals") not in (None, ""):
        s.xg_home, s.xg_away = _num(h["expected_goals"]), _num(a["expected_goals"])
    else:
        # rough proxy: ~0.12 xG per shot in the box, ~0.03 per shot from outside
        def proxy(t):
            return 0.12 * _num(t.get("shots insidebox")) + 0.03 * _num(t.get("shots outsidebox"))
        if any(k in h for k in ("shots insidebox", "shots outsidebox")):
            s.xg_home, s.xg_away, s.xg_is_proxy = round(proxy(h), 2), round(proxy(a), 2), True
    s.red_home, s.red_away = int(_num(h.get("red cards"))), int(_num(a.get("red cards")))
    s.shots_home, s.shots_away = int(_num(h.get("total shots"))), int(_num(a.get("total shots")))
    return s


# ------------------------------------------------------------------ odds
# Normalised selection keys (shared with pricing.py):
#   home, draw, away, over2.5, under2.5, btts_yes, btts_no, ah_home-0.5, ah_away+0.5
@dataclass
class OddsBook:
    fixture_id: int
    # key -> {bookmaker_name: decimal odds}
    prices: dict[str, dict[str, float]] = field(default_factory=dict)

    def add(self, key: str, book: str, odd) -> None:
        try:
            o = float(odd)
        except (TypeError, ValueError):
            return
        if o > 1.0:
            self.prices.setdefault(key, {})[book] = o


def _fmt_line(x: float) -> str:
    return f"{x:+g}" if x != 0 else "+0"


def _ou_key(side: str, line: float) -> str:
    return f"{side}{line:g}"


_OU_RE = re.compile(r"^(over|under)\s*([0-9.]+)$", re.I)
_AH_RE = re.compile(r"^(home|away)\s*([+-]?[0-9.]+)$", re.I)


def _map_prematch_bet(name: str, value: str, handicap=None) -> str | None:
    n, v = name.strip().lower(), str(value).strip().lower()
    if n in ("match winner", "fulltime result", "1x2"):
        return {"home": "home", "draw": "draw", "away": "away", "1": "home", "x": "draw", "2": "away"}.get(v)
    if n in ("goals over/under", "over/under", "over/under line", "match goals", "total - goals"):
        m = _OU_RE.match(v)
        if m:
            return _ou_key(m.group(1), float(m.group(2)))
        if v in ("over", "under") and handicap not in (None, ""):
            return _ou_key(v, float(handicap))
        return None
    if n in ("both teams score", "both teams to score", "both teams to score - full time"):
        return {"yes": "btts_yes", "no": "btts_no"}.get(v)
    if n in ("asian handicap", "asian handicap - full time"):
        # API-Football quotes the HOME team's handicap on both sides:
        # "Home -0.5" / "Away -0.5" means home -0.5 vs away +0.5.
        m = _AH_RE.match(v)
        side, line = (m.group(1), float(m.group(2))) if m else (v, None)
        if line is None and v in ("home", "away") and handicap not in (None, ""):
            line = float(handicap)
        if line is None or side not in ("home", "away"):
            return None
        if side == "away":
            line = -line
        return f"ah_{side}{_fmt_line(line)}"
    return None


def parse_prematch_odds(item: dict) -> OddsBook:
    ob = OddsBook(fixture_id=item["fixture"]["id"])
    for bm in item.get("bookmakers", []):
        book = bm.get("name", str(bm.get("id")))
        for bet in bm.get("bets", []):
            for val in bet.get("values", []):
                key = _map_prematch_bet(bet.get("name", ""), val.get("value", ""))
                if key:
                    ob.add(key, book, val.get("odd"))
    return ob


def parse_live_odds(item: dict, book_name: str = "live") -> OddsBook:
    """/odds/live returns one price per selection (no bookmaker breakdown)."""
    ob = OddsBook(fixture_id=item["fixture"]["id"])
    for bet in item.get("odds", []):
        for val in bet.get("values", []):
            if val.get("suspended"):
                continue
            key = _map_prematch_bet(bet.get("name", ""), val.get("value", ""), val.get("handicap"))
            if key:
                ob.add(key, book_name, val.get("odd"))
    return ob
