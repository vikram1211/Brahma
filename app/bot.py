"""Telegram command bot on top of TheStatsAPI: spends requests only when you ask.

Commands (only from TELEGRAM_CHAT_ID):
  /today            today's matches                                1 request (+1 once for league names)
  /live             matches in play now, numbered                  1 request
  /analyze 2        full in-play analysis of match #2 from the     2-3 requests per match
  /analyze 1 3      last /live (or /today) list                    (pre-match odds are cached)
  /usage            requests left (no request)
  /help
"""
from __future__ import annotations

import html
import logging
import re
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from . import context as ctxmod
from . import mystic
from . import insights as ins
from . import pricing, scanner
from .apifootball import Fixture
from .config import Settings
from .statsapi import BudgetExhausted, SMatch, StatsApi, StatsApiError, parse_live_stats, parse_match, parse_odds
from .store import Store

log = logging.getLogger(__name__)
DEFAULT_XG = (1.45, 1.15)
MAX_PER_COMMAND = 5


def _int_id(match_id: str) -> int:
    return zlib.crc32(match_id.encode()) & 0x7FFFFFFF


class Bot:
    def __init__(self, s: Settings, api: StatsApi, store: Store, send, prophecy=None):
        self.s, self.api, self.store, self.send = s, api, store, send
        self.prophecy = prophecy
        self.tz = ZoneInfo(s.timezone)
        self.last_list: list[SMatch] = []
        self.comp_names: dict[str, str] | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------ helpers
    def _usage_line(self) -> str:
        left = self.api.quota_remaining
        return f"<i>StatsAPI requests left: {left if left is not None else '?'} (used {self.api.calls} since restart)</i>"

    def _comp(self, cid) -> str:
        if self.comp_names is None:
            cached = self.store.get_latest("statsapi_competitions")["data"]
            if cached:
                self.comp_names = cached
            else:
                self.comp_names = {}
                try:
                    body = self.api.competitions()
                    self.comp_names = {str(c.get("id")): c.get("name", "") for c in body.get("data", [])}
                    self.store.set_latest("statsapi_competitions", self.comp_names)
                except (StatsApiError, BudgetExhausted, httpx.HTTPError) as e:
                    log.warning("competition names unavailable: %s", e)
        return self.comp_names.get(str(cid), "") if cid else ""

    def _local(self, iso: str) -> str:
        try:
            return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(self.tz).strftime("%H:%M")
        except ValueError:
            return "?"

    # ------------------------------------------------------------ commands
    def handle(self, text: str) -> str:
        cmd, *args = (text or "").strip().split()
        cmd = cmd.split("@")[0].lower()
        with self._lock:
            try:
                if cmd in ("/start", "/help"):
                    return self.help()
                if cmd == "/usage":
                    return self._usage_line()
                if cmd == "/prophecy":
                    return self.prophecy() if self.prophecy else "The prophecy is not available here."
                if cmd == "/today":
                    return self.today()
                if cmd == "/live":
                    return self.live()
                if cmd in ("/analyze", "/analyse", "/a"):
                    return self.analyze(args)
                return "Unknown command. " + self.help()
            except BudgetExhausted as e:
                return f"⛔ {html.escape(str(e))}. Not spending any more."
            except StatsApiError as e:
                return f"⚠️ StatsAPI error: {html.escape(str(e))}\n{self._usage_line()}"
            except httpx.HTTPError as e:
                return f"⚠️ Network error: {html.escape(str(e))}"

    def help(self) -> str:
        return ("<b>Brahma: commands</b>\n"
                "/prophecy: Brahma's view of today's matches (free, no requests)\n"
                "/today: today's matches (1 request)\n"
                "/live: matches in play now, numbered (1 request)\n"
                "/analyze 2: analyse match #2 from the last list (2–3 requests each, max 5 per command)\n"
                "/analyze 2 full: also lineups, injuries, key players, season xG and form, and flags where they "
                "disagree with the odds (~5–7 more the first time, cached after)\n"
                "/usage: requests left (free)\n\n" + self._usage_line())

    def today(self) -> str:
        day = datetime.now(self.tz).strftime("%Y-%m-%d")
        rows = [parse_match(m) for m in self.api.matches(day, day)]
        rows.sort(key=lambda m: m.utc_date)
        self.last_list = rows
        if not rows:
            return f"No matches found for {day}.\n{self._usage_line()}"
        lines = [f"<b>📅 Today ({day}): {len(rows)} matches</b>"]
        for i, m in enumerate(rows[:60], 1):
            live = "🔴 " if m.status == "live" else ("✅ " if m.status == "finished" else "")
            score = f" {m.home_goals}-{m.away_goals}" if m.home_goals is not None and m.status != "scheduled" else ""
            odds = "" if m.odds_available or m.live_odds_available else " <i>(no odds)</i>"
            comp = self._comp(m.competition_id)
            lines.append(f"{i}. {live}{self._local(m.utc_date)} {html.escape(m.label)}{score}"
                         f"{' · ' + html.escape(comp) if comp else ''}{odds}")
        if len(rows) > 60:
            lines.append(f"… and {len(rows) - 60} more")
        lines += ["", "Send /analyze N for a match that is in play (🔴).", self._usage_line()]
        return "\n".join(lines)

    def live(self) -> str:
        rows = [parse_match(m) for m in self.api.live_matches()]
        # matches with live odds first: those can be priced
        rows.sort(key=lambda m: (not m.live_odds_available, m.utc_date))
        self.last_list = rows
        if not rows:
            return f"No matches in play right now.\n{self._usage_line()}"
        lines = [f"<b>🔴 In play now: {len(rows)}</b>"]
        for i, m in enumerate(rows[:50], 1):
            score = f"{m.home_goals}-{m.away_goals}" if m.home_goals is not None else ""
            odds = " 💹" if m.live_odds_available else ""
            comp = self._comp(m.competition_id)
            lines.append(f"{i}. {html.escape(m.label)} {score}{odds}{' · ' + html.escape(comp) if comp else ''}")
        lines += ["", "💹 = live odds available (full value analysis). Send /analyze N (e.g. /analyze 1 4).",
                  self._usage_line()]
        return "\n".join(lines)

    def analyze(self, args: list[str]) -> str:
        if not self.last_list:
            return "Send /live first, then /analyze N with a number from that list."
        full = any(a.lower() in ("full", "f", "deep") for a in args)
        nums = []
        for a in args:
            for p in re.split(r"[,\s]+", a):
                if p.isdigit():
                    nums.append(int(p))
        if not nums:
            return "Which match? e.g. /analyze 2 or /analyze 1 3"
        nums = nums[:MAX_PER_COMMAND]
        out = []
        for n in nums:
            if not 1 <= n <= len(self.last_list):
                out.append(f"#{n}: not in the last list ({len(self.last_list)} matches).")
                continue
            out.append(self.analyze_match(self.last_list[n - 1], full=full, idx=n))
        return "\n\n".join(out) + "\n\n" + self._usage_line()

    # ------------------------------------------------------------ analysis
    def _prematch_xg(self, m: SMatch) -> tuple[tuple[float, float] | None, str]:
        fid = _int_id(m.id)
        cached = self.store.get_fixture_xg(fid)
        if cached:
            return cached, "pre-match xG (cached)"
        if not m.odds_available:
            return None, "no pre-match odds"
        try:
            ob = parse_odds(self.api.odds(m.id), "last_seen")
        except StatsApiError as e:
            return None, f"pre-match odds unavailable ({e.code or e.status})"
        fair, src = scanner.fair_probabilities(ob, self.s.sharp_bookmakers)
        targets = {k: v for k, v in fair.items()
                   if k in ("home", "draw", "away") or (k.startswith("over") and float(k[4:]) % 1 == 0.5)}
        if not all(k in targets for k in ("home", "draw", "away")):
            return None, "pre-match odds incomplete"
        hx, ax, _ = pricing.fit_xg(targets)
        self.store.save_fixture_xg(fid, m.label, str(m.competition_id), m.utc_date, "pre", hx, ax)
        return (hx, ax), f"pre-match xG from closing odds ({src.get('home', '?')})"

    def analyze_match(self, m: SMatch, full: bool = False, idx: int | None = None) -> str:
        e = html.escape
        try:
            state = parse_live_stats(self.api.live_stats(m.id))
        except StatsApiError as err:
            if err.status == 409:
                return f"<b>{e(m.label)}</b>: not in play right now (no live stats)."
            raise
        xg, xg_src = self._prematch_xg(m)
        estimate = xg is None
        xg = xg or DEFAULT_XG
        lob = None
        if m.live_odds_available:
            try:
                lob = parse_odds(self.api.live_odds(m.id), "live")
            except StatsApiError as err:
                lob = None
                xg_src += f"; live odds unavailable ({err.code or err.status})"
        minute = state.minute or 1
        status = "HT" if str(state.period or "").upper() in ("HT", "HALFTIME", "HALF_TIME") else ("1H" if minute <= 45 else "2H")
        fx = Fixture(id=_int_id(m.id), kickoff=m.utc_date, status=status, minute=minute, league_id=0,
                     league=self._comp(m.competition_id) or "", country="", season=None, home_id=0, home=m.home,
                     away_id=0, away=m.away, home_goals=state.home_goals, away_goals=state.away_goals,
                     red_home=state.live.red_home or 0, red_away=state.live.red_away or 0)
        priced, notes = scanner.live_price(fx, state.live, xg)

        tot = state.home_goals + state.away_goals
        lines = [f"<b>🔴 {e(m.label)}: {state.home_goals}-{state.away_goals}, {minute}'</b>"
                 + (f"\n{e(fx.league)}" if fx.league else "")]

        # 🌕 Artha: the market
        artha = [f"Before kick-off the odds saw {xg[0]:.2f}–{xg[1]:.2f} expected goals"
                 f" ({e(xg_src)}{', default guess: low confidence' if estimate else ''})"]
        keys = ["home", "draw", "away", f"over{tot + 0.5:g}", f"under{tot + 0.5:g}",
                f"over{tot + 1.5:g}", f"under{tot + 1.5:g}", "btts_yes", "btts_no"]
        best_row = None  # (ev, key, odds, book)
        for k in keys:
            p = priced.prob(k)
            if p is None or p < 0.005 or p > 0.995:
                continue  # already settled (e.g. BTTS once both teams have scored)
            best = max(lob.prices[k].items(), key=lambda kv: kv[1]) if lob and lob.prices.get(k) else None
            label = scanner.pretty_selection(k, m.home, m.away)
            if best:
                ev = priced.ev(k, scanner.effective_odds(best[0], best[1], self.s))[0]
                comm = " (after commission)" if "exchange" in best[0].lower() else ""
                artha.append(f"• {e(label)}: {p*100:.0f}% (fair {1/p:.2f}) | {best[1]:.2f} {e(best[0])} "
                             f"→ EV {ev*100:+.1f}%{comm}")
                if best_row is None or ev > best_row[0]:
                    best_row = (ev, k, best[1], best[0])
            else:
                artha.append(f"• {e(label)}: {p*100:.0f}% (fair {1/p:.2f})")
        if not lob:
            artha.append("<i>no live odds: probabilities only</i>")
        lines.append(mystic.FACE["artha"] + "\n" + "\n".join(artha))

        # ⚔️ Yuddha: the battle
        yuddha = []
        order = ["expected_goals", "total_shots", "shots_on_target", "big_chances", "dangerous_attacks",
                 "ball_possession", "corner_kicks", "red_cards"]
        show = []
        for k, (h, a) in sorted(state.stats.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99):
            if h is None or (k not in order and len(show) >= 6):
                continue
            fmt = (lambda v: f"{v:.0f}%" if "possession" in k else (f"{v:.2f}" if v % 1 else f"{v:.0f}"))
            show.append(f"{k.replace('_', ' ')} {fmt(h)}–{fmt(a)}")
        if show:
            yuddha.append(" · ".join(show[:8]))
        if state.live.xg_is_proxy and state.live.xg_home is not None:
            yuddha.append(f"xG estimated from shots: {state.live.xg_home:.2f}–{state.live.xg_away:.2f}")
        yuddha.append(f"Still to come: {priced.rem_home:.2f}–{priced.rem_away:.2f} goals")
        live_ins = ins.live_insights(fx, state.live, lob or scanner.OddsBook(0), priced, self.s)
        for i in live_ins:
            yuddha.append(f"🔥 {e(i.reason)}")
        lines.append(mystic.FACE["yuddha"] + "\n" + "\n".join(yuddha))

        # 🔮 Shakuna and 📜 Smriti: only awake on /analyze N full
        ctx = None
        market_xg = None if estimate else xg
        if full:
            ctx = ctxmod.compare(ctxmod.gather(self.api, self.store, m), market_xg)
            self.store.log_second_opinion(m.id, m.label, minute, f"{state.home_goals}-{state.away_goals}",
                                          market_xg, ctx.alt_xg, ctx.flags)
            lines.append(mystic.FACE["shakuna"] + "\n" + "\n".join(ctxmod.format_omens(ctx)))
            lines.append(mystic.FACE["smriti"] + "\n" + "\n".join(ctxmod.format_memory(ctx, market_xg)))
        else:
            hint = mystic.SLEEPING.format(n=idx or "N")
            lines.append(mystic.FACE["shakuna"] + " · " + hint)
            lines.append(mystic.FACE["smriti"] + " · " + hint)

        # 🪷 Brahma's vision
        vision = []
        cands = scanner.live_candidates(fx, state.live, lob, xg, self.s, xg_is_estimate=estimate) if lob else []
        top = None
        if cands:
            c = cands[0]
            top = (c.selection, c.ev, c.flag, c.odds, c.bookmaker)
        elif best_row:
            top = (best_row[1], best_row[0], "-", best_row[2], best_row[3])
        if top:
            sel, ev, flag, odds, book = top
            sc = mystic.brahma_score(
                sel, ev, flag, xg_live=(state.live.xg_home, state.live.xg_away),
                goals=(state.home_goals, state.away_goals), xg_is_proxy=state.live.xg_is_proxy,
                prematch_estimated=estimate, home=m.home, away=m.away, omen_flags=ctx.flags if ctx else None)
            label = e(scanner.pretty_selection(sel, m.home, m.away))
            if flag == "VALUE":
                stake = cands[0].stake_pct
                vision.append(f"✅ <b>{label} @ {odds:.2f}</b> ({e(book)}), EV {ev*100:+.1f}%, "
                              f"stake {stake:.2f}% of bankroll")
            elif flag == "CHECK":
                vision.append(f"⚠️ {label} @ {odds:.2f} ({e(book)}) shows EV {ev*100:+.1f}%: too good, verify the price first")
            else:
                vision.append(f"No value. Closest: {label} @ {odds:.2f} ({e(book)}), EV {ev*100:+.1f}%")
            vision.append(mystic.format_score(sc))
            for c in cands[1:3]:
                vision.append(f"also {c.flag.lower()}: {e(scanner.pretty_selection(c.selection, m.home, m.away))} "
                              f"@ {c.odds:.2f}, EV {c.ev*100:+.1f}%")
        else:
            vision.append("No live prices to judge against: probabilities only.")
        if ctx and ctx.flags:
            vision.append("<b>The omens warn</b>\n" + "\n".join(f"• {e(f)}" for f in ctx.flags))
        lines.append(mystic.FACE["vision"] + "\n" + "\n".join(vision))
        return "\n\n".join(lines)


