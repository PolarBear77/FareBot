"""Split-ticket (self-transfer) pairing: two separately booked tickets through a hub.

Ported from split-ticket-finder by Jaime Barreto (https://github.com/jaimebg/split-ticket-finder),
MIT License, Copyright (c) 2026 Jaime Barreto; the full notice is in licenses/split-ticket-finder-LICENSE.txt.
The ideas taken from its engine/risk.py, engine/pairing.py and engine/grid.py are: one risk function judges every self-transfer, the two
tickets are paired by connection risk first and price second among offers already fetched, and a
hub's onward leg is only searched once the first leg proved it reachable. They are rewritten here
for FareBot's FlightOffer, which carries clock times and a day offset rather than full segments.

The safety rule this fork adds: a connection shorter than the minimum self-transfer time is never a
candidate at all, and neither is one whose times or airports can't be checked. Separate tickets mean
no airline rebooks you when the first flight is late.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum
from typing import Optional

from providers.base import FlightOffer

# Metro codes a hub can belong to, so ICN -> HND -> TYO (Tokyo via Tokyo) is never built.
CITY_AIRPORTS = {
    "TYO": {"HND", "NRT"}, "OSA": {"KIX", "ITM", "UKB"}, "SEL": {"ICN", "GMP"}, "TPE": {"TPE", "TSA"},
    "BKK": {"BKK", "DMK"}, "SHA": {"PVG", "SHA"}, "BJS": {"PEK", "PKX"}, "MNL": {"MNL", "CRK"},
    "PAR": {"CDG", "ORY", "BVA"}, "ROM": {"FCO", "CIA"}, "LON": {"LHR", "LGW", "STN", "LTN", "LCY", "SEN"},
    "MIL": {"MXP", "LIN", "BGY"}, "JKT": {"CGK", "HLP"},
}


def same_city(a: str, b: str) -> bool:
    a, b = a.upper(), b.upper()
    if a == b:
        return True
    group_a = CITY_AIRPORTS.get(a, {a}) | {a}
    group_b = CITY_AIRPORTS.get(b, {b}) | {b}
    return bool(group_a & group_b)


class Risk(IntEnum):
    """Lower is better; the order is also the pairing preference (from split-ticket-finder)."""

    LOW = 0
    MEDIUM = 1
    UNKNOWN = 2
    HIGH = 3
    IMPOSSIBLE = 4


RISK_LABELS_KO = {
    Risk.LOW: "낮음", Risk.MEDIUM: "보통", Risk.UNKNOWN: "알 수 없음", Risk.HIGH: "높음", Risk.IMPOSSIBLE: "불가능",
}


@dataclass(frozen=True)
class TransferRules:
    min_hours: float = 3.0      # below this the pair is dropped, not just labelled
    medium_below_hours: float = 5.0
    max_hours: float = 20.0     # longer waits are dropped too: nobody wants a day in the terminal by accident

    def __post_init__(self) -> None:
        if not 0 < self.min_hours <= self.medium_below_hours <= self.max_hours:
            raise ValueError("self-transfer hours must satisfy 0 < min <= medium <= max")


def _clock(day: str, hhmm: Optional[str], offset_days: int = 0) -> Optional[datetime]:
    if not hhmm:
        return None
    try:
        return datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M") + timedelta(days=offset_days)
    except ValueError:
        return None


def ground_time(arriving: FlightOffer, departing: FlightOffer) -> Optional[timedelta]:
    """Time on the ground between the first ticket landing and the second leaving, or None if unknown.

    Both times are local to the same hub airport, so subtracting them is meaningful. An airport change
    returns None too: across town is not a connection this can check.
    """
    if arriving.destination != departing.origin:
        return None
    landed = _clock(arriving.departure_date, arriving.arrival_time, arriving.day_offset)
    leaving = _clock(departing.departure_date, departing.departure_time)
    if landed is None or leaving is None:
        return None
    return leaving - landed


def connection_risk(arriving: FlightOffer, departing: FlightOffer, rules: TransferRules) -> Risk:
    if arriving.destination != departing.origin:
        return Risk.HIGH
    gap = ground_time(arriving, departing)
    if gap is None:
        return Risk.UNKNOWN
    if gap < timedelta(0):
        return Risk.IMPOSSIBLE
    if gap < timedelta(hours=rules.min_hours):
        return Risk.HIGH
    if gap < timedelta(hours=rules.medium_below_hours):
        return Risk.MEDIUM
    return Risk.LOW


def is_allowed(arriving: FlightOffer, departing: FlightOffer, rules: TransferRules) -> bool:
    """Only LOW and MEDIUM pairs within the maximum wait are candidates; everything else is dropped."""
    if connection_risk(arriving, departing, rules) not in (Risk.LOW, Risk.MEDIUM):
        return False
    return ground_time(arriving, departing) <= timedelta(hours=rules.max_hours)


@dataclass
class SplitItinerary:
    hub: str
    first: FlightOffer
    second: FlightOffer
    through_price: float        # cheapest single ticket for the same trip, the price to beat
    risk: Risk
    transfer: timedelta

    @property
    def total(self) -> float:
        return self.first.price + self.second.price

    @property
    def saving(self) -> float:
        return self.through_price - self.total


def best_pair(firsts: list[FlightOffer], seconds: list[FlightOffer],
              rules: TransferRules) -> Optional[tuple[FlightOffer, FlightOffer]]:
    """The allowed pair with the lowest risk, cheapest among equals, or None (split-ticket-finder's rule,
    with disallowed pairs removed instead of ranked last)."""
    pairs = [(a, b) for a in firsts for b in seconds if is_allowed(a, b, rules)]
    if not pairs:
        return None
    return min(pairs, key=lambda pair: (connection_risk(*pair, rules), pair[0].price + pair[1].price))


def combine(hub: str, firsts: list[FlightOffer], seconds: list[FlightOffer], through_price: float,
            rules: TransferRules) -> Optional[SplitItinerary]:
    """A split itinerary through hub that beats through_price, or None."""
    pair = best_pair([o for o in firsts if o.destination == hub or same_city(o.destination, hub)],
                     seconds, rules)
    if pair is None:
        return None
    first, second = pair
    itinerary = SplitItinerary(hub=first.destination, first=first, second=second, through_price=through_price,
                               risk=connection_risk(first, second, rules), transfer=ground_time(first, second))
    return itinerary if itinerary.saving > 0 else None


def hubs_worth_searching(first_leg: dict[str, list[FlightOffer]], through_price: float, destination: str,
                         limit: int) -> list[str]:
    """Hubs whose cheapest first leg leaves room under the through fare, cheapest first, at most limit.

    Like split-ticket-finder's grid, the onward leg is only searched where the first leg proved the hub
    reachable; a first leg already at the through fare can't be part of a cheaper split.
    """
    cheapest = {hub: min(o.price for o in offers) for hub, offers in first_leg.items() if offers}
    usable = [hub for hub, price in cheapest.items() if price < through_price and not same_city(hub, destination)]
    return sorted(usable, key=lambda hub: cheapest[hub])[:limit]
