"""Scan fares from Incheon once and post the result to a Telegram chat.

    python -m tools.icn_deals            # search, then send to DEAL_CHAT_ID (General topic unless DEAL_TOPIC_ID)
    python -m tools.icn_deals --dry-run  # search and print the message, send nothing

Settings are read from .env; see the "Incheon deals" section of .env.example.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

import httpx

import config  # loads .env before the settings are read
from bot.formatting_ko import scan_message, split_message
from providers.fast_flights import FastFlightsProvider
from services.icn_scan import ScanSettings, scan
from utils.date_parser import now_local

logger = logging.getLogger("icn_deals")
LAST_ALERT = config.BASE_DIR / "data" / "last_icn_alert.html"  # data/ is gitignored


def send_telegram(chunks: list[str]) -> list[int]:
    """Post each chunk with the Bot API; returns the message ids. Raises on any failure."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("DEAL_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise SystemExit("TELEGRAM_BOT_TOKEN and DEAL_CHAT_ID must be set in .env")
    topic = os.getenv("DEAL_TOPIC_ID", "").strip()  # empty: a forum group's General topic
    ids = []
    with httpx.Client(timeout=30) as client:
        for chunk in chunks:
            payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
            if topic:
                payload["message_thread_id"] = int(topic)
            response = client.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
            body = response.json()
            if not body.get("ok"):
                # The description never contains the token; the URL (which does) is not logged.
                raise RuntimeError(f"Telegram refused the message: {body.get('description')}")
            ids.append(body["result"]["message_id"])
    return ids


async def run(dry_run: bool) -> int:
    settings = ScanSettings.from_env()
    provider = FastFlightsProvider()
    provider.concurrency = settings.concurrency  # read when the slot scheduler is first created
    logger.info(f"Scanning {settings.origins} -> {settings.destinations} on {settings.dates} "
                f"via hubs {settings.hubs}, at most {settings.max_searches} searches")
    try:
        result = await scan(provider, settings)
    finally:
        await provider.close()
    google_requests = provider.stats().google_requests
    logger.info(f"{result.searches} searches, {google_requests} Google requests, "
                f"{sum(len(r.splits) for r in result.routes)} split candidates")
    chunks = split_message(scan_message(result, now_local(), google_requests))
    print("\n\n".join(chunks))
    failed = sum(1 for r in result.routes if r.error)
    if failed * 2 > len(result.routes):
        # Most of the alert would be "조회 실패": Google is blocking, so try again later instead of posting it.
        logger.error(f"{failed} of {len(result.routes)} routes couldn't be searched; not sending")
        return 2
    if dry_run:
        return 0
    ids = send_telegram(chunks)
    LAST_ALERT.parent.mkdir(exist_ok=True)
    LAST_ALERT.write_text("\n\n".join(chunks), encoding="utf-8")
    logger.info(f"Sent {len(ids)} message(s): ids {ids}; text saved to {LAST_ALERT}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the message instead of sending it")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request log line would include the bot token
    sys.exit(asyncio.run(run(args.dry_run)))


if __name__ == "__main__":
    main()
