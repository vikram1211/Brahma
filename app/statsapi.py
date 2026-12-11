"""TheStatsAPI client (https://api.thestatsapi.com/api), built to spend as few requests as possible.

Every request counts against the quota (trial: 200 in total). Nothing here polls on its own:
calls only happen when the Telegram bot gets a command. Quota headers are read on every
response and stored, so /usage costs nothing.

Endpoints used
  GET /football/matches?date_from=&date_to=&status=     list (1 request per page)
  GET /football/matches/{id}/live-stats                 running stats (409 outside live window)
  GET /football/matches/{id}/odds                       pre-match odds (opening / last_seen)
  GET /football/matches/{id}/odds/live                  live odds
  GET /football/competitions                            names for competition ids (cached for good)
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field

import httpx

from .apifootball import LiveStats, OddsBook

log = logging.getLogger(__name__)

BASE = "https://api.thestatsapi.com/api"
SHARP_SLUGS = {"pinnacle": "Pinnacle", "betfair-exchange": "Betfair Exchange"}


class BudgetExhausted(RuntimeError):
    pass


class StatsApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code = status, code


class StatsApi:
    def __init__(self, key: str, reserve: int = 5, debug_dir: str = "data/statsapi_debug",
                 transport: httpx.BaseTransport | None = None):
        self.key = key
        self.reserve = reserve
        self.debug_dir = debug_dir
        self.calls = 0
        self.quota_remaining: int | None = None
        self.quota_limit: int | None = None
        self.minute_remaining: int | None = None
        self._c = httpx.Client(timeout=25, transport=transport,
                               headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})

    def _save_debug(self, path: str, status: int, body):
        """Keep the last raw response per endpoint, so parsing problems can be fixed without new requests."""
        try:
            os.makedirs(self.debug_dir, exist_ok=True)
            name = path.strip("/").replace("/", "_")
            parts = name.split("_")
            name = "_".join("ID" if p.startswith("mt_") else p for p in parts)
            with open(os.path.join(self.debug_dir, f"{name}.json"), "w") as fh:
                json.dump({"ts": time.time(), "path": path, "status": status, "body": body}, fh)
        except OSError:
            pass

    def get(self, path: str, **params) -> dict:
        if self.quota_remaining is not None and self.quota_remaining <= self.reserve:
            raise BudgetExhausted(f"only {self.quota_remaining} StatsAPI requests left (reserve {self.reserve})")
        r = self._c.get(f"{BASE}{path}", params={k: v for k, v in params.items() if v is not None})
        self.calls += 1
        h = r.headers
        for attr, name in (("quota_remaining", "X-Monthly-Quota-Remaining"), ("quota_limit", "X-Monthly-Quota-Limit"),
                           ("minute_remaining", "X-RateLimit-Remaining")):
            v = h.get(name)
            if v is not None and v.lstrip("-").isdigit():
                setattr(self, attr, int(v))
        try:
            body = r.json()
        except ValueError:
            body = {"raw": r.text[:500]}
        self._save_debug(path, r.status_code, body)
        if r.status_code >= 400:
            err = body.get("error", body) if isinstance(body, dict) else {}
            raise StatsApiError(r.status_code, str(err.get("code", "")), str(err.get("message", r.text[:200])))
        return body

    # ---- endpoints
    def matches(self, date_from: str, date_to: str, status: str | None = None, per_page: int = 100) -> list[dict]:
        return self.get("/football/matches", date_from=date_from, date_to=date_to, status=status,
                        per_page=per_page, sort="utc_date").get("data", [])

    def live_matches(self, per_page: int = 100) -> list[dict]:
        return self.get("/football/matches", status="live", per_page=per_page, sort="utc_date").get("data", [])

    def live_stats(self, match_id: str) -> dict:
        return self.get(f"/football/matches/{match_id}/live-stats").get("data", {})

    def odds(self, match_id: str) -> dict:
        return self.get(f"/football/matches/{match_id}/odds").get("data", {})

    def live_odds(self, match_id: str) -> dict:
        return self.get(f"/football/matches/{match_id}/odds/live").get("data", {})

    def lineups(self, match_id: str) -> dict:
        return self.get(f"/football/matches/{match_id}/lineups").get("data", {})

    def team_stats(self, team_id: str, season_id: str) -> dict:
        return self.get(f"/football/teams/{team_id}/stats", season_id=season_id).get("data", {})

    def injuries(self, team_id: str) -> dict:
        return self.get(f"/football/teams/{team_id}/injuries-suspensions", current="true").get("data", {})

    def team_players(self, team_id: str) -> list[dict]:
        return self.get(f"/football/teams/{team_id}/players").get("data", [])  # takes no query parameters

    def competitions(self, page: int = 1) -> dict:
        return self.get("/football/competitions", page=page, per_page=100)


# ------------------------------------------------------------------ parsing
@dataclass
class SMatch:
    id: str
    competition_id: str | None
    utc_date: str
    status: str
    home: str
    away: str
    home_goals: int | None
    away_goals: int | None
    odds_available: bool = False
    live_odds_available: bool = False
    raw: dict = field(default_factory=dict)
    home_id: str | None = None
    away_id: str | None = None
    season_id: str | None = None

    @property
    def label(self) -> str:
        return f"{self.home} v {self.away}"


def parse_match(m: dict) -> SMatch:
    sc = m.get("score") or {}
    return SMatch(
        id=str(m.get("id")), competition_id=m.get("competition_id"), utc_date=m.get("utc_date") or "",
        status=str(m.get("status") or ""), home=(m.get("home_team") or {}).get("name", "?"),
        away=(m.get("away_team") or {}).get("name", "?"), home_goals=sc.get("home"), away_goals=sc.get("away"),
        odds_available=bool(m.get("odds_available")), live_odds_available=bool(m.get("live_odds_available")), raw=m,
        home_id=(m.get("home_team") or {}).get("id"), away_id=(m.get("away_team") or {}).get("id"),
        season_id=m.get("season_id"),
    )


def _price(v):
    try:
        x = float(v)
        return x if x > 1.0 else None
    except (TypeError, ValueError):
        return None


def _line_key(prefix: str, line: str) -> str | None:
    try:
        L = float(str(line).replace("+", ""))
    except ValueError:
        return None
    return f"{prefix}{L:+g}" if L != 0 else f"{prefix}+0"


def parse_odds(data: dict, which: str) -> OddsBook:
    """which: 'last_seen' (pre-match, latest), 'opening', or 'live'."""
    ob = OddsBook(fixture_id=0)

    def pick(v):
        if isinstance(v, dict):
            for k in (which, "live", "last_seen", "opening"):
                if k in v:
                    return _price(v[k])
            return None
        return _price(v)

    for bm in data.get("bookmakers") or []:
        book = SHARP_SLUGS.get(str(bm.get("bookmaker", "")).lower(), bm.get("bookmaker", "?"))
        mk = bm.get("markets") or {}
        mo = mk.get("match_odds") or {}
        for side in ("home", "draw", "away"):
            ob.add(side, book, pick(mo.get(side)))
        bt = mk.get("btts") or {}
        ob.add("btts_yes", book, pick(bt.get("yes")))
        ob.add("btts_no", book, pick(bt.get("no")))
        for line, ou in (mk.get("total_goals") or {}).items():
            try:
                L = float(line)
            except ValueError:
                continue
            if isinstance(ou, dict):
                ob.add(f"over{L:g}", book, pick(ou.get("over")))
                ob.add(f"under{L:g}", book, pick(ou.get("under")))
        ah = mk.get("asian_handicap") or {}
        for side in ("home", "away"):
            for line, v in (ah.get(side) or {}).items():
                key = _line_key(f"ah_{side}", line)
                if key:
                    ob.add(key, book, pick(v))
    return ob


def _side_val(entry) -> tuple[float | None, float | None]:
    """Stats entries look like {"all": {"home": n, "away": n}} (or a flat {"home","away"})."""
    if not isinstance(entry, dict):
        return None, None
    e = entry.get("all", entry)
    def num(x):
        try:
            return float(str(x).replace("%", ""))
        except (TypeError, ValueError):
            return None
    return num(e.get("home")), num(e.get("away"))


@dataclass
class LiveState:
    minute: int | None
    status: str
    home_goals: int
    away_goals: int
    period: str | None
    stats: dict            # stat name -> (home, away)
    live: LiveStats


def parse_live_stats(data: dict) -> LiveState:
    meta = data.get("meta") or {}
    raw = data.get("stats") or {}
    stats = {k: _side_val(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    # accept a list form too: [{"name"/"type": ..., "all": {...}}]
    if isinstance(raw, list):
        for item in raw:
            name = item.get("name") or item.get("type")
            if name:
                stats[str(name)] = _side_val(item)

    def find(*names):
        for n in names:
            for k, v in stats.items():
                if k.lower() == n and v[0] is not None:
                    return v
        return None, None

    ls = LiveStats()
    xg = find("expected_goals", "xg")
    if xg[0] is not None:
        ls.xg_home, ls.xg_away = xg
    else:
        sot = find("shots_on_target", "shots_on_goal")
        tot = find("total_shots")
        box = find("shots_inside_box", "shots_insidebox")
        if box[0] is not None:
            out = find("shots_outside_box", "shots_outsidebox")
            ls.xg_home = round(0.12 * box[0] + 0.03 * (out[0] or 0), 2)
            ls.xg_away = round(0.12 * box[1] + 0.03 * (out[1] or 0), 2)
            ls.xg_is_proxy = True
        elif sot[0] is not None or tot[0] is not None:
            sh, sa = sot if sot[0] is not None else (0, 0)
            th, ta = tot if tot[0] is not None else (sh, sa)
            ls.xg_home = round(0.30 * sh + 0.05 * max(th - sh, 0), 2)
            ls.xg_away = round(0.30 * sa + 0.05 * max(ta - sa, 0), 2)
            ls.xg_is_proxy = True
    red = find("red_cards")
    if red[0] is not None:
        ls.red_home, ls.red_away = int(red[0]), int(red[1])
    tot = find("total_shots")
    if tot[0] is not None:
        ls.shots_home, ls.shots_away = int(tot[0]), int(tot[1])

    try:
        minute = int(meta.get("elapsed_minutes")) if meta.get("elapsed_minutes") is not None else None
    except (TypeError, ValueError):
        minute = None
    return LiveState(minute=minute, status=str(meta.get("match_status") or ""),
                     home_goals=int(meta.get("home_goals") or 0), away_goals=int(meta.get("away_goals") or 0),
                     period=meta.get("period"), stats=stats, live=ls)
