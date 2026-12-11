"""Fake API-Football responses shaped like the real v3 payloads."""
import httpx

HOME, AWAY = 101, 202
LIVE_HOME, LIVE_AWAY = 303, 404


def fixture(fid, status, elapsed, home, away, hg=None, ag=None, hid=HOME, aid=AWAY, league=39, events=None):
    return {
        "fixture": {"id": fid, "date": "2026-12-11T20:00:00+05:30", "status": {"short": status, "elapsed": elapsed}},
        "league": {"id": league, "name": "Premier League", "country": "England", "season": 2026},
        "teams": {"home": {"id": hid, "name": home}, "away": {"id": aid, "name": away}},
        "goals": {"home": hg, "away": ag},
        "events": events or [],
    }


def book(name, h, d, a, o25, u25, by=None, bn=None, ahh=None, aha=None):
    bets = [
        {"id": 1, "name": "Match Winner", "values": [
            {"value": "Home", "odd": str(h)}, {"value": "Draw", "odd": str(d)}, {"value": "Away", "odd": str(a)}]},
        {"id": 5, "name": "Goals Over/Under", "values": [
            {"value": "Over 2.5", "odd": str(o25)}, {"value": "Under 2.5", "odd": str(u25)}]},
    ]
    if by:
        bets.append({"id": 8, "name": "Both Teams Score", "values": [
            {"value": "Yes", "odd": str(by)}, {"value": "No", "odd": str(bn)}]})
    if ahh:
        bets.append({"id": 4, "name": "Asian Handicap", "values": [
            {"value": "Home -0.5", "odd": str(ahh)}, {"value": "Away +0.5", "odd": str(aha)}]})
    return {"id": hash(name) % 1000, "name": name, "bets": bets}


PREMATCH_ODDS = {
    "fixture": {"id": 1},
    "bookmakers": [
        book("Pinnacle", 2.10, 3.50, 3.70, 1.95, 1.95, 1.85, 2.02, 2.10, 1.81),
        book("Bet365", 2.05, 3.40, 3.60, 1.91, 1.91, 1.80, 1.98, 2.05, 1.78),
        # soft book well out of line on the home price -> value
        book("1xBet", 2.28, 3.30, 3.50, 1.90, 1.92, 1.83, 1.95, 2.06, 1.80),
        book("Unibet", 2.00, 3.45, 3.65, 1.88, 1.94, 1.82, 1.96, 2.02, 1.79),
    ],
}

LIVE_ODDS = {
    "fixture": {"id": 2},
    "odds": [
        {"id": 59, "name": "Fulltime Result", "values": [
            {"value": "Home", "odd": "1.40", "handicap": None, "main": None, "suspended": False},
            {"value": "Draw", "odd": "4.50", "handicap": None, "main": None, "suspended": False},
            {"value": "Away", "odd": "9.00", "handicap": None, "main": None, "suspended": False}]},
        {"id": 36, "name": "Over/Under Line", "values": [
            {"value": "Over", "odd": "1.65", "handicap": "1.5", "main": True, "suspended": False},
            {"value": "Under", "odd": "2.20", "handicap": "1.5", "main": True, "suspended": False}]},
        {"id": 69, "name": "Both Teams To Score", "values": [
            {"value": "Yes", "odd": "3.10", "handicap": None, "main": None, "suspended": True},
            {"value": "No", "odd": "1.33", "handicap": None, "main": None, "suspended": False}]},
    ],
}

LIVE_STATS = [
    {"team": {"id": LIVE_HOME}, "statistics": [
        {"type": "Total Shots", "value": 11}, {"type": "Shots insidebox", "value": 7},
        {"type": "Shots outsidebox", "value": 4}, {"type": "Red Cards", "value": None},
        {"type": "expected_goals", "value": "1.35"}]},
    {"team": {"id": LIVE_AWAY}, "statistics": [
        {"type": "Total Shots", "value": 3}, {"type": "Shots insidebox", "value": 1},
        {"type": "Shots outsidebox", "value": 2}, {"type": "Red Cards", "value": 1},
        {"type": "expected_goals", "value": "0.30"}]},
]


def transport(remaining=500):
    def handler(req: httpx.Request):
        p, q = req.url.path, dict(req.url.params)
        hdr = {"x-ratelimit-requests-remaining": str(remaining)}
        if p == "/fixtures" and q.get("live") == "all":
            resp = [fixture(2, "2H", 63, "Live FC", "Away Utd", 1, 0, LIVE_HOME, LIVE_AWAY)]
        elif p == "/fixtures":
            resp = [fixture(1, "NS", None, "Home Town", "Away City"),
                    fixture(2, "2H", 63, "Live FC", "Away Utd", 1, 0, LIVE_HOME, LIVE_AWAY)]
        elif p == "/odds/live":
            resp = [LIVE_ODDS]
        elif p == "/odds":
            return httpx.Response(200, headers=hdr, json={"response": [PREMATCH_ODDS], "paging": {"current": 1, "total": 1}, "errors": []})
        elif p == "/fixtures/statistics":
            resp = LIVE_STATS
        else:
            return httpx.Response(404, json={})
        return httpx.Response(200, headers=hdr, json={"response": resp, "errors": []})
    return httpx.MockTransport(handler)
