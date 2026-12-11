"""Walk-forward backtest on football-data.co.uk history.

For each week of the test season(s):
  1. fit the team model on every earlier match (time-decayed)
  2. blend model xG with market-implied xG (opening Pinnacle) using weight w
  3. "bet" 1X2 and O/U 2.5 where EV against the opening best price (Max*) clears min_edge
  4. grade with the real result, and with closing-line value against Pinnacle's no-vig close

The honest scorecard is CLV and log loss vs the closing line; ROI over a few hundred bets is mostly noise.

  python -m app.model.backtest --div E0 --seasons 2425 2526 --weights 0 0.25 0.5 1
"""
from __future__ import annotations

import argparse
import math
from collections import defaultdict
from datetime import date, timedelta

from .. import pricing
from ..free.footballdata import FootballData, previous_seasons
from .dixon_coles import LeagueModel, _to_date

SELS = (("home", "H", "H"), ("draw", "D", "D"), ("away", "A", "A"), ("over2.5", ">2.5", None), ("under2.5", "<2.5", None))


def _f(r, k):
    try:
        v = float(r.get(k) or "nan")
        return v if v > 1 else None
    except ValueError:
        return None


def _fair(r, cols):
    odds = [_f(r, c) for c in cols]
    if any(o is None for o in odds):
        return None
    return pricing.devig(odds)


def run(div: str, test_seasons: list[str], train_seasons: int = 3, weights=(0.0, 0.25, 0.5, 1.0),
        min_edge: float = 0.03, max_edge: float = 0.08, min_odds: float = 1.3, max_odds: float = 8.0,
        fd: FootballData | None = None, verbose: bool = True) -> dict:
    fd = fd or FootballData()
    first = min(test_seasons)
    y = 2000 + int(first[:2])
    train = [f"{(y - i) % 100:02d}{(y - i + 1) % 100:02d}" for i in range(train_seasons, 0, -1)]
    rows = fd.results(div, train + list(test_seasons))
    rows.sort(key=lambda r: r["date"])
    test = [r for r in rows if r["season"] in test_seasons]
    if not test:
        raise SystemExit(f"no test rows for {div} {test_seasons}")

    stats = {w: defaultdict(float) for w in weights}
    bets = {w: [] for w in weights}
    model = LeagueModel()
    # group test matches by week
    weeks = defaultdict(list)
    for r in test:
        d = _to_date(r["date"])
        weeks[d - timedelta(days=d.weekday())].append(r)
    for wk in sorted(weeks):
        try:
            model.fit(rows, ref_date=wk)
        except ValueError:
            continue
        for r in weeks[wk]:
            raw = r["raw"]
            open_1x2 = _fair(raw, ["PSH", "PSD", "PSA"]) or _fair(raw, ["AvgH", "AvgD", "AvgA"])
            close_1x2 = _fair(raw, ["PSCH", "PSCD", "PSCA"]) or _fair(raw, ["AvgCH", "AvgCD", "AvgCA"])
            open_ou = _fair(raw, ["P>2.5", "P<2.5"]) or _fair(raw, ["Avg>2.5", "Avg<2.5"])
            close_ou = _fair(raw, ["PC>2.5", "PC<2.5"]) or _fair(raw, ["AvgC>2.5", "AvgC<2.5"])
            pred = model.predict(r["home"], r["away"])
            if not (open_1x2 and close_1x2 and pred):
                continue
            targets = {"home": open_1x2[0], "draw": open_1x2[1], "away": open_1x2[2]}
            if open_ou:
                targets["over2.5"] = open_ou[0]
            mkt = pricing.fit_xg(targets)[:2]
            res = "home" if r["hg"] > r["ag"] else ("away" if r["hg"] < r["ag"] else "draw")
            over = r["hg"] + r["ag"] > 2.5
            for w in weights:
                xg = (w * pred[0] + (1 - w) * mkt[0], w * pred[1] + (1 - w) * mkt[1])
                pr = pricing.price(pricing.MatchState(*xg))
                p1 = pricing.p_1x2(pr.final)
                st = stats[w]
                st["n"] += 1
                st["logloss"] += -math.log(max(p1[res], 1e-9))
                st["logloss_close"] += -math.log(max(dict(zip(("home", "draw", "away"), close_1x2))[res], 1e-9))
                for key, col, _ in SELS:
                    if key in ("home", "draw", "away"):
                        price = _f(raw, f"Max{col}")
                        fair_close = dict(zip(("home", "draw", "away"), close_1x2))[key]
                        won = res == key
                    else:
                        price = _f(raw, f"Max{col}")
                        if not close_ou:
                            continue
                        fair_close = close_ou[0] if key == "over2.5" else close_ou[1]
                        won = over if key == "over2.5" else not over
                    if not price or not (min_odds <= price <= max_odds):
                        continue
                    ev, p = pr.ev(key, price)
                    if not (min_edge <= ev <= max_edge):
                        continue
                    bets[w].append({"date": r["date"], "match": f"{r['home']} v {r['away']}", "sel": key,
                                    "odds": price, "p": p, "ev": ev, "won": won,
                                    "clv": price * fair_close - 1})
    report = {}
    for w in weights:
        b, st = bets[w], stats[w]
        n = len(b)
        profit = sum((x["odds"] - 1) if x["won"] else -1 for x in b)
        report[w] = {
            "matches": int(st["n"]),
            "logloss": round(st["logloss"] / max(st["n"], 1), 4),
            "logloss_pinnacle_close": round(st["logloss_close"] / max(st["n"], 1), 4),
            "bets": n,
            "roi": round(profit / n, 4) if n else None,
            "avg_clv": round(sum(x["clv"] for x in b) / n, 4) if n else None,
            "clv_positive_share": round(sum(x["clv"] > 0 for x in b) / n, 3) if n else None,
            "avg_ev_claimed": round(sum(x["ev"] for x in b) / n, 4) if n else None,
        }
    if verbose:
        print(f"\n{div} test seasons {', '.join(test_seasons)} (trained on {train_seasons} prior seasons, refit weekly)")
        print("w = weight on our model (0 = pure market, 1 = pure model)\n")
        print(f"{'w':>5} {'matches':>8} {'logloss':>8} {'close LL':>9} {'bets':>6} {'ROI':>8} {'avg CLV':>8} {'CLV>0':>6} {'claimed EV':>10}")
        for w, rr in report.items():
            f = lambda v, pct=True: "-" if v is None else (f"{v*100:+.1f}%" if pct else f"{v}")
            print(f"{w:>5} {rr['matches']:>8} {rr['logloss']:>8} {rr['logloss_pinnacle_close']:>9} {rr['bets']:>6} "
                  f"{f(rr['roi']):>8} {f(rr['avg_clv']):>8} {f(rr['clv_positive_share']):>6} {f(rr['avg_ev_claimed']):>10}")
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--div", default="E0", help="football-data division, e.g. E0, SP1, I1, D1, F1")
    ap.add_argument("--seasons", nargs="+", default=previous_seasons(3)[1:], help="test seasons, e.g. 2425 2526")
    ap.add_argument("--train-seasons", type=int, default=3)
    ap.add_argument("--weights", nargs="+", type=float, default=[0.0, 0.25, 0.5, 1.0])
    ap.add_argument("--min-edge", type=float, default=0.03)
    ap.add_argument("--max-edge", type=float, default=0.08)
    a = ap.parse_args()
    run(a.div, a.seasons, a.train_seasons, tuple(a.weights), a.min_edge, a.max_edge)


if __name__ == "__main__":
    main()
