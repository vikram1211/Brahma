import json

import httpx

from app.bot import Bot, TelegramPoller
from app.statsapi import StatsApi, parse_live_stats, parse_odds
from app.store import Store
from tests.test_core import settings

LIVE_LIST = {"data": [
    {"id": "mt_1", "competition_id": "comp_8", "status": "live", "utc_date": "2026-12-11T18:00:00Z",
     "home_team": {"id": "tm_1", "name": "Al Ittihad"}, "away_team": {"id": "tm_2", "name": "Al Ahli"},
     "score": {"home": 0, "away": 1}, "odds_available": True, "live_odds_available": True},
    {"id": "mt_2", "competition_id": "comp_9", "status": "live", "utc_date": "2026-12-11T18:30:00Z",
     "home_team": {"id": "tm_3", "name": "Small FC"}, "away_team": {"id": "tm_4", "name": "Tiny United"},
     "score": {"home": 0, "away": 0}, "odds_available": False, "live_odds_available": False},
], "meta": {"page": 1, "per_page": 100, "total": 2, "total_pages": 1}}

LIVE_STATS = {"data": {"match_id": "mt_1",
                       "meta": {"match_status": "live", "elapsed_minutes": 63, "home_goals": 0, "away_goals": 1,
                                "ht_score": "0-1", "period": "2H"},
                       "stats": {"ball_possession": {"all": {"home": 64, "away": 36}},
                                 "total_shots": {"all": {"home": 14, "away": 4}},
                                 "shots_on_target": {"all": {"home": 5, "away": 2}},
                                 "corner_kicks": {"all": {"home": 7, "away": 1}}}}}


def bm(name, **markets):
    return {"bookmaker": name, "markets": markets}


PRE_ODDS = {"data": {"match_id": "mt_1", "bookmakers": [
    bm("pinnacle", match_odds={"home": {"opening": "2.60", "last_seen": "2.50"},
                               "draw": {"opening": "3.40", "last_seen": "3.45"},
                               "away": {"opening": "2.70", "last_seen": "2.80"}},
       total_goals={"2.5": {"over": {"opening": "1.90", "last_seen": "1.85"},
                            "under": {"opening": "1.95", "last_seen": "2.00"}}}),
    bm("Bet365", match_odds={"home": {"opening": "2.50", "last_seen": "2.45"},
                             "draw": {"opening": "3.30", "last_seen": "3.40"},
                             "away": {"opening": "2.70", "last_seen": "2.75"}}),
]}}

LIVE_ODDS = {"data": {"match_id": "mt_1", "bookmakers": [
    bm("Bet365", match_odds={"home": {"live": "3.60"}, "draw": {"live": "3.10"}, "away": {"live": "2.05"}},
       total_goals={"1.5": {"over": {"live": "1.70"}, "under": {"live": "2.10"}}},
       btts={"yes": {"live": "2.40"}, "no": {"live": "1.55"}},
       asian_handicap={"home": {"+0.5": {"live": "1.95"}}, "away": {"-0.5": {"live": "1.85"}}}),
]}}


def transport(counter, remaining=150):
    def handler(req: httpx.Request):
        counter.append(req.url.path)
        hdr = {"X-Monthly-Quota-Remaining": str(remaining - len(counter)), "X-Monthly-Quota-Limit": "200"}
        p = req.url.path
        if p.endswith("/football/matches"):
            return httpx.Response(200, headers=hdr, json=LIVE_LIST)
        if p.endswith("/live-stats"):
            if "mt_2" in p:
                return httpx.Response(409, headers=hdr, json={"error": {"code": "MATCH_NOT_LIVE", "message": "x"}})
            return httpx.Response(200, headers=hdr, json=LIVE_STATS)
        if p.endswith("/odds/live"):
            return httpx.Response(200, headers=hdr, json=LIVE_ODDS)
        if p.endswith("/odds"):
            return httpx.Response(200, headers=hdr, json=PRE_ODDS)
        if p.endswith("/competitions"):
            return httpx.Response(200, headers=hdr, json={"data": [{"id": "comp_8", "name": "Saudi Pro League"}]})
        return httpx.Response(404, headers=hdr, json={"error": {"code": "NOT_FOUND", "message": p}})
    return httpx.MockTransport(handler)


def make(tmp_path, remaining=150, reserve=5):
    calls = []
    s = settings(database_path=str(tmp_path / "b.db"), timezone="Asia/Kolkata")
    api = StatsApi("k", reserve=reserve, debug_dir=str(tmp_path / "dbg"), transport=transport(calls, remaining))
    return Bot(s, api, Store(s.database_path), lambda t: None), calls


