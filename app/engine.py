"""Scan orchestration: pre-match scan and in-play scan, each one cycle."""
from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import insights as ins
from . import scanner
from .alerts import Notifier, format_alert
from .apifootball import (NOT_STARTED, AccountBlocked, ApiFootball, QuotaExhausted, parse_fixture, parse_live_odds,
                          parse_prematch_odds, parse_statistics)
from .config import Settings
from .store import Store

log = logging.getLogger(__name__)

DEFAULT_XG = (1.45, 1.15)  # used only when no pre-match odds were ever seen for a live match


class Engine:
    def __init__(self, s: Settings, api: ApiFootball, store: Store, notifier: Notifier):
        self.s, self.api, self.store, self.notifier = s, api, store, notifier
        self.kickoffs: list[datetime] | None = None  # watched kickoffs from the last pre-match scan
        self.paused_until: datetime | None = None
        self.pause_reason: str | None = None

    def _paused(self) -> bool:
        return bool(self.paused_until and datetime.now(timezone.utc) < self.paused_until)

    def _block(self, err: AccountBlocked) -> str:
        """Stop hammering the API for an hour and tell the user once."""
        first = not self._paused()
        self.paused_until = datetime.now(timezone.utc) + timedelta(hours=1)
        self.pause_reason = str(err)
        if first:
            self.notifier.send("⛔ API-Football refused the account, so scanning is paused for 1 hour.\n"
                               f"{err}\nCheck https://dashboard.api-football.com")
        log.error("%s - pausing scans for 1 hour", err)
        return str(err)

    @staticmethod
    def _ko(fx) -> datetime | None:
        try:
            return datetime.fromisoformat(fx.kickoff)
        except (TypeError, ValueError):
            return None

    def live_window_open(self, now: datetime | None = None) -> bool:
        """With LEAGUES set, only poll live while a watched match can be in play (saves API quota)."""
        if not self.s.leagues or self.kickoffs is None:
            return True
        now = now or datetime.now(timezone.utc)
        return any(k - timedelta(minutes=5) <= now <= k + timedelta(minutes=135) for k in self.kickoffs)

    def _watched(self, fx) -> bool:
        return not self.s.leagues or fx.league_id in self.s.leagues

    def _emit_insights(self, items) -> int:
        """Send all new insights of a scan as one grouped message."""
        new = [i for i in items if self.store.new_insight(i)]
        if new:
            self.notifier.send(ins.format_digest(new))
        return len(new)

    def _emit(self, cands) -> int:
        sent = 0
        for c in cands:
            if c.flag == "CHECK" and not self.s.alert_suspicious:
                continue
            if not self.store.should_alert(c, self.s.realert_ev_step):
                continue
            self.notifier.send(format_alert(c, self.s))
            self.store.save_alert(c)
            sent += 1
        return sent

    # ------------------------------------------------------------ pre-match
    def scan_prematch(self) -> dict:
        if self._paused():
            return {"fixtures": 0, "candidates": 0, "alerts": 0, "error": None, "skipped": self.pause_reason}
        calls0 = self.api.calls
        today = datetime.now(ZoneInfo(self.s.timezone)).strftime("%Y-%m-%d")
        n_fx = n_c = n_a = n_i = 0
        err = None
        board = []
        found = []
        try:
            fixtures = {f.id: f for f in map(parse_fixture, self.api.fixtures_by_date(today)) if self._watched(f)}
            self.kickoffs = [k for k in (self._ko(f) for f in fixtures.values()) if k]
            if self.s.leagues:
                # only the watched matches kicking off soon: one request each, soonest first
                now = datetime.now(timezone.utc)
                horizon = now + timedelta(hours=self.s.prematch_window_hours)
                todo = sorted((f for f in fixtures.values()
                               if f.status in NOT_STARTED and (k := self._ko(f)) and now <= k <= horizon),
                              key=lambda f: f.kickoff)[: self.s.max_prematch_fixtures]
                odds_items = []
                for f in todo:
                    odds_items += self.api.prematch_odds(f.id)
            else:
                odds_items = self.api.prematch_odds_by_date(today, self.s.max_prematch_odds_pages)
            for item in odds_items:
                fx = fixtures.get(item["fixture"]["id"])
                if fx is None or fx.status not in NOT_STARTED:
                    continue
                n_fx += 1
                ob = parse_prematch_odds(item)
                team_xg = None
                if self.s.team_stats_weight > 0 and fx.season:
                    try:
                        team_xg = scanner.team_stats_xg(
                            self.api.team_statistics(fx.home_id, fx.league_id, fx.season),
                            self.api.team_statistics(fx.away_id, fx.league_id, fx.season))
                    except QuotaExhausted:
                        raise
                    except Exception as e:  # noqa: BLE001
                        log.warning("team stats failed for %s: %s", fx.label, e)
                xg, cands = scanner.prematch_candidates(fx, ob, self.s, team_xg)
                if xg:
                    self.store.save_fixture_xg(fx.id, fx.label, f"{fx.country} - {fx.league}", fx.kickoff,
                                               fx.status, *xg)
                # closing-line tracking for selections we already alerted
                fair, _ = scanner.fair_probabilities(ob, self.s.sharp_bookmakers)
                for sel in self.store.alerted_selections(fx.id):
                    best = max(ob.prices.get(sel, {}).values(), default=None)
                    self.store.update_closing(fx.id, sel, best, round(1 / fair[sel], 3) if sel in fair else None)
                n_c += len(cands)
                n_a += self._emit(cands)
                prev = self.store.swap_fair(fx.id, fair)
                picks = ins.prematch_insights(fx, ob, xg, fair, prev, self.s) if (xg and self.s.insights_enabled) else []
                found += picks
                board.append({"fixture_id": fx.id, "match": fx.label, "league": f"{fx.country} - {fx.league}",
                              "kickoff": fx.kickoff, "xg": xg, "books": len({b for v in ob.prices.values() for b in v}),
                              "best": [asdict(c) for c in cands[:3]],
                              "insights": [asdict(i) for i in picks]})
            n_i = self._emit_insights(found)
            board.sort(key=lambda r: r["kickoff"])
            self.store.set_latest("today", {"date": today, "fixtures_total": len(fixtures), "priced": board})
        except AccountBlocked as e:
            err = self._block(e)
        except QuotaExhausted as e:
            err = str(e)
            log.warning(err)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            log.exception("pre-match scan failed")
        self.store.log_scan("prematch", n_fx, n_c, n_a, self.api.calls - calls0, self.api.remaining, err)
        return {"fixtures": n_fx, "candidates": n_c, "alerts": n_a, "insights": n_i, "error": err}

    # ------------------------------------------------------------ in-play
    def scan_live(self) -> dict:
        if self._paused():
            return {"fixtures": 0, "candidates": 0, "alerts": 0, "error": None, "skipped": self.pause_reason}
        if not self.live_window_open():
            return {"fixtures": 0, "candidates": 0, "alerts": 0, "error": None, "skipped": "no watched match in play"}
        calls0 = self.api.calls
        n_fx = n_c = n_a = n_i = 0
        err = None
        board = []
        found = []
        try:
            live = [f for f in map(parse_fixture, self.api.live_fixtures()) if self._watched(f) and f.is_live]
            if live:
                odds = {it["fixture"]["id"]: it for it in self.api.live_odds()}
                live = [f for f in live if f.id in odds][: self.s.max_live_fixtures]
                for fx in live:
                    n_fx += 1
                    try:
                        stats = (parse_statistics(self.api.fixture_statistics(fx.id), fx.home_id)
                                 if self.s.live_stats else None)
                    except QuotaExhausted:
                        raise
                    except Exception as e:  # noqa: BLE001
                        log.warning("stats failed for %s: %s", fx.label, e)
                        stats = None
                    xg = self.store.get_fixture_xg(fx.id)
                    estimate = xg is None
                    lob = parse_live_odds(odds[fx.id])
                    cands = scanner.live_candidates(fx, stats, lob, xg or DEFAULT_XG, self.s, xg_is_estimate=estimate)
                    n_c += len(cands)
                    n_a += self._emit(cands)
                    picks = []
                    if self.s.insights_enabled:
                        priced, _ = scanner.live_price(fx, stats, xg or DEFAULT_XG)
                        picks = ins.live_insights(fx, stats, lob, priced, self.s)
                        found += picks
                    board.append({"fixture_id": fx.id, "match": fx.label, "league": f"{fx.country} - {fx.league}",
                                  "minute": fx.minute, "status": fx.status,
                                  "score": f"{fx.home_goals}-{fx.away_goals}",
                                  "reds": [fx.red_home, fx.red_away],
                                  "live_xg": [stats.xg_home, stats.xg_away] if stats else None,
                                  "prematch_xg": xg, "best": [asdict(c) for c in cands[:3]],
                                  "insights": [asdict(i) for i in picks]})
            n_i = self._emit_insights(found)
            self.store.set_latest("live", board)
        except AccountBlocked as e:
            err = self._block(e)
        except QuotaExhausted as e:
            err = str(e)
            log.warning(err)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            log.exception("live scan failed")
        self.store.log_scan("live", n_fx, n_c, n_a, self.api.calls - calls0, self.api.remaining, err)
        return {"fixtures": n_fx, "candidates": n_c, "alerts": n_a, "insights": n_i, "error": err}
