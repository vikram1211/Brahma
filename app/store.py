"""SQLite storage: cached pre-match xG, sent alerts (with closing-line tracking), scan log."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from .scanner import Candidate

SCHEMA = """
CREATE TABLE IF NOT EXISTS fixtures (
    fixture_id INTEGER PRIMARY KEY,
    match TEXT, league TEXT, kickoff TEXT, status TEXT,
    home_xg REAL, away_xg REAL, updated TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, fixture_id INTEGER, match TEXT, league TEXT, mode TEXT, market TEXT,
    selection TEXT, bookmaker TEXT, odds REAL, model_prob REAL, fair_odds REAL,
    ev REAL, stake_pct REAL, flag TEXT, minute INTEGER, score TEXT, kickoff TEXT,
    notes TEXT, last_seen_odds REAL, last_seen_fair REAL, last_seen_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_key ON alerts (fixture_id, mode, selection);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, kind TEXT, fixtures INTEGER, candidates INTEGER, alerts INTEGER,
    api_calls INTEGER, api_remaining INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS fair_history (
    fixture_id INTEGER, selection TEXT, prob REAL, ts TEXT,
    PRIMARY KEY (fixture_id, selection)
);
CREATE TABLE IF NOT EXISTS insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, fixture_id INTEGER, match TEXT, kind TEXT, selection TEXT, label TEXT,
    prob REAL, odds REAL, bookmaker TEXT, ev REAL, reason TEXT, mode TEXT, score TEXT
);
CREATE INDEX IF NOT EXISTS idx_insights_key ON insights (fixture_id, kind, selection);
CREATE TABLE IF NOT EXISTS second_opinion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, match_id TEXT, match TEXT, minute INTEGER, score TEXT,
    market_home_xg REAL, market_away_xg REAL, alt_home_xg REAL, alt_away_xg REAL, flags TEXT
);
CREATE TABLE IF NOT EXISTS latest (
    kind TEXT PRIMARY KEY, ts TEXT, payload TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    # ---- fixtures / pre-match xG cache
    def save_fixture_xg(self, fixture_id, match, league, kickoff, status, hx, ax):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO fixtures VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(fixture_id) DO UPDATE SET "
                "status=excluded.status, home_xg=excluded.home_xg, away_xg=excluded.away_xg, updated=excluded.updated",
                (fixture_id, match, league, kickoff, status, hx, ax, now()))

    def get_fixture_xg(self, fixture_id) -> tuple[float, float] | None:
        with self.lock:
            r = self.db.execute("SELECT home_xg, away_xg FROM fixtures WHERE fixture_id=?", (fixture_id,)).fetchone()
        return (r["home_xg"], r["away_xg"]) if r and r["home_xg"] is not None else None

    # ---- alerts
    def last_alert(self, c: Candidate):
        with self.lock:
            return self.db.execute(
                "SELECT * FROM alerts WHERE fixture_id=? AND mode=? AND selection=? ORDER BY id DESC LIMIT 1",
                (c.fixture_id, c.mode, c.selection)).fetchone()

    def should_alert(self, c: Candidate, ev_step: float) -> bool:
        prev = self.last_alert(c)
        if prev is None:
            return True
        if c.mode == "live" and prev["score"] != c.score:
            return True  # match state changed
        return c.ev >= prev["ev"] + ev_step

    def save_alert(self, c: Candidate):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO alerts (ts, fixture_id, match, league, mode, market, selection, bookmaker, odds, "
                "model_prob, fair_odds, ev, stake_pct, flag, minute, score, kickoff, notes, last_seen_odds, "
                "last_seen_fair, last_seen_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now(), c.fixture_id, c.match, c.league, c.mode, c.market, c.selection, c.bookmaker, c.odds,
                 c.model_prob, c.fair_odds, c.ev, c.stake_pct, c.flag, c.minute, c.score, c.kickoff,
                 json.dumps(c.notes), c.odds, c.fair_odds, now()))

    def update_closing(self, fixture_id: int, selection: str, best_odds: float | None, fair_odds: float | None):
        """Called on every pre-match scan; the last value before kickoff is the closing line."""
        with self.lock, self.db:
            self.db.execute(
                "UPDATE alerts SET last_seen_odds=COALESCE(?, last_seen_odds), last_seen_fair=COALESCE(?, last_seen_fair), "
                "last_seen_ts=? WHERE fixture_id=? AND selection=? AND mode='prematch'",
                (best_odds, fair_odds, now(), fixture_id, selection))

    def alerted_selections(self, fixture_id: int) -> list[str]:
        with self.lock:
            rows = self.db.execute("SELECT DISTINCT selection FROM alerts WHERE fixture_id=? AND mode='prematch'",
                                   (fixture_id,)).fetchall()
        return [r["selection"] for r in rows]

    def alerts(self, limit: int = 200) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["notes"] = json.loads(d["notes"] or "[]")
            # closing-line value: price taken vs last no-vig fair price seen before kickoff
            if d["mode"] == "prematch" and d["last_seen_fair"]:
                d["clv"] = round(d["odds"] / d["last_seen_fair"] - 1, 4)
            out.append(d)
        return out

    # ---- fair-price history (for market movers)
    def swap_fair(self, fixture_id: int, fair: dict[str, float]) -> dict[str, float]:
        """Store the current fair probabilities and return the previous ones."""
        with self.lock, self.db:
            prev = {r["selection"]: r["prob"] for r in self.db.execute(
                "SELECT selection, prob FROM fair_history WHERE fixture_id=?", (fixture_id,))}
            self.db.executemany(
                "INSERT INTO fair_history VALUES (?,?,?,?) ON CONFLICT(fixture_id, selection) DO UPDATE SET "
                "prob=excluded.prob, ts=excluded.ts", [(fixture_id, k, v, now()) for k, v in fair.items()])
        return prev

    # ---- insights
    def new_insight(self, i) -> bool:
        """True (and recorded) if this insight wasn't sent before for the same match state."""
        with self.lock, self.db:
            r = self.db.execute("SELECT 1 FROM insights WHERE fixture_id=? AND kind=? AND selection=? "
                                "AND COALESCE(score,'')=?", (i.fixture_id, i.kind, i.selection, i.score or "")).fetchone()
            if r:
                return False
            self.db.execute("INSERT INTO insights (ts, fixture_id, match, kind, selection, label, prob, odds, bookmaker, "
                            "ev, reason, mode, score) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (now(), i.fixture_id, i.match, i.kind, i.selection, i.label, i.prob, i.odds, i.bookmaker,
                             i.ev, i.reason, i.mode, i.score))
            return True

    def insights(self, limit: int = 100) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM insights ORDER BY id DESC LIMIT ?", (limit,))]

    # ---- second-opinion log (to judge later whether the flags point at real market mistakes)
    def log_second_opinion(self, match_id, match, minute, score, market_xg, alt_xg, flags: list[str]):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO second_opinion (ts, match_id, match, minute, score, market_home_xg, market_away_xg, "
                "alt_home_xg, alt_away_xg, flags) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now(), match_id, match, minute, score, *(market_xg or (None, None)), *(alt_xg or (None, None)),
                 json.dumps(flags)))

    def second_opinions(self, limit=100) -> list[dict]:
        with self.lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM second_opinion ORDER BY id DESC LIMIT ?", (limit,))]
        for r in rows:
            r["flags"] = json.loads(r["flags"] or "[]")
        return rows

    # ---- scans & latest snapshots for the dashboard
    def log_scan(self, kind, fixtures, candidates, alerts, api_calls, api_remaining, error=None):
        with self.lock, self.db:
            self.db.execute("INSERT INTO scans (ts, kind, fixtures, candidates, alerts, api_calls, api_remaining, error) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (now(), kind, fixtures, candidates, alerts, api_calls, api_remaining, error))

    def scans(self, limit=50) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM scans ORDER BY id DESC LIMIT ?", (limit,))]

    def set_latest(self, kind: str, payload):
        with self.lock, self.db:
            self.db.execute("INSERT INTO latest VALUES (?,?,?) ON CONFLICT(kind) DO UPDATE SET ts=excluded.ts, "
                            "payload=excluded.payload", (kind, now(), json.dumps(payload)))

    def cache_get(self, kind: str, max_age_hours: float):
        """Cached payload if younger than max_age_hours, else None."""
        r = self.get_latest(kind)
        if not r["ts"]:
            return None
        from datetime import datetime as _dt
        age = (_dt.now(timezone.utc) - _dt.fromisoformat(r["ts"])).total_seconds() / 3600
        return r["data"] if age <= max_age_hours else None

    def get_latest(self, kind: str):
        with self.lock:
            r = self.db.execute("SELECT ts, payload FROM latest WHERE kind=?", (kind,)).fetchone()
        return {"ts": r["ts"], "data": json.loads(r["payload"])} if r else {"ts": None, "data": []}
