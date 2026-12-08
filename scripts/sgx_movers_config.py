"""
Tuning for the daily SGX top-movers update (sgx_movers.py ->
send_sgx_movers_slack.py). Edit values here; no logic lives in this file.
"""

# --- Universe & liquidity ---------------------------------------------------
UNIVERSE_PATH = "../data/universe.csv"     # all Mainboard + Catalist (get_universe.py)
ADTV_WINDOW_DAYS = 20                      # trailing trading days, EXCLUDING today
MIN_ADTV_SGD = 100_000                     # liquidity floor, S$ average daily turnover
MIN_TODAY_TURNOVER_SGD = 50_000            # a move needs at least this much traded TODAY
HISTORY_PERIOD = "3mo"                     # enough bars for a 20-day window plus holidays
DOWNLOAD_CHUNK = 50                        # tickers per yfinance batch download
DOWNLOAD_PAUSE_SECONDS = 2                 # pause between batches (Yahoo throttles cloud servers)
DOWNLOAD_TIMEOUT_SECONDS = 30
MIN_DOWNLOAD_SHARE = 0.7                   # below this share of tickers returned -> job FAILS

# --- Mover rules ------------------------------------------------------------
TOP_N = 5                                  # gainers and losers each
MIN_ABS_PCT = 5.0                          # only moves of at least +/-5%
CLUSTER_MIN_NAMES = 2                      # same-sector names moving the same way
SECTOR_LOOKUP_CAP = 40                     # max names to look up sectors for (clusters)

# --- Data readiness ---------------------------------------------------------
# SGX's closing auction ends ~17:06 SGT; Yahoo can lag a few minutes. If too
# few liquid names have a bar dated today, wait and retry before deciding the
# market was closed (holiday).
MIN_TODAY_COVERAGE = 0.5                   # share of names that must have today's bar
READY_RETRIES = 3
READY_RETRY_SECONDS = 120
EARLIEST_RUN_SGT = (17, 5)                 # refuse a "today" run before SGX's close (use --asof)

# --- "Why it moved" ---------------------------------------------------------
NEWS_LOOKBACK_DAYS = 1                     # today + yesterday evening (dates are UTC)
NEWS_MAX_HEADLINES = 5
ARTICLE_EXCERPT_CHARS = 1500
NO_NEWS_TEXT = "No company-specific news"
REASON_MAX_WORDS = 20
LLM_MAX_TOKENS = 2000                      # one batched Groq call for all movers
LLM_MODEL = "openai/gpt-oss-120b"          # Groq free tier
LLM_FALLBACK_MODEL = "openai/gpt-oss-20b"  # separate quota bucket if the main one is rate-limited
LLM_RATE_LIMIT_MAX_RETRIES = 1
LLM_RATE_LIMIT_RETRY_SECONDS = 20

# --- News fetching ----------------------------------------------------------
GOOGLE_NEWS_LOCALE = ("en-SG", "SG", "SG:en")
HTTP_TIMEOUT_SECONDS = 15
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# --- Output -----------------------------------------------------------------
OUT_JSON = "../output/sgx_movers.json"     # payload the Slack sender reads (gitignored)
OUT_MD = "../output/sgx_movers.md"         # human-readable daily record (committed)
# Slack delivery: either an incoming webhook URL, or a bot token + channel ID.
# The workflow maps whichever repo secrets you use onto these env names.
SLACK_WEBHOOK_ENV = "SLACK_WEBHOOK_URL"
SLACK_BOT_TOKEN_ENV = "SLACK_BOT_TOKEN"
SLACK_CHANNEL_ENV = "SLACK_CHANNEL_ID"
SLACK_USERNAME = "SGX Daily Movers"        # bot-token mode only; needs chat:write.customize
