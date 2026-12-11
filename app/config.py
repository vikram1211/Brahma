"""Settings, all read from environment variables (Railway → Variables)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _f(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


def _i(name: str, default: int) -> int:
    v = os.getenv(name)
    return int(v) if v not in (None, "") else default


def _b(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v in (None, ""):
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    v = os.getenv(name, "")
    return [x.strip() for x in v.split(",") if x.strip()]


@dataclass
class Settings:
    # --- data source: "free" (ESPN + football-data.co.uk, no key) or "apifootball"
    data_source: str = field(default_factory=lambda: os.getenv("DATA_SOURCE", "free").strip().lower())
    espn_leagues: list[str] = field(default_factory=lambda: _list("ESPN_LEAGUES") or [
        "eng.1", "esp.1", "ita.1", "ger.1", "fra.1", "uefa.champions", "ksa.1", "ind.1", "eng.2", "ned.1", "por.1"])
    # weight of our own team model vs the market-implied xG. Backtests: 0 (pure market) had the best CLV.
    model_weight: float = field(default_factory=lambda: _f("MODEL_WEIGHT", 0.0))
    model_edge_gap: float = field(default_factory=lambda: _f("MODEL_EDGE_GAP", 0.07))
    history_months: int = field(default_factory=lambda: _i("HISTORY_MONTHS", 18))
    cache_dir: str = field(default_factory=lambda: os.getenv("CACHE_DIR", "data/cache"))
    # --- TheStatsAPI (on-demand Telegram commands only; never polled automatically)
    statsapi_key: str = field(default_factory=lambda: os.getenv("STATSAPI_KEY", ""))
    statsapi_reserve: int = field(default_factory=lambda: _i("STATSAPI_RESERVE", 5))
    # --- data (API-Football mode)
    api_football_key: str = field(default_factory=lambda: os.getenv("API_FOOTBALL_KEY", ""))
    api_football_base: str = field(default_factory=lambda: os.getenv("API_FOOTBALL_BASE", "https://v3.football.api-sports.io"))
    timezone: str = field(default_factory=lambda: os.getenv("TIMEZONE", "Asia/Kolkata"))
    # API-Football league ids to watch; empty = every league that has odds
    leagues: list[int] = field(default_factory=lambda: [int(x) for x in _list("LEAGUES")])
    sharp_bookmakers: list[str] = field(default_factory=lambda: [x.lower() for x in (_list("SHARP_BOOKMAKERS") or ["Pinnacle", "Betfair Exchange"])])
    # bookmakers you can actually bet with; empty = all
    my_bookmakers: list[str] = field(default_factory=lambda: [x.lower() for x in _list("MY_BOOKMAKERS")])

    # --- alerts
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", ""))
    discord_webhook_url: str = field(default_factory=lambda: os.getenv("DISCORD_WEBHOOK_URL", ""))

    # --- value thresholds
    min_edge_prematch: float = field(default_factory=lambda: _f("MIN_EDGE_PREMATCH", 0.03))
    max_edge_prematch: float = field(default_factory=lambda: _f("MAX_EDGE_PREMATCH", 0.08))
    min_edge_live: float = field(default_factory=lambda: _f("MIN_EDGE_LIVE", 0.05))
    max_edge_live: float = field(default_factory=lambda: _f("MAX_EDGE_LIVE", 0.10))
    min_odds: float = field(default_factory=lambda: _f("MIN_ODDS", 1.30))
    max_odds: float = field(default_factory=lambda: _f("MAX_ODDS", 8.0))
    min_bookmakers: int = field(default_factory=lambda: _i("MIN_BOOKMAKERS", 3))
    kelly_fraction: float = field(default_factory=lambda: _f("KELLY_FRACTION", 0.25))
    kelly_cap: float = field(default_factory=lambda: _f("KELLY_CAP", 0.02))
    bankroll: float = field(default_factory=lambda: _f("BANKROLL", 10000))
    alert_suspicious: bool = field(default_factory=lambda: _b("ALERT_SUSPICIOUS", False))
    # fraction of weight on the team-stats estimate vs market-implied xG (0 = pure market)
    team_stats_weight: float = field(default_factory=lambda: _f("TEAM_STATS_WEIGHT", 0.0))
    live_markets: list[str] = field(default_factory=lambda: _list("LIVE_MARKETS") or ["1x2", "totals", "btts"])
    exchange_commission: float = field(default_factory=lambda: _f("EXCHANGE_COMMISSION", 0.02))
    live_ah_rest_of_match: bool = field(default_factory=lambda: _b("LIVE_AH_REST_OF_MATCH", True))

    # --- insights ("worth a look", not value)
    insights_enabled: bool = field(default_factory=lambda: _b("INSIGHTS_ENABLED", True))
    pick_min_prob: float = field(default_factory=lambda: _f("PICK_MIN_PROB", 0.60))
    max_picks_per_match: int = field(default_factory=lambda: _i("MAX_PICKS_PER_MATCH", 1))
    near_value_min: float = field(default_factory=lambda: _f("NEAR_VALUE_MIN", -0.015))
    move_threshold: float = field(default_factory=lambda: _f("MOVE_THRESHOLD", 0.04))
    pressure_xg_gap: float = field(default_factory=lambda: _f("PRESSURE_XG_GAP", 0.8))
    late_goals_xg_gap: float = field(default_factory=lambda: _f("LATE_GOALS_XG_GAP", 1.0))

    # --- morning prophecy (free data only)
    prophecy_enabled: bool = field(default_factory=lambda: _b("PROPHECY_ENABLED", True))
    prophecy_time: str = field(default_factory=lambda: os.getenv("PROPHECY_TIME", "09:30"))

    # --- scheduling / quota
    prematch_poll_minutes: int = field(default_factory=lambda: _i("PREMATCH_POLL_MINUTES", 30))
    live_poll_seconds: int = field(default_factory=lambda: _i("LIVE_POLL_SECONDS", 120))
    max_prematch_odds_pages: int = field(default_factory=lambda: _i("MAX_PREMATCH_ODDS_PAGES", 5))
    max_prematch_fixtures: int = field(default_factory=lambda: _i("MAX_PREMATCH_FIXTURES", 12))
    prematch_window_hours: float = field(default_factory=lambda: _f("PREMATCH_WINDOW_HOURS", 12))
    live_stats: bool = field(default_factory=lambda: _b("LIVE_STATS", True))
    max_live_fixtures: int = field(default_factory=lambda: _i("MAX_LIVE_FIXTURES", 10))
    min_requests_reserve: int = field(default_factory=lambda: _i("MIN_REQUESTS_RESERVE", 10))
    realert_ev_step: float = field(default_factory=lambda: _f("REALERT_EV_STEP", 0.02))
    scheduler_enabled: bool = field(default_factory=lambda: _b("SCHEDULER_ENABLED", True))

    # --- storage / web
    database_path: str = field(default_factory=lambda: os.getenv("DATABASE_PATH", "data/value_alerts.db"))
    dashboard_token: str = field(default_factory=lambda: os.getenv("DASHBOARD_TOKEN", ""))


settings = Settings()
