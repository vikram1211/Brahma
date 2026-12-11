import pytest

from app import pricing, scanner
from app.alerts import Notifier, format_alert
from app.apifootball import (ApiFootball, QuotaExhausted, parse_fixture, parse_live_odds, parse_prematch_odds,
                             parse_statistics)
from app.config import Settings
from app.engine import Engine
from app.store import Store
from tests import fakes


def settings(**kw):
    s = Settings()
    s.api_football_key = "test"
    s.telegram_bot_token = s.telegram_chat_id = s.discord_webhook_url = ""
    s.leagues, s.my_bookmakers = [], []
    s.team_stats_weight = 0.0
    for k, v in kw.items():
        setattr(s, k, v)
    return s


# ------------------------------------------------------------------ pricing
def test_probabilities_sum_to_one():
    m = pricing.score_matrix(1.5, 1.1, -0.05)
    p = pricing.p_1x2(m)
    assert abs(sum(p.values()) - 1) < 1e-9
    o, u, push = pricing.p_over_under(m, 2.5)
    assert abs(o + u - 1) < 1e-9 and push == 0
    o, u, push = pricing.p_over_under(m, 2)
    assert push > 0 and abs(o + u + push - 1) < 1e-9


def test_fit_recovers_known_xg():
    m = pricing.score_matrix(1.7, 0.9, pricing.DEFAULT_RHO)
    fair = pricing.p_1x2(m)
    fair["over2.5"] = pricing.p_over_under(m, 2.5)[0]
    hx, ax, err = pricing.fit_xg(fair)
    assert abs(hx - 1.7) < 0.03 and abs(ax - 0.9) < 0.03 and err < 1e-5


def test_ah_quarter_line_matches_split():
    d = pricing.goal_diff(pricing.score_matrix(1.6, 1.0))
    q = pricing.ah_ev(d, -0.25, 2.0)
    assert abs(q - (pricing.ah_ev(d, 0, 2.0) + pricing.ah_ev(d, -0.5, 2.0)) / 2) < 1e-12


def test_red_card_and_live_state_move_prices():
    base = pricing.price(pricing.MatchState(1.4, 1.2, minute=60, home_goals=0, away_goals=0))
    red = pricing.price(pricing.MatchState(1.4, 1.2, minute=60, home_goals=0, away_goals=0, red_away=1))
    assert red.prob("home") > base.prob("home")
    lead = pricing.price(pricing.MatchState(1.4, 1.2, minute=80, home_goals=1, away_goals=0))
    assert lead.prob("home") > 0.75
    assert lead.prob("over0.5") == pytest.approx(1.0)


# ------------------------------------------------------------------ parsing
def test_parse_prematch_and_live_odds():
    ob = parse_prematch_odds(fakes.PREMATCH_ODDS)
    assert ob.prices["home"]["1xBet"] == 2.28
    assert "over2.5" in ob.prices and "btts_yes" in ob.prices
    assert ob.prices["ah_home-0.5"]["Pinnacle"] == 2.10 and "ah_away+0.5" in ob.prices
    lv = parse_live_odds(fakes.LIVE_ODDS)
    assert lv.prices["over1.5"]["live"] == 1.65
    assert "btts_yes" not in lv.prices  # suspended selection skipped


def test_parse_statistics_and_fixture():
    st = parse_statistics(fakes.LIVE_STATS, fakes.LIVE_HOME)
    assert (st.xg_home, st.xg_away, st.red_away, st.xg_is_proxy) == (1.35, 0.30, 1, False)
    no_xg = [{"team": t["team"], "statistics": [x for x in t["statistics"] if x["type"] != "expected_goals"]}
             for t in fakes.LIVE_STATS]
    proxy = parse_statistics(no_xg, fakes.LIVE_HOME)
    assert proxy.xg_is_proxy and proxy.xg_home == pytest.approx(0.96)
    fx = parse_fixture(fakes.fixture(9, "1H", 30, "A", "B", 0, 0, events=[
        {"type": "Card", "detail": "Red Card", "team": {"id": fakes.AWAY}}]))
    assert fx.is_live and fx.red_away == 1 and fx.red_home == 0


# ------------------------------------------------------------------ scanner
def test_fair_prices_prefer_sharp_book():
    ob = parse_prematch_odds(fakes.PREMATCH_ODDS)
    fair, src = scanner.fair_probabilities(ob, ["pinnacle"])
    assert src["home"] == "Pinnacle"
    assert fair["home"] == pytest.approx(pricing.devig([2.10, 3.50, 3.70])[0])
    fair2, src2 = scanner.fair_probabilities(ob, ["nobody"])
    assert "median" in src2["home"]


