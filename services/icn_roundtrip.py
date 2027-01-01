"""Round trips from Incheon: one round-trip ticket against two one-way tickets, whichever is cheaper.

Round trips are collected in small runs through the day (`tools.icn_deals --collect-only`), never priced by
the run that sends the alert. A run takes the next (route, stay length) combinations a cursor in data/
points at, prices each one (the round-trip ticket, the one-way out and the one-way back: 3 searches),
stores them in the price history and moves the cursor on, so every combination comes round on a fixed
cycle. The 03:00 alert shows each route's latest stored round trip and says how old it is.

Which trips: STAY_NIGHTS (with STAY_NIGHTS_BY_DEST overrides such as PAR:6) leaving on the one-way search
day (DEPART_DAYS_AHEAD, 30 by default), or the first day of DEPART_WINDOW / DEPART_WINDOW_DAYS, or explicit
pairs (DEPART_DATES with RETURN_DATES).
"""
from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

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


@dataclass(frozen=True)
class Combo:
    origin: str
    destination: str
    depart_date: str
    return_date: str

    @property
    def nights(self) -> int:
        return (date.fromisoformat(self.return_date) - date.fromisoformat(self.depart_date)).days


def combos(settings: RoundTripSettings, origins: list[str], destinations: list[str]) -> list[Combo]:
    """Every (route, stay) combination, in a stable order so the cursor keeps its place from day to day."""
    out = []
    for origin in origins:
        for dest in destinations:
            if same_city(origin, dest):
                continue
            if settings.is_scan:
                depart = settings.window[0]
                stay_min, stay_max = settings.stays(dest)
                out += [Combo(origin, dest, depart.isoformat(), (depart + timedelta(days=n)).isoformat())
                        for n in range(stay_min, stay_max + 1)]
            else:
                out += [Combo(origin, dest, d, r) for d, r in settings.pairs]
    return out


class Cursor:
    """Where the next collect run starts in the combination list, kept in a small JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> int:
        try:
            return int(json.loads(self.path.read_text(encoding="utf-8"))["next"])
        except (FileNotFoundError, KeyError, ValueError):
            return 0

    def save(self, position: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"next": position}) + "\n", encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class CollectResult:
    total: int                                   # combinations in one full cycle
    start: int                                   # cursor before the run
    next: int                                    # cursor after it
    planned: list[Combo] = field(default_factory=list)
    priced: list[tuple[Combo, TripPrice]] = field(default_factory=list)


async def price_combo(searcher, combo: Combo, compare_oneway: bool = True) -> Optional[TripPrice]:
    """One round trip priced both ways, one search at a time; None when nothing could be read."""
    rt = await searcher.search(combo.origin, combo.destination, combo.depart_date, combo.return_date)
    out = back = None
    if compare_oneway:
        out = await searcher.search(combo.origin, combo.destination, combo.depart_date)
        back = await searcher.search(combo.destination, combo.origin, combo.return_date)
    trip = TripPrice(combo.depart_date, combo.return_date, round_trip=_cheapest(rt), outbound=_cheapest(out),
                     inbound=_cheapest(back))
    return trip if trip.best else None


async def collect(searcher, settings: RoundTripSettings, origins: list[str], destinations: list[str],
                  cursor: Cursor) -> CollectResult:
    """Price the combinations from the cursor on, as many as the budget holds, and move the cursor past the
    ones priced in a row. A combination Google blocked stays at the cursor for the next run."""
    todo = combos(settings, origins, destinations)
    if not todo:
        return CollectResult(0, 0, 0)
    start = cursor.load() % len(todo)
    result = CollectResult(len(todo), start, start)
    cost = 3 if settings.compare_oneway else 1
    for step in range(min(len(todo), searcher.left() // cost)):
        result.planned.append(todo[(start + step) % len(todo)])
    in_a_row = True
    for combo in result.planned:
        trip = await price_combo(searcher, combo, settings.compare_oneway)
        if trip:
            result.priced.append((combo, trip))
        in_a_row = in_a_row and trip is not None
        if in_a_row:
            result.next = (result.next + 1) % len(todo)
    cursor.save(result.next)
    return result
