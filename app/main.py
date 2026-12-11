"""Web service: background scanners + a small dashboard and JSON API."""
from __future__ import annotations

import asyncio
import os
import html
import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse

from .alerts import Notifier
from .apifootball import ApiFootball
from .config import settings
from .engine import Engine
from .scanner import pretty_selection
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
# httpx logs full URLs, and the Telegram URL contains the bot token: keep it out of the logs
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("app")

store = Store(settings.database_path)
notifier = Notifier(settings)
if settings.data_source == "apifootball":
    api = ApiFootball(settings.api_football_key, settings.api_football_base, settings.timezone,
                      reserve=settings.min_requests_reserve)
    engine = Engine(settings, api, store, notifier)
    SOURCE_OK = bool(settings.api_football_key)
else:
    from .free_engine import FreeEngine
    api = None
    engine = FreeEngine(settings, store, notifier)
    SOURCE_OK = True


bot = poller = None
if settings.statsapi_key:
    import threading

    from .bot import Bot, TelegramPoller
    from .statsapi import StatsApi
    import os as _os
    stats_api = StatsApi(settings.statsapi_key, reserve=settings.statsapi_reserve,
                         debug_dir=_os.path.join(_os.path.dirname(settings.database_path) or ".", "statsapi_debug"))
    bot = Bot(settings, stats_api, store, notifier.send, prophecy=lambda: prophecy_now())
    if settings.telegram_bot_token and settings.telegram_chat_id:
        poller = TelegramPoller(settings.telegram_bot_token, settings.telegram_chat_id, bot)


def _remaining():
    return api.remaining if api is not None else None
_lock = asyncio.Lock()


async def _run(fn):
    async with _lock:  # never run two scans at once (shared quota and DB)
        return await asyncio.to_thread(fn)


async def prematch_loop():
    while True:
        res = await _run(engine.scan_prematch)
        log.info("pre-match scan: %s (API remaining %s)", res, _remaining())
        await asyncio.sleep(settings.prematch_poll_minutes * 60)


async def live_loop():
    await asyncio.sleep(20)
    while True:
        res = await _run(engine.scan_live)
        log.info("live scan: %s (API remaining %s)", res, _remaining())
        await asyncio.sleep(settings.live_poll_seconds)


async def prophecy_loop():
    from . import prophecy
    while True:
        await asyncio.sleep(prophecy.seconds_until(settings.prophecy_time, settings.timezone))
        try:
            await _run(engine.scan_prematch)
            notifier.send(prophecy.build(store, settings))
        except Exception:  # noqa: BLE001
            log.exception("prophecy failed")


def prophecy_now() -> str:
    """For /prophecy: refresh the free board if it is older than an hour, then build the message."""
    from . import prophecy
    if store.cache_get("today", 1) is None:
        engine.scan_prematch()
    return prophecy.build(store, settings)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    tasks = []
    if not SOURCE_OK:
        log.warning("API_FOOTBALL_KEY is not set: scanners are disabled")
    elif settings.scheduler_enabled:
        tasks = [asyncio.create_task(prematch_loop()), asyncio.create_task(live_loop())]
        if settings.prophecy_enabled and notifier.enabled:
            tasks.append(asyncio.create_task(prophecy_loop()))
        if notifier.enabled:
            notifier.send("✅ Brahma started (" + ("free data: ESPN + football-data.co.uk"
                          if api is None else "API-Football") + "). Scanning today's fixtures and live games.")
    if poller is not None:
        threading.Thread(target=poller.run_forever, daemon=True, name="telegram-bot").start()
        log.info("Telegram command bot started (/today /live /analyze /usage)")
    yield
    if poller is not None:
        poller.stop = True
    for t in tasks:
        t.cancel()


app = FastAPI(title="Brahma: football value & in-play analysis", lifespan=lifespan)


def _auth(token: str | None):
    if settings.dashboard_token and token != settings.dashboard_token:
        raise HTTPException(status_code=401, detail="add ?token=<DASHBOARD_TOKEN>")


_ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")


@app.get("/logo.svg")
def logo():
    return FileResponse(os.path.join(_ASSETS, "brahma-logo.svg"), media_type="image/svg+xml")


@app.get("/favicon.png")
def favicon():
    return FileResponse(os.path.join(_ASSETS, "favicon.png"), media_type="image/png")


@app.get("/health")
def health():
    return {"ok": True, "source": settings.data_source, "api_remaining": _remaining(),
            "statsapi_remaining": bot.api.quota_remaining if bot else None,
            "api_calls": api.calls if api is not None else None,
            "paused_until": engine.paused_until.isoformat() if engine.paused_until else None,
            "pause_reason": engine.pause_reason,
            "alerts_channel": notifier.enabled, "scanner": SOURCE_OK}


