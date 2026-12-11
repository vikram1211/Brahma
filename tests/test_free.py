import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.alerts import Notifier
from app.free import espn as E
from app.free.footballdata import FootballData, odds_from_row, season_code
from app.free.names import match_fixture, similarity
from app.free_engine import FreeEngine
from app.model.dixon_coles import LeagueModel
from app.store import Store
from tests.test_core import settings

DATA = os.path.join(os.path.dirname(__file__), "data")


def load(name):
    with open(os.path.join(DATA, name)) as fh:
        return json.load(fh)


def future_pre_scoreboard(hours=24):
    d = load("espn_scoreboard_pre.json")
    ko = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%MZ")
    for ev in d["events"]:
        ev["date"] = ko
    return d


FD_FIXTURES = (
    "Div,Date,Time,HomeTeam,AwayTeam,B365H,B365D,B365A,BFEH,BFED,BFEA,MaxH,MaxD,MaxA,"
    "B365>2.5,B365<2.5,BFE>2.5,BFE<2.5,Max>2.5,Max<2.5,AHh,B365AHH,B365AHA,BFEAHH,BFEAHA,MaxAHH,MaxAHA\n"
    "E0,{d},15:00,Fulham,Brentford,3.00,3.50,2.30,3.20,3.70,2.40,3.35,3.60,2.40,"
    "1.75,2.05,1.80,2.15,1.80,2.10,0.25,1.95,1.90,2.00,1.95,2.00,1.95\n"
)


def transport(live=False):
    def handler(req: httpx.Request):
        url, q = str(req.url), dict(req.url.params)
        if "football-data" in url:
            if url.endswith("fixtures.csv") and "new_league" not in url:
                d = (datetime.now(timezone.utc) + timedelta(hours=24)).strftime("%d/%m/%Y")
                return httpx.Response(200, text=FD_FIXTURES.format(d=d))
            return httpx.Response(404, text="")
        if url.endswith("/summary") or "/summary?" in url:
            return httpx.Response(200, json=load("espn_summary_live.json"))
        if "/scoreboard" in url:
            dates = q.get("dates", "")
            if len(dates) == 6:  # month history
                return httpx.Response(200, json=load("espn_month_results.json"))
            if live or "ksa.1" in url:
                return httpx.Response(200, json=load("espn_scoreboard_live.json"))
            return httpx.Response(200, json=future_pre_scoreboard())
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def make(tmp_path, live=False, **kw):
    s = settings(database_path=str(tmp_path / "f.db"), cache_dir=str(tmp_path / "cache"),
                 espn_leagues=kw.pop("espn_leagues", ["eng.1"]), prematch_window_hours=72, **kw)
    tr = transport(live)
    eng = FreeEngine(s, Store(s.database_path), Notifier(s),
                     espn=E.Espn(cache_dir=str(tmp_path / "cache/espn"), transport=tr),
                     fd=FootballData(cache_dir=str(tmp_path / "cache/fd"), transport=tr))
    return eng, s


# ------------------------------------------------------------------ parsers
def test_espn_parsing_live_and_pre():
    live = [E.parse_event(e, "ksa.1") for e in load("espn_scoreboard_live.json")["events"]]
    inplay = [x for x in live if x.fixture.is_live][0]
    assert inplay.fixture.minute == 22 and inplay.fixture.status == "1H"
    assert inplay.odds.prices["home"]["DraftKings"] == pytest.approx(5.25)  # live "current" price, not close
    pre = [E.parse_event(e, "eng.1") for e in load("espn_scoreboard_pre.json")["events"]]
    f = pre[0]
    assert f.fixture.status == "NS" and f.fixture.home == "Fulham"
    assert set(f.odds.prices) >= {"home", "draw", "away", "over2.5", "under2.5"}
    assert E.american_to_decimal("+150") == 2.5 and E.american_to_decimal("-200") == 1.5
    assert E.parse_minute("45'+2'") == 47


def test_espn_summary_proxy_xg():
    s = load("espn_summary_live.json")
    hid = int([c for c in s["header"]["competitions"][0]["competitors"] if c["homeAway"] == "home"][0]["id"])
    st = E.parse_summary_stats(s, hid)
    assert st.xg_is_proxy and st.shots_home == 4 and st.xg_home > st.xg_away


def test_footballdata_row_to_odds():
    row = dict(zip(FD_FIXTURES.splitlines()[0].split(","), FD_FIXTURES.format(d="12/12/2026").splitlines()[1].split(",")))
    ob = odds_from_row(row)
    assert ob.prices["home"]["Best price (market max)"] == 3.35
    assert ob.prices["ah_home+0.25"]["Bet365"] == 1.95 and ob.prices["ah_away-0.25"]["Betfair Exchange"] == 1.95
    assert season_code(datetime(2026, 12, 1)) == "2627" and season_code(datetime(2027, 3, 1)) == "2627"


