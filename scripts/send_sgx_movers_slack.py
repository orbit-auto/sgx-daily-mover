"""
Posts output/sgx_movers.json (built by sgx_movers.py) to Slack as Block Kit.

Two delivery modes, picked by which env vars are set:
  - SLACK_WEBHOOK_URL                   incoming webhook (posts to its own channel)
  - SLACK_BOT_TOKEN + SLACK_CHANNEL_ID  chat.postMessage as the bot
The workflow maps the repo's secrets onto these names.

Skips silently when SGX was closed (status "closed") or when the payload
isn't for today's SGT date (stale file from an earlier run).

Run from scripts/:  python send_sgx_movers_slack.py [--force]
  --force  post even if the payload date isn't today (for --asof reruns)
"""
import argparse
import datetime as dt
import json
import os
import sys

import requests

import sgx_movers_config as cfg

SGT = dt.timezone(dt.timedelta(hours=8))


def fail(msg):
    """Exit non-zero AND emit a GitHub annotation, so the reason shows on the
    run's summary page (readable without opening the log)."""
    print(f"::error title=Slack post failed::{msg}")
    sys.exit(1)


def _shape(value):
    """Describe a secret's format without revealing it."""
    if not value:
        return "missing/empty"
    v = value.strip()
    if v.startswith("https://hooks.slack.com/"):
        return "a webhook URL"
    if v.startswith("xoxb-"):
        return "a bot token (xoxb-)"
    if v.startswith("xoxp-"):
        return "a USER token (xoxp-)"
    if v[:1] in "CGD" and v[1:].isalnum() and 8 <= len(v) <= 12:
        return "a channel ID"
    if v.startswith("#"):
        return "a channel NAME (#...)"
    return f"an unrecognised value ({len(v)} chars)"


def post_webhook(url, message):
    resp = requests.post(url, json=message, timeout=20)
    if resp.status_code != 200:
        fail(f"Slack webhook returned {resp.status_code}: {resp.text[:300]}")


def post_bot(token, channel, message):
    body = {"channel": channel, "username": cfg.SLACK_USERNAME, **message}
    resp = requests.post("https://slack.com/api/chat.postMessage", json=body, timeout=20,
                         headers={"Authorization": f"Bearer {token}"})
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not data.get("ok"):
        hint = ""
        if data.get("error") == "not_in_channel":
            hint = " (invite the bot to the channel: /invite @<bot name>)"
        elif data.get("error") in ("invalid_auth", "not_authed", "account_inactive"):
            hint = " (SLACK_BOT_TOKEN is not a valid bot token for this workspace)"
        elif data.get("error") == "channel_not_found":
            hint = " (check the channel ID, and that the bot is in the channel)"
        fail(f"Slack chat.postMessage failed: {data.get('error') or resp.text[:300]}{hint}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(cfg.OUT_JSON):
        print(f"{cfg.OUT_JSON} not found -- nothing to send.")
        return
    with open(cfg.OUT_JSON, encoding="utf-8") as f:
        payload = json.load(f)

    if payload.get("status") == "closed":
        print(f"SGX closed on {payload.get('date')} -- nothing to send.")
        return
    today = dt.datetime.now(SGT).date().isoformat()
    if payload.get("date") != today and not args.force:
        print(f"Payload is for {payload.get('date')}, not today ({today}) -- not sending. "
              "Use --force to send anyway.")
        return

    webhook = (os.environ.get(cfg.SLACK_WEBHOOK_ENV) or "").strip()
    token = (os.environ.get(cfg.SLACK_BOT_TOKEN_ENV) or "").strip()
    channel = (os.environ.get(cfg.SLACK_CHANNEL_ENV) or "").strip()
    print(f"Slack config: {cfg.SLACK_BOT_TOKEN_ENV} is {_shape(token)}; "
          f"channel secret is {_shape(channel)}.")
    if not webhook and (channel or "").startswith("https://hooks.slack.com/"):
        webhook, channel = channel, None  # channel secret holds a webhook URL
    if webhook:
        post_webhook(webhook, payload["slack"])
    elif token and channel:
        post_bot(token, channel, payload["slack"])
    else:
        fail(f"Can't post: {cfg.SLACK_BOT_TOKEN_ENV} is {_shape(token)}, channel secret is "
             f"{_shape(channel)}. Needs a bot token (xoxb-) + channel ID, or a webhook URL.")
    print(f"Posted SGX movers for {payload['date']} to Slack.")


if __name__ == "__main__":
    main()
