"""Second opinion for /analyze N full: things the odds might have missed.

Gathers lineups, injuries/suspensions, squad market values and season xG for both teams, and
flags where they disagree with the market. The flags are shown next to the analysis and logged:
they never change the prices, because an unproven signal mixed into the price makes it worse
(see the README backtests). Once enough flagged matches are logged, check whether they line up
with real market mistakes before trusting them more.

Request cost (first time): lineups 1 + team stats 2 + injuries 2 + squads 2 = 7.
Squads are cached 7 days, team stats and injuries 6 hours, so a repeat costs ~1.
"""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field

from .statsapi import BudgetExhausted, SMatch, StatsApi, StatsApiError
from .store import Store

log = logging.getLogger(__name__)

XG_GAP = 0.35          # per-side xG disagreement worth flagging
KEY_RANK = 5           # a player in the top-N squad market values counts as a key player
HOME_ADV = 1.08


@dataclass
class TeamCtx:
    name: str
    season: dict | None = None            # team stats (season totals)
    absent: list[dict] = field(default_factory=list)   # {name, reason, key, value}
    benched_keys: list[str] = field(default_factory=list)
    formation: str | None = None
    xg_for_pg: float | None = None
    xg_against_pg: float | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class Context:
    home: TeamCtx
    away: TeamCtx
    lineup_type: str | None = None
    lineup_confirmed: bool | None = None
    alt_xg: tuple[float, float] | None = None
    flags: list[str] = field(default_factory=list)


def _cached(store: Store, key: str, hours: float, fetch):
    hit = store.cache_get(key, hours)
    if hit is not None:
        return hit
    data = fetch()
    store.set_latest(key, data)
    return data


def _value(p: dict) -> float:
    v = p.get("market_value")
    if isinstance(v, dict):
        v = v.get("value") or v.get("amount")
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def gather(api: StatsApi, store: Store, m: SMatch) -> Context:
    ctx = Context(TeamCtx(m.home), TeamCtx(m.away))

    # lineups (1 request; changes close to kick-off, cache 20 min)
    lineup = None
    try:
        lineup = _cached(store, f"sa:lineups:{m.id}", 0.33, lambda: api.lineups(m.id))
        ctx.lineup_type, ctx.lineup_confirmed = lineup.get("type"), lineup.get("confirmed")
    except (StatsApiError, BudgetExhausted) as e:
        ctx.home.errors.append(f"lineups unavailable ({getattr(e, 'code', '') or e})")

    for side, tid, tc in (("home", m.home_id, ctx.home), ("away", m.away_id, ctx.away)):
        if not tid:
            tc.errors.append("no team id")
            continue
        # season stats (xG for/against, form)
        if m.season_id:
            try:
                st = _cached(store, f"sa:teamstats:{tid}:{m.season_id}", 6, lambda: api.team_stats(tid, m.season_id))
                tc.season = st
                n = st.get("xg_matches") or st.get("matches_played")
                if n and st.get("expected_goals_for") is not None:
                    tc.xg_for_pg = float(st["expected_goals_for"]) / n
                    tc.xg_against_pg = float(st["expected_goals_against"]) / n
            except (StatsApiError, BudgetExhausted) as e:
                tc.errors.append(f"season stats unavailable ({getattr(e, 'code', '') or e})")
        # injuries / suspensions (names and "key player" status come from the squad list)
        out_ids: dict[str, str] = {}
        try:
            inj = _cached(store, f"sa:injuries:{tid}", 6, lambda: api.injuries(tid))
            for i in inj.get("injuries") or []:
                if i.get("active", True):
                    out_ids[str(i.get("player_id"))] = f"injured: {i.get('reason') or i.get('status') or '?'}"
            for sus in inj.get("suspensions") or []:
                if sus.get("active", True):
                    why = str(sus.get("reason") or "").replace("_", " ")
                    out_ids[str(sus.get("player_id"))] = f"suspended ({why})" if why else "suspended"
        except (StatsApiError, BudgetExhausted) as e:
            tc.errors.append(f"injuries unavailable ({getattr(e, 'code', '') or e})")
        starters = set()
        if lineup and isinstance(lineup.get(side), dict):
            tc.formation = lineup[side].get("formation")
            starters = {str(p.get("id")) for p in lineup[side].get("starting_xi") or []}
        rank, names, ranked = {}, {}, []
        if out_ids or (lineup and lineup.get("confirmed") and starters):
            try:
                squad = _cached(store, f"sa:squad:{tid}", 24 * 7, lambda: api.team_players(tid))
                ranked = sorted(squad, key=_value, reverse=True) if any(_value(p) for p in squad) else []
                rank = {str(p.get("id")): i + 1 for i, p in enumerate(ranked)}
                names = {str(p.get("id")): p.get("name") for p in squad}
            except (StatsApiError, BudgetExhausted) as e:
                tc.errors.append(f"squad unavailable ({getattr(e, 'code', '') or e})")
        for pid, why in out_ids.items():
            r = rank.get(pid)
            tc.absent.append({"name": names.get(pid) or pid, "reason": why, "key": bool(r and r <= KEY_RANK), "rank": r})
        if lineup and lineup.get("confirmed") and starters and lineup.get("type") != "predicted":
            for p in ranked[:3]:
                pid = str(p.get("id"))
                if pid not in starters and pid not in out_ids:
                    tc.benched_keys.append(p.get("name", pid))
    return ctx