# ------------------------------------------------------------------ Telegram long polling
class TelegramPoller:
    def __init__(self, token: str, chat_id: str, bot: Bot, transport: httpx.BaseTransport | None = None):
        self.token, self.chat_id, self.bot = token, str(chat_id), bot
        self.offset = None
        self._c = httpx.Client(timeout=70, transport=transport)
        self.stop = False

    def _api(self, method: str, **params):
        r = self._c.post(f"https://api.telegram.org/bot{self.token}/{method}", json=params)
        return r.json()

    def reply(self, text: str):
        # Telegram caps messages at 4096 characters
        chunks, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > 3900:
                chunks.append(cur)
                cur = ""
            cur += line + "\n"
        chunks.append(cur)
        for ch in chunks:
            if ch.strip():
                self._api("sendMessage", chat_id=self.chat_id, text=ch, parse_mode="HTML",
                          disable_web_page_preview=True)

    def poll_once(self, timeout: int = 50):
        params = {"timeout": timeout, "allowed_updates": ["message"]}
        if self.offset is not None:
            params["offset"] = self.offset
        res = self._api("getUpdates", **params)
        for upd in res.get("result", []):
            self.offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) != self.chat_id:
                continue  # ignore anyone else
            text = msg.get("text") or ""
            if text.startswith("/"):
                self.reply(self.bot.handle(text))

    def run_forever(self):
        try:
            self._api("deleteWebhook")
            self._api("setMyCommands", commands=[
                {"command": "today", "description": "Today's matches (1 request)"},
                {"command": "live", "description": "Matches in play now (1 request)"},
                {"command": "analyze", "description": "Analyse match N from the last list"},
                {"command": "prophecy", "description": "Brahma's view of today (free)"},
                {"command": "usage", "description": "Requests left"},
                {"command": "help", "description": "Help"},
            ])
        except httpx.HTTPError as e:
            log.warning("Telegram setup failed: %s", e)
        while not self.stop:
            try:
                self.poll_once()
            except Exception as e:  # noqa: BLE001
                log.warning("Telegram polling error: %s", e)
                time.sleep(5)
