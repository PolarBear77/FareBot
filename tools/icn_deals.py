"""Scan fares from Incheon once and post the result to a Telegram chat.

    python -m tools.icn_deals                  # search, then send to DEAL_CHAT_ID (General topic unless DEAL_TOPIC_ID)
    python -m tools.icn_deals --dry-run        # search and print the message, send nothing
    python -m tools.icn_deals dest list        # the destination list (the way to manage it; the bot isn't run)
    python -m tools.icn_deals dest add DAD FUK
    python -m tools.icn_deals dest remove ROM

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
from services import destinations
from services.icn_roundtrip import TWO_ONEWAYS, RoundTripSettings, scan_round_trips
from services.icn_scan import ScanSettings, Searcher, scan
from services.price_history import DealRules, Observation, PriceHistory
from utils.date_parser import now_local

logger = logging.getLogger("icn_deals")
LAST_ALERT = config.BASE_DIR / "data" / "last_icn_alert.html"  # data/ is gitignored
RUN_LOG = config.BASE_DIR / "data" / "icn_runs.log"


def silent() -> bool:
    """DEAL_SILENT=1 posts without a notification sound, for a run scheduled at night."""
    return os.getenv("DEAL_SILENT", "").strip().lower() in ("1", "true", "yes")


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
            payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True,
                       "disable_notification": silent()}
            if topic:
                payload["message_thread_id"] = int(topic)
            response = client.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
            body = response.json()
            if not body.get("ok"):
                # The description never contains the token; the URL (which does) is not logged.
                raise RuntimeError(f"Telegram refused the message: {body.get('description')}")
            ids.append(body["result"]["message_id"])
    return ids


def observations(result, round_trips) -> list[Observation]:
    """What this run saw: the shown one-way fare per route and day, and every priced round trip."""
    out = []
    for route in result.routes:
        if route.cheapest:
            o = route.cheapest
            out.append(Observation(route.origin, route.destination, "OW", route.date, o.price, o.currency,
                                   "oneway", airline=o.airline))
    for route in (round_trips.routes if round_trips else []):
        for trip in route.trips:
            price, kind = trip.best
            offer = trip.outbound if kind == TWO_ONEWAYS else trip.round_trip
            out.append(Observation(route.origin, route.destination, f"RT{trip.nights}", trip.depart_date, price,
                                   offer.currency,
                                   kind, return_date=trip.return_date, airline=offer.airline))
    return out


def judge(history: PriceHistory, result, round_trips, now) -> dict:
    """One verdict per route: its cheapest fare this run against its own past."""
    verdicts = {}
    for route in result.routes:
        if route.cheapest:
            verdicts[(route.origin, route.destination, "OW")] = history.judge(
                route.origin, route.destination, "OW", route.cheapest.currency, route.cheapest.price, now)
    for route in (round_trips.routes if round_trips else []):
        trip = route.best
        if trip:
            currency = (trip.round_trip or trip.outbound).currency
            trip_key = f"RT{trip.nights}"  # a route's round trips are judged per stay length
            verdicts[(route.origin, route.destination, trip_key)] = history.judge(
                route.origin, route.destination, trip_key, currency, trip.best[0], now)
    return verdicts


async def run(dry_run: bool) -> int:
    settings = ScanSettings.from_env()
    rt_settings = RoundTripSettings.from_env()
    send_mode = os.getenv("SEND_MODE", "digest").strip().lower()
    provider = FastFlightsProvider()
    provider.concurrency = settings.concurrency  # read when the slot scheduler is first created
    history = PriceHistory(rules=DealRules.from_env())
    now = now_local()
    logger.info(f"Scanning {settings.origins} -> {settings.destinations} on {settings.dates} "
                f"via hubs {settings.hubs}, round trips {'on' if rt_settings else 'off'}, "
                f"at most {settings.max_searches} searches")
    searcher = Searcher(provider, settings)
    round_trips = None

    async def price_round_trips() -> None:
        # Between the one-way fares and the split legs (services/icn_scan.scan): the round trips take
        # what the budget has left, and the split search gets whatever remains after them, often nothing.
        nonlocal round_trips
        if rt_settings:
            round_trips = await scan_round_trips(searcher, rt_settings, settings.origins, settings.destinations,
                                                 history.last_checked)

    try:
        result = await scan(provider, settings, searcher=searcher, before_splits=price_round_trips)
    finally:
        await provider.close()
    stats = provider.stats()
    google_requests = stats.google_requests
    sent = searcher.used - searcher.blocked_skips
    failed_searches = sum(1 for r in result.routes if r.error)
    rt_priced = sum(1 for r in round_trips.routes if r.best) if round_trips else 0
    rt_total = len(round_trips.routes) if round_trips else 0
    completed = stats.rate_limit_pauses == 0 and searcher.blocked_skips == 0 and failed_searches == 0
    # The run's own record; none of this goes to Telegram.
    summary = (f"RUN SUMMARY searches_sent={sent} budget={settings.max_searches} google_requests={google_requests} "
               f"blocks={stats.rate_limit_pauses} not_sent_after_blocks={searcher.blocked_skips} "
               f"over_budget={searcher.skipped} oneway={len(result.routes) - failed_searches}/{len(result.routes)} "
               f"roundtrips={rt_priced}/{rt_total} splits={'searched' if result.splits_searched else 'skipped'} "
               f"completed={'yes' if completed else 'no'}{' dry_run' if dry_run else ''}")
    logger.info(summary)
    RUN_LOG.parent.mkdir(exist_ok=True)
    with RUN_LOG.open("a", encoding="utf-8") as f:  # one line per run, kept so capacity can be read back later
        f.write(f"{now.isoformat(timespec='seconds')} {summary}\n")

    verdicts = judge(history, result, round_trips, now)
    history.record(now, observations(result, round_trips))
    text = scan_message(result, now, google_requests, round_trips, verdicts, searches=sent)
    chunks = split_message(text)
    print("\n\n".join(chunks))

    if failed_searches * 2 > len(result.routes):
        # Most of the alert would be "조회 실패": Google is blocking, so try again later instead of posting it.
        logger.error(f"{failed_searches} of {len(result.routes)} routes couldn't be searched; not sending")
        return 2
    new_deals = {key: v for key, v in verdicts.items() if v.is_new_deal}
    if dry_run:
        return 0
    if send_mode == "deals" and not new_deals:
        logger.info("SEND_MODE=deals and no new deal: nothing sent")
        return 0
    ids = send_telegram(chunks)
    for (origin, dest, trip), verdict in new_deals.items():
        history.mark_alerted(now, origin, dest, trip, settings.currency, verdict.price)
    history.close()
    LAST_ALERT.parent.mkdir(exist_ok=True)
    LAST_ALERT.write_text("\n\n".join(chunks), encoding="utf-8")
    logger.info(f"Sent {len(ids)} message(s): ids {ids}; text saved to {LAST_ALERT}")
    return 0


def destinations_command(action: str, codes: list[str]) -> int:
    if action == "list":
        for code in destinations.load():
            print(f"{code}  {destinations.describe(code) or '(unknown code)'}")
        return 0
    status = 0
    for raw in codes:
        if action == "add":
            try:
                code, added = destinations.add(raw)
            except destinations.InvalidCode as e:
                print(f"refused: {e}", file=sys.stderr)
                status = 1
                continue
            print(f"added {code}: {destinations.describe(code)}" if added else f"{code} is already on the list")
        else:
            code, removed = destinations.remove(raw)
            print(f"removed {code}" if removed else f"{code} is not on the list")
    print("now:", ", ".join(destinations.load()))
    return status


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the message instead of sending it")
    sub = parser.add_subparsers(dest="command")
    dest = sub.add_parser("dest", help="list, add or remove destinations (saved in data/icn_destinations.json)")
    dest.add_argument("action", choices=["list", "add", "remove"])
    dest.add_argument("codes", nargs="*", help="IATA airport codes (NRT) or city codes (TYO)")
    args = parser.parse_args()
    if args.command == "dest":
        if args.action != "list" and not args.codes:
            parser.error(f"dest {args.action} needs at least one code")
        sys.exit(destinations_command(args.action, args.codes))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request log line would include the bot token
    sys.exit(asyncio.run(run(args.dry_run)))


if __name__ == "__main__":
    main()
