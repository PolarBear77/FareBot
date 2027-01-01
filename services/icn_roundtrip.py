"""Round trips from Incheon: one round-trip ticket against two one-way tickets, whichever is cheaper.

Two ways to say which trips: explicit pairs (DEPART_DATES with RETURN_DATES, matched in order), or a stay
length (STAY_NIGHTS, with STAY_NIGHTS_BY_DEST overrides such as PAR:6) departing on the one-way search day,
or over DEPART_WINDOW / DEPART_WINDOW_DAYS when those are set. Departing on the one-way day means the
outbound one-way is a search the run already made, so a round trip costs 2 searches, not 3.

When a window holds more pairs than the budget allows, they are ranked:

1. Pairs never priced come first, then the ones priced longest ago (from the price history).
2. Then pairs that cost fewer days off: leaving Thu/Fri/Sat, coming back Sun/Mon.
3. Then the earliest departure, then the shortest stay.

Destinations take turns, starting from a different one each day, so when the budget covers only some of
them, each still gets priced on most days.
"""
from __future__ import annotations

import asyncio
import os
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Optional

from fast_flights import FlightQuery, Passengers, create_query

from providers.base import FlightOffer
from services.split_ticket import same_city
from utils.date_parser import today_local

ROUND_TRIP = "roundtrip"       # one round-trip ticket
TWO_ONEWAYS = "two_oneways"    # an outbound and a return one-way, booked separately


def parse_stay(text: str) -> tuple[int, int]:
    low, _, high = text.strip().partition("-")
    stay_min, stay_max = int(low), int(high or low)
    if not 1 <= stay_min <= stay_max <= 30:
        raise ValueError(f"stay '{text}' must be like 3 or 3-5 (1 to 30 nights)")
    return stay_min, stay_max


@dataclass
class RoundTripSettings:
    pairs: list[tuple[str, str]] = field(default_factory=list)   # explicit (depart, return)
    window: Optional[tuple[date, date]] = None                   # departure days for a stay scan
    stay_min: int = 3
    stay_max: int = 3
    stays_by_dest: dict[str, tuple[int, int]] = field(default_factory=dict)   # PAR -> (6, 6)
    compare_oneway: bool = True

    @property
    def is_scan(self) -> bool:
        return self.window is not None

    def stays(self, destination: str) -> tuple[int, int]:
        return self.stays_by_dest.get(destination.upper(), (self.stay_min, self.stay_max))

    def candidates(self, destination: str = "") -> list[tuple[str, str]]:
        if not self.is_scan:
            return list(self.pairs)
        start, end = self.window
        stay_min, stay_max = self.stays(destination)
        out = []
        day = start
        while day <= end:
            for nights in range(stay_min, stay_max + 1):
                out.append((day.isoformat(), (day + timedelta(days=nights)).isoformat()))
            day += timedelta(days=1)
        return out

    @classmethod
    def from_env(cls) -> Optional["RoundTripSettings"]:
        """None when round trips are off: TRIP_TYPES without roundtrip, or neither RETURN_DATES nor STAY_NIGHTS."""
        types = [t.strip().lower() for t in os.getenv("TRIP_TYPES", "oneway,roundtrip").split(",")]
        if "roundtrip" not in types:
            return None
        compare = os.getenv("ROUNDTRIP_COMPARE_ONEWAY", "1").strip() not in ("0", "false", "no")
        returns = [d.strip() for d in os.getenv("RETURN_DATES", "").split(",") if d.strip()]
        if returns:
            departs = [d.strip() for d in os.getenv("DEPART_DATES", "").split(",") if d.strip()]
            if len(departs) != len(returns):
                raise ValueError("RETURN_DATES needs one DEPART_DATES entry per return date, in the same order")
            for d, r in zip(departs, returns, strict=True):
                if date.fromisoformat(r) <= date.fromisoformat(d):
                    raise ValueError(f"return {r} is not after departure {d}")
            return cls(pairs=list(zip(departs, returns, strict=True)), compare_oneway=compare)
        stay = os.getenv("STAY_NIGHTS", "").strip()
        if not stay:
            return None
        stay_min, stay_max = parse_stay(stay)
        by_dest = {}
        for item in os.getenv("STAY_NIGHTS_BY_DEST", "").split(","):
            if item.strip():
                code, _, nights = item.partition(":")
                by_dest[code.strip().upper()] = parse_stay(nights)
        window = os.getenv("DEPART_WINDOW", "").strip()
        if window:
            first, _, last = window.partition("..")
            start, end = date.fromisoformat(first), date.fromisoformat(last or first)
        else:
            # By default the round trip leaves on the one-way search day, whose outbound search it reuses.
            ahead = os.getenv("DEPART_DAYS_AHEAD", "30").split(",")[0].strip() or "30"
            low_days, _, high_days = (os.getenv("DEPART_WINDOW_DAYS", "").strip() or f"{ahead}-{ahead}").partition("-")
            today = today_local()
            start = today + timedelta(days=int(low_days))
            end = today + timedelta(days=int(high_days or low_days))
        if end < start:
            raise ValueError("the departure window ends before it starts")
        return cls(window=(start, end), stay_min=stay_min, stay_max=stay_max, stays_by_dest=by_dest,
                   compare_oneway=compare)


