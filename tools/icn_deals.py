"""Scan fares from Incheon once and post the result to a Telegram chat.

    python -m tools.icn_deals                  # search, then send to DEAL_CHAT_ID (General topic unless DEAL_TOPIC_ID)
    python -m tools.icn_deals --dry-run        # search and print the message, send nothing
    python -m tools.icn_deals --collect-only   # price the next round trips into the history; no Telegram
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
from typing import Optional

import httpx

import config  # loads .env before the settings are read
from bot.formatting_ko import scan_message, split_message
from providers.fast_flights import FastFlightsProvider
from services import destinations
from services.icn_roundtrip import TWO_ONEWAYS, Combo, Cursor, RoundTripSettings, TripPrice, collect
from services.icn_scan import ScanSettings, Searcher, scan
from services.price_history import DealRules, Observation, PriceHistory
from utils.date_parser import now_local

logger = logging.getLogger("icn_deals")
LAST_ALERT = config.BASE_DIR / "data" / "last_icn_alert.html"  # data/ is gitignored
RUN_LOG = config.BASE_DIR / "data" / "icn_runs.log"
CURSOR_FILE = config.BASE_DIR / "data" / "icn_rotation.json"  # next round-trip combination to collect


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


def _leg(offer) -> Optional[dict]:
    if offer is None:
        return None
    return {"price": offer.price, "airline": offer.airline, "flight": offer.flight_number}


def trip_observation(combo: Combo, trip: TripPrice) -> Observation:
    """A priced round trip as stored: the cheaper way to book it, with both ways kept for the alert."""
    price, kind = trip.best
    offer = trip.outbound if kind == TWO_ONEWAYS else trip.round_trip
    details = {"round_trip": trip.round_trip.price if trip.round_trip else None, "two_oneways": trip.two_oneways,
               "rt_out": _leg(trip.round_trip), "out": _leg(trip.outbound), "back": _leg(trip.inbound)}
    return Observation(combo.origin, combo.destination, f"RT{combo.nights}", combo.depart_date, price,
                       offer.currency, kind, return_date=combo.return_date, airline=offer.airline, details=details)


def oneway_observations(result) -> list[Observation]:
    """The shown one-way fare per route and day."""
    return [Observation(r.origin, r.destination, "OW", r.date, r.cheapest.price, r.cheapest.currency, "oneway",
                        airline=r.cheapest.airline) for r in result.routes if r.cheapest]


def judge(history: PriceHistory, result, stored_trips, now) -> dict:
    """One verdict per route. One-way fares are judged now; a stored round trip against what was known
    when it was priced, so it never counts towards its own baseline."""
    verdicts = {}
    for route in result.routes:
        if route.cheapest:
            verdicts[(route.origin, route.destination, "OW")] = history.judge(
                route.origin, route.destination, "OW", route.cheapest.currency, route.cheapest.price, now)
    for trip in stored_trips:
        verdicts[(trip.origin, trip.destination, trip.trip)] = history.judge(
            trip.origin, trip.destination, trip.trip, trip.currency, trip.price, trip.observed_at)
    return verdicts


def log_run(mode: str, now, searcher: Searcher, stats, completed: bool, extra: str) -> None:
    """One RUN SUMMARY line, logged and appended to data/icn_runs.log. None of this goes to Telegram."""
    sent = searcher.used - searcher.blocked_skips
    summary = (f"RUN SUMMARY mode={mode} searches_sent={sent} budget={searcher.limit} "
               f"google_requests={stats.google_requests} blocks={stats.rate_limit_pauses} "
               f"not_sent_after_blocks={searcher.blocked_skips} {extra} completed={'yes' if completed else 'no'}")
    logger.info(summary)
    RUN_LOG.parent.mkdir(exist_ok=True)
    with RUN_LOG.open("a", encoding="utf-8") as f:  # one line per run, kept so capacity can be read back later
        f.write(f"{now.isoformat(timespec='seconds')} {summary}\n")


async def collect_only() -> int:
    """Price the next round-trip combinations and store them. No Telegram call of any kind."""
    settings = ScanSettings.from_env()
    settings.max_searches = int(os.getenv("COLLECT_SEARCHES_PER_RUN", "6"))
    rt_settings = RoundTripSettings.from_env()
    if rt_settings is None:
        logger.error("Round trips are off (set STAY_NIGHTS or RETURN_DATES); nothing to collect")
        return 1
    provider = FastFlightsProvider()
    provider.concurrency = settings.concurrency
    history = PriceHistory(rules=DealRules.from_env())
    now = now_local()
    searcher = Searcher(provider, settings)
    try:
        result = await collect(searcher, rt_settings, settings.origins, settings.destinations, Cursor(CURSOR_FILE))
    finally:
        await provider.close()
    found = [trip_observation(combo, trip) for combo, trip in result.priced]
    # The one-way out of each round trip is the same fare the alert searches, so it counts for that route too.
    found += [Observation(c.origin, c.destination, "OW", c.depart_date, t.outbound.price, t.outbound.currency,
                          "oneway", airline=t.outbound.airline) for c, t in result.priced if t.outbound]
    history.record(now, found)
    history.close()
    stats = provider.stats()
    completed = stats.rate_limit_pauses == 0 and len(result.priced) == len(result.planned)
    log_run("collect", now, searcher, stats, completed,
            f"combos={len(result.priced)}/{len(result.planned)} cursor={result.start}->{result.next} "
            f"cycle={result.total}")
    return 0


async def run(dry_run: bool) -> int:
    """The alert: one-way fares priced now, round trips from the collect runs' history."""
    settings = ScanSettings.from_env()
    rt_settings = RoundTripSettings.from_env()
    send_mode = os.getenv("SEND_MODE", "digest").strip().lower()
    provider = FastFlightsProvider()
    provider.concurrency = settings.concurrency  # read when the slot scheduler is first created
    history = PriceHistory(rules=DealRules.from_env())
    now = now_local()
    logger.info(f"Scanning {settings.origins} -> {settings.destinations} on {settings.dates}, "
                f"at most {settings.max_searches} searches")
    searcher = Searcher(provider, settings)
    try:
        result = await scan(provider, settings, searcher=searcher)
    finally:
        await provider.close()
    stats = provider.stats()
    failed_searches = sum(1 for r in result.routes if r.error)
    stored = [t for r in result.routes for t in history.latest_round_trips(r.origin, r.destination, now)]
    log_run("send", now, searcher, stats,
            stats.rate_limit_pauses == 0 and searcher.blocked_skips == 0 and failed_searches == 0,
            f"over_budget={searcher.skipped} oneway={len(result.routes) - failed_searches}/{len(result.routes)} "
            f"stored_roundtrips={len(stored)} splits={'searched' if result.splits_searched else 'skipped'}"
            f"{' dry_run' if dry_run else ''}")

    verdicts = judge(history, result, stored, now)
    history.record(now, oneway_observations(result))
    text = scan_message(result, now, stats.google_requests, rt_settings, stored, verdicts,
                        searches=searcher.used - searcher.blocked_skips)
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
    parser.add_argument("--collect-only", action="store_true",
                        help="price the next round trips into the history; never touches Telegram")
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
    sys.exit(asyncio.run(collect_only() if args.collect_only else run(args.dry_run)))


if __name__ == "__main__":
    main()