def test_name_matching():
    assert similarity("Manchester United", "Man United") == 1.0
    assert similarity("Nottingham Forest", "Nott'm Forest") == 1.0

    class C:
        def __init__(self, h, a):
            self.home, self.away = h, a
    cands = [C("Man City", "Chelsea"), C("Man United", "Everton")]
    assert match_fixture("Manchester United", "Everton", cands).home == "Man United"
    assert match_fixture("Liverpool", "Leeds United", cands) is None


# ------------------------------------------------------------------ model
def test_model_learns_strengths():
    import random
    random.seed(1)
    rows = []
    strong, weak = "A", "Z"
    teams = ["A", "B", "C", "D", "Z"]
    day = datetime(2026, 1, 1)
    for k in range(200):
        h, a = random.sample(teams, 2)
        hg = 3 if h == strong else (0 if h == weak else 1)
        ag = 2 if a == strong else (0 if a == weak else 1)
        rows.append({"date": (day + timedelta(days=k)).date().isoformat(), "home": h, "away": a, "hg": hg, "ag": ag})
    m = LeagueModel().fit(rows)
    hx, ax = m.predict("A", "Z")
    assert hx > 2 and ax < 0.6
    assert m.predict("A", "unknown") is None


# ------------------------------------------------------------------ engine
def test_free_engine_prematch_value_and_merge(tmp_path):
    eng, s = make(tmp_path)
    r = eng.scan_prematch()
    assert r["error"] is None and r["fixtures"] >= 3
    board = eng.store.get_latest("today")["data"]["priced"]
    fulham = [b for b in board if b["match"] == "Fulham v Brentford"][0]
    assert fulham["fd_books"] >= 3  # football-data prices merged into the ESPN match
    # Max home price 3.35 vs Betfair Exchange fair (~3.14) -> value alert from line shopping
    sent = [m for m in eng.notifier.sent if "PRE-MATCH" in m]
    assert any("Fulham to win @ 3.35" in m for m in sent)


def test_free_engine_live(tmp_path):
    eng, s = make(tmp_path, live=True, espn_leagues=["ksa.1"], live_stats=True)
    r = eng.scan_live()
    assert r["error"] is None and r["fixtures"] == 1
    live = eng.store.get_latest("live")["data"][0]
    assert live["minute"] == 22 and live["live_xg"] is not None


def test_football_data_fallback_when_espn_unavailable(tmp_path):
    s = settings(database_path=str(tmp_path / "b.db"), cache_dir=str(tmp_path / "c"), espn_leagues=["eng.1"],
                 prematch_window_hours=72)
    ok = transport()

    def handler(req):
        if "espn.com" in str(req.url):
            return httpx.Response(503, text="unavailable")
        return ok.handle_request(req)
    tr = httpx.MockTransport(handler)
    eng = FreeEngine(s, Store(s.database_path), Notifier(s), espn=E.Espn(cache_dir=str(tmp_path / "c/e"), transport=tr),
                     fd=FootballData(cache_dir=str(tmp_path / "c/f"), transport=tr))
    r = eng.scan_prematch()
    assert r["error"] is None and r["fixtures"] == 1
    b = eng.store.get_latest("today")["data"]["priced"][0]
    assert b["source"] == "football-data only" and b["match"] == "Fulham v Brentford" and b["league"] == "Premier League"
    assert any("Fulham to win @ 3.35" in m for m in eng.notifier.sent)
    calls = eng.espn.calls
    eng.scan_prematch()
    assert eng.espn.calls == calls  # backed off after ESPN refused everything
    assert eng.store.get_latest("today")["data"]["source"] == "football-data.co.uk only (ESPN unreachable)"


def test_prophecy_from_free_board(tmp_path):
    from app import prophecy
    eng, s = make(tmp_path, pick_min_prob=0.4)
    eng.scan_prematch()
    msg = prophecy.build(eng.store, s, hours=72)
    assert "Brahma's prophecy" in msg and "Value the market left open" in msg
    assert "Fulham to win @ 3.35" in msg and "🪷" in msg
    assert prophecy.seconds_until("09:30", "Asia/Kolkata",
                                  datetime(2026, 12, 12, 3, 0, tzinfo=timezone.utc)) == 60 * 60
    assert eng.store.get_latest("today")["data"]["source"] == "ESPN + football-data.co.uk"
