"""
Daily SGX top movers -- builds the 17:30 SGT Slack update.

Steps (all tuning in sgx_movers_config.py):
  1. Load the full Mainboard + Catalist universe (data/universe.csv).
  2. Batch-download ~3 months of daily bars from Yahoo (yfinance).
  3. Keep names with 20-day ADTV >= S$100k (window excludes today, so a
     single spike day can't qualify itself).
  4. If Yahoo has no bar dated today for most names, wait/retry; if still
     none, treat SGX as closed (holiday) and write status "closed".
  5. Rank liquid names by % change vs prior close; keep top 5 gainers and
     top 5 losers moving at least +/-5%.
  6. For each mover: sector, market cap, today's turnover, volume vs
     20-day average volume.
  7. "Why it moved": same-day Google News headlines per mover, summarised
     into one line each by a single batched Groq call. SGX's own
     announcements API is NOT used -- it blocks datacenter traffic. No news -> "No company-specific
     news". No GROQ_API_KEY or a Groq failure -> falls back to the top
     headline, or the no-news line.
  8. Flag sector clusters: 2+ liquid names in one sector past +/-5% the
     same way (counted over ALL liquid movers, not just the top 5).

Writes output/sgx_movers.json (read by send_sgx_movers_slack.py) and
output/sgx_movers.md.

Run from scripts/:
  python sgx_movers.py                 # today (SGT)
  python sgx_movers.py --asof 2026-12-07   # rebuild for a past session
  python sgx_movers.py --no-llm        # skip Groq (headline fallback)
"""
import argparse
import datetime as dt
import json
import logging
import os
import re
import sys
import calendar
import time
import urllib.parse

import feedparser
import pandas as pd
import requests
import yfinance as yf

import sgx_movers_config as cfg

SGT = dt.timezone(dt.timedelta(hours=8))
logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # "possibly delisted" noise


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------
def load_universe():
    df = pd.read_csv(cfg.UNIVERSE_PATH, dtype=str)
    return df.dropna(subset=["yahoo_ticker"])


class DataError(RuntimeError):
    """Price data couldn't be fetched -- the job must FAIL (red), never
    quietly post nothing."""