def test_parsers():
    ob = parse_odds(PRE_ODDS["data"], "last_seen")
    assert ob.prices["home"]["Pinnacle"] == 2.50 and ob.prices["over2.5"]["Pinnacle"] == 1.85
    lv = parse_odds(LIVE_ODDS["data"], "live")
    assert lv.prices["away"]["Bet365"] == 2.05 and lv.prices["ah_home+0.5"]["Bet365"] == 1.95
    assert lv.prices["btts_no"]["Bet365"] == 1.55
    st = parse_live_stats(LIVE_STATS["data"])
    assert st.minute == 63 and st.home_goals == 0 and st.away_goals == 1
    assert st.live.xg_is_proxy and st.live.xg_home > st.live.xg_away


def test_live_then_analyze_spends_requests_economically(tmp_path):
    bot, calls = make(tmp_path)
    out = bot.handle("/live")
    assert "Al Ittihad v Al Ahli" in out and "💹" in out and "requests left" in out
    n_list = len(calls)  # list + one-off competition names
    rep = bot.handle("/analyze 1")
    assert "63'" in rep and "Verdict" in rep and "Prices" in rep
    assert "Al Ahli to win" in rep
    assert len(calls) - n_list == 3  # live-stats + pre-match odds + live odds
    bot.handle("/analyze 1")
    assert len(calls) - n_list == 5  # pre-match xG now cached: only 2 more
    rep2 = bot.handle("/analyze 2")
    assert "not in play" in rep2
    assert bot.handle("/usage").startswith("<i>StatsAPI requests left")


def test_budget_guard_stops_spending(tmp_path):
    bot, calls = make(tmp_path, remaining=7, reserve=5)
    bot.handle("/live")
    before = len(calls)
    out = bot.handle("/analyze 1")
    assert "Not spending" in out or "requests left" in out
    assert len(calls) - before <= 1


def test_telegram_poller_only_answers_owner(tmp_path):
    bot, _ = make(tmp_path)
    sent = []

    def tg(req: httpx.Request):
        body = json.loads(req.content or b"{}")
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [
                {"update_id": 10, "message": {"chat": {"id": 999}, "text": "/usage"}},
                {"update_id": 11, "message": {"chat": {"id": 123}, "text": "/help"}},
            ]})
        if req.url.path.endswith("/sendMessage"):
            sent.append(body)
        return httpx.Response(200, json={"ok": True})
    p = TelegramPoller("T", "123", bot, transport=httpx.MockTransport(tg))
    p.poll_once(timeout=0)
    assert p.offset == 12
    assert len(sent) == 1 and sent[0]["chat_id"] == "123" and "Commands" in sent[0]["text"]


# ------------------------------------------------------------------ real TheStatsAPI responses (captured)
def _real(name):
    import os
    with open(os.path.join(os.path.dirname(__file__), "data", name)) as fh:
        return json.load(fh)


def test_real_responses_parse_and_analyze(tmp_path):
    ls = parse_live_stats(_real("statsapi_live-stats.json")["data"])
    assert ls.live.xg_home == 0.65 and not ls.live.xg_is_proxy  # real xG, not the shots estimate
    assert "dangerous_attacks" in ls.stats
    pre = parse_odds(_real("statsapi_odds.json")["data"], "last_seen")
    assert pre.prices["home"]["Bet365"] == 1.90 and "over2.5" in pre.prices
    live = parse_odds(_real("statsapi_odds_live.json")["data"], "live")
    assert live.prices["draw"]["Bet365"] == 2.40 and live.prices["over3.25"]["Bet365"] == 1.925

    calls = []
    real = {"list": _real("statsapi_live_list.json"), "ls": _real("statsapi_live-stats.json"),
            "odds": _real("statsapi_odds.json"), "live": _real("statsapi_odds_live.json")}
    mid = real["ls"]["data"]["match_id"]

    def handler(req):
        calls.append(req.url.path)
        p = req.url.path
        hdr = {"X-Monthly-Quota-Remaining": "190"}
        if p.endswith("/football/matches"):
            return httpx.Response(200, headers=hdr, json=real["list"])
        if p.endswith("/live-stats"):
            return httpx.Response(200, headers=hdr, json=real["ls"])
        if p.endswith("/odds/live"):
            return httpx.Response(200, headers=hdr, json=real["live"])
        if p.endswith("/odds"):
            return httpx.Response(200, headers=hdr, json=real["odds"])
        return httpx.Response(200, headers=hdr, json={"data": []})
    s = settings(database_path=str(tmp_path / "r.db"), timezone="Asia/Kolkata")
    bot = Bot(s, StatsApi("k", debug_dir=str(tmp_path / "d"), transport=httpx.MockTransport(handler)),
              Store(s.database_path), lambda t: None)
    bot.handle("/live")
    idx = [i for i, m in enumerate(bot.last_list, 1) if m.id == mid][0]
    rep = bot.handle(f"/analyze {idx}")
    assert "1-1" in rep and "Prices" in rep and "Verdict" in rep
    assert "xG 0.65–0.78" in rep and "dangerous attacks" in rep
    assert "Both teams to score" not in rep.split("<b>Prices</b>")[1].split("<b>Verdict</b>")[0]  # settled at 1-1
