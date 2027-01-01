from datetime import timedelta

import pytest

from bot.formatting_ko import SELF_TRANSFER_WARNING, krw, scan_message, split_message
from providers.base import FlightOffer
from services.icn_scan import RouteResult, ScanResult, ScanSettings
from services.split_ticket import (Risk, TransferRules, combine, connection_risk, ground_time,
                                   hubs_worth_searching, same_city)

DAY = "2027-02-01"
RULES = TransferRules(min_hours=3, medium_below_hours=5, max_hours=20)


def offer(origin, dest, price, dep, arr, day=DAY, offset=0, airline="Test Air"):
    return FlightOffer(origin=origin, destination=dest, departure_date=day, price=price, currency="KRW",
                       airline=airline, departure_time=dep, arrival_time=arr, day_offset=offset)


def test_ground_time_uses_the_day_offset_of_the_first_ticket():
    first = offer("ICN", "HKG", 100000, "22:00", "01:00", offset=1)
    second = offer("HKG", "CDG", 400000, "08:00", "15:00", day="2027-02-02")
    assert ground_time(first, second) == timedelta(hours=7)


@pytest.mark.parametrize("dep, risk", [("12:00", Risk.IMPOSSIBLE), ("14:30", Risk.HIGH),
                                       ("16:00", Risk.MEDIUM), ("19:00", Risk.LOW)])
def test_connection_risk_levels(dep, risk):
    first = offer("ICN", "HKG", 100000, "10:00", "13:00")
    assert connection_risk(first, offer("HKG", "CDG", 1, dep, "23:00"), RULES) is risk


def test_airport_change_and_missing_times_are_never_candidates():
    first = offer("ICN", "HND", 100000, "08:00", "10:00")
    other_airport = offer("NRT", "CDG", 100000, "18:00", "23:00")
    no_times = offer("HND", "CDG", 100000, None, None)
    assert connection_risk(first, other_airport, RULES) is Risk.HIGH
    assert combine("HND", [first], [other_airport, no_times], 900000, RULES) is None


def test_connections_under_the_minimum_are_dropped_even_when_much_cheaper():
    first = offer("ICN", "HKG", 100000, "10:00", "13:00")
    tight = offer("HKG", "CDG", 100000, "15:00", "22:00")    # 2h: under the 3h floor
    roomy = offer("HKG", "CDG", 500000, "17:00", "23:00")    # 4h
    split = combine("HKG", [first], [tight, roomy], 700000, RULES)
    assert split.second is roomy and split.risk is Risk.MEDIUM and split.saving == 100000


def test_safer_pair_beats_a_cheaper_riskier_one():
    first = offer("ICN", "HKG", 100000, "10:00", "13:00")
    medium = offer("HKG", "CDG", 400000, "16:30", "23:00")
    low = offer("HKG", "CDG", 420000, "19:00", "23:59")
    assert combine("HKG", [first], [medium, low], 700000, RULES).second is low


def test_split_that_does_not_beat_the_single_ticket_is_dropped():
    first = offer("ICN", "HKG", 300000, "10:00", "13:00")
    second = offer("HKG", "CDG", 500000, "19:00", "23:00")
    assert combine("HKG", [first], [second], 700000, RULES) is None


def test_waits_over_the_maximum_are_dropped():
    first = offer("ICN", "HKG", 100000, "01:00", "04:00")
    second = offer("HKG", "CDG", 100000, "23:30", "07:00")
    assert combine("HKG", [first], [second], 700000, TransferRules(3, 5, 12)) is None


def test_rules_refuse_nonsense():
    with pytest.raises(ValueError):
        TransferRules(min_hours=0)


def test_hubs_worth_searching_keeps_cheap_first_legs_and_skips_the_destination_city():
    legs = {"HKG": [offer("ICN", "HKG", 150000, "08:00", "11:00")],
            "NRT": [offer("ICN", "NRT", 90000, "08:00", "10:00")],
            "PVG": [offer("ICN", "PVG", 800000, "08:00", "10:00")]}
    assert hubs_worth_searching(legs, 700000, "PAR", 2) == ["NRT", "HKG"]
    assert hubs_worth_searching(legs, 700000, "TYO", 5) == ["HKG"]
    assert same_city("HND", "TYO") and not same_city("HKG", "TYO")


def test_settings_refuse_a_transfer_floor_below_two_hours(monkeypatch):
    monkeypatch.setenv("MIN_SELF_TRANSFER_HOURS", "1")
    with pytest.raises(ValueError):
        ScanSettings.from_env()


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("ORIGINS", "ICN,GMP")
    monkeypatch.setenv("DESTINATIONS", "bkk, dad")
    monkeypatch.setenv("DEPART_DATES", "2027-03-01")
    settings = ScanSettings.from_env()
    assert settings.origins == ["ICN", "GMP"] and settings.destinations == ["BKK", "DAD"]
    assert settings.dates == ["2027-03-01"] and settings.currency == "KRW" and settings.rules.min_hours == 3


def test_message_shows_both_tickets_the_saving_and_the_warning():
    from datetime import datetime

    from services.split_ticket import SplitItinerary
    first = offer("ICN", "HKG", 150000, "08:00", "11:00", airline="Cathay")
    second = offer("HKG", "CDG", 450000, "17:00", "06:00", offset=1, airline="Air France")
    through = offer("ICN", "CDG", 700000, "10:00", "18:00", airline="Korean Air")
    route = RouteResult("ICN", "PAR", DAY, cheapest=through, cheapest_direct=through)
    route.splits = [SplitItinerary("HKG", first, second, 700000, Risk.LOW, timedelta(hours=6))]
    settings = ScanSettings(origins=["ICN"], destinations=["PAR"], hubs=["HKG"], dates=[DAY])
    text = scan_message(ScanResult(settings, [route], searches=3, split_pairs_checked=1), datetime(2027, 1, 1, 9))
    assert SELF_TRANSFER_WARNING in text
    assert "인천(ICN) → 파리(PAR)" in text and "2월 1일(월)" in text
    assert "1번 표 인천(ICN)→홍콩(HKG): ₩150,000" in text and "2번 표 홍콩(HKG)→파리 샤를드골(CDG): ₩450,000" in text
    assert "₩100,000(14%) 저렴" in text and "17:00→06:00(+1일)" in text
    assert text.count("google.com/travel/flights") == 3 and "hl=ko&" in text and "hl=&" not in text
    assert krw(1234.6) == "₩1,235"


