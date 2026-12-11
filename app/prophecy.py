"""Brahma's morning prophecy: one Telegram message about the day ahead.

Built only from the free pre-match board (football-data.co.uk + ESPN when reachable), so it
costs no TheStatsAPI requests. Sent daily at PROPHECY_TIME (your timezone) and on /prophecy.
"""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import mystic
from .config import Settings
from .scanner import pretty_selection
from .store import Store


def _ko(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def build(store: Store, s: Settings, now: datetime | None = None, hours: float = 24) -> str:
    e = html.escape
    tz = ZoneInfo(s.timezone)
    now = now or datetime.now(timezone.utc)
    latest = store.get_latest("today")
    board = (latest["data"] or {}).get("priced") or []
    soon = [b for b in board if (k := _ko(b.get("kickoff", ""))) and now <= k <= now + timedelta(hours=hours)]
    leagues = {b.get("league") for b in soon}
    day = now.astimezone(tz).strftime("%a %d %b")
    lines = [f"🌅 <b>Brahma's prophecy · {day}</b>",
             f"<i>{len(soon)} matches in the next {hours:.0f} hours across {len(leagues)} leagues.</i>"]

    def when(b):
        k = _ko(b["kickoff"])
        return k.astimezone(tz).strftime("%H:%M") if k else "?"

    # ✅ value, scored
    vals = []
    for b in soon:
        for c in b.get("best") or []:
            if c.get("flag") == "VALUE":
                sc = mystic.brahma_score(c["selection"], c["ev"], "VALUE", xg_live=None, goals=(0, 0),
                                         xg_is_proxy=False, prematch_estimated=False,
                                         home=b["match"].split(" v ")[0], away=b["match"].split(" v ")[-1])
                vals.append((sc.value, b, c, sc))
    vals.sort(key=lambda v: -v[0])
    lines.append("\n✅ <b>Value the market left open</b>")
    if vals:
        for _, b, c, sc in vals[:6]:
            h, a = (b["match"].split(" v ", 1) + [""])[:2]
            lines.append(f"• {when(b)} {e(b['match'])}: <b>{e(pretty_selection(c['selection'], h, a))} @ {c['odds']:.2f}</b>"
                         f" ({e(c['bookmaker'])}), EV {c['ev']*100:+.1f}% · {sc.petals} {sc.value}")
    else:
        lines.append("<i>None today. The prices are fair: patience is also a position.</i>")

    ins = [(b, i) for b in soon for i in b.get("insights") or []]
    strong = sorted((x for x in ins if x[1]["kind"] == "strong"), key=lambda x: -x[1]["prob"])[:5]
    if strong:
        lines.append("\n💪 <b>Most likely outcomes</b> <i>(likely, not value)</i>")
        for b, i in strong:
            price = f" @ {i['odds']:.2f}, EV {i['ev']*100:+.1f}%" if i.get("odds") else ""
            lines.append(f"• {when(b)} {e(b['match'])}: {e(i['label'])} {i['prob']*100:.0f}%{price}")
    watch = sorted((x for x in ins if x[1]["kind"] == "near_value"), key=lambda x: -(x[1]["ev"] or -1))[:4]
    if watch:
        lines.append("\n👀 <b>Watch these prices</b>")
        for b, i in watch:
            lines.append(f"• {when(b)} {e(b['match'])}: {e(i['label'])} @ {i['odds']:.2f} · {e(i['reason'])}")
    movers = [x for x in ins if x[1]["kind"] == "mover"][:4]
    if movers:
        lines.append("\n📈 <b>The market is moving</b>")
        for b, i in movers:
            lines.append(f"• {e(b['match'])}: {e(i['label'])} · {e(i['reason'])}")
    src = (latest["data"] or {}).get("source", "")
    lines.append(f"\n<i>Seen through {e(src) or 'the pre-match board'} at {e(str(latest['ts'])[:16])} UTC. "
                 "Prices move: check before acting. In play, ask /live.</i>")
    return "\n".join(lines)


def seconds_until(hhmm: str, tz_name: str, now: datetime | None = None) -> float:
    tz = ZoneInfo(tz_name)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    h, m = (int(x) for x in hhmm.split(":"))
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()