def _download_chunk(chunk):
    frames = {}
    try:
        data = yf.download(chunk, period=cfg.HISTORY_PERIOD, interval="1d",
                           group_by="ticker", auto_adjust=False, threads=True,
                           progress=False, timeout=cfg.DOWNLOAD_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001
        print(f"  download error ({len(chunk)} tickers): {e}", file=sys.stderr)
        return frames
    for t in chunk:
        try:
            sub = data[t] if len(chunk) > 1 else data
            sub = sub[["Close", "Volume"]].dropna(subset=["Close"])
            if not sub.empty:
                frames[t] = sub
        except Exception:  # noqa: BLE001 -- one bad ticker must not sink the chunk
            continue
    return frames


def _download(tickers):
    """Small batches with a pause between them (Yahoo throttles cloud
    servers), then one slower retry pass for tickers that came back empty."""
    frames = {}
    for i in range(0, len(tickers), cfg.DOWNLOAD_CHUNK):
        frames.update(_download_chunk(tickers[i:i + cfg.DOWNLOAD_CHUNK]))
        time.sleep(cfg.DOWNLOAD_PAUSE_SECONDS)
    missing = [t for t in tickers if t not in frames]
    if missing:
        print(f"  {len(missing)} tickers empty on first pass; retrying them...")
        time.sleep(cfg.DOWNLOAD_PAUSE_SECONDS * 3)
        for i in range(0, len(missing), cfg.DOWNLOAD_CHUNK // 2):
            frames.update(_download_chunk(missing[i:i + cfg.DOWNLOAD_CHUNK // 2]))
            time.sleep(cfg.DOWNLOAD_PAUSE_SECONDS)
    return frames


def compute_metrics(frames, names, asof):
    """Per-ticker stats for the session dated `asof` (a date). Only tickers
    with a bar on `asof` and a full prior ADTV window are returned."""
    rows = []
    for t, df in frames.items():
        df = df[df.index.date <= asof]
        if df.empty or df.index[-1].date() != asof:
            continue
        prior = df.iloc[:-1].tail(cfg.ADTV_WINDOW_DAYS)
        if len(prior) < cfg.ADTV_WINDOW_DAYS:
            continue
        close, vol = float(df["Close"].iloc[-1]), float(df["Volume"].iloc[-1] or 0)
        prev = float(prior["Close"].iloc[-1])
        if prev <= 0 or close <= 0:
            continue
        adtv = float((prior["Close"] * prior["Volume"].fillna(0)).mean())
        avg_vol = float(prior["Volume"].fillna(0).mean())
        rows.append({
            "ticker": t,
            "code": t.removesuffix(".SI"),
            "short_name": names.get(t, t),
            "close": close,
            "prev_close": prev,
            "pct": (close / prev - 1.0) * 100.0,
            "volume": vol,
            "turnover": close * vol,
            "adtv": adtv,
            "vol_mult": (vol / avg_vol) if avg_vol > 0 else None,
        })
    return pd.DataFrame(rows)


def load_session(universe, asof, wait_for_today):
    """Returns metrics for `asof`, or None if SGX was closed that day.
    Raises DataError if Yahoo returned too little data to tell."""
    names = dict(zip(universe["yahoo_ticker"], universe["name"]))
    tickers = list(names)
    attempts = cfg.READY_RETRIES + 1 if wait_for_today else 1
    for attempt in range(attempts):
        t0 = time.time()
        frames = _download(tickers)
        metrics = compute_metrics(frames, names, asof)
        got = len(frames) / max(len(tickers), 1)
        coverage = len(metrics) / max(len(frames), 1)
        print(f"Downloaded {len(frames)}/{len(tickers)} tickers ({got:.0%}) in "
              f"{time.time() - t0:.0f}s; {len(metrics)} have a {asof} bar ({coverage:.0%}).",
              flush=True)
        if got < cfg.MIN_DOWNLOAD_SHARE:
            if attempt < attempts - 1:
                time.sleep(cfg.READY_RETRY_SECONDS)
                continue
            raise DataError(
                f"Yahoo returned data for only {len(frames)}/{len(tickers)} tickers "
                f"(need {cfg.MIN_DOWNLOAD_SHARE:.0%}). Likely throttling -- nothing posted.")
        if coverage >= cfg.MIN_TODAY_COVERAGE:
            return metrics
        if attempt < attempts - 1:
            print(f"  Not enough {asof} bars yet; retrying in {cfg.READY_RETRY_SECONDS}s...",
                  flush=True)
            time.sleep(cfg.READY_RETRY_SECONDS)
    return None


# ---------------------------------------------------------------------------
# News + Groq helpers (self-contained)
# ---------------------------------------------------------------------------
_SESSION = requests.Session()
_SESSION.headers["User-Agent"] = cfg.USER_AGENT
_TRAIL_SOURCE_RE = re.compile(r"\s+-\s+[^-]+$")  # Google News appends " - Publisher"


def _google_news_entries(query, max_results=10):
    """Free Google News RSS search. Returns [{title, source, url, published}]
    newest first, deduped by title."""
    hl, gl, ceid = cfg.GOOGLE_NEWS_LOCALE
    url = (f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}"
           f"&hl={hl}&gl={gl}&ceid={ceid}")
    try:
        resp = _SESSION.get(url, timeout=cfg.HTTP_TIMEOUT_SECONDS)
        resp.raise_for_status()
        feed = feedparser.parse(resp.text)
    except Exception as e:  # noqa: BLE001
        print(f"  news feed error for {query}: {e}", file=sys.stderr)
        return []
    seen, results = set(), []
    for entry in feed.entries:
        title = (getattr(entry, "title", "") or "").strip()
        tm = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
        if not title or not tm:
            continue
        clean = _TRAIL_SOURCE_RE.sub("", title).strip()
        if clean.lower() in seen:
            continue
        seen.add(clean.lower())
        src = getattr(getattr(entry, "source", None), "title", None) or "Google News"
        results.append({
            "title": clean,
            "source": src,
            "url": getattr(entry, "link", "") or "",
            "published": dt.datetime.fromtimestamp(calendar.timegm(tm), dt.timezone.utc).date(),
        })
    results.sort(key=lambda r: r["published"], reverse=True)
    return results[:max_results]


def _title_matches_company(title, company):
    """Title must contain the company's first distinctive word -- a cheap
    guard against Google News returning a different company."""
    words = company.split()
    first = re.sub(r"[^\w]", "", words[0]) if words else ""
    return bool(first) and first.lower() in title.lower()


def _fetch_article_text(url):
    """Best-effort plain text of a public news page; None on any failure."""
    if not url:
        return None
    try:
        resp = requests.get(url, headers={"User-Agent": cfg.USER_AGENT},
                            timeout=cfg.HTTP_TIMEOUT_SECONDS)
        resp.raise_for_status()
        import lxml.html
        return " ".join(lxml.html.fromstring(resp.content).text_content().split())
    except Exception:  # noqa: BLE001
        return None


def _run_completion(prompt, max_tokens, model=None):
    """One Groq chat completion (reads GROQ_API_KEY). Retries a 429 once,
    then falls back once to cfg.LLM_FALLBACK_MODEL (separate quota bucket).
    reasoning_effort='low' keeps gpt-oss from spending the whole token
    budget on hidden reasoning and returning empty content."""
    from groq import Groq, RateLimitError

    target = model or cfg.LLM_MODEL
    client = Groq()
    rate_limited = False
    for attempt in range(cfg.LLM_RATE_LIMIT_MAX_RETRIES + 1):
        rate_limited = False
        try:
            resp = client.chat.completions.create(
                model=target,
                messages=[{"role": "user", "content": prompt}],
                max_completion_tokens=max_tokens,
                reasoning_effort="low",
            )
            content = resp.choices[0].message.content
            if content and content.strip():
                return content
        except RateLimitError:
            rate_limited = True
        if attempt < cfg.LLM_RATE_LIMIT_MAX_RETRIES:
            time.sleep(cfg.LLM_RATE_LIMIT_RETRY_SECONDS * (attempt + 1))
    if target != cfg.LLM_FALLBACK_MODEL:
        print(f"  {target} unavailable after retries -- falling back to "
              f"{cfg.LLM_FALLBACK_MODEL}", file=sys.stderr)
        return _run_completion(prompt, max_tokens, model=cfg.LLM_FALLBACK_MODEL)
    raise RuntimeError(f"{target} {'rate-limited' if rate_limited else 'returned empty content'}")


# ---------------------------------------------------------------------------
# Per-stock details
# ---------------------------------------------------------------------------
def stock_info(ticker):
    """Sector, long name, market cap and currency. Best-effort."""
    out = {"sector": None, "long_name": None, "market_cap": None, "currency": "SGD"}
    try:
        tk = yf.Ticker(ticker)
        try:
            fi = tk.fast_info
            out["market_cap"] = fi.get("marketCap") or fi.get("market_cap")
            out["currency"] = fi.get("currency") or "SGD"
        except Exception:  # noqa: BLE001
            pass
        info = tk.info or {}
        out["sector"] = info.get("sector")
        out["long_name"] = info.get("longName") or info.get("shortName")
        out["market_cap"] = out["market_cap"] or info.get("marketCap")
        out["currency"] = info.get("currency") or out["currency"]
    except Exception as e:  # noqa: BLE001
        print(f"  info error {ticker}: {e}", file=sys.stderr)
    return out


_SUFFIX_RE = re.compile(r"[\s,]+(limited|ltd\.?|inc\.?|corporation|corp\.?|plc|bhd|berhad|n\.?v\.?)$", re.I)


def _search_name(name):
    name = (name or "").strip()
    while True:
        new = _SUFFIX_RE.sub("", name).strip()
        if new == name:
            return name
        name = new


# Quote/profile pages that Google News indexes as "news" (seen live:
# "MetaOptics Ltd (9MT.SI) stock price, news, quote and history").
_JUNK_TITLE_RE = re.compile(r"stock price|share price|\bquote\b|price target|"
                            r"\(\w+\.SI\)|stock forecast|dividend history|dividend analysis|stock analysis", re.I)


def gather_news(mover, asof):
    """Same-day Google News headlines (+ one article excerpt) for a mover."""
    name = _search_name(mover.get("long_name") or mover["short_name"])
    entries = _google_news_entries(f'"{name}"', max_results=10)
    entries = [e for e in entries
               if (asof - dt.timedelta(days=cfg.NEWS_LOOKBACK_DAYS)
                   <= e["published"] <= asof + dt.timedelta(days=1))
               and _title_matches_company(e["title"], name)
               and not _JUNK_TITLE_RE.search(e["title"])]
    entries = entries[:cfg.NEWS_MAX_HEADLINES]
    excerpt = None
    if entries:
        text = _fetch_article_text(entries[0]["url"])
        if text:
            excerpt = text[:cfg.ARTICLE_EXCERPT_CHARS]
    return entries, excerpt


_LLM_PROMPT = """You write the "why it moved" line for an SGX daily top-movers update.

For each stock below you get its move today and the only source material
available: same-day news headlines (and sometimes an article excerpt).

Rules:
- Use ONLY the material given. Never guess, never cite general market
  conditions, never speculate about technicals or sector rotation.
- If the material does not plausibly explain a same-day move of this
  direction, the reason must be exactly: "{no_news}"
- Otherwise give one plain sentence of at most {max_words} words stating
  the company-specific driver (e.g. contract win, results, placement,
  takeover offer), with a key number if the material has one. No ticker,
  no % move, no source names, no trailing full stop.

Return ONLY a JSON object mapping each ticker code to its reason string,
e.g. {{"ABC": "Wins S$80m data-centre contract"}}.

Stocks:
{stocks}
"""


def write_reasons(movers, use_llm):
    """Returns {code: reason}. One batched Groq call for all movers."""
    reasons = {}
    blocks = []
    for m in movers:
        if not m["news"]:
            reasons[m["code"]] = cfg.NO_NEWS_TEXT
            continue
        lines = [f'- "{e["title"]}" ({e["source"]}, {e["published"]})' for e in m["news"]]
        block = (f'[{m["code"]}] {m["display_name"]}: {m["pct"]:+.1f}% today\n'
                 + "\n".join(lines))
        if m.get("excerpt"):
            block += f'\nExcerpt: {m["excerpt"]}'
        blocks.append(block)

    pending = [m for m in movers if m["code"] not in reasons]
    if pending and use_llm and os.environ.get("GROQ_API_KEY"):
        try:
            prompt = _LLM_PROMPT.format(no_news=cfg.NO_NEWS_TEXT,
                                        max_words=cfg.REASON_MAX_WORDS,
                                        stocks="\n\n".join(blocks))
            raw = _run_completion(prompt, cfg.LLM_MAX_TOKENS)
            match = re.search(r"\{.*\}", raw, re.S)
            parsed = json.loads(match.group(0)) if match else {}
            for m in pending:
                r = str(parsed.get(m["code"], "")).strip().rstrip(".")
                if r:
                    reasons[m["code"]] = r
        except Exception as e:  # noqa: BLE001 -- fall back to headlines below
            print(f"  Groq reasons failed, using headline fallback: {e}", file=sys.stderr)

    for m in pending:  # no key / LLM off / LLM failed or skipped a name
        if m["code"] not in reasons:
            reasons[m["code"]] = f'Headline: {m["news"][0]["title"]}'
    return reasons


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------
def _ccy(currency):
    return {"SGD": "S$", "USD": "US$", "HKD": "HK$"}.get((currency or "SGD").upper(),
                                                          f"{currency} ")


def _money(x, currency):
    if x is None or pd.isna(x):
        return "n/a"
    sym = _ccy(currency)
    if x >= 1e9:
        return f"{sym}{x / 1e9:.1f}b"
    if x >= 1e6:
        return f"{sym}{x / 1e6:.1f}m"
    return f"{sym}{x / 1e3:.0f}k"


def _price(x, currency):
    return f"{_ccy(currency)}{x:.3f}" if x < 1 else f"{_ccy(currency)}{x:.2f}"


def mover_lines(i, m):
    """Two display lines + reason, shared by Slack and Markdown."""
    sector = f" · _{m['sector']}_" if m.get("sector") else ""
    line1 = f"*{i}. {m['display_name']} ({m['code']})*{sector}"
    vm = f" ({m['vol_mult']:.1f}x avg vol)" if m.get("vol_mult") else ""
    line2 = (f"`{_price(m['close'], m['currency'])}`  *{m['pct']:+.1f}%*  ·  "
             f"{_money(m['turnover'], m['currency'])} traded{vm}  ·  "
             f"Mkt cap {_money(m['market_cap'], m['currency'])}")
    line3 = f"↳ {m['reason']}"
    return line1, line2, line3


def build_blocks(p):
    d = dt.date.fromisoformat(p["date"])
    title = f"📈 SGX Top Movers — {d.strftime('%a')} {d.day} {d.strftime('%b %Y')}"
    sub = (f"Liquid names (≥S${cfg.MIN_ADTV_SGD / 1000:.0f}k {cfg.ADTV_WINDOW_DAYS}-day ADTV) · "
           f"≥S${cfg.MIN_TODAY_TURNOVER_SGD / 1000:.0f}k traded today · "
           f"moves ≥ ±{cfg.MIN_ABS_PCT:.0f}% · {p['liquid_count']} names screened")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": title, "emoji": True}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": sub}]},
        {"type": "divider"},
    ]
    if p["status"] == "quiet":
        b = p["biggest"]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": (
            f"No liquid movers beyond ±{cfg.MIN_ABS_PCT:.0f}% today.\n"
            f"Biggest move: *{b['display_name']} ({b['code']})* {b['pct']:+.1f}%")}})
        return title, blocks

    for label, key in (("🟢 *GAINERS*", "gainers"), ("🔴 *LOSERS*", "losers")):
        if not p[key]:
            continue
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": label}})
        for i, m in enumerate(p[key], 1):
            blocks.append({"type": "section",
                           "text": {"type": "mrkdwn", "text": "\n".join(mover_lines(i, m))}})
        blocks.append({"type": "divider"})
    if p["clusters"]:
        txt = "\n".join(
            f"🔎 *{c['sector']}* — {len(c['codes'])} names {c['direction']} "
            f">{cfg.MIN_ABS_PCT:.0f}% ({', '.join(c['codes'])})" for c in p["clusters"])
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                                                         "text": "Sector clusters:\n" + txt}]})
    elif blocks[-1]["type"] == "divider":
        blocks.pop()
    return title, blocks


