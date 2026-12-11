"""Team-strength model: time-decayed Poisson attack/defence ratings (Dixon-Coles style).

  log(home goals rate) = mu + home_adv + attack[home] + defence[away]
  log(away goals rate) = mu +            attack[away] + defence[home]

Fitted by weighted maximum likelihood:
  - recent matches weigh more (exponential decay, HALF_LIFE_DAYS)
  - the target is goals, blended with match xG when available (xG is less noisy)
  - a small ridge penalty pulls teams with few matches toward average

The Dixon-Coles low-score correction (rho) is applied at pricing time
(pricing.score_matrix), not fitted here: it barely moves 1X2/totals prices
and fitting it needs integer goals.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime

import numpy as np
from scipy.optimize import minimize


def _to_date(d) -> date:
    if isinstance(d, date):
        return d if not isinstance(d, datetime) else d.date()
    return datetime.fromisoformat(str(d)[:10]).date()


@dataclass
class LeagueModel:
    half_life_days: float = 180.0
    xg_weight: float = 0.5          # share of xG in the target when xG is known
    ridge: float = 0.05
    min_matches: int = 5
    teams: dict = field(default_factory=dict)    # key -> index
    attack: np.ndarray | None = None
    defence: np.ndarray | None = None
    mu: float = 0.0
    home_adv: float = 0.0
    n_matches: dict = field(default_factory=dict)
    fitted_on: date | None = None

    # -------------------------------------------------------------- fitting
    def fit(self, rows: list[dict], ref_date=None) -> "LeagueModel":
        """rows: dicts with home, away (team keys), date, hg, ag and optional hxg, axg.
        Only matches strictly before ref_date are used."""
        ref = _to_date(ref_date) if ref_date else max(_to_date(r["date"]) for r in rows)
        use = [r for r in rows if _to_date(r["date"]) < ref or ref_date is None]
        if len(use) < 20:
            raise ValueError(f"not enough matches to fit ({len(use)})")
        keys = sorted({r["home"] for r in use} | {r["away"] for r in use}, key=str)
        self.teams = {k: i for i, k in enumerate(keys)}
        n = len(keys)
        hi = np.array([self.teams[r["home"]] for r in use])
        ai = np.array([self.teams[r["away"]] for r in use])

        def target(g, xg):
            if xg is None or (isinstance(xg, float) and math.isnan(xg)):
                return float(g)
            return (1 - self.xg_weight) * float(g) + self.xg_weight * float(xg)

        yh = np.array([target(r["hg"], r.get("hxg")) for r in use])
        ya = np.array([target(r["ag"], r.get("axg")) for r in use])
        age = np.array([(ref - _to_date(r["date"])).days for r in use], dtype=float)
        w = np.exp(-math.log(2) * np.maximum(age, 0) / self.half_life_days)

        self.n_matches = {}
        for r in use:
            self.n_matches[r["home"]] = self.n_matches.get(r["home"], 0) + 1
            self.n_matches[r["away"]] = self.n_matches.get(r["away"], 0) + 1

        def unpack(p):
            return p[:n], p[n:2 * n], p[2 * n], p[2 * n + 1]

        def nll(p):
            att, dfn, mu, ha = unpack(p)
            lh = np.exp(mu + ha + att[hi] + dfn[ai])
            la = np.exp(mu + att[ai] + dfn[hi])
            f = np.sum(w * (lh - yh * np.log(lh))) + np.sum(w * (la - ya * np.log(la)))
            f += self.ridge * (np.sum(att ** 2) + np.sum(dfn ** 2)) * w.sum() / n
            # gradient
            gh = w * (lh - yh)
            ga = w * (la - ya)
            g_att = np.bincount(hi, gh, n) + np.bincount(ai, ga, n)
            g_def = np.bincount(ai, gh, n) + np.bincount(hi, ga, n)
            r = 2 * self.ridge * w.sum() / n
            g = np.concatenate([g_att + r * att, g_def + r * dfn, [gh.sum() + ga.sum()], [gh.sum()]])
            return f, g

        p0 = np.zeros(2 * n + 2)
        p0[2 * n] = math.log(max((yh.mean() + ya.mean()) / 2, 0.3))
        p0[2 * n + 1] = 0.2
        res = minimize(nll, p0, jac=True, method="L-BFGS-B")
        att, dfn, mu, ha = unpack(res.x)
        # identifiability: centre attack and defence on zero, fold the mean into mu
        mu += att.mean() + dfn.mean()
        self.attack, self.defence = att - att.mean(), dfn - dfn.mean()
        self.mu, self.home_adv = float(mu), float(ha)
        self.fitted_on = ref
        return self

    # -------------------------------------------------------------- prediction
    def knows(self, team) -> bool:
        return team in self.teams and self.n_matches.get(team, 0) >= self.min_matches

    def predict(self, home, away, neutral: bool = False) -> tuple[float, float] | None:
        """Expected goals (home, away), or None if either team has too little data."""
        if self.attack is None or not (self.knows(home) and self.knows(away)):
            return None
        h, a = self.teams[home], self.teams[away]
        ha = 0.0 if neutral else self.home_adv
        lh = math.exp(self.mu + ha + self.attack[h] + self.defence[a])
        la = math.exp(self.mu + self.attack[a] + self.defence[h])
        return round(lh, 3), round(la, 3)

    def table(self) -> list[tuple]:
        """(team, attack, defence) sorted by overall strength: for eyeballing the fit."""
        inv = {i: k for k, i in self.teams.items()}
        rows = [(inv[i], round(float(self.attack[i]), 3), round(float(self.defence[i]), 3)) for i in range(len(inv))]
        return sorted(rows, key=lambda r: r[2] - r[1])