@app.get("/api/today")
def api_today(token: str | None = Query(None)):
    _auth(token)
    return store.get_latest("today")


@app.get("/api/live")
def api_live(token: str | None = Query(None)):
    _auth(token)
    return store.get_latest("live")


@app.get("/api/alerts")
def api_alerts(token: str | None = Query(None), limit: int = 200):
    _auth(token)
    return store.alerts(limit)


@app.post("/api/bot")
def bot_command(text: str = Query(...), token: str | None = Query(None), send: bool = Query(False)):
    """Run a bot command (same as sending it on Telegram). Spends StatsAPI requests like the command does."""
    _auth(token)
    if bot is None:
        raise HTTPException(404, "STATSAPI_KEY not set")
    reply = bot.handle(text)
    if send and poller is not None:
        poller.reply(reply)
    return {"reply": reply, "quota_remaining": bot.api.quota_remaining, "calls": bot.api.calls}


@app.get("/api/second-opinions")
def api_second_opinions(token: str | None = Query(None), limit: int = 100):
    """Logged /analyze ... full flags, to check later whether they pointed at real market mistakes."""
    _auth(token)
    return store.second_opinions(limit)


@app.get("/api/statsapi/debug")
def statsapi_debug(token: str | None = Query(None)):
    """Last raw response per StatsAPI endpoint (for fixing parsers without spending requests)."""
    _auth(token)
    if bot is None:
        raise HTTPException(404, "STATSAPI_KEY not set")
    import json as _json
    import os as _os
    d = bot.api.debug_dir
    out = {}
    if _os.path.isdir(d):
        for f in sorted(_os.listdir(d)):
            with open(_os.path.join(d, f)) as fh:
                out[f] = _json.load(fh)
    return out


@app.get("/api/insights")
def api_insights(token: str | None = Query(None), limit: int = 100):
    _auth(token)
    return store.insights(limit)


@app.get("/api/scans")
def api_scans(token: str | None = Query(None)):
    _auth(token)
    return store.scans()


@app.post("/api/scan/{kind}")
async def scan_now(kind: str, token: str | None = Query(None)):
    _auth(token)
    if kind not in ("prematch", "live"):
        raise HTTPException(404)
    return await _run(engine.scan_prematch if kind == "prematch" else engine.scan_live)


@app.post("/api/test-alert")
def test_alert(token: str | None = Query(None)):
    _auth(token)
    ok = notifier.send("🔔 Test alert from Brahma.")
    return {"sent": ok, "channel_configured": notifier.enabled}


# ------------------------------------------------------------------ dashboard
CSS = """
:root{--gold:#e3c06e;--gold2:#b8913f;--ink:#efe6d2;--muted:#9a93b5;--line:rgba(227,192,110,.18)}
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;padding:20px 16px 40px;color:var(--ink);
  background:radial-gradient(1200px 700px at 50% -10%,#2a1f5c 0%,#140f33 45%,#07061a 100%) fixed;min-height:100vh}
header{display:flex;align-items:center;gap:14px;margin-bottom:6px}
header img{width:56px;height:56px;filter:drop-shadow(0 0 12px rgba(227,192,110,.35))}
h1{font-family:"Cormorant Garamond",Georgia,serif;font-weight:600;font-size:34px;letter-spacing:.06em;margin:0;color:var(--gold)}
.tag{font-family:Georgia,serif;font-style:italic;color:var(--muted);font-size:14px}
h2{font-family:"Cormorant Garamond",Georgia,serif;font-weight:600;font-size:22px;margin:30px 0 8px;color:var(--gold);
  border-bottom:1px solid var(--line);padding-bottom:4px}
h2 small{font-family:system-ui,sans-serif;font-size:12px;color:var(--muted);font-weight:400;margin-left:8px}
.muted{color:var(--muted);font-size:13px} table{border-collapse:collapse;width:100%;font-size:13px}
td,th{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:500} .v{color:#9be7a8;font-weight:600} .c{color:#f3c56b}
tr:hover td{background:rgba(227,192,110,.04)} .wrap{overflow-x:auto}
"""


def _sel(c):
    h, a = (c["match"].split(" v ", 1) + [""])[:2]
    return pretty_selection(c["selection"], h, a)


def _best(rows):
    if not rows:
        return '<span class="muted">no value</span>'
    out = []
    for c in rows:
        cls = "v" if c["flag"] == "VALUE" else "c"
        out.append(f'<span class="{cls}">{html.escape(_sel(c))} @ {c["odds"]:.2f} ({c["ev"]*100:+.1f}%)</span>')
    return "<br>".join(out)