def render_markdown(p, title):
    out = [f"# {title.replace('📈 ', '')}", ""]
    if p["status"] == "quiet":
        b = p["biggest"]
        out += [f"No liquid movers beyond ±{cfg.MIN_ABS_PCT:.0f}% today. "
                f"Biggest move: **{b['display_name']} ({b['code']})** {b['pct']:+.1f}%", ""]
        return "\n".join(out)
    for label, key in (("Gainers", "gainers"), ("Losers", "losers")):
        if not p[key]:
            continue
        out += [f"## {label}", ""]
        for i, m in enumerate(p[key], 1):
            l1, l2, l3 = mover_lines(i, m)
            out += [l1.replace("*", "**").replace("_", "*"), "",
                    l2.replace("*", "**"), "", l3, ""]
    if p["clusters"]:
        out += ["## Sector clusters", ""]
        out += [f"- {c['sector']}: {len(c['codes'])} names {c['direction']} "
                f">{cfg.MIN_ABS_PCT:.0f}% ({', '.join(c['codes'])})" for c in p["clusters"]]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def build(asof, use_llm=True):
    universe = load_universe()
    today_sgt = dt.datetime.now(SGT).date()
    metrics = load_session(universe, asof, wait_for_today=(asof == today_sgt))
    if metrics is None or metrics.empty:
        print(f"No session data for {asof} -- treating SGX as closed. Nothing to post.")
        return {"date": asof.isoformat(), "status": "closed"}

    liquid = metrics[metrics["adtv"] >= cfg.MIN_ADTV_SGD].copy()
    print(f"{len(liquid)} liquid names (20-day ADTV >= S${cfg.MIN_ADTV_SGD:,.0f}).")
    # Moves on thin same-day trading are noise even in a normally liquid name
    # (seen live 7 Dec 2026: -7.4% on S$6k traded, 0.0x avg volume).
    traded = liquid[liquid["turnover"] >= cfg.MIN_TODAY_TURNOVER_SGD]
    movers_all = traded[traded["pct"].abs() >= cfg.MIN_ABS_PCT]
    gainers = movers_all[movers_all["pct"] > 0].nlargest(cfg.TOP_N, "pct")
    losers = movers_all[movers_all["pct"] < 0].nsmallest(cfg.TOP_N, "pct")

    payload = {"date": asof.isoformat(), "liquid_count": int(len(liquid)),
               "gainers": [], "losers": [], "clusters": []}

    if movers_all.empty:
        pool = traded if not traded.empty else liquid
        b = pool.loc[pool["pct"].abs().idxmax()].to_dict()
        b["display_name"] = b["short_name"]
        payload.update(status="quiet", biggest=b)
        return payload

    # Info (sector/name/mcap) for every liquid mover past the cutoff -- needed
    # for clusters too, not just the top 5 shown.
    ranked = movers_all.reindex(movers_all["pct"].abs().sort_values(ascending=False).index)
    infos = {}
    for t in ranked["ticker"].head(cfg.SECTOR_LOOKUP_CAP):
        infos[t] = stock_info(t)

    def enrich(row):
        m = row.to_dict()
        m.update(infos.get(m["ticker"]) or stock_info(m["ticker"]))
        m["display_name"] = _search_name(m.get("long_name")) or m["short_name"]
        m["news"], m["excerpt"] = gather_news(m, asof)
        return m

    shown = [enrich(r) for _, r in pd.concat([gainers, losers]).iterrows()]
    reasons = write_reasons(shown, use_llm)
    for m in shown:
        m["reason"] = reasons.get(m["code"], cfg.NO_NEWS_TEXT)
        m["news"] = [{**e, "published": str(e["published"])} for e in m["news"]]
        m.pop("excerpt", None)
    payload["gainers"] = [m for m in shown if m["pct"] > 0]
    payload["losers"] = [m for m in shown if m["pct"] < 0]

    clusters = {}
    for _, r in ranked.head(cfg.SECTOR_LOOKUP_CAP).iterrows():
        sector = (infos.get(r["ticker"]) or {}).get("sector")
        if sector:
            direction = "up" if r["pct"] > 0 else "down"
            clusters.setdefault((sector, direction), []).append(r["code"])
    payload["clusters"] = [{"sector": s, "direction": d, "codes": codes}
                           for (s, d), codes in sorted(clusters.items(), key=lambda kv: -len(kv[1]))
                           if len(codes) >= cfg.CLUSTER_MIN_NAMES]
    payload["status"] = "movers"
    return payload


