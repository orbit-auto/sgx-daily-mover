# SGX Daily Top Movers

Weekday post-close update of the day's biggest **liquid** SGX movers, posted to Slack as
Block Kit cards at ~17:15–17:30 SGT. All tuning lives in `scripts/sgx_movers_config.py`.

## What it does
- **Universe:** all SGX Mainboard + Catalist stocks (`data/universe.csv`, refreshed each run by
  `scripts/get_universe.py` when SGX's securities list is reachable; the committed copy is the
  fallback).
- **Liquidity:** 20-day average daily turnover **≥ S$100k** (window excludes today), and
  **≥ S$50k traded today** (a big move on thin same-day volume is noise).
- **Movers:** top **5 gainers and 5 losers** moving **at least ±5%** vs prior close.
- **Each mover:** name, ticker, sector, price, % change, S$ turnover with the volume multiple vs
  its 20-day average, market cap, and a one-line **why it moved**.
- **Why it moved:** same-day Google News headlines per mover (quote/profile pages filtered out),
  summarised by one batched Groq call. No relevant news → "No company-specific news". No Groq key
  or a Groq failure → the top headline is shown instead. SGX's own announcements site blocks cloud
  servers, so a filing with no press coverage yet won't be picked up.
- **Sector clusters:** a note when 2+ qualifying names in one sector move past ±5% the same way.
- **Holidays / late data:** if most names have no bar dated today it retries (3 × 2 min), then
  treats SGX as closed and posts nothing. **Quiet days** post a short card with the biggest move.

## Files
- `scripts/sgx_movers.py` — builds `output/sgx_movers.json` (Slack payload, gitignored) and
  `output/sgx_movers.md` (committed daily record). `--asof YYYY-MM-DD` rebuilds a past session;
  `--no-llm` skips Groq.
- `scripts/send_sgx_movers_slack.py` — posts the payload. Skips if SGX was closed or the payload
  isn't for today (`--force` overrides).
- `.github/workflows/sgx_movers.yml` — runs at 09:15 UTC (17:15 SGT) Mon–Fri; manual runs have
  `dry_run`, `asof` and `channel` (test / main) inputs.

## Secrets (repo Settings → Secrets and variables → Actions)
All keys come from orbit.auto accounts.

| Secret | What |
|---|---|
| `GROQ_API_KEY` | Groq API key (console.groq.com -> API Keys) |
| `SLACK_BOT_TOKEN` | Slack bot token (`xoxb-...`); invite the bot to both channels |
| `SLACK_CHANNEL_TEST` | Test channel ID -- **default** for the daily schedule and manual runs |
| `SLACK_CHANNEL_ID_ORBITMAIN` | Main channel ID -- manual runs with channel = main |

A channel secret may also hold an incoming-webhook URL instead of an ID; the sender detects it.
To move the daily schedule to the main channel, change the `SLACK_CHANNEL_ID` line in
`.github/workflows/sgx_movers.yml` to default to `SLACK_CHANNEL_ID_ORBITMAIN`. Posts are named
"SGX Daily Movers" if the Slack app has the `chat:write.customize` scope.

## Known limits
Prices are Yahoo closes, not SGX official closes; turnover is close × volume; the S$ floors treat
USD-quoted counters' turnover as S$.
