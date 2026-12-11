"""
Pricing engine: Poisson / Dixon-Coles score model, in-play adjustments,
margin removal, expected value and capped fractional Kelly.

Same maths as the football-betting-analyst skill's football_model.py,
reorganised as a library with a fast two-stage market fit.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

MAX_GOALS = 12
MATCH_MINUTES = 95.0

# Tunable assumptions (see README "Model assumptions").
RED_CARD_OWN = 0.67
RED_CARD_OPP = 1.25
TRAILING_BOOST = 1.10
LEADING_DAMP = 0.92
PRIOR_WEIGHT_MATCHES = 2.0
DEFAULT_RHO = -0.05

_LGAMMA = np.array([math.lgamma(i + 1) for i in range(MAX_GOALS + 1)])
_K = np.arange(MAX_GOALS + 1)


# ------------------------------------------------------------------ score model
def poisson_pmf(lam: float) -> np.ndarray:
    lam = max(lam, 1e-9)
    p = np.exp(-lam + _K * math.log(lam) - _LGAMMA)
    return p / p.sum()


def score_matrix(lh: float, la: float, rho: float = 0.0) -> np.ndarray:
    m = np.outer(poisson_pmf(lh), poisson_pmf(la))
    if rho:
        m[0, 0] *= 1 - lh * la * rho
        m[0, 1] *= 1 + lh * rho
        m[1, 0] *= 1 + la * rho
        m[1, 1] *= 1 - rho
        m = np.clip(m, 0, None)
        m /= m.sum()
    return m


def shift(m: np.ndarray, h: int, a: int) -> np.ndarray:
    n = m.shape[0]
    out = np.zeros((n + h, n + a))
    out[h:, a:] = m
    return out


def p_1x2(f: np.ndarray) -> dict:
    i, j = np.indices(f.shape)
    return {"home": float(f[i > j].sum()), "draw": float(f[i == j].sum()), "away": float(f[i < j].sum())}


def p_over_under(f: np.ndarray, line: float) -> tuple[float, float, float]:
    """(over, under, push) on total goals."""
    i, j = np.indices(f.shape)
    t = i + j
    over = float(f[t > line + 1e-9].sum())
    under = float(f[t < line - 1e-9].sum())
    push = float(f[np.abs(t - line) < 1e-9].sum())
    return over, under, push


def totals_ev(f: np.ndarray, side: str, line: float, odds: float) -> float:
    """EV per unit on over/under `line`; quarter lines (2.25, 2.75) settle half on each neighbour."""
    parts = _ah_split(line)
    ev = 0.0
    for L in parts:
        o, u, push = p_over_under(f, L)
        win = o if side == "over" else u
        ev += (win * (odds - 1) - (1 - win - push)) / len(parts)
    return ev


def p_btts(f: np.ndarray) -> float:
    return float(f[1:, 1:].sum())


def goal_diff(m: np.ndarray) -> dict[int, float]:
    i, j = np.indices(m.shape)
    d = i - j
    return {int(k): float(m[d == k].sum()) for k in np.unique(d)}


def _ah_split(line: float) -> list[float]:
    if round((line * 4) % 2) == 1:  # quarter line
        return [line - 0.25, line + 0.25]
    return [line]


def ah_ev(diff: dict[int, float], line: float, odds: float) -> float:
    """Expected profit per unit on the side whose goal difference is `diff`, at handicap `line`."""
    parts = _ah_split(line)
    ev = 0.0
    for L in parts:
        win = sum(p for d, p in diff.items() if d + L > 1e-9)
        lose = sum(p for d, p in diff.items() if d + L < -1e-9)
        ev += (win * (odds - 1) - lose) / len(parts)
    return ev


def ah_fair_odds(diff: dict[int, float], line: float) -> float:
    lo, hi = 1.001, 1000.0
    for _ in range(70):
        mid = (lo + hi) / 2
        if ah_ev(diff, line, mid) > 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


# ------------------------------------------------------------------ odds maths
def devig(odds: list[float]) -> list[float]:
    imp = [1 / o for o in odds]
    s = sum(imp)
    return [x / s for x in imp]


def overround(odds: list[float]) -> float:
    return sum(1 / o for o in odds) - 1


def kelly_stake(p: float, odds: float, fraction: float, cap: float) -> float:
    if odds <= 1:
        return 0.0
    full = (p * odds - 1) / (odds - 1)
    return max(0.0, min(full * fraction, cap))


# ------------------------------------------------------------------ market fit
def fit_xg(fair: dict[str, float], rho: float = DEFAULT_RHO) -> tuple[float, float, float]:
    """Find home/away expected goals that reproduce fair (no-vig) probabilities.

    `fair` may contain home/draw/away and any 'overL' keys (probability of over L).
    Coarse grid, then a fine grid around the best point.
    """
    keys_1x2 = [k for k in ("home", "draw", "away") if k in fair]
    tot = [(float(k[4:]), v) for k, v in fair.items() if k.startswith("over")]

    def err(lh, la):
        m = score_matrix(lh, la, rho)
        e = 0.0
        if keys_1x2:
            r = p_1x2(m)
            e += sum((r[k] - fair[k]) ** 2 for k in keys_1x2)
        for L, p in tot:
            e += (p_over_under(m, L)[0] - p) ** 2
        return e

    best = (1e9, 1.4, 1.1)
    for lh in np.arange(0.2, 4.01, 0.1):
        for la in np.arange(0.2, 4.01, 0.1):
            e = err(lh, la)
            if e < best[0]:
                best = (e, lh, la)
    _, bh, ba = best
    for lh in np.arange(max(0.05, bh - 0.1), bh + 0.101, 0.01):
        for la in np.arange(max(0.05, ba - 0.1), ba + 0.101, 0.01):
            e = err(lh, la)
            if e < best[0]:
                best = (e, lh, la)
    return round(float(best[1]), 3), round(float(best[2]), 3), float(best[0])


# ------------------------------------------------------------------ match state
@dataclass
class MatchState:
    home_xg: float                 # pre-match expected goals, full match
    away_xg: float
    minute: float | None = None    # None / 0 = pre-match
    home_goals: int = 0
    away_goals: int = 0
    red_home: int = 0
    red_away: int = 0
    live_xg_home: float | None = None
    live_xg_away: float | None = None
    rho: float = DEFAULT_RHO
    notes: list[str] = field(default_factory=list)

    @property
    def in_play(self) -> bool:
        return bool(self.minute) and self.minute > 0


@dataclass
class Priced:
    final: np.ndarray            # final-score distribution
    remaining: np.ndarray        # rest-of-match distribution (== final pre-match)
    rem_home: float
    rem_away: float
    notes: list[str]

    def prob(self, key: str) -> float | None:
        """Model probability for a normalised selection key (not AH)."""
        if key in ("home", "draw", "away"):
            return p_1x2(self.final)[key]
        if key.startswith("over") or key.startswith("under"):
            side = "over" if key.startswith("over") else "under"
            L = float(key[len(side):])
            o, u, _ = p_over_under(self.final, L)
            return o if side == "over" else u
        if key == "btts_yes":
            return p_btts(self.final)
        if key == "btts_no":
            return 1 - p_btts(self.final)
        return None

    def ev(self, key: str, odds: float, ah_rest_of_match: bool = True) -> tuple[float, float]:
        """(expected value per unit, effective win probability) for a selection at given odds."""
        if key.startswith("ah_"):
            side, line = key[3:7], float(key[7:])
            base = self.remaining if ah_rest_of_match else self.final
            d = goal_diff(base)
            if side == "away":
                d = {-k: p for k, p in d.items()}
            ev = ah_ev(d, line, odds)
            return ev, 1 / ah_fair_odds(d, line)
        if key.startswith(("over", "under")):
            side = "over" if key.startswith("over") else "under"
            line = float(key[len(side):])
            ev = totals_ev(self.final, side, line, odds)
            lo, hi = 1.001, 1000.0  # break-even odds -> effective win probability
            for _ in range(60):
                mid = (lo + hi) / 2
                if totals_ev(self.final, side, line, mid) > 0:
                    hi = mid
                else:
                    lo = mid
            return ev, 1 / ((lo + hi) / 2)
        p = self.prob(key)
        if p is None:
            raise KeyError(key)
        return p * odds - 1, p


def price(state: MatchState) -> Priced:
    notes = list(state.notes)
    if not state.in_play:
        m = score_matrix(state.home_xg, state.away_xg, state.rho)
        return Priced(m, m, state.home_xg, state.away_xg, notes)

    minute = state.minute
    rem = max(MATCH_MINUTES - minute, 0.5) / MATCH_MINUTES
    lh, la = state.home_xg, state.away_xg
    if state.live_xg_home is not None and state.live_xg_away is not None:
        t = minute / 90.0
        k = PRIOR_WEIGHT_MATCHES
        lh = (lh * k + state.live_xg_home) / (k + t)
        la = (la * k + state.live_xg_away) / (k + t)
    for _ in range(state.red_home):
        lh *= RED_CARD_OWN
        la *= RED_CARD_OPP
    for _ in range(state.red_away):
        la *= RED_CARD_OWN
        lh *= RED_CARD_OPP
    if minute >= 60 and state.home_goals != state.away_goals:
        if state.home_goals > state.away_goals:
            lh *= LEADING_DAMP
            la *= TRAILING_BOOST
        else:
            la *= LEADING_DAMP
            lh *= TRAILING_BOOST
    rh, ra = lh * rem, la * rem
    rem_m = score_matrix(rh, ra, 0.0)
    final = shift(rem_m, state.home_goals, state.away_goals)
    return Priced(final, rem_m, rh, ra, notes)