def _pair(v):
    return "" if not v or v[0] is None else f"{v[0]:.2f}-{v[1]:.2f}"


def _odds(v):
    return "" if v is None else f"{v:.2f}"


def _pct(v):
    return "" if v is None else f"{v * 100:+.1f}%"


@app.get("/", response_class=HTMLResponse)
def dashboard(token: str | None = Query(None)):
    _auth(token)
    live, today, alerts = store.get_latest("live"), store.get_latest("today"), store.alerts(30)
    picks = store.insights(40)
    e = html.escape
    rows_live = "".join(
        f"<tr><td>{e(r['match'])}<div class=muted>{e(r['league'])}</div></td>"
        f"<td>{r['minute']}' {e(r['score'])}</td><td>{_pair(r.get('live_xg'))}</td>"
        f"<td>{_best(r['best'])}</td></tr>"
        for r in live["data"]) or "<tr><td colspan=4 class=muted>no live games with odds right now</td></tr>"
    td = today["data"] or {}
    rows_today = "".join(
        f"<tr><td>{e(r['kickoff'][11:16])}</td><td>{e(r['match'])}<div class=muted>{e(r['league'])}</div></td>"
        f"<td>{_pair(r['xg'])}</td><td>{r['books']}</td><td>{_best(r['best'])}</td></tr>"
        for r in (td.get("priced") or [])) or "<tr><td colspan=5 class=muted>no scan yet</td></tr>"
    rows_alerts = "".join(
        f"<tr><td>{e(a['ts'][5:16].replace('T', ' '))}</td><td>{e(a['mode'])}</td><td>{e(a['match'])}</td>"
        f"<td>{e(_sel(a))}</td><td>{a['odds']:.2f} <span class=muted>{e(a['bookmaker'])}</span></td>"
        f"<td>{_pct(a['ev'])}</td><td>{a['stake_pct']:.2f}%</td><td>{_pct(a.get('clv'))}</td></tr>"
        for a in alerts) or "<tr><td colspan=8 class=muted>no alerts yet</td></tr>"
    rows_picks = "".join(
        f"<tr><td>{e(i['ts'][5:16].replace('T', ' '))}</td><td>{e(i['kind'].replace('_', ' '))}</td>"
        f"<td>{e(i['match'])}{' [' + e(i['score']) + ']' if i['score'] else ''}</td><td>{e(i['label'])}</td>"
        f"<td>{i['prob'] * 100:.0f}%</td><td>{_odds(i['odds'])}</td>"
        f"<td>{_pct(i['ev'])}</td><td class=muted>{e(i['reason'])}</td></tr>"
        for i in picks) or "<tr><td colspan=8 class=muted>nothing yet</td></tr>"
    left = (f"API requests left today: {_remaining() if _remaining() is not None else '?'}"
            if api is not None else f"source: {(today['data'] or {}).get('source', 'free data')}")
    return f"""<!doctype html><html><head><meta name=viewport content="width=device-width,initial-scale=1">
<meta http-equiv=refresh content=60><title>Brahma</title><link rel=icon href="/favicon.png">
<link rel=preconnect href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600&display=swap" rel=stylesheet>
<style>{CSS}</style></head><body>
<header><img src="/logo.svg" alt=""><div><h1>BRAHMA</h1><div class=tag>four faces on every match: market, battle, omens, memory</div></div></header>
<div class=muted>{left} · live updated {e(str(live['ts']))} · today updated {e(str(today['ts']))}</div>
<h2>⚔️ Yuddha <small>matches in play</small></h2><div class=wrap><table><tr><th>Match</th><th>State</th><th>Live xG</th><th>Best edges</th></tr>{rows_live}</table></div>
<h2>🌕 Artha <small>today's market ({e(str(td.get('date', '')))}: {len(td.get('priced') or [])} priced of {td.get('fixtures_total', 0)} fixtures)</small></h2>
<div class=wrap><table><tr><th>KO</th><th>Match</th><th>xG</th><th>Books</th><th>Best edges</th></tr>{rows_today}</table></div>
<h2>🔮 Worth a look <small>not value: EV is your expected return</small></h2><div class=wrap><table><tr><th>Time (UTC)</th><th>Kind</th><th>Match</th><th>Selection</th><th>Chance</th><th>Odds</th><th>EV</th><th>Why</th></tr>{rows_picks}</table></div>
<h2>🪷 Visions <small>value alerts sent, with closing-line value</small></h2><div class=wrap><table><tr><th>Time (UTC)</th><th>Mode</th><th>Match</th><th>Selection</th><th>Odds</th><th>EV</th><th>Stake</th><th>CLV</th></tr>{rows_alerts}</table></div>
</body></html>"""
