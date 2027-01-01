"""Scan fares from Incheon once and post the result to a Telegram chat.

    python -m tools.icn_deals                  # search, then send to DEAL_CHAT_ID (General topic unless DEAL_TOPIC_ID)
    python -m tools.icn_deals --dry-run        # search and print the message, send nothing
    python -m tools.icn_deals dest list        # the destination list (also /icn in the bot)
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


def split_reserve(settings: ScanSettings) -> int:
    """Searches the split legs need at most: each hub's first leg, then the onward legs worth trying."""
    per_leg = len(settings.hubs) + len(settings.destinations) * settings.hubs_per_destination
    return per_leg * len(settings.dates) * len(settings.origins)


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
            out.append(Observation(route.origin, route.destination, "RT", trip.depart_date, price, offer.currency,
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
            verdicts[(route.origin, route.destination, "RT")] = history.judge(
                route.origin, route.destination, "RT", currency, trip.best[0], now)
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
        # Ahead of the split legs: see services/icn_scan.scan. The round trips get the budget the
        # split legs will need held back, so the splits still run when Google lets the run finish.
        nonlocal round_trips
        if rt_settings:
            reserve = min(searcher.left(), split_reserve(settings))
            searcher.limit -= reserve
            round_trips = await scan_round_trips(searcher, rt_settings, settings.origins, settings.destinations,
                                                 history.last_checked)
            searcher.limit += reserve

    try:
        result = await scan(provider, settings, searcher=searcher, before_splits=price_round_trips)
    finally:
        await provider.close()
    google_requests = provider.stats().google_requests
    logger.info(f"{searcher.used} searches, {google_requests} Google requests, {searcher.skipped} over budget, "
                f"{searcher.blocked_skips} not sent after repeated blocks")

    verdicts = judge(history, result, round_trips, now)
    history.record(now, observations(result, round_trips))
    text = scan_message(result, now, google_requests, round_trips, verdicts,
                        searches=searcher.used - searcher.blocked_skips,
                        skipped=searcher.skipped, blocked=searcher.blocked_skips)
    chunks = split_message(text)
    print("\n\n".join(chunks))

    failed = sum(1 for r in result.routes if r.error)
    if failed * 2 > len(result.routes):
        # Most of the alert would be "조회 실패": Google is blocking, so try again later instead of posting it.
        logger.error(f"{failed} of {len(result.routes)} routes couldn't be searched; not sending")
        return 2
    if round_trips and round_trips.planned and not any(r.trips for r in round_trips.routes) and searcher.blocked_skips:
        logger.error("Google blocked every round trip; not sending an alert without them")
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
