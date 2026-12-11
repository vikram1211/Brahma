# Football value alerts

A small service that:

- pulls **today's fixtures** and **in-play games** from [API-Football](https://www.api-football.com/)
- prices 1X2, Over/Under, both teams to score and Asian handicap with a Poisson / Dixon-Coles model
- compares those prices with every bookmaker's odds and sends **Telegram (or Discord) alerts** when a price has positive expected value
- shows a live dashboard and logs every alert with its **closing-line value (CLV)**, so you can tell whether the alerts actually beat the market

It never places bets.

```
API-Football ──► fixtures, odds, live stats
                    │
                    ▼
         scanner: fair prices ─► fitted xG ─► model prices ─► EV vs best price
                    │
     ┌──────────────┼───────────────┐
     ▼              ▼               ▼
 Telegram       SQLite log      dashboard (/)
```

## How value is found

**Pre-match** (every `PREMATCH_POLL_MINUTES`)
1. For each market, remove the bookmaker margin. Fair probabilities come from the sharp book (`SHARP_BOOKMAKERS`, Pinnacle by default) when it prices the match, otherwise from the median across all books.
2. Fit home/away expected goals (xG) to the fair 1X2 and every Over/Under line. Optionally blend in a team-stats estimate (`TEAM_STATS_WEIGHT`).
3. Price every market from the score model and compare with the **best price** on offer. An alert fires when EV is between `MIN_EDGE_PREMATCH` and `MAX_EDGE_PREMATCH`.

In practice, pre-match value comes from line shopping: a soft book that is slow or out of line with the sharp price.

**In-play** (every `LIVE_POLL_SECONDS`)
The cached pre-match xG is combined with the minute, score, red cards and live xG. Live xG comes from API-Football when it provides it, otherwise from a shots-in-the-box proxy. The result is the number of goals still to come, which gives prices for the final result and totals to compare with the live odds.

**Sanity ceiling.** An edge above `MAX_EDGE_*` is flagged **CHECK** and gets no stake. It usually means stale odds, a missed goal or red card, or a mis-keyed price. CHECK alerts are only sent if `ALERT_SUSPICIOUS=true`.

**Stakes** are ¼ Kelly, capped at `KELLY_CAP` (2%) of `BANKROLL`.

## Setup

### 1. Keys you need
| What | Where | Env var |
|---|---|---|
| API-Football key | dashboard.api-football.com (free: 100 requests/day; a paid plan is needed for steady in-play polling) | `API_FOOTBALL_KEY` |
| Telegram bot | message @BotFather → `/newbot` → copy the token | `TELEGRAM_BOT_TOKEN` |
| Your chat id | send your bot a message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id` | `TELEGRAM_CHAT_ID` |

### 2. Deploy on Railway
1. New project → **Deploy from GitHub repo** → pick this repo. The included `Dockerfile` and `railway.json` are picked up automatically.
2. **Add a volume** mounted at `/data`, so alerts and history survive redeploys.
3. **Variables**: paste in `.env.example` and fill in your keys. Keep `DATABASE_PATH=/data/value_alerts.db`.
4. **Settings → Networking → Generate domain** to open the dashboard. Set `DASHBOARD_TOKEN`, then open `https://<domain>/?token=<DASHBOARD_TOKEN>`.
5. Check it works: `POST /api/test-alert?token=...` should send you a Telegram message.

Keep **one replica**: each replica runs its own scanner and would use up the API quota twice as fast.

### 3. Run locally
```bash
pip install -r requirements-dev.txt
cp .env.example .env    # fill in keys, set DATABASE_PATH=data/value_alerts.db
set -a; . ./.env; set +a
uvicorn app.main:app --reload
pytest -q
```

## API quota

| Scan | Requests |
|---|---|
| Pre-match | 1 (fixtures) + 1 per odds page (`MAX_PREMATCH_ODDS_PAGES`) [+2 per fixture if `TEAM_STATS_WEIGHT > 0`] |
| In-play | 2 (live fixtures + live odds) + 1 per live match (stats), up to `MAX_LIVE_FIXTURES` |

The free plan (100/day) covers pre-match scans plus occasional live checks. For proper in-play alerts, use a paid plan or raise `LIVE_POLL_SECONDS`. The client stops when fewer than `MIN_REQUESTS_RESERVE` requests are left.

## Endpoints
| Path | What |
|---|---|
| `/` | dashboard (refreshes every 60 s) |
| `/health` | status and remaining API requests |
| `/api/today`, `/api/live` | latest scan results (JSON) |
| `/api/alerts` | sent alerts with CLV |
| `/api/scans` | scan log, including errors |
| `POST /api/scan/prematch` / `POST /api/scan/live` | run a scan now |
| `POST /api/test-alert` | send a test message |

Add `?token=<DASHBOARD_TOKEN>` to every path once the token is set.

## Model assumptions (tune in `app/pricing.py`)
| Constant | Default | Meaning |
|---|---|---|
| `RED_CARD_OWN` / `RED_CARD_OPP` | 0.67 / 1.25 | scoring rate for the side down to ten / for its opponent |
| `TRAILING_BOOST` / `LEADING_DAMP` | 1.10 / 0.92 | game state after 60' |
| `PRIOR_WEIGHT_MATCHES` | 2.0 | weight of the pre-match xG versus live xG |
| `DEFAULT_RHO` | -0.05 | Dixon-Coles low-score correction |

These are reasonable starting values, not fitted ones. Calibrate them on a few hundred matches from the alert log.

## Caveats
- Odds and stats lag the stadium. In-play alerts can arrive after the price has gone.
- In-play Asian handicaps are priced on goals from now (`LIVE_AH_REST_OF_MATCH`). Check your book's settlement rule. AH is off for live alerts by default.
- Judge the system on **CLV** over hundreds of alerts, not on single results.
