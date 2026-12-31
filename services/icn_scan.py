"""One scan of fares from Incheon (or other Korean airports): cheapest single ticket per destination,
plus split-ticket candidates through hubs (services/split_ticket.py). Used by tools/icn_deals.py.

Every setting comes from the environment (.env), so destinations, hubs and the self-transfer floor
change without touching code.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

from providers.base import FlightOffer, FlightSearchError
from services.split_ticket import SplitItinerary, TransferRules, best_pair, combine, hubs_worth_searching, same_city
from utils.date_parser import today_local

logger = logging.getLogger(__name__)

DEFAULT_ORIGINS = "ICN"                                # GMP, PUS can be added
DEFAULT_DESTINATIONS = "TYO,OSA,BKK,DAD,TPE,SIN,PAR,ROM"
DEFAULT_HUBS = "HKG,TPE,BKK,SIN,HND,NRT,PVG,MNL"
# Hard floor for MIN_SELF_TRANSFER_HOURS: below this a missed connection is too likely to allow at all.
ABSOLUTE_MIN_TRANSFER_HOURS = 2.0


def _codes(name: str, default: str) -> list[str]:
    raw = os.getenv(name, "") or default
    return [c.strip().upper() for c in raw.replace(";", ",").split(",") if c.strip()]


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


@dataclass
class ScanSettings:
    origins: list[str]
    destinations: list[str]
    hubs: list[str]
    dates: list[str]
    currency: str = "KRW"
    rules: TransferRules = field(default_factory=TransferRules)
    hubs_per_destination: int = 2   # onward legs searched per destination, the cheapest first legs
    min_saving: float = 10000.0      # a split must beat the single ticket by at least this much
    max_searches: int = 60           # Google requests one run may send, at most
    concurrency: int = 2
    retries: int = 2                 # a search blocked by Google's rate limit waits out the pause and retries

    @classmethod
    def from_env(cls) -> "ScanSettings":
        explicit = [d.strip() for d in os.getenv("DEPART_DATES", "").split(",") if d.strip()]
        if explicit:
            dates = explicit
        else:
            today = today_local()
            dates = [(today + timedelta(days=int(n))).isoformat()
                     for n in os.getenv("DEPART_DAYS_AHEAD", "30").split(",") if n.strip()]
        min_hours = _float("MIN_SELF_TRANSFER_HOURS", 3.0)
        if min_hours < ABSOLUTE_MIN_TRANSFER_HOURS:
            raise ValueError(f"MIN_SELF_TRANSFER_HOURS={min_hours} is below the {ABSOLUTE_MIN_TRANSFER_HOURS}h floor: "
                             "separate tickets get no protection when the first flight is late")
        rules = TransferRules(min_hours=min_hours,
                              medium_below_hours=max(min_hours, _float("SAFE_SELF_TRANSFER_HOURS", 5.0)),
                              max_hours=_float("MAX_SELF_TRANSFER_HOURS", 20.0))
        return cls(
            origins=_codes("ORIGINS", DEFAULT_ORIGINS),
            destinations=_codes("DESTINATIONS", DEFAULT_DESTINATIONS),
            hubs=_codes("SPLIT_HUBS", DEFAULT_HUBS),
            dates=dates,
            currency=os.getenv("CURRENCY", "KRW").strip().upper() or "KRW",
            rules=rules,
            hubs_per_destination=_int("SPLIT_HUBS_PER_DESTINATION", 2),
            min_saving=_float("SPLIT_MIN_SAVING", 10000.0),
            max_searches=_int("MAX_GOOGLE_SEARCHES", 60),
        )


@dataclass
class RouteResult:
    origin: str
    destination: str
    date: str
    cheapest: Optional[FlightOffer] = None          # cheapest single ticket, any stops
    cheapest_direct: Optional[FlightOffer] = None   # cheapest nonstop, when there is one
    lowest_price: Optional[float] = None            # lowest price on the page, summary cards included
    splits: list[SplitItinerary] = field(default_factory=list)
    error: Optional[str] = None


@dataclass
class ScanResult:
    settings: ScanSettings
    routes: list[RouteResult]
    searches: int = 0
    split_pairs_checked: int = 0    # (hub, destination) onward legs that were searched
    skipped_for_budget: int = 0


class BudgetExceeded(Exception):
    pass


class _Budget:
    def __init__(self, limit: int) -> None:
        self.limit, self.used = limit, 0

    def take(self, n: int = 1) -> None:
        if self.used + n > self.limit:
            raise BudgetExceeded
        self.used += n


async def scan(provider, settings: ScanSettings, sleep=asyncio.sleep) -> ScanResult:
    """Search every origin x destination x date once, then the split legs worth trying.

    Searches are budgeted by settings.max_searches, one Google page each: city codes (TYO, PAR) are sent
    as one query, which Google answers for every airport in the city. Past the budget, the rest is
    skipped and counted in skipped_for_budget rather than sent.
    """
    budget = _Budget(settings.max_searches)
    result = ScanResult(settings=settings, routes=[])
    gate = asyncio.Semaphore(settings.concurrency)

    async def search(origin: str, destination: str, day: str, expand_city: bool) -> Optional[list[FlightOffer]]:
        try:
            budget.take()
        except BudgetExceeded:
            result.skipped_for_budget += 1
            return None
        for attempt in range(settings.retries + 1):
            async with gate:
                try:
                    return await provider.search_flights(origin, destination, day, currency=settings.currency,
                                                         single_ticket_only=True, expand_city=expand_city)
                except FlightSearchError as e:
                    logger.warning(f"[ICN] {origin} -> {destination} on {day}: {e}")
            # The provider fails fast while Google's rate-limit pause has over a minute left. A one-off
            # scan can afford to wait the pause out, outside the gate, then ask once more.
            pause = provider.stats().paused_for if hasattr(provider, "stats") else 0.0
            if attempt == settings.retries or pause <= 0:
                return None
            await sleep(pause + 1)
        return None

    for day in settings.dates:
        for origin in settings.origins:
            dests = [d for d in settings.destinations if not same_city(d, origin)]
            hubs = [h for h in settings.hubs if not same_city(h, origin)]
            through, first_legs = await asyncio.gather(
                asyncio.gather(*(search(origin, d, day, False) for d in dests)),
                asyncio.gather(*(search(origin, h, day, False) for h in hubs)),
            )
            first_by_hub = {h: [o for o in offers if o.departure_time] for h, offers in zip(hubs, first_legs, strict=True) if offers}

            routes = []
            plans = []  # (route, hub) pairs whose onward leg is worth a search
            for dest, offers in zip(dests, through, strict=True):
                route = RouteResult(origin, dest, day)
                routes.append(route)
                if offers is None:
                    route.error = "조회 실패"
                    continue
                if not offers:
                    continue
                # Google's summary cards have no airline or times; show a real flight, but keep the lowest
                # price seen as the one a split must beat.
                detailed = [o for o in offers if o.departure_time and o.airline != "Various Airlines"]
                route.cheapest = detailed[0] if detailed else offers[0]
                route.lowest_price = offers[0].price
                route.cheapest_direct = next((o for o in detailed if o.is_direct), None)
                target = route.lowest_price - settings.min_saving
                for hub in hubs_worth_searching(first_by_hub, target, dest, settings.hubs_per_destination):
                    plans.append((route, hub))

            onward = await asyncio.gather(*(search(hub, route.destination, day, False) for route, hub in plans))
            result.split_pairs_checked += sum(1 for offers in onward if offers is not None)
            for (route, hub), seconds in zip(plans, onward, strict=True):
                if not seconds:
                    continue
                firsts = first_by_hub.get(hub, [])
                itinerary = combine(hub, firsts, seconds, route.lowest_price, settings.rules)
                if itinerary and itinerary.saving >= settings.min_saving:
                    route.splits.append(itinerary)
                pair = best_pair([o for o in firsts if o.destination == hub], seconds, settings.rules)
                logger.info(f"[SPLIT] {route.origin}-{hub}-{route.destination} {day}: single ticket "
                            f"{route.lowest_price:,.0f}, " + (f"best allowed split {pair[0].price + pair[1].price:,.0f}"
                                                              if pair else "no pair meets the transfer rules"))
            for route in routes:
                route.splits.sort(key=lambda s: s.total)
            result.routes.extend(routes)

    result.searches = budget.used
    return result
