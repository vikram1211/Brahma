<p align="center"><img src="assets/brahma-logo.svg" width="140" alt="Brahma"></p>

# Brahma

**Football value alerts and in-play analysis.**

Brahma is shown with four faces looking in four directions. This system looks at every match the same way:

| Face | Sanskrit | What it watches |
|---|---|---|
| 🌕 | **Artha** · the market | pre-match and live odds, fair prices, value |
| ⚔️ | **Yuddha** · the battle | live xG, shots, big chances, pressure, goals still to come |
| 🔮 | **Shakuna** · the omens | lineups, injuries, suspensions, key players left out (`/analyze N full`) |
| 📜 | **Smriti** · memory | season form and xG compared with what the odds assume (`/analyze N full`) |
| 🪷 | **Brahma's vision** | the verdict and the **Brahma Score** |

**The Brahma Score (0–100)** sums up how strongly the edge and the faces point the same way: base 50, edge ±40, battle ±10, omens ±20, clarity of data. Stages: 🪷 Dormant < 40 ≤ Stirring < 60 ≤ Awakened < 80 ≤ Radiant. It is a measure of **conviction, not a probability**, and it has not been backtested. It is capped at 65 when only the market has spoken, at 79 when two faces are silent, and at 35 when the edge looks too good to be true (CHECK).

**The morning prophecy** arrives on Telegram every day at `PROPHECY_TIME` (default 09:30, your `TIMEZONE`), and on demand with `/prophecy`. It lists value the market left open (with scores), the most likely outcomes, prices to watch, and market moves, all from the free data, so it costs no TheStatsAPI requests.

A small service that:

- pulls **today's fixtures and live games** from free sources (**ESPN** public API + **football-data.co.uk** CSVs, no API key)
- prices 1X2, Over/Under, both teams to score and Asian handicap with a Poisson / Dixon-Coles model
- sends **Telegram (or Discord) alerts** when a bookmaker price beats the fair price, plus a "worth a look" digest
- fits **its own team-strength model** and includes a **walk-forward backtest** against Pinnacle's closing line
- shows a live dashboard and logs every alert with its **closing-line value (CLV)**

It never places bets.

```
ESPN  ──► fixtures, live minute/score/cards/shots, DraftKings odds (pre + live), results history
football-data.co.uk ──► Bet365, Betfred, Sky Bet, Pinnacle*, Betfair Exchange, market max, xG, history
                         │
                         ▼
   fair price (Pinnacle / Betfair Exchange) ─► fitted xG ─► model prices ─► EV vs best price
                         │                         ▲
                         │            own team model (optional blend, MODEL_WEIGHT)
     ┌───────────────────┼────────────────┐
     ▼                   ▼                ▼
 Telegram           SQLite log      dashboard (/)
```

## Data sources (free, `DATA_SOURCE=free`, the default)

| Source | What it gives | Freshness |
|---|---|---|
| ESPN site API (`site.api.espn.com`) | fixtures for every `ESPN_LEAGUES` league (incl. Saudi `ksa.1`, ISL `ind.1`, Champions League), live minute, score, cards, shots, **DraftKings odds before and during the match**, monthly results for model training | live |
| football-data.co.uk `fixtures.csv` | upcoming matches in ~20 European leagues with Bet365, Betfred, BetVictor, Paddy Power, Sky Bet, **Betfair Exchange** and the market's best price for 1X2, O/U 2.5 and Asian handicap | a snapshot, refreshed a few times a week |
| football-data.co.uk results | years of results with **closing odds** (Pinnacle, best, average) and **match xG** for the current season | daily |

ESPN matches and football-data matches are joined by date and fuzzy team names ("Manchester United" = "Man United").

**ESPN refuses requests from most cloud hosts (403), including Railway.** The service then falls back to football-data alone for pre-match: every football-data fixture becomes its own match, which keeps the line-shopping value alerts working. It retries ESPN every 6 hours. Live alerts, DraftKings prices, the model and leagues football-data doesn't cover (Saudi, ISL, Champions League) need ESPN, so run the service from a home connection (`uvicorn app.main:app`) or set `DATA_SOURCE=apifootball` with a working key.
Live polling only runs for leagues that have a match in play. `DATA_SOURCE=apifootball` switches back to the API-Football engine.

## Backtest: what actually has an edge?

`python -m app.model.backtest --div E0 --seasons 2425 2526` refits the model every week on earlier matches only. It "bets" 1X2 and O/U 2.5 when EV against the opening best price is 3–8%, and grades every bet against **Pinnacle's no-vig closing price** (CLV). `w` is the weight on our own model; `w=0` means the fair price comes purely from the market.

| League (2024/25 + 2025/26) | w | bets | avg CLV | bets beating the close |
|---|---|---|---|---|
| Premier League | **0** | 131 | **+2.6%** | 61% |
| Premier League | 0.5 | 469 | −1.4% | 38% |
| League One | **0** | 93 | **+0.9%** | 58% |
| League One | 0.5 | 658 | −1.7% | 34% |
| La Liga 2 | **0** | 108 | **+0.5%** | 47% |
| La Liga 2 | 0.5 | 496 | −2.9% | 30% |

Conclusion: **line shopping against a sharp price has a measurable edge, and our model does not (yet)**. Its log loss is worse than the closing line's. So `MODEL_WEIGHT=0` by default: value alerts are market-based, and the model only appears as a "🧠 model disagrees (unproven)" insight. Improve the model, rerun the backtest, and raise `MODEL_WEIGHT` only if CLV improves. ROI over a few hundred bets is mostly noise (one league showed −17% ROI with positive CLV).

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

## Telegram commands (TheStatsAPI, on demand)

