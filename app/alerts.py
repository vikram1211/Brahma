"""Alert delivery: Telegram (recommended) and/or a Discord webhook."""
from __future__ import annotations

import html
import logging

import httpx

from .config import Settings
from .scanner import Candidate, pretty_selection

log = logging.getLogger(__name__)


def format_alert(c: Candidate, s: Settings) -> str:
    home, away = c.match.split(" v ", 1) if " v " in c.match else (c.match, "")
    sel = pretty_selection(c.selection, home, away)
    head = "🔴 LIVE" if c.mode == "live" else "📅 PRE-MATCH"
    if c.flag == "CHECK":
        head += " ⚠️ CHECK DATA"
    lines = [
        f"<b>{head}: {html.escape(c.match)}</b>",
        html.escape(c.league),
    ]
    if c.mode == "live":
        lines.append(f"⏱ {c.minute}'  score {c.score}")
    elif c.kickoff:
        lines.append(f"Kick-off {c.kickoff[:16].replace('T', ' ')}")
    lines += [
        "",
        f"<b>{html.escape(sel)} @ {c.odds:.2f}</b> ({html.escape(c.bookmaker)})",
        f"Model {c.model_prob*100:.1f}%  ·  fair {c.fair_odds:.2f}  ·  EV {c.ev*100:+.1f}%",
    ]
    if c.flag == "VALUE":
        units = s.bankroll * c.stake_pct / 100
        lines.append(f"Stake {c.stake_pct:.2f}% of bankroll (≈ {units:,.0f})  ·  ¼ Kelly, capped")
    else:
        lines.append("Edge is above the sanity ceiling: probably stale odds, a missed event or a wrong price. No stake.")
    if c.home_xg is not None:
        lines.append(f"Pre-match xG {c.home_xg:.2f}-{c.away_xg:.2f}")
    for n in c.notes[:4]:
        lines.append(f"• {html.escape(n)}")
    if c.mode == "live" and c.market == "ah":
        lines.append("• Asian handicap priced on goals from now; check your book's settlement rule")
    return "\n".join(lines)


class Notifier:
    def __init__(self, s: Settings, transport: httpx.BaseTransport | None = None):
        self.s = s
        self.client = httpx.Client(timeout=15, transport=transport)
        self.sent: list[str] = []  # kept for tests / dry runs

    @property
    def enabled(self) -> bool:
        return bool((self.s.telegram_bot_token and self.s.telegram_chat_id) or self.s.discord_webhook_url)

    def send(self, text: str) -> bool:
        self.sent.append(text)
        ok = False
        if self.s.telegram_bot_token and self.s.telegram_chat_id:
            try:
                r = self.client.post(
                    f"https://api.telegram.org/bot{self.s.telegram_bot_token}/sendMessage",
                    json={"chat_id": self.s.telegram_chat_id, "text": text, "parse_mode": "HTML",
                          "disable_web_page_preview": True})
                ok = r.status_code == 200
                if not ok:
                    log.warning("Telegram send failed: %s %s", r.status_code, r.text[:200])
            except httpx.HTTPError as e:
                log.warning("Telegram error: %s", e)
        if self.s.discord_webhook_url:
            plain = text.replace("<b>", "**").replace("</b>", "**")
            try:
                r = self.client.post(self.s.discord_webhook_url, json={"content": html.unescape(plain)})
                ok = ok or r.status_code in (200, 204)
            except httpx.HTTPError as e:
                log.warning("Discord error: %s", e)
        if not self.enabled:
            log.info("ALERT (no channel configured):\n%s", text)
        return ok