def compare(ctx: Context, market_xg: tuple[float, float] | None) -> Context:
    """Season-xG second opinion vs the market, plus absences: produce flags (never prices)."""
    h, a = ctx.home, ctx.away
    if None not in (h.xg_for_pg, h.xg_against_pg, a.xg_for_pg, a.xg_against_pg):
        ctx.alt_xg = (round((h.xg_for_pg + a.xg_against_pg) / 2 * HOME_ADV, 2),
                      round((a.xg_for_pg + h.xg_against_pg) / 2 / HOME_ADV, 2))
    if market_xg and ctx.alt_xg:
        for i, (team, mk, alt) in enumerate(((h.name, market_xg[0], ctx.alt_xg[0]), (a.name, market_xg[1], ctx.alt_xg[1]))):
            if alt - mk >= XG_GAP:
                ctx.flags.append(f"Season xG says {team} should create more ({alt:.2f}) than the odds assume ({mk:.2f})")
            elif mk - alt >= XG_GAP:
                ctx.flags.append(f"Odds expect more from {team} ({mk:.2f}) than their season xG ({alt:.2f})")
    for tc in (h, a):
        keys = [x for x in tc.absent if x["key"]]
        if keys:
            ctx.flags.append(f"{tc.name} missing key player(s): " + ", ".join(f"{x['name']} ({x['reason']})" for x in keys))
        if tc.benched_keys:
            ctx.flags.append(f"{tc.name} top-value player(s) not starting: " + ", ".join(tc.benched_keys))
        form = (tc.season or {}).get("form") or ""
        if len(form) >= 5 and (form[-5:] in ("WWWWW", "LLLLL") or form[:5] in ("WWWWW", "LLLLL")):
            ctx.flags.append(f"{tc.name} on a streak: form {form[:5]}")
    return ctx


def format_context(ctx: Context, market_xg: tuple[float, float] | None) -> str:
    e = html.escape
    lines = ["<b>🔍 Second opinion</b> <i>(shown, not priced in)</i>"]
    if ctx.lineup_type:
        lines.append(f"Lineups: {e(str(ctx.lineup_type))}{' ✅ confirmed' if ctx.lineup_confirmed else ''}"
                     + (f" · {e(ctx.home.formation or '?')} v {e(ctx.away.formation or '?')}"
                        if ctx.home.formation or ctx.away.formation else ""))
    for tc in (ctx.home, ctx.away):
        s = tc.season or {}
        bits = []
        if s.get("position"):
            bits.append(f"#{s['position']} in league")
        if s.get("form"):
            bits.append(f"form {s['form'][:5]}")
        if tc.xg_for_pg is not None:
            bits.append(f"season xG {tc.xg_for_pg:.2f} for / {tc.xg_against_pg:.2f} against per game")
        if tc.absent:
            bits.append("out: " + ", ".join(f"{x['name']}{' ⭐' if x['key'] else ''}" for x in tc.absent[:6]))
        lines.append(f"• <b>{e(tc.name)}</b>: " + (e(" · ".join(bits)) if bits else "no data"))
        for err in tc.errors:
            lines.append(f"   <i>{e(err)}</i>")
    if market_xg and ctx.alt_xg:
        lines.append(f"Pre-match xG: odds {market_xg[0]:.2f}–{market_xg[1]:.2f} vs season form "
                     f"{ctx.alt_xg[0]:.2f}–{ctx.alt_xg[1]:.2f}")
    if ctx.flags:
        lines.append("<b>⚠️ Possible things the market missed</b>")
        lines += [f"• {e(f)}" for f in ctx.flags]
    else:
        lines.append("✅ No disagreement found: the odds look consistent with form, lineups and absences.")
    return "\n".join(lines)


def format_omens(ctx: Context) -> list[str]:
    """Shakuna: lineups, absences, players left out."""
    e = html.escape
    out = []
    if ctx.lineup_type:
        out.append(f"Lineups {e(str(ctx.lineup_type))}{' ✅ confirmed' if ctx.lineup_confirmed else ''}"
                   + (f" · {e(ctx.home.formation or '?')} v {e(ctx.away.formation or '?')}"
                      if ctx.home.formation or ctx.away.formation else ""))
    for tc in (ctx.home, ctx.away):
        if tc.absent:
            out.append(f"{e(tc.name)} without: " + ", ".join(
                f"{e(str(x['name']))}{' ⭐' if x['key'] else ''} – {e(x['reason'])}" for x in tc.absent[:6]))
        if tc.benched_keys:
            out.append(f"{e(tc.name)} leave out top-value: " + ", ".join(e(n) for n in tc.benched_keys))
        out += [f"<i>{e(err)}</i>" for err in tc.errors if "injur" in err or "squad" in err or "lineup" in err]
    if not out:
        out.append("No absences or surprises seen.")
    return out


def format_memory(ctx: Context, market_xg: tuple[float, float] | None) -> list[str]:
    """Smriti: league position, form and season xG against what the odds assume."""
    e = html.escape
    out = []
    for tc in (ctx.home, ctx.away):
        s = tc.season or {}
        bits = []
        if s.get("position"):
            bits.append(f"#{s['position']}")
        if s.get("form"):
            bits.append(f"form {s['form'][:5]}")
        if tc.xg_for_pg is not None:
            bits.append(f"xG {tc.xg_for_pg:.2f} for / {tc.xg_against_pg:.2f} against per game")
        out.append(f"{e(tc.name)}: " + (e(" · ".join(bits)) if bits else "no season data"))
    if market_xg and ctx.alt_xg:
        out.append(f"Odds expected {market_xg[0]:.2f}–{market_xg[1]:.2f}; season form says "
                   f"{ctx.alt_xg[0]:.2f}–{ctx.alt_xg[1]:.2f}")
    return out
