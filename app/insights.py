"""Insights: bets worth a look even when the price is not value.

Value alerts (scanner.py) answer "is this price too high?".
Insights answer "what is interesting about this match?" and always show the
EV, so you can see what a non-value bet costs you on average.

Kinds
  strong      the model rates an outcome highly (>= PICK_MIN_PROB), whatever the odds
  near_value  the best price is just short of fair (NEAR_VALUE_MIN <= EV < MIN_EDGE)
  mover       the fair probability moved sharply since the last scan (team news / sharp money)
  pressure    live: a side well ahead on xG but not winning
  late_goals  live: lots of chances, few goals, time running out
"""
from __future__ import annotations

from dataclasses import dataclass

from . import pricing
from .apifootball import Fixture, LiveStats, OddsBook
from .config import Settings
from .scanner import market_of, pretty_selection

# selections considered for strong picks: the headline line of each market
# headline selections only: lines like Under 3.5 sit at 60-70% in most games and are not news
_PICK_KEYS = ("home", "draw", "away", "over2.5", "under2.5", "btts_yes", "btts_no")


@dataclass
class Insight:
    fixture_id: int
    match: str
    league: str
    kind: str
    selection: str
    label: str
    prob: float
    odds: float | None
    bookmaker: str | None
    ev: float | None
    reason: str
    mode: str = "prematch"
    minute: int | None = None
    score: str | None = None
    kickoff: str = ""


def _best(ob: OddsBook, key: str, s: Settings) -> tuple[str, float] | None:
    books = {b: o for b, o in ob.prices.get(key, {}).items()
             if (not s.my_bookmakers or b.lower() in s.my_bookmakers) and b.lower() not in s.sharp_bookmakers}
    return max(books.items(), key=lambda kv: kv[1]) if books else None


def _odds_for_ev(priced: pricing.Priced, key: str, target_ev: float) -> float:
    """Smallest decimal price at which `key` reaches `target_ev` (EV rises with the price)."""
    lo, hi = 1.001, 1000.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if priced.ev(key, mid)[0] >= target_ev:
            hi = mid
        else:
            lo = mid
    return hi


def _is_main_ah(ob: OddsBook, key: str) -> bool:
    """Main Asian line = the one whose two sides are priced closest to evens."""
    homes = [k for k in ob.prices if k.startswith("ah_home")]
    def gap(hk):
        ak = "ah_away" + ("+" if hk[7] == "-" else "-") + hk[8:] if hk[7] in "+-" else None
        if ak not in ob.prices or hk[7:] in ("+0", "-0"):
            ak = "ah_away+0" if hk == "ah_home+0" else ak
        if not ak or ak not in ob.prices:
            return 9.0
        return abs(max(ob.prices[hk].values()) - max(ob.prices[ak].values()))
    if not homes:
        return False
    main = min(homes, key=gap)
    line = main[7:]
    mirror = "ah_away" + ("+" if line.startswith("-") else "-") + line[1:] if line not in ("+0", "-0") else "ah_away+0"
    return key in (main, mirror)


def _mk(fx: Fixture, kind, key, prob, best, ev, reason, mode="prematch") -> Insight:
    return Insight(
        fixture_id=fx.id, match=fx.label, league=f"{fx.country} - {fx.league}" if fx.country else fx.league, kind=kind, selection=key,
        label=pretty_selection(key, fx.home, fx.away), prob=round(prob, 4),
        odds=best[1] if best else None, bookmaker=best[0] if best else None,
        ev=round(ev, 4) if ev is not None else None, reason=reason, mode=mode,
        minute=fx.minute if mode == "live" else None,
        score=f"{fx.home_goals}-{fx.away_goals}" if mode == "live" else None, kickoff=fx.kickoff)


def prematch_insights(fx: Fixture, ob: OddsBook, xg: tuple[float, float], fair_now: dict[str, float],
                      fair_prev: dict[str, float], s: Settings) -> list[Insight]:
    priced = pricing.price(pricing.MatchState(*xg))
    out: list[Insight] = []

    # strong picks: best one per market
    by_market: dict[str, tuple[str, float]] = {}
    for key in _PICK_KEYS:
        if not ob.prices.get(key):
            continue  # no price for this market: the model's number is unanchored (e.g. totals from 1X2 alone)
        p = priced.prob(key)
        if p is None or p < s.pick_min_prob:
            continue
        m = market_of(key) + ("" if market_of(key) != "totals" else key[-3:])
        if m not in by_market or p > by_market[m][1]:
            by_market[m] = (key, p)
    for key, p in sorted(by_market.values(), key=lambda kp: -kp[1])[: s.max_picks_per_match]:
        best = _best(ob, key, s)
        ev = priced.ev(key, best[1])[0] if best else None
        why = f"fair odds {1/p:.2f}"
        if best and ev is not None:
            why += f"; best price {best[1]:.2f} costs {abs(ev)*100:.1f}% per bet" if ev < 0 else f"; price {best[1]:.2f} is above fair"
        out.append(_mk(fx, "strong", key, p, best, ev, why))

    # near value: the single closest headline price per match
    near = None
    for key in _PICK_KEYS + tuple(k for k in ob.prices if k.startswith("ah_") and _is_main_ah(ob, k)):
        best = _best(ob, key, s)
        if not best or not (s.min_odds <= best[1] <= s.max_odds):
            continue
        try:
            ev, p = priced.ev(key, best[1])
        except KeyError:
            continue
        if s.near_value_min <= ev < s.min_edge_prematch and (near is None or ev > near[0]):
            near = (ev, key, p, best)
    if near:
        ev, key, p, best = near
        target = _odds_for_ev(priced, key, s.min_edge_prematch)
        out.append(_mk(fx, "near_value", key, p, best, ev, f"becomes value at {target:.2f}+"))

    # market movers
    for key in ("home", "draw", "away", "over2.5", "under2.5", "btts_yes", "btts_no"):
        if key in fair_now and key in fair_prev:
            d = fair_now[key] - fair_prev[key]
            if d >= s.move_threshold:  # shortening = money coming in
                best = _best(ob, key, s)
                ev = priced.ev(key, best[1])[0] if best else None
                out.append(_mk(fx, "mover", key, fair_now[key], best, ev,
                                f"fair chance {fair_prev[key]*100:.0f}% → {fair_now[key]*100:.0f}% since last scan"))
    return out


