"""Value detection: turns fixtures + odds (+ live stats) into alert candidates.

Pure functions, no network calls, so it is easy to test.

Pre-match logic
  1. For each market, remove the margin from each bookmaker's complete
     set of prices. Fair probabilities come from the sharp book (Pinnacle by
     default) if it is there, otherwise from the median across books.
  2. Fit home/away expected goals to those fair probabilities (1X2 + every
     Over/Under line), optionally blended with a team-stats estimate.
  3. Price every market from the fitted score model and compare it with the
     best price available. EV between MIN_EDGE and MAX_EDGE -> VALUE alert;
     above MAX_EDGE -> CHECK (usually stale or wrong data).

In-play logic
  Pre-match xG (cached from the pre-match scan) + minute, score, red cards
  and live xG -> remaining-goals model -> compare with live odds.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from . import pricing
from .apifootball import Fixture, LiveStats, OddsBook
from .config import Settings


@dataclass
class Candidate:
    fixture_id: int
    match: str
    league: str
    mode: str              # prematch | live
    market: str            # 1x2 | totals | btts | ah
    selection: str         # normalised key, e.g. over2.5
    bookmaker: str
    odds: float
    model_prob: float
    fair_odds: float
    ev: float
    stake_pct: float
    flag: str              # VALUE | CHECK
    n_books: int
    kickoff: str = ""
    minute: int | None = None
    score: str | None = None
    home_xg: float | None = None
    away_xg: float | None = None
    notes: list[str] = field(default_factory=list)


def market_of(key: str) -> str:
    if key in ("home", "draw", "away"):
        return "1x2"
    if key.startswith(("over", "under")):
        return "totals"
    if key.startswith("btts"):
        return "btts"
    if key.startswith("ah_"):
        return "ah"
    return "other"


def pretty_selection(key: str, home: str, away: str) -> str:
    if key == "home":
        return f"{home} to win"
    if key == "away":
        return f"{away} to win"
    if key == "draw":
        return "Draw"
    if key.startswith("over"):
        return f"Over {key[4:]} goals"
    if key.startswith("under"):
        return f"Under {key[5:]} goals"
    if key == "btts_yes":
        return "Both teams to score: Yes"
    if key == "btts_no":
        return "Both teams to score: No"
    if key.startswith("ah_home"):
        return f"{home} {key[7:]} (Asian)"
    if key.startswith("ah_away"):
        return f"{away} {key[7:]} (Asian)"
    return key


# ------------------------------------------------------------------ fair prices
def _groups(prices: dict) -> list[list[str]]:
    groups = [["home", "draw", "away"], ["btts_yes", "btts_no"]]
    lines = sorted({k[4:] for k in prices if k.startswith("over")})
    groups += [[f"over{L}", f"under{L}"] for L in lines]
    return groups


def fair_probabilities(ob: OddsBook, sharp: list[str]) -> tuple[dict[str, float], dict[str, str]]:
    """No-vig probabilities per selection, plus which source each came from."""
    fair, source = {}, {}
    for grp in _groups(ob.prices):
        if not all(k in ob.prices for k in grp):
            continue
        books = set.intersection(*(set(ob.prices[k]) for k in grp))
        per_book = {b: pricing.devig([ob.prices[k][b] for k in grp]) for b in books}
        if not per_book:
            continue
        sharp_b = next((b for b in per_book if b.lower() in sharp), None)
        if sharp_b:
            probs, src = per_book[sharp_b], sharp_b
        else:
            probs = [statistics.median(p[i] for p in per_book.values()) for i in range(len(grp))]
            s = sum(probs)
            probs, src = [p / s for p in probs], f"median of {len(per_book)} books"
        for k, p in zip(grp, probs):
            fair[k], source[k] = p, src
    return fair, source


def team_stats_xg(home_stats: dict, away_stats: dict, league_avg: float = 1.35) -> tuple[float, float] | None:
    """Attack x defence estimate from /teams/statistics goal averages (venue splits)."""
    try:
        hf = float(home_stats["goals"]["for"]["average"]["home"])
        ha = float(home_stats["goals"]["against"]["average"]["home"])
        af = float(away_stats["goals"]["for"]["average"]["away"])
        aa = float(away_stats["goals"]["against"]["average"]["away"])
    except (KeyError, TypeError, ValueError):
        return None
    # venue splits already include home advantage; shrink toward the league mean
    shrink = 0.7
    hx = league_avg * ((hf / league_avg) * (aa / league_avg)) ** shrink
    ax = league_avg * ((af / league_avg) * (ha / league_avg)) ** shrink
    return round(hx, 3), round(ax, 3)


# ------------------------------------------------------------------ candidates
def effective_odds(book: str, odds: float, s: Settings) -> float:
    """Exchange prices pay winnings minus commission."""
    if "exchange" in book.lower():
        return 1 + (odds - 1) * (1 - s.exchange_commission)
    return odds


def _allowed_book(book: str, s: Settings) -> bool:
    return not s.my_bookmakers or book.lower() in s.my_bookmakers


def _evaluate(priced: pricing.Priced, ob: OddsBook, fx: Fixture, s: Settings, mode: str,
              markets: set[str] | None, ah_rest: bool, home_xg: float, away_xg: float,
              notes: list[str], fair_src: dict | None = None) -> list[Candidate]:
    lo, hi = (s.min_edge_prematch, s.max_edge_prematch) if mode == "prematch" else (s.min_edge_live, s.max_edge_live)
    out = []
    for key, books in ob.prices.items():
        mkt = market_of(key)
        if mkt == "other" or (markets and mkt not in markets):
            continue
        # pre-match: sharp books set the fair price, so only the others are "bettable" value.
        # in-play the model sets the fair price, so every book counts (exchanges after commission).
        usable = {b: effective_odds(b, o, s) for b, o in books.items()
                  if _allowed_book(b, s) and (mode == "live" or b.lower() not in s.sharp_bookmakers)}
        if mode == "prematch" and len(books) < s.min_bookmakers:
            continue
        if not usable:
            continue
        book, odds = max(usable.items(), key=lambda kv: kv[1])
        if not (s.min_odds <= odds <= s.max_odds):
            continue
        # don't price totals lines that are already settled in-play
        if key.startswith(("over", "under")) and fx.is_live:
            L = float(key[4:] if key.startswith("over") else key[5:])
            if L < fx.home_goals + fx.away_goals:
                continue
        try:
            ev, p = priced.ev(key, odds, ah_rest_of_match=ah_rest)
        except KeyError:
            continue
        if ev < lo:
            continue
        flag = "VALUE" if ev <= hi else "CHECK"
        stake = pricing.kelly_stake(p, odds, s.kelly_fraction, s.kelly_cap) if flag == "VALUE" else 0.0
        n = list(notes)
        if fair_src and key in fair_src:
            n.append(f"fair price from {fair_src[key]}")
        if "exchange" in book.lower():
            n.append(f"exchange price {books[book]:.2f} counted as {odds:.2f} after {s.exchange_commission:.0%} commission")
        out.append(Candidate(
            fixture_id=fx.id, match=fx.label, league=f"{fx.country} - {fx.league}" if fx.country else fx.league, mode=mode, market=mkt,
            selection=key, bookmaker=book, odds=round(books[book], 3), model_prob=round(p, 4),
            fair_odds=round(1 / p, 3) if p > 0 else 0.0, ev=round(ev, 4), stake_pct=round(stake * 100, 2),
            flag=flag, n_books=len(books), kickoff=fx.kickoff,
            minute=fx.minute if mode == "live" else None,
            score=f"{fx.home_goals}-{fx.away_goals}" if mode == "live" else None,
            home_xg=home_xg, away_xg=away_xg, notes=n,
        ))
    out.sort(key=lambda c: c.ev, reverse=True)
    return out


def prematch_candidates(fx: Fixture, ob: OddsBook, s: Settings,
                        team_xg: tuple[float, float] | None = None,
                        weight: float | None = None) -> tuple[tuple[float, float] | None, list[Candidate]]:
    fair, src = fair_probabilities(ob, s.sharp_bookmakers)
    # fit only on 1X2 and half-goal totals (quarter/whole lines carry push effects)
    targets = {k: v for k, v in fair.items()
               if k in ("home", "draw", "away") or (k.startswith("over") and float(k[4:]) % 1 == 0.5)}
    if not all(k in targets for k in ("home", "draw", "away")):
        return None, []
    hx, ax, _err = pricing.fit_xg(targets)
    notes = [f"market-implied xG {hx:.2f}-{ax:.2f}"]
    w = s.team_stats_weight if weight is None else weight
    if team_xg and w > 0:
        hx, ax = round(w * team_xg[0] + (1 - w) * hx, 3), round(w * team_xg[1] + (1 - w) * ax, 3)
        notes.append(f"blended {w:.0%} with model xG {team_xg[0]:.2f}-{team_xg[1]:.2f}")
    priced = pricing.price(pricing.MatchState(hx, ax))
    return (hx, ax), _evaluate(priced, ob, fx, s, "prematch", None, False, hx, ax, notes, src)


def live_price(fx: Fixture, stats: LiveStats | None, prematch_xg: tuple[float, float]) -> tuple[pricing.Priced, list[str]]:
    """Remaining-goals model for a live match."""
    notes = []
    red_h = max(fx.red_home, stats.red_home or 0) if stats else fx.red_home
    red_a = max(fx.red_away, stats.red_away or 0) if stats else fx.red_away
    st = pricing.MatchState(
        home_xg=prematch_xg[0], away_xg=prematch_xg[1], minute=float(fx.minute or 1),
        home_goals=fx.home_goals, away_goals=fx.away_goals, red_home=red_h, red_away=red_a,
        live_xg_home=stats.xg_home if stats else None, live_xg_away=stats.xg_away if stats else None,
    )
    if stats and stats.xg_home is not None:
        notes.append(f"live xG {stats.xg_home:.2f}-{stats.xg_away:.2f}" + (" (shots proxy)" if stats.xg_is_proxy else ""))
    if red_h or red_a:
        notes.append(f"red cards H{red_h}/A{red_a}")
    if fx.status == "HT":
        st.minute = 45.0
    priced = pricing.price(st)
    notes.append(f"expected goals still to come {priced.rem_home:.2f}-{priced.rem_away:.2f}")
    return priced, notes


def live_candidates(fx: Fixture, stats: LiveStats | None, ob: OddsBook, prematch_xg: tuple[float, float],
                    s: Settings, xg_is_estimate: bool = False) -> list[Candidate]:
    priced, notes = live_price(fx, stats, prematch_xg)
    if xg_is_estimate:
        notes.insert(0, "no pre-match odds cached: used default xG (lower confidence)")
    markets = set(s.live_markets)
    return _evaluate(priced, ob, fx, s, "live", markets, s.live_ah_rest_of_match,
                     prematch_xg[0], prematch_xg[1], notes)
