"""Free data engine: ESPN (fixtures, live state, DraftKings odds, results history) +
football-data.co.uk (more bookmakers, Betfair Exchange, xG) + our own team model.

Same interface as engine.Engine: scan_prematch(), scan_live(), live_window_open().
"""
from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone

from . import insights as ins
from . import scanner
from .alerts import Notifier
from .config import Settings
from .engine import Engine
from .free import espn as E
import zlib

from .apifootball import Fixture
from .free.footballdata import DIV_NAMES, FootballData, previous_seasons
from .free.names import match_fixture
from .model.dixon_coles import LeagueModel
from .store import Store

log = logging.getLogger(__name__)
DEFAULT_XG = (1.45, 1.15)


class FreeEngine(Engine):
    def __init__(self, s: Settings, store: Store, notifier: Notifier,
                 espn: E.Espn | None = None, fd: FootballData | None = None):
        # no API-Football client in free mode
        self.s, self.store, self.notifier, self.api = s, store, notifier, None
        self.espn = espn or E.Espn(cache_dir=f"{s.cache_dir}/espn")
        self.fd = fd or FootballData(cache_dir=f"{s.cache_dir}/footballdata")
        self.kickoffs: dict[str, list[datetime]] | None = None   # slug -> watched kickoffs
        self.paused_until = None
        self.pause_reason = None
        self.models: dict[str, tuple[date, LeagueModel | None]] = {}
        # DraftKings live spreads/totals settle on the full-match score
        self.s.live_ah_rest_of_match = False
        self.espn_off_until: datetime | None = None   # back off when ESPN refuses every request

    # ------------------------------------------------------------ model
    def model_for(self, slug: str) -> LeagueModel | None:
        today = datetime.now(timezone.utc).date()
        cached = self.models.get(slug)
        if cached and cached[0] == today:
            return cached[1]
        model = None
        try:
            rows = self.espn.history(slug, self.s.history_months)
            div = E.LEAGUES.get(slug, ("", None))[1]
            if div:
                self._add_xg(rows, div)
            for r in rows:  # model keys = ESPN team ids (stable across seasons and names)
                r["home_name"], r["away_name"] = r["home"], r["away"]
                r["home"], r["away"] = r["home_id"], r["away_id"]
            if len(rows) >= 40:
                model = LeagueModel().fit(rows, ref_date=today)
        except Exception as e:  # noqa: BLE001
            log.warning("model fit failed for %s: %s", slug, e)
        self.models[slug] = (today, model)
        return model

    def _add_xg(self, rows: list[dict], div: str):
        """Attach football-data match xG to ESPN results (same date, fuzzy team names)."""
        try:
            fd_rows = [r for r in self.fd.results(div, previous_seasons(2)) if r.get("hxg") is not None]
        except Exception as e:  # noqa: BLE001
            log.warning("football-data xG for %s unavailable: %s", div, e)
            return
        by_date: dict[str, list[dict]] = {}
        for r in fd_rows:
            by_date.setdefault(r["date"], []).append(r)
        hits = 0
        for r in rows:
            m = match_fixture(r["home"], r["away"], by_date.get(r["date"], []), key=lambda c: (c["home"], c["away"]))
            if m:
                r["hxg"], r["axg"] = m["hxg"], m["axg"]
                hits += 1
        log.info("xG attached to %d/%d %s matches", hits, len(rows), div)

    # ------------------------------------------------------------ helpers
    def _fd_fixtures(self):
        try:
            return self.fd.fixtures()
        except Exception as e:  # noqa: BLE001
            log.warning("football-data fixtures unavailable: %s", e)
            return []

    def _merge_fd(self, ev: E.EspnEvent, fd_fx: list) -> int:
        """Add football-data bookmaker prices for the same match. Returns number of books added."""
        ko = ev.fixture.kickoff[:10]
        same_day = [f for f in fd_fx if abs((date.fromisoformat(f.kickoff[:10]) - date.fromisoformat(ko)).days) <= 1]
        m = match_fixture(ev.fixture.home, ev.fixture.away, same_day)
        if not m:
            return 0
        m.matched = True
        books = set()
        for key, prices in m.odds.prices.items():
            for book, o in prices.items():
                ev.odds.add(key, book, o)
                books.add(book)
        return len(books)

    def _dates(self) -> list[str]:
        now = datetime.now(timezone.utc)
        return [(now + timedelta(days=i)).strftime("%Y%m%d") for i in range(2)]

    def live_window_open(self, now: datetime | None = None, slug: str | None = None) -> bool:
        if self.kickoffs is None:
            return True
        now = now or datetime.now(timezone.utc)
        slugs = [slug] if slug else list(self.kickoffs)
        return any(k - timedelta(minutes=5) <= now <= k + timedelta(minutes=135)
                   for sl in slugs for k in self.kickoffs.get(sl, []))

    # ------------------------------------------------------------ pre-match
    def scan_prematch(self) -> dict:
        calls0 = self.espn.calls + self.fd.calls
        n_fx = n_c = n_a = n_i = 0
        err = None
        board, found = [], []
        kickoffs: dict[str, list[datetime]] = {}
        try:
            fd_fx = self._fd_fixtures()
            now = datetime.now(timezone.utc)
            horizon = now + timedelta(hours=self.s.prematch_window_hours)
            total = 0
            espn_ok = espn_fail = 0
            espn_on = not (self.espn_off_until and now < self.espn_off_until)
            for slug in (self.s.espn_leagues if espn_on else []):
                seen = set()
                for d in self._dates():
                    try:
                        events = self.espn.scoreboard(slug, d)
                        espn_ok += 1
                    except Exception as e:  # noqa: BLE001
                        espn_fail += 1
                        log.warning("ESPN %s %s failed: %s", slug, d, e)
                        continue
                    for ev in events:
                        fx = ev.fixture
                        if fx.id in seen:
                            continue
                        seen.add(fx.id)
                        total += 1
                        try:
                            ko = datetime.fromisoformat(fx.kickoff.replace("Z", "+00:00"))
                        except ValueError:
                            continue
                        kickoffs.setdefault(slug, []).append(ko)
                        if fx.status != "NS" or not (now <= ko <= horizon):
                            continue
                        n_fx += 1
                        extra_books = self._merge_fd(ev, fd_fx)
                        model = self.model_for(slug)
                        model_xg = model.predict(fx.home_id, fx.away_id) if model else None
                        xg, cands = scanner.prematch_candidates(fx, ev.odds, self.s, model_xg, self.s.model_weight)
                        fair, _ = scanner.fair_probabilities(ev.odds, self.s.sharp_bookmakers)
                        if xg is None and model_xg:
                            xg = model_xg  # no market odds at all: model only
                        if xg:
                            self.store.save_fixture_xg(fx.id, fx.label, fx.league, fx.kickoff, fx.status, *xg)
                        for sel in self.store.alerted_selections(fx.id):
                            best = max(ev.odds.prices.get(sel, {}).values(), default=None)
                            self.store.update_closing(fx.id, sel, best, round(1 / fair[sel], 3) if sel in fair else None)
                        n_c += len(cands)
                        n_a += self._emit(cands)
                        picks = []
                        if self.s.insights_enabled and xg:
                            prev = self.store.swap_fair(fx.id, fair)
                            picks = ins.prematch_insights(fx, ev.odds, xg, fair, prev, self.s)
                            if model_xg and fair:
                                picks += ins.model_insights(fx, ev.odds, model_xg, fair, self.s)
                            found += picks
                        board.append({"fixture_id": fx.id, "match": fx.label, "league": fx.league,
                                      "kickoff": fx.kickoff, "xg": xg, "model_xg": model_xg,
                                      "books": len({b for v in ev.odds.prices.values() for b in v}),
                                      "fd_books": extra_books,
                                      "best": [asdict(c) for c in cands[:3]],
                                      "insights": [asdict(i) for i in picks]})
            if espn_on and espn_fail and not espn_ok:
                self.espn_off_until = now + timedelta(hours=6)
                log.warning("ESPN refused every request: using football-data only for 6 hours")
            # fallback: football-data fixtures that ESPN didn't give us (ESPN unavailable, or league not on ESPN)
            for f in fd_fx:
                if f.matched:
                    continue
                try:
                    ko = datetime.fromisoformat(f.kickoff)
                except ValueError:
                    continue
                if not (now <= ko <= horizon):
                    continue
                total += 1
                n_fx += 1
                fid = zlib.crc32(f"{f.div}|{f.kickoff[:10]}|{f.home}|{f.away}".encode()) & 0x7FFFFFFF
                fx = Fixture(id=fid, kickoff=f.kickoff, status="NS", minute=None, league_id=0,
                             league=DIV_NAMES.get(f.div, f.div), country="", season=None, home_id=0, home=f.home,
                             away_id=0, away=f.away, home_goals=0, away_goals=0)
                xg, cands = scanner.prematch_candidates(fx, f.odds, self.s)
                fair, _ = scanner.fair_probabilities(f.odds, self.s.sharp_bookmakers)
                if xg:
                    self.store.save_fixture_xg(fx.id, fx.label, fx.league, fx.kickoff, fx.status, *xg)
                for sel in self.store.alerted_selections(fx.id):
                    best = max(f.odds.prices.get(sel, {}).values(), default=None)
                    self.store.update_closing(fx.id, sel, best, round(1 / fair[sel], 3) if sel in fair else None)
                n_c += len(cands)
                n_a += self._emit(cands)
                picks = []
                if self.s.insights_enabled and xg:
                    prev = self.store.swap_fair(fx.id, fair)
                    picks = ins.prematch_insights(fx, f.odds, xg, fair, prev, self.s)
                    found += picks
                board.append({"fixture_id": fx.id, "match": fx.label, "league": fx.league, "kickoff": fx.kickoff,
                              "xg": xg, "model_xg": None, "books": len({b for v in f.odds.prices.values() for b in v}),
                              "fd_books": None, "source": "football-data only",
                              "best": [asdict(c) for c in cands[:3]], "insights": [asdict(i) for i in picks]})
            self.kickoffs = kickoffs
            n_i = self._emit_insights(found)
            board.sort(key=lambda r: r["kickoff"])
            self.store.set_latest("today", {"date": now.strftime("%Y-%m-%d"), "fixtures_total": total,
                                            "priced": board,
                                            "source": ("ESPN + football-data.co.uk" if espn_ok
                                                       else "football-data.co.uk only (ESPN unreachable)")})
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            log.exception("free pre-match scan failed")
        calls = self.espn.calls + self.fd.calls - calls0
        self.store.log_scan("prematch", n_fx, n_c, n_a, calls, None, err)
        return {"fixtures": n_fx, "candidates": n_c, "alerts": n_a, "insights": n_i, "error": err}

    # ------------------------------------------------------------ in-play
    def scan_live(self) -> dict:
        if not self.live_window_open():
            return {"fixtures": 0, "candidates": 0, "alerts": 0, "error": None, "skipped": "no watched match in play"}
        calls0 = self.espn.calls
        n_fx = n_c = n_a = n_i = 0
        err = None
        board, found = [], []
        try:
            for slug in self.s.espn_leagues:
                if not self.live_window_open(slug=slug):
                    continue
                try:
                    events = self.espn.scoreboard(slug)
                except Exception as e:  # noqa: BLE001
                    log.warning("ESPN live %s failed: %s", slug, e)
                    continue
                for ev in events:
                    fx = ev.fixture
                    if not fx.is_live or n_fx >= self.s.max_live_fixtures:
                        continue
                    n_fx += 1
                    stats = None
                    if self.s.live_stats:
                        try:
                            stats = E.parse_summary_stats(self.espn.summary(slug, fx.id), fx.home_id)
                        except Exception as e:  # noqa: BLE001
                            log.warning("ESPN summary %s failed: %s", fx.id, e)
                    xg = self.store.get_fixture_xg(fx.id)
                    if xg is None:
                        model = self.model_for(slug)
                        xg = model.predict(fx.home_id, fx.away_id) if model else None
                    estimate = xg is None
                    xg = xg or DEFAULT_XG
                    cands = scanner.live_candidates(fx, stats, ev.odds, xg, self.s, xg_is_estimate=estimate)
                    n_c += len(cands)
                    n_a += self._emit(cands)
                    picks = []
                    if self.s.insights_enabled:
                        priced, _ = scanner.live_price(fx, stats, xg)
                        picks = ins.live_insights(fx, stats, ev.odds, priced, self.s)
                        found += picks
                    board.append({"fixture_id": fx.id, "match": fx.label, "league": fx.league,
                                  "minute": fx.minute, "status": fx.status,
                                  "score": f"{fx.home_goals}-{fx.away_goals}",
                                  "reds": [fx.red_home, fx.red_away],
                                  "live_xg": [stats.xg_home, stats.xg_away] if stats else None,
                                  "prematch_xg": xg, "best": [asdict(c) for c in cands[:3]],
                                  "insights": [asdict(i) for i in picks]})
            n_i = self._emit_insights(found)
            self.store.set_latest("live", board)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            log.exception("free live scan failed")
        self.store.log_scan("live", n_fx, n_c, n_a, self.espn.calls - calls0, None, err)
        return {"fixtures": n_fx, "candidates": n_c, "alerts": n_a, "insights": n_i, "error": err}