def test_prematch_flags_out_of_line_soft_price():
    fx = parse_fixture(fakes.fixture(1, "NS", None, "Home Town", "Away City"))
    ob = parse_prematch_odds(fakes.PREMATCH_ODDS)
    xg, cands = scanner.prematch_candidates(fx, ob, settings())
    assert xg is not None
    top = cands[0]
    assert (top.selection, top.bookmaker, top.flag) == ("home", "1xBet", "VALUE")
    assert 0.03 <= top.ev <= 0.08 and 0 < top.stake_pct <= 2.0
    assert all(c.bookmaker != "Pinnacle" for c in cands)


def test_sanity_ceiling_marks_check_with_no_stake():
    item = {"fixture": {"id": 1}, "bookmakers": [dict(b) for b in fakes.PREMATCH_ODDS["bookmakers"]]}
    item["bookmakers"][2] = fakes.book("1xBet", 2.80, 3.30, 3.50, 1.90, 1.92)
    fx = parse_fixture(fakes.fixture(1, "NS", None, "Home Town", "Away City"))
    _, cands = scanner.prematch_candidates(fx, parse_prematch_odds(item), settings())
    top = cands[0]
    assert top.flag == "CHECK" and top.stake_pct == 0 and top.ev > 0.08


def test_live_candidates_skip_settled_lines_and_respect_markets():
    fx = parse_fixture(fakes.fixture(2, "2H", 63, "Live FC", "Away Utd", 1, 0, fakes.LIVE_HOME, fakes.LIVE_AWAY))
    st = parse_statistics(fakes.LIVE_STATS, fakes.LIVE_HOME)
    cands = scanner.live_candidates(fx, st, parse_live_odds(fakes.LIVE_ODDS), (1.5, 1.1),
                                    settings(min_edge_live=-1.0, max_edge_live=5.0))
    sels = {c.selection for c in cands}
    assert "home" in sels and all(c.mode == "live" and c.score == "1-0" for c in cands)
    only_1x2 = scanner.live_candidates(fx, st, parse_live_odds(fakes.LIVE_ODDS), (1.5, 1.1),
                                       settings(min_edge_live=-1.0, max_edge_live=5.0, live_markets=["1x2"]))
    assert {c.market for c in only_1x2} == {"1x2"}


# ------------------------------------------------------------------ engine end to end
def make_engine(tmp_path, remaining=500, **kw):
    s = settings(database_path=str(tmp_path / "t.db"), **kw)
    api = ApiFootball("k", "https://fake", transport=fakes.transport(remaining), reserve=s.min_requests_reserve)
    return Engine(s, api, Store(s.database_path), Notifier(s)), s


def test_engine_prematch_then_live(tmp_path):
    eng, s = make_engine(tmp_path)
    r = eng.scan_prematch()
    assert r["error"] is None and r["fixtures"] == 1 and r["alerts"] >= 1
    assert "1xBet" in eng.notifier.sent[0] and "PRE-MATCH" in eng.notifier.sent[0]
    # second scan with the same prices: no duplicate alert
    assert eng.scan_prematch()["alerts"] == 0
    alerts = eng.store.alerts()
    assert alerts[0]["clv"] is not None
    assert eng.store.get_latest("today")["data"]["priced"][0]["match"] == "Home Town v Away City"
    lr = eng.scan_live()
    assert lr["error"] is None and lr["fixtures"] == 1
    board = eng.store.get_latest("live")["data"]
    assert board[0]["score"] == "1-0" and board[0]["live_xg"] == [1.35, 0.30]


def test_quota_guard(tmp_path):
    eng, _ = make_engine(tmp_path, remaining=5)
    eng.scan_prematch()  # first call learns remaining=5, second call is refused
    r = eng.scan_prematch()
    assert r["error"] and "requests left" in r["error"]


def test_alert_text():
    fx = parse_fixture(fakes.fixture(1, "NS", None, "Home Town", "Away City"))
    _, cands = scanner.prematch_candidates(fx, parse_prematch_odds(fakes.PREMATCH_ODDS), settings())
    txt = format_alert(cands[0], settings())
    assert "Home Town to win @ 2.28" in txt and "EV +" in txt and "Stake" in txt


# ------------------------------------------------------------------ real-data regressions
def test_api_football_ah_uses_home_line_for_both_sides():
    item = {"fixture": {"id": 5}, "bookmakers": [{"name": "Bet365", "bets": [{"name": "Asian Handicap", "values": [
        {"value": "Home -0.5", "odd": "3.30"}, {"value": "Away -0.5", "odd": "1.32"},
        {"value": "Home +0.25", "odd": "2.08"}, {"value": "Away +0.25", "odd": "1.72"}]}]}]}
    p = parse_prematch_odds(item).prices
    assert p["ah_home-0.5"]["Bet365"] == 3.30 and p["ah_away+0.5"]["Bet365"] == 1.32
    assert p["ah_away-0.25"]["Bet365"] == 1.72


