"""ESPN public site API (no key): fixtures, live state, live stats, DraftKings odds, results history.

Endpoints (undocumented but public; be gentle):
  /apis/site/v2/sports/soccer/{slug}/scoreboard              today's matches (+ odds)
  /apis/site/v2/sports/soccer/{slug}/scoreboard?dates=YYYYMM  a month of matches (history)
  /apis/site/v2/sports/soccer/{slug}/summary?event={id}      live box score
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from ..apifootball import Fixture, LiveStats, OddsBook

log = logging.getLogger(__name__)

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"

# ESPN slug -> (display name, football-data.co.uk division code or None)
LEAGUES = {
    "eng.1": ("Premier League", "E0"), "eng.2": ("Championship", "E1"), "eng.3": ("League One", "E2"),
    "esp.1": ("La Liga", "SP1"), "esp.2": ("La Liga 2", "SP2"),
    "ita.1": ("Serie A", "I1"), "ita.2": ("Serie B", "I2"),
    "ger.1": ("Bundesliga", "D1"), "ger.2": ("2. Bundesliga", "D2"),
    "fra.1": ("Ligue 1", "F1"), "fra.2": ("Ligue 2", "F2"),
    "ned.1": ("Eredivisie", "N1"), "por.1": ("Primeira Liga", "P1"), "bel.1": ("Belgian Pro League", "B1"),
    "sco.1": ("Scottish Premiership", "SC0"), "tur.1": ("Super Lig", "T1"), "gre.1": ("Greek Super League", "G1"),
    "uefa.champions": ("Champions League", None), "uefa.europa": ("Europa League", None),
    "ksa.1": ("Saudi Pro League", None), "ind.1": ("Indian Super League", None), "usa.1": ("MLS", None),
}

BOOK = "DraftKings"


def american_to_decimal(v) -> float | None:
    if v in (None, "", "EVEN", "even"):
        return 2.0 if v in ("EVEN", "even") else None
    try:
        a = float(str(v).replace("+", ""))
    except ValueError:
        return None
    if a == 0:
        return None
    return round(1 + a / 100, 4) if a > 0 else round(1 + 100 / abs(a), 4)


_MIN_RE = re.compile(r"(\d+)'?(?:\s*\+\s*(\d+))?")


def parse_minute(clock: str | None) -> int | None:
    if not clock:
        return None
    m = _MIN_RE.match(clock.strip())
    if not m:
        return None
    return int(m.group(1)) + (int(m.group(2)) if m.group(2) else 0)


@dataclass
class EspnEvent:
    fixture: Fixture
    slug: str
    odds: OddsBook
    raw_state: str


def _status(ev: dict) -> tuple[str, int | None]:
    st = ev.get("status", {})
    t = st.get("type", {})
    state, name = t.get("state"), (t.get("name") or "").upper()
    if state == "pre":
        return "NS", None
    if state == "post":
        return "FT", 90
    minute = parse_minute(st.get("displayClock"))
    if "HALFTIME" in name:
        return "HT", 45
    if "EXTRA" in name or (st.get("period") or 0) > 2:
        return "ET", minute
    return ("1H" if (st.get("period") or 1) == 1 else "2H"), minute


def parse_event(ev: dict, slug: str) -> EspnEvent:
    comp = ev["competitions"][0]
    teams = {c["homeAway"]: c for c in comp["competitors"]}
    h, a = teams["home"], teams["away"]
    status, minute = _status(ev)
    red_h = red_a = 0
    for d in comp.get("details") or []:
        if d.get("redCard") or "red card" in ((d.get("type") or {}).get("text") or "").lower():
            if str((d.get("team") or {}).get("id")) == str(h["team"]["id"]):
                red_h += 1
            else:
                red_a += 1
    name = LEAGUES.get(slug, (slug, None))[0]
    fx = Fixture(
        id=int(ev["id"]), kickoff=ev.get("date", ""), status=status, minute=minute,
        league_id=0, league=name, country="", season=None,
        home_id=int(h["team"]["id"]), home=h["team"]["displayName"],
        away_id=int(a["team"]["id"]), away=a["team"]["displayName"],
        home_goals=int(h.get("score") or 0), away_goals=int(a.get("score") or 0),
        red_home=red_h, red_away=red_a,
    )
    return EspnEvent(fx, slug, parse_odds((comp.get("odds") or [None])[0], fx.id, status != "NS"),
                     ev.get("status", {}).get("type", {}).get("state", ""))


def _pick(node: dict | None, live: bool) -> dict | None:
    """Choose the price snapshot: live/current in-play, else the latest pre-match ('close'), else 'open'."""
    if not isinstance(node, dict):
        return None
    order = ("live", "current") if live else ("close", "current", "open")
    for k in order:
        if isinstance(node.get(k), dict) and node[k].get("odds") not in (None, ""):
            return node[k]
    return None


def _line(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return float(s.strip().lstrip("ou"))
    except ValueError:
        return None


def parse_odds(o: dict | None, fixture_id: int, live: bool) -> OddsBook:
    ob = OddsBook(fixture_id=fixture_id)
    if not o:
        return ob
    ml = o.get("moneyline") or {}
    for side in ("home", "draw", "away"):
        snap = _pick(ml.get(side), live)
        if snap:
            ob.add(side, BOOK, american_to_decimal(snap.get("odds")))
    tot = o.get("total") or {}
    for side in ("over", "under"):
        snap = _pick(tot.get(side), live)
        if snap and (L := _line(snap.get("line"))) is not None:
            ob.add(f"{side}{L:g}", BOOK, american_to_decimal(snap.get("odds")))
    ps = o.get("pointSpread") or {}
    for side in ("home", "away"):
        snap = _pick(ps.get(side), live)
        if snap and (L := _line(snap.get("line"))) is not None:
            ob.add(f"ah_{side}{L:+g}" if L != 0 else f"ah_{side}+0", BOOK, american_to_decimal(snap.get("odds")))
    return ob


def parse_summary_stats(summary: dict, home_id: int) -> LiveStats:
    """Shots-based live xG proxy from the box score (ESPN has no xG)."""
    s = LiveStats()
    per = {}
    for t in (summary.get("boxscore") or {}).get("teams", []):
        st = {x["name"]: x.get("displayValue") for x in t.get("statistics", [])}
        per["home" if int(t["team"]["id"]) == home_id else "away"] = st
    if len(per) < 2:
        return s

    def f(d, k):
        try:
            return float(d.get(k) or 0)
        except ValueError:
            return 0.0

    def proxy(d):
        shots, sot = f(d, "totalShots"), f(d, "shotsOnTarget")
        pens = f(d, "penaltyKickShots")
        # ~0.30 xG per shot on target, ~0.05 per other shot, penalties at 0.76 replace a shot on target
        return 0.30 * max(sot - pens, 0) + 0.05 * max(shots - sot, 0) + 0.76 * pens

    h, a = per["home"], per["away"]
    s.xg_home, s.xg_away, s.xg_is_proxy = round(proxy(h), 2), round(proxy(a), 2), True
    s.red_home, s.red_away = int(f(h, "redCards")), int(f(a, "redCards"))
    s.shots_home, s.shots_away = int(f(h, "totalShots")), int(f(a, "totalShots"))
    return s


class Espn:
    def __init__(self, cache_dir: str = "data/cache/espn", transport: httpx.BaseTransport | None = None):
        self.cache_dir = cache_dir
        self.calls = 0
        self._c = httpx.Client(timeout=25, transport=transport, follow_redirects=True,
                               headers={"User-Agent": "Mozilla/5.0 (football-value-alerts)"})

    def _get(self, url: str, **params) -> dict:
        self.calls += 1
        r = self._c.get(url, params=params)
        r.raise_for_status()
        return r.json()

    def scoreboard(self, slug: str, date: str | None = None) -> list[EspnEvent]:
        params = {"dates": date} if date else {}
        body = self._get(f"{BASE}/{slug}/scoreboard", **params)
        out = []
        for ev in body.get("events", []):
            try:
                out.append(parse_event(ev, slug))
            except (KeyError, ValueError, TypeError) as e:
                log.warning("skipping ESPN event %s: %s", ev.get("id"), e)
        return out

    def summary(self, slug: str, event_id: int) -> dict:
        return self._get(f"{BASE}/{slug}/summary", event=event_id)

    def month_results(self, slug: str, yyyymm: str, max_age_hours: float | None) -> list[dict]:
        """Finished matches for one month; cached on disk (past months never expire)."""
        path = os.path.join(self.cache_dir, slug, f"{yyyymm}.json")
        if os.path.exists(path) and (max_age_hours is None or time.time() - os.path.getmtime(path) < max_age_hours * 3600):
            with open(path) as fh:
                return json.load(fh)
        body = self._get(f"{BASE}/{slug}/scoreboard", dates=yyyymm, limit=500)
        rows = results_from_scoreboard(body)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(rows, fh)
        return rows

    def history(self, slug: str, months: int) -> list[dict]:
        now = datetime.now(timezone.utc)
        y, m = now.year, now.month
        rows = []
        for i in range(months):
            mm = m - i
            yy = y + (mm - 1) // 12
            mm = (mm - 1) % 12 + 1
            recent = i <= 1
            try:
                rows += self.month_results(slug, f"{yy}{mm:02d}", 6 if recent else None)
            except httpx.HTTPError as e:
                log.warning("ESPN history %s %s%02d failed: %s", slug, yy, mm, e)
        return rows


def results_from_scoreboard(body: dict) -> list[dict]:
    rows = []
    for ev in body.get("events", []):
        if (ev.get("status", {}).get("type", {}) or {}).get("state") != "post":
            continue
        comp = ev["competitions"][0]
        t = {c["homeAway"]: c for c in comp["competitors"]}
        try:
            rows.append({"date": ev["date"][:10], "home_id": int(t["home"]["team"]["id"]),
                         "away_id": int(t["away"]["team"]["id"]), "home": t["home"]["team"]["displayName"],
                         "away": t["away"]["team"]["displayName"],
                         "hg": int(t["home"]["score"]), "ag": int(t["away"]["score"])})
        except (KeyError, ValueError, TypeError):
            continue
    return rows