With `STATSAPI_KEY` set, the bot answers commands in your Telegram chat (only `TELEGRAM_CHAT_ID`; everyone else is ignored).
TheStatsAPI is **never polled automatically**: each command spends requests only when you send it, and every reply shows how many are left.

| Command | What it does | Requests |
|---|---|---|
| `/today` | today's matches with kick-off (your timezone), competition, 🔴 live / ✅ finished | 1 (+1 once for league names) |
| `/live` | matches in play now, numbered; 💹 = live odds available | 1 |
| `/analyze 2` or `/analyze 1 3` | in-play analysis: minute, score, stats, xG (or a shots-based estimate), the model's remaining-goals forecast, probabilities and fair odds vs live prices, value / CHECK flags, pressure and late-goals insights | 2–3 per match (pre-match odds are cached after the first time) |
| `/analyze 2 full` | everything above **plus a second opinion**: lineups (formation, confirmed or predicted), injuries and suspensions with ⭐ key players (top-5 squad market value), top players left out of a confirmed XI, league position, form, season xG for/against. **Flags** where these disagree with the odds (e.g. season xG says a team should create 0.4 more than the price implies, or a key player is out) | +7 the first time; squads cached 7 days, stats and injuries 6 h, lineups 20 min, so a repeat costs ~2 |
| `/prophecy` | Brahma's view of the next 24 hours (free data) | 0 |
| `/usage` | requests left, from the last response headers | 0 |

The second opinion is **shown, not priced in**: an unproven signal mixed into the price made the backtest worse. Every `full` analysis is logged (`GET /api/second-opinions?token=…`) with the market's and the season-form xG and the flags, so after a few weeks you can check whether the flags really point to mistakes in the odds.

The service refuses to spend below `STATSAPI_RESERVE` (default 5) requests. The last raw response of each endpoint is saved, and `GET /api/statsapi/debug?token=…` shows it, so parsing can be fixed without spending more requests.

## "Worth a look" insights

Value alerts only fire when a price is too high. Insights cover bets that are interesting for other reasons. Each one shows its EV, so you can see what a non-value bet costs you on average. All new insights from a scan arrive as **one grouped Telegram message**, and each is sent only once (per score, for live games).

| Kind | When | Setting |
|---|---|---|
| 💪 Strong pick | the model's most likely headline outcome (1X2, O/U 2.5, BTTS) is at or above `PICK_MIN_PROB` | `PICK_MIN_PROB=0.60`, `MAX_PICKS_PER_MATCH=1` |
| 👀 Near value | the closest headline price is within `NEAR_VALUE_MIN` of being value; the message says the price at which it becomes value | `NEAR_VALUE_MIN=-0.015` |
| 📈 Market mover | a fair probability rose by `MOVE_THRESHOLD` or more since the last scan (team news or sharp money) | `MOVE_THRESHOLD=0.04` |
| 🔥 Live pressure | 25'–80', a team leads live xG by `PRESSURE_XG_GAP` but isn't winning | `PRESSURE_XG_GAP=0.8` |
| ⏳ Late goals | 55'–80', live xG exceeds goals scored by `LATE_GOALS_XG_GAP` | `LATE_GOALS_XG_GAP=1.0` |

Live insights need live xG, so they require `LIVE_STATS=true` (one extra request per live match). Turn the whole feed off with `INSIGHTS_ENABLED=false`.

A strong pick with negative EV still loses money on average. It tells you what is likely, not what is profitable.

## Setup

### 1. Keys you need
No data key is needed in free mode. For alerts:

| What | Where | Env var |
|---|---|---|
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

## API quota (only for `DATA_SOURCE=apifootball`)

With `LEAGUES` set (recommended), the service saves requests:
- **Pre-match:** 1 request for today's fixtures, plus 1 per watched match kicking off within `PREMATCH_WINDOW_HOURS` (up to `MAX_PREMATCH_FIXTURES`), soonest first.
- **In-play:** runs only while a watched match can be in play (kick-off −5' to +135'). Each poll is 2 requests (live fixtures and live odds), plus 1 per match for live stats when `LIVE_STATS=true`.

Without `LEAGUES`, odds are pulled page by page for every league (`MAX_PREMATCH_ODDS_PAGES`).

The **free plan (100/day)** settings in `.env.example` cover a normal day. On busy weekends the reserve guard (`MIN_REQUESTS_RESERVE`) pauses scanning before the quota runs out. A paid plan makes in-play alerts much more useful: suggested settings are at the bottom of `.env.example`.

## Real-data notes
- API-Football quotes the **home** team's handicap on both sides of an Asian handicap ("Away -0.5" means Away +0.5). The parser corrects for this.
- Quarter-goal totals (2.25, 2.75) and whole-goal totals (3.0) settle as split or push bets, and are priced that way. The xG fit uses only half-goal lines.

## Endpoints
| Path | What |
|---|---|
| `/` | dashboard (refreshes every 60 s) |
| `/health` | status and remaining API requests |
| `/api/today`, `/api/live` | latest scan results (JSON) |
| `/api/alerts` | sent alerts with CLV |
| `/api/insights` | sent "worth a look" insights |
| `/api/scans` | scan log, including errors |
| `POST /api/scan/prematch` / `POST /api/scan/live` | run a scan now |
| `POST /api/test-alert` | send a test message |

Add `?token=<DASHBOARD_TOKEN>` to every path once the token is set.

## Own model (`app/model/dixon_coles.py`)
Each team gets an attack and a defence rating, plus a league home advantage. Ratings come from a weighted Poisson fit on `HISTORY_MONTHS` of ESPN results (team ids are stable across seasons). Matches lose half their weight every 180 days, the target blends goals 50/50 with football-data xG where it exists, and a small ridge penalty keeps teams with few matches near average. The fit is redone once a day per league.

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