def test_quarter_totals_split_stakes():
    pr = pricing.price(pricing.MatchState(1.5, 1.2))
    ev_q, _ = pr.ev("over2.75", 2.0)
    ev_a, _ = pr.ev("over2.5", 2.0)
    ev_b, _ = pr.ev("over3", 2.0)
    assert ev_q == pytest.approx((ev_a + ev_b) / 2)
    ev_line, p = pr.ev("over3", 1 / 0.5)
    assert 0 < p < 1


def test_league_mode_uses_per_fixture_odds_and_live_window(tmp_path):
    from datetime import datetime, timedelta, timezone
    eng, s = make_engine(tmp_path, leagues=[39], prematch_window_hours=10**7)
    r = eng.scan_prematch()
    assert r["error"] is None and r["fixtures"] == 1
    ko = datetime.fromisoformat("2099-12-11T20:00:00+05:30")
    assert eng.live_window_open(ko + timedelta(minutes=60))
    assert not eng.live_window_open(ko + timedelta(hours=5))


def test_suspended_account_pauses_and_notifies_once(tmp_path):
    import httpx
    s = settings(database_path=str(tmp_path / "t.db"))
    tr = httpx.MockTransport(lambda req: httpx.Response(200, json={"response": [], "errors": {
        "access": "Your account is suspended"}}))
    api = ApiFootball("k", "https://fake", transport=tr)
    eng = Engine(s, api, Store(s.database_path), Notifier(s))
    r = eng.scan_prematch()
    assert "suspended" in r["error"] and eng._paused()
    assert eng.scan_live().get("skipped") and eng.scan_prematch().get("skipped")
    assert api.calls == 1 and len(eng.notifier.sent) == 1


# ------------------------------------------------------------------ insights
def test_prematch_insights_kinds_and_dedupe(tmp_path):
    from app import insights as ins
    fx = parse_fixture(fakes.fixture(1, "NS", None, "Home Town", "Away City"))
    ob = parse_prematch_odds(fakes.PREMATCH_ODDS)
    s = settings(pick_min_prob=0.5)
    xg, _ = scanner.prematch_candidates(fx, ob, s)
    fair, _ = scanner.fair_probabilities(ob, s.sharp_bookmakers)
    prev = dict(fair, home=fair["home"] - 0.06)
    items = ins.prematch_insights(fx, ob, xg, fair, prev, s)
    kinds = {i.kind for i in items}
    assert "mover" in kinds
    assert all(i.ev is None or i.ev < 1 for i in items)
    for i in items:
        if i.kind == "near_value":
            assert s.near_value_min <= i.ev < s.min_edge_prematch and "becomes value at" in i.reason
    st = Store(str(tmp_path / "i.db"))
    assert st.new_insight(items[0]) and not st.new_insight(items[0])
    txt = ins.format_digest(items)
    assert "Worth a look" in txt and "Market movers" in txt


def test_live_pressure_and_late_goals():
    from app import insights as ins
    fx = parse_fixture(fakes.fixture(2, "2H", 65, "Live FC", "Away Utd", 0, 0, fakes.LIVE_HOME, fakes.LIVE_AWAY))
    st = parse_statistics(fakes.LIVE_STATS, fakes.LIVE_HOME)  # xG 1.35 v 0.30, 0-0
    priced, _ = scanner.live_price(fx, st, (1.5, 1.1))
    items = ins.live_insights(fx, st, parse_live_odds(fakes.LIVE_ODDS), priced, settings())
    kinds = {i.kind: i for i in items}
    assert kinds["pressure"].selection == "home"
    assert kinds["late_goals"].selection == "over0.5"


def test_engine_sends_one_digest(tmp_path):
    eng, _ = make_engine(tmp_path, pick_min_prob=0.4)
    r = eng.scan_prematch()
    assert r["insights"] >= 1
    digests = [m for m in eng.notifier.sent if "Worth a look" in m]
    assert len(digests) == 1
    assert eng.scan_prematch()["insights"] == 0  # same items are not re-sent


def test_strong_picks_need_a_priced_market():
    from app import insights as ins
    fx = parse_fixture(fakes.fixture(1, "NS", None, "Home Town", "Away City"))
    ob = parse_prematch_odds(fakes.PREMATCH_ODDS)
    ob.prices.pop("over2.5"); ob.prices.pop("under2.5"); ob.prices.pop("btts_yes"); ob.prices.pop("btts_no")
    items = ins.prematch_insights(fx, ob, (3.5, 3.5), {}, {}, settings(pick_min_prob=0.5))
    assert not any(i.kind == "strong" and i.selection.startswith(("over", "under", "btts")) for i in items)