def _fail(msg):
    """Exit non-zero with a GitHub annotation, so the reason shows on the run summary."""
    print(f"::error title=Movers build stopped::{msg}")
    sys.exit(1)


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", help="session date YYYY-MM-DD (default: today SGT)")
    ap.add_argument("--no-llm", action="store_true", help="skip Groq; use headline fallback")
    args = ap.parse_args()
    asof = (dt.date.fromisoformat(args.asof) if args.asof
            else dt.datetime.now(SGT).date())

    now = dt.datetime.now(SGT)
    if asof == now.date() and now.time() < dt.time(*cfg.EARLIEST_RUN_SGT):
        _fail(f"SGX hasn't closed yet (it's {now:%H:%M} SGT; today's update can run from "
                 f"{cfg.EARLIEST_RUN_SGT[0]}:{cfg.EARLIEST_RUN_SGT[1]:02d}). For a test, pass a "
                 "past trading day: --asof YYYY-MM-DD (the 'asof' box in Run workflow).")
    try:
        payload = build(asof, use_llm=not args.no_llm)
    except DataError as e:
        _fail(str(e))
    if payload["status"] == "closed":
        # Visible in the GitHub run summary even though the job passes.
        print(f"::warning::No SGX session data for {asof} -- treated as a market holiday, "
              "nothing posted.")
    os.makedirs(os.path.dirname(cfg.OUT_JSON), exist_ok=True)
    if payload["status"] != "closed":
        title, blocks = build_blocks(payload)
        n_up, n_dn = len(payload["gainers"]), len(payload["losers"])
        payload["slack"] = {
            "text": (f"SGX movers {payload['date']}: {n_up} up, {n_dn} down"
                     if payload["status"] == "movers"
                     else f"SGX movers {payload['date']}: no liquid moves beyond ±{cfg.MIN_ABS_PCT:.0f}%"),
            "blocks": blocks,
        }
        md = render_markdown(payload, title)
        with open(cfg.OUT_MD, "w", encoding="utf-8") as f:
            f.write(md)
        print("\n" + md)
    with open(cfg.OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=str)
    print(f"Wrote {cfg.OUT_JSON} (status: {payload['status']}).")


if __name__ == "__main__":
    main()