@dataclass
class TripPrice:
    depart_date: str
    return_date: str
    round_trip: Optional[FlightOffer] = None    # cheapest round-trip ticket; price is the whole trip
    outbound: Optional[FlightOffer] = None      # cheapest one-way out
    inbound: Optional[FlightOffer] = None       # cheapest one-way back

    @property
    def nights(self) -> int:
        return (date.fromisoformat(self.return_date) - date.fromisoformat(self.depart_date)).days

    @property
    def two_oneways(self) -> Optional[float]:
        if self.outbound and self.inbound:
            return self.outbound.price + self.inbound.price
        return None

    @property
    def best(self) -> Optional[tuple[float, str]]:
        """(price, ROUND_TRIP or TWO_ONEWAYS), the cheaper way to book this trip."""
        options = []
        if self.round_trip:
            options.append((self.round_trip.price, ROUND_TRIP))
        if self.two_oneways is not None:
            options.append((self.two_oneways, TWO_ONEWAYS))
        return min(options) if options else None


@dataclass
class RoundTripRoute:
    origin: str
    destination: str
    trips: list[TripPrice] = field(default_factory=list)   # priced date pairs
    failed: int = 0                                       # pairs where nothing could be read

    @property
    def best(self) -> Optional[TripPrice]:
        priced = [t for t in self.trips if t.best]
        return min(priced, key=lambda t: t.best[0]) if priced else None


@dataclass
class RoundTripResult:
    settings: RoundTripSettings
    routes: list[RoundTripRoute]
    candidates: int = 0       # date pairs x destinations the settings describe
    planned: int = 0          # how many of them fit in the budget and were searched

    @property
    def truncated(self) -> bool:
        return self.planned < self.candidates


def weekend_fit(depart: str, ret: str) -> int:
    """2 for a Thu/Fri/Sat departure coming back Sun/Mon, 1 for either, 0 for neither."""
    return int(date.fromisoformat(depart).weekday() in (3, 4, 5)) + int(date.fromisoformat(ret).weekday() in (6, 0))


def rank(pairs: list[tuple[str, str]], last_checked: Callable[[str, str], Optional[str]]) -> list[tuple[str, str]]:
    """Order in the module docstring: least recently priced, then weekend fit, then date and stay."""
    return sorted(pairs, key=lambda p: (last_checked(*p) or "", -weekend_fit(*p), p[0], p[1]))


def _cheapest(offers: Optional[list[FlightOffer]]) -> Optional[FlightOffer]:
    if not offers:
        return None
    detailed = [o for o in offers if o.departure_time and o.airline != "Various Airlines"]
    return (detailed or offers)[0]


def round_trip_url(origin: str, destination: str, depart: str, ret: str, currency: str) -> str:
    q = create_query(flights=[FlightQuery(date=depart, from_airport=origin, to_airport=destination),
                              FlightQuery(date=ret, from_airport=destination, to_airport=origin)],
                     trip="round-trip", passengers=Passengers(adults=1), currency=currency, language="ko")
    return f"https://www.google.com/travel/flights/search?{urllib.parse.urlencode(q.params())}"


async def scan_round_trips(searcher, settings: RoundTripSettings, origins: list[str], destinations: list[str],
                           last_checked: Callable[[str, str, str, str], Optional[str]],
                           today: Optional[date] = None) -> RoundTripResult:
    """Price as many ranked date pairs as the searcher's remaining budget allows (see module docstring)."""
    routes = [RoundTripRoute(o, d) for o in origins for d in destinations if not same_city(o, d)]
    queues = {id(r): rank(settings.candidates(r.destination),
                          lambda dep, ret, r=r: last_checked(r.origin, r.destination, dep, ret))
              for r in routes}
    result = RoundTripResult(settings, routes, candidates=sum(len(q) for q in queues.values()))
    # Start from a different destination each day, so a budget that covers only some still reaches all.
    if routes:
        shift = (today or today_local()).toordinal() % len(routes)
        turn_order = routes[shift:] + routes[:shift]
    else:
        turn_order = []

    def keys(route: RoundTripRoute, dep: str, ret: str) -> list[tuple]:
        out = [(route.origin, route.destination, dep, ret)]
        if settings.compare_oneway:
            out += [(route.origin, route.destination, dep, None), (route.destination, route.origin, ret, None)]
        return out

    planned: list[tuple[RoundTripRoute, str, str]] = []
    reserved: set[tuple] = set()
    budget = searcher.left()
    full = False
    for turn in range(max((len(q) for q in queues.values()), default=0)):
        for route in turn_order:
            queue = queues[id(route)]
            if turn >= len(queue):
                continue
            dep, ret = queue[turn]
            new = [k for k in keys(route, dep, ret) if k not in reserved and searcher.would_cost(k)]
            if len(new) > budget:
                full = True
                break
            budget -= len(new)
            reserved.update(new)
            planned.append((route, dep, ret))
        if full:
            break
    result.planned = len(planned)

    async def price(route: RoundTripRoute, dep: str, ret: str) -> None:
        jobs = [searcher.search(route.origin, route.destination, dep, ret)]
        if settings.compare_oneway:
            jobs += [searcher.search(route.origin, route.destination, dep),
                     searcher.search(route.destination, route.origin, ret)]
        found = await asyncio.gather(*jobs)
        trip = TripPrice(dep, ret, round_trip=_cheapest(found[0]),
                         outbound=_cheapest(found[1]) if len(found) > 1 else None,
                         inbound=_cheapest(found[2]) if len(found) > 2 else None)
        if trip.best:
            route.trips.append(trip)
        else:
            route.failed += 1

    await asyncio.gather(*(price(*p) for p in planned))
    return result
