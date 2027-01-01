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
from typing import Awaitable, Callable, Optional

from providers.base import FlightOffer, FlightSearchError
from services import destinations
from services.split_ticket import SplitItinerary, TransferRules, best_pair, combine, hubs_worth_searching, same_city
from utils.date_parser import today_local

logger = logging.getLogger(__name__)

DEFAULT_ORIGINS = "ICN"                                # GMP, PUS can be added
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
    max_searches: int = 16           # searches one run may send, at most (MAX_SEARCHES_PER_RUN, see README)
    concurrency: int = 1
    retries: int = 2                 # a search blocked by Google's rate limit waits out the pause and retries
    max_blocks: int = 3              # after this many rate-limit pauses in one run, send no more searches
    interval: float = 0.0            # seconds between two Google requests; from_env makes it 6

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
            destinations=destinations.load(),
            hubs=_codes("SPLIT_HUBS", DEFAULT_HUBS),
            dates=dates,
            currency=os.getenv("CURRENCY", "KRW").strip().upper() or "KRW",
            rules=rules,
            hubs_per_destination=_int("SPLIT_HUBS_PER_DESTINATION", 2),
            min_saving=_float("SPLIT_MIN_SAVING", 10000.0),
            max_searches=_int("MAX_SEARCHES_PER_RUN", _int("MAX_GOOGLE_SEARCHES", 16)),
            max_blocks=_int("MAX_GOOGLE_BLOCKS", 3),
            interval=_float("GOOGLE_REQUEST_INTERVAL", 6.0),
            concurrency=_int("GOOGLE_CONCURRENCY", 1),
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
    splits_searched: bool = False   # False when the budget ran out before the split search


class Searcher:
    """Every Google search of one run: budgeted, remembered and retried after a rate-limit pause.

    The budget counts distinct searches (one Google page each: city codes such as TYO are one query), so
    a search the one-way and round-trip scans share is paid once. Past the budget a search returns None
    and is counted in skipped; nothing is sent.
    """

    def __init__(self, provider, settings: "ScanSettings", sleep=asyncio.sleep) -> None:
        self.provider, self.settings, self._sleep = provider, settings, sleep
        self.limit, self.used, self.skipped = settings.max_searches, 0, 0
        self.blocked_skips = 0   # searches not sent because Google kept blocking
        self._gate = asyncio.Semaphore(settings.concurrency)
        self._memo: dict[tuple, asyncio.Task] = {}
        self._next_start = 0.0

    @property
    def stopped(self) -> bool:
        """Google blocked this run max_blocks times: asking again only makes the block last longer."""
        stats = self.provider.stats() if hasattr(self.provider, "stats") else None
        return bool(stats and stats.rate_limit_pauses >= self.settings.max_blocks)

    async def _pace(self) -> None:
        loop = asyncio.get_running_loop()
        wait = self._next_start - loop.time()
        self._next_start = max(loop.time(), self._next_start) + self.settings.interval
        if wait > 0:
            await self._sleep(wait)

    def left(self) -> int:
        return self.limit - self.used

    def would_cost(self, *keys: tuple) -> int:
        """Searches the given (origin, destination, day, return_date) keys would add to the budget."""
        return len({key for key in keys if key not in self._memo})

    async def search(self, origin: str, destination: str, day: str,
                     return_date: Optional[str] = None) -> Optional[list[FlightOffer]]:
        key = (origin, destination, day, return_date)
        if key not in self._memo:
            if self.used >= self.limit:
                self.skipped += 1
                return None
            self.used += 1
            self._memo[key] = asyncio.ensure_future(self._fetch(origin, destination, day, return_date))
        return await self._memo[key]

    async def _fetch(self, origin, destination, day, return_date) -> Optional[list[FlightOffer]]:
        extra = {"return_date": return_date} if return_date else {}
        for attempt in range(self.settings.retries + 1):
            async with self._gate:
                if self.stopped:
                    self.blocked_skips += 1
                    return None
                await self._pace()
                try:
                    return await self.provider.search_flights(origin, destination, day, currency=self.settings.currency,
                                                              single_ticket_only=True, expand_city=False, **extra)
                except FlightSearchError as e:
                    logger.warning(f"[ICN] {origin} -> {destination} on {day}"
                                   + (f" back {return_date}" if return_date else "") + f": {e}")
            # The provider fails fast while Google's rate-limit pause has over a minute left. A one-off
            # scan can afford to wait the pause out, outside the gate, then ask once more.
            pause = self.provider.stats().paused_for if hasattr(self.provider, "stats") else 0.0
            if attempt == self.settings.retries or pause <= 0 or self.stopped:
                return None
            await self._sleep(pause + 1)
        return None


async def scan(provider, settings: ScanSettings, sleep=asyncio.sleep, searcher: Optional[Searcher] = None,
               before_splits: Optional[Callable[[], Awaitable[None]]] = None) -> ScanResult:
    """Search every origin x destination x date once, then the split legs worth trying.

    before_splits runs between the two (the round-trip scan): Google tends to stop a run after a few dozen
    requests, so what runs last gets starved first, and the split legs are the most speculative searches.
    """
    searcher = searcher or Searcher(provider, settings, sleep)
    result = ScanResult(settings=settings, routes=[])
    search = searcher.search

    legs = [(day, origin) for day in settings.dates for origin in settings.origins]
    batches = []
    for day, origin in legs:
        dests = [d for d in settings.destinations if not same_city(d, origin)]
        through = await asyncio.gather(*(search(origin, d, day) for d in dests))
        routes = []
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
        result.routes.extend(routes)
        batches.append((day, origin, routes))

    if before_splits:
        await before_splits()

    if searcher.left() <= 0:
        return _finish(result, searcher)  # no budget left: the split search is skipped, quietly
    result.splits_searched = True
    for day, origin, routes in batches:
        hubs = [h for h in settings.hubs if not same_city(h, origin)]
        first_legs = await asyncio.gather(*(search(origin, h, day) for h in hubs))
        first_by_hub = {h: [o for o in offers if o.departure_time]
                        for h, offers in zip(hubs, first_legs, strict=True) if offers}
        plans = []  # (route, hub) pairs whose onward leg is worth a search
        for route in routes:
            if route.lowest_price is None:
                continue
            target = route.lowest_price - settings.min_saving
            for hub in hubs_worth_searching(first_by_hub, target, route.destination, settings.hubs_per_destination):
                plans.append((route, hub))

        onward = await asyncio.gather(*(search(hub, route.destination, day) for route, hub in plans))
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
            route.splits.sort(key=lambda sp: sp.total)

    return _finish(result, searcher)


def _finish(result: ScanResult, searcher: Searcher) -> ScanResult:
    result.searches = searcher.used
    result.skipped_for_budget = searcher.skipped
    return result