def model_insights(fx: Fixture, ob: OddsBook, model_xg: tuple[float, float], fair: dict[str, float],
                   s: Settings) -> list[Insight]:
    """Our own team model disagrees with the market's fair price (unproven: see README backtests)."""
    out = []
    mp = pricing.price(pricing.MatchState(*model_xg))
    best_gap = None
    for key in ("home", "draw", "away", "over2.5", "under2.5", "btts_yes", "btts_no"):
        if key not in fair:
            continue
        p = mp.prob(key)
        if p is not None and p - fair[key] >= s.model_edge_gap and (best_gap is None or p - fair[key] > best_gap[0]):
            best_gap = (p - fair[key], key, p)
    if best_gap:
        gap, key, p = best_gap
        best = _best(ob, key, s) or (max(ob.prices.get(key, {}).items(), key=lambda kv: kv[1]) if ob.prices.get(key) else None)
        ev = mp.ev(key, best[1])[0] if best else None
        out.append(_mk(fx, "model", key, p, best, ev,
                        f"model {p*100:.0f}% vs market {fair[key]*100:.0f}% (model xG {model_xg[0]:.2f}-{model_xg[1]:.2f}); unproven"))
    return out


def live_insights(fx: Fixture, stats: LiveStats | None, ob: OddsBook, priced: pricing.Priced,
                  s: Settings) -> list[Insight]:
    out: list[Insight] = []
    if not stats or stats.xg_home is None or not fx.minute:
        return out
    m, hg, ag = fx.minute, fx.home_goals, fx.away_goals
    dx = stats.xg_home - stats.xg_away

    def add(kind, key, reason):
        p = priced.prob(key)
        if p is None:
            return
        best = _best(ob, key, s)
        ev = priced.ev(key, best[1])[0] if best else None
        out.append(_mk(fx, kind, key, p, best, ev, reason, mode="live"))

    if 25 <= m <= 80 and abs(dx) >= s.pressure_xg_gap:
        side = "home" if dx > 0 else "away"
        ahead = hg > ag if side == "home" else ag > hg
        if not ahead:
            who = fx.home if side == "home" else fx.away
            add("pressure", side, f"{who} lead live xG {stats.xg_home:.2f}-{stats.xg_away:.2f} but aren't winning")
    total_xg, goals = stats.xg_home + stats.xg_away, hg + ag
    if 55 <= m <= 80 and total_xg - goals >= s.late_goals_xg_gap:
        line = goals + 0.5
        add("late_goals", f"over{line:g}", f"live xG {total_xg:.2f} vs {goals} goals: chances not yet converted")
    return out


_KIND_TITLE = {"strong": "💪 Strong picks", "near_value": "👀 Near value (watch the price)",
               "mover": "📈 Market movers", "model": "🧠 Model disagrees with market (unproven)", "pressure": "🔥 Live pressure", "late_goals": "⏳ Late goals"}


def format_digest(items: list[Insight], max_lines: int = 15) -> str:
    """One grouped Telegram message for all new insights of a scan."""
    import html
    lines = ["<b>🔎 Worth a look</b> <i>(not value alerts: EV shown is your expected return)</i>"]
    for kind, title in _KIND_TITLE.items():
        group = [i for i in items if i.kind == kind]
        if not group:
            continue
        lines += ["", f"<b>{title}</b>"]
        for i in group[:max_lines]:
            price = f" @ {i.odds:.2f} ({html.escape(i.bookmaker)})" if i.odds else ""
            ev = f", EV {i.ev*100:+.1f}%" if i.ev is not None else ""
            state = f" [{i.minute}' {i.score}]" if i.mode == "live" else ""
            lines.append(f"• {html.escape(i.match)}{state}: <b>{html.escape(i.label)}</b>{price}"
                         f" · {i.prob*100:.0f}%{ev}\n   <i>{html.escape(i.reason)}</i>")
    return "\n".join(lines)