def test_split_message_keeps_lines_whole():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
    chunks = split_message(text, limit=1000)
    assert all(len(c) <= 1000 for c in chunks) and "\n".join(chunks) == text


class LegProvider:
    """Answers search_flights from a table, and records what was asked."""

    def __init__(self, table):
        self.table, self.asked = table, []

    async def search_flights(self, origin, destination, day, currency="KRW", single_ticket_only=False,
                             expand_city=True):
        assert single_ticket_only and not expand_city
        self.asked.append((origin, destination))
        return self.table.get((origin, destination), [])


async def test_scan_finds_a_split_and_only_searches_onward_legs_worth_trying():
    from services.icn_scan import scan
    table = {
        ("ICN", "PAR"): [FlightOffer("ICN", "CDG", DAY, 500000, "KRW", airline="Through", departure_time="10:00",
                                     arrival_time="20:00")],
        ("ICN", "HKG"): [offer("ICN", "HKG", 100000, "08:00", "11:00")],
        ("ICN", "PVG"): [offer("ICN", "PVG", 600000, "08:00", "10:00")],   # dearer than the through fare
        ("HKG", "PAR"): [offer("HKG", "CDG", 300000, "12:00", "19:00"),    # 1h: under the floor
                         offer("HKG", "CDG", 330000, "16:00", "23:00")],
    }
    provider = LegProvider(table)
    settings = ScanSettings(origins=["ICN"], destinations=["PAR"], hubs=["HKG", "PVG"], dates=[DAY])
    result = await scan(provider, settings)
    (route,) = result.routes
    (split,) = route.splits
    assert split.total == 430000 and split.saving == 70000 and split.risk is Risk.LOW
    assert ("PVG", "PAR") not in provider.asked and result.searches == 4


async def test_scan_stops_at_the_search_budget():
    from services.icn_scan import scan
    provider = LegProvider({})
    settings = ScanSettings(origins=["ICN"], destinations=["PAR", "ROM"], hubs=["HKG", "PVG"], dates=[DAY],
                            max_searches=3)
    result = await scan(provider, settings)
    assert len(provider.asked) == 3 and result.skipped_for_budget == 1


class BlockedOnceProvider(LegProvider):
    def __init__(self, table):
        super().__init__(table)
        self.blocked = True

    def stats(self):
        from providers.base import ProviderStats
        return ProviderStats(paused_for=120.0 if self.blocked else 0.0)

    async def search_flights(self, *args, **kwargs):
        if self.blocked:
            from providers.base import FlightSearchError
            raise FlightSearchError("rate limited")
        return await super().search_flights(*args, **kwargs)


async def test_scan_waits_out_a_rate_limit_pause_and_retries():
    from services.icn_scan import scan
    provider = BlockedOnceProvider({("ICN", "BKK"): [offer("ICN", "BKK", 200000, "08:00", "12:00")]})
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        provider.blocked = False

    settings = ScanSettings(origins=["ICN"], destinations=["BKK"], hubs=[], dates=[DAY])
    result = await scan(provider, settings, sleep=sleep)
    assert slept == [121.0] and result.routes[0].cheapest.price == 200000


class AlwaysBlockedProvider(LegProvider):
    def __init__(self):
        super().__init__({})
        self.pauses = 0

    def stats(self):
        from providers.base import ProviderStats
        return ProviderStats(paused_for=60.0, rate_limit_pauses=self.pauses)

    async def search_flights(self, *args, **kwargs):
        from providers.base import FlightSearchError
        self.pauses += 1
        self.asked.append(args[:2])
        raise FlightSearchError("rate limited")


async def test_scan_stops_sending_after_repeated_blocks():
    from services.icn_scan import Searcher, scan

    async def sleep(seconds):
        pass

    provider = AlwaysBlockedProvider()
    settings = ScanSettings(origins=["ICN"], destinations=["PAR", "ROM", "BKK", "DAD"], hubs=["HKG"], dates=[DAY],
                            concurrency=1)
    searcher = Searcher(provider, settings, sleep)
    await scan(provider, settings, searcher=searcher)
    assert len(provider.asked) == 3 and searcher.blocked_skips == 4   # the other 4 were never sent


async def test_round_trips_run_between_the_single_tickets_and_the_split_legs():
    from services.icn_scan import scan
    provider = LegProvider({})
    seen = []

    async def before_splits():
        seen.append(list(provider.asked))

    settings = ScanSettings(origins=["ICN"], destinations=["PAR"], hubs=["HKG"], dates=[DAY])
    await scan(provider, settings, before_splits=before_splits)
    assert seen == [[("ICN", "PAR")]] and provider.asked == [("ICN", "PAR"), ("ICN", "HKG")]


def test_split_reserve_covers_first_and_onward_legs():
    from tools.icn_deals import split_reserve
    settings = ScanSettings(origins=["ICN"], destinations=["A", "B", "C"], hubs=["H1", "H2"], dates=[DAY],
                            hubs_per_destination=2)
    assert split_reserve(settings) == 2 + 3 * 2
