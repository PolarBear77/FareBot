from datetime import date, datetime, timedelta

import pytest

from bot.formatting_ko import round_trip_lines, scan_message, verdict_line
from providers.base import FlightOffer
from services import destinations
from services.icn_roundtrip import (ROUND_TRIP, TWO_ONEWAYS, RoundTripRoute, RoundTripSettings, TripPrice, rank,
                                    scan_round_trips, weekend_fit)
from services.icn_scan import RouteResult, ScanResult, ScanSettings, Searcher
from services.price_history import DealRules, Observation, PriceHistory, quantile

NOW = datetime(2027, 1, 20, 9, 0)


def offer(origin, dest, price, day="2027-02-05", airline="Air", number="XX1", dep="09:00", arr="12:00"):
    return FlightOffer(origin=origin, destination=dest, departure_date=day, price=price, currency="KRW",
                       airline=airline, flight_number=number, departure_time=dep, arrival_time=arr)


# ── destinations ────────────────────────────────────────────────────────────────────

def test_airport_and_city_codes_are_accepted_and_nonsense_is_refused_when_added():
    assert destinations.add("cju") == ("CJU", True)
    assert destinations.add("TYO") == ("TYO", False)      # on the default list already
    assert destinations.add("FUK") == ("FUK", True)
    for bad in ("XXQ", "TOKYO", "12A", ""):
        with pytest.raises(destinations.InvalidCode):
            destinations.add(bad)
    assert destinations.load()[-1] == "FUK" and "XXQ" not in destinations.load()
    assert destinations.remove("rom") == ("ROM", True) and "ROM" not in destinations.load()
    assert destinations.remove("ROM") == ("ROM", False)
    assert "city code (HND, NRT)" == destinations.describe("TYO")
    assert "Incheon" in destinations.describe("ICN")


def test_the_list_starts_from_env_until_it_is_changed(monkeypatch):
    monkeypatch.setenv("DESTINATIONS", "BKK,SIN")
    assert destinations.load() == ["BKK", "SIN"]
    destinations.add("HKG")
    monkeypatch.setenv("DESTINATIONS", "LAX")
    assert destinations.load() == ["BKK", "SIN", "HKG"]   # the saved file wins from then on


async def test_icn_command_adds_removes_and_refuses(bot):
    await bot.send("/icn add CJU XYZQ")
    assert "✅ <code>CJU</code> 추가" in bot.telegram.last_text and "⛔" in bot.telegram.last_text
    await bot.send("/icn add QQQ")
    assert "not a known airport or city code" in bot.telegram.last_text
    await bot.send("/icn remove ROM")
    assert "🗑️ <code>ROM</code> 삭제" in bot.telegram.last_text
    await bot.send("/icn")
    text = bot.telegram.last_text
    assert "<code>CJU</code>" in text and "<code>ROM</code>" not in text and "QQQ" not in text


async def test_icn_command_is_admin_only(bot, monkeypatch):
    monkeypatch.setattr("bot.handlers.icn.admin_id", lambda: 999)
    await bot.send("/icn add CJU")
    assert "관리자만" in bot.telegram.last_text and "CJU" not in destinations.load()


# ── round trips ─────────────────────────────────────────────────────────────────────

def test_stay_scan_settings(monkeypatch):
    monkeypatch.setenv("STAY_NIGHTS", "3-5")
    monkeypatch.setenv("DEPART_WINDOW", "2027-02-01..2027-02-03")
    settings = RoundTripSettings.from_env()
    pairs = settings.candidates()
    assert len(pairs) == 9 and pairs[0] == ("2027-02-01", "2027-02-04") and pairs[-1] == ("2027-02-03", "2027-02-08")


def test_explicit_pairs_and_bad_input(monkeypatch):
    monkeypatch.setenv("DEPART_DATES", "2027-02-05,2027-03-01")
    monkeypatch.setenv("RETURN_DATES", "2027-02-09,2027-03-04")
    assert RoundTripSettings.from_env().pairs == [("2027-02-05", "2027-02-09"), ("2027-03-01", "2027-03-04")]
    monkeypatch.setenv("RETURN_DATES", "2027-02-04,2027-03-04")
    with pytest.raises(ValueError):
        RoundTripSettings.from_env()
    monkeypatch.delenv("RETURN_DATES")
    monkeypatch.setenv("TRIP_TYPES", "oneway")
    monkeypatch.setenv("STAY_NIGHTS", "3-7")
    assert RoundTripSettings.from_env() is None


def test_rank_prefers_unchecked_then_weekend_then_earliest():
    fri_mon = ("2027-02-05", "2027-02-08")   # Fri -> Mon
    tue_fri = ("2027-02-02", "2027-02-05")   # Tue -> Fri
    wed_sun = ("2027-02-03", "2027-02-07")   # Wed -> Sun
    assert weekend_fit(*fri_mon) == 2 and weekend_fit(*tue_fri) == 0 and weekend_fit(*wed_sun) == 1
    checked = {fri_mon: "2027-01-19T09:00:00"}
    assert rank([tue_fri, fri_mon, wed_sun], lambda d, r: checked.get((d, r))) == [wed_sun, tue_fri, fri_mon]


def test_trip_uses_the_cheaper_of_one_round_trip_and_two_oneways():
    trip = TripPrice("2027-02-05", "2027-02-08", round_trip=offer("ICN", "BKK", 400000),
                     outbound=offer("ICN", "BKK", 150000), inbound=offer("BKK", "ICN", 180000, day="2027-02-08"))
    assert trip.best == (330000, TWO_ONEWAYS) and trip.nights == 3
    trip.inbound = offer("BKK", "ICN", 300000, day="2027-02-08")
    assert trip.best == (400000, ROUND_TRIP)


class TableProvider:
    def __init__(self, table):
        self.table, self.asked = table, []

    async def search_flights(self, origin, destination, day, currency="KRW", single_ticket_only=False,
                             expand_city=True, return_date=None):
        self.asked.append((origin, destination, day, return_date))
        return self.table.get((origin, destination, day, return_date), [])


async def test_round_trip_scan_keeps_to_the_budget_and_says_so():
    table = {("ICN", "BKK", "2027-02-05", "2027-02-08"): [offer("ICN", "BKK", 400000)],
             ("ICN", "BKK", "2027-02-05", None): [offer("ICN", "BKK", 150000)],
             ("BKK", "ICN", "2027-02-08", None): [offer("BKK", "ICN", 180000, day="2027-02-08")]}
    provider = TableProvider(table)
    settings = ScanSettings(origins=["ICN"], destinations=["BKK", "DAD"], hubs=[], dates=[], max_searches=7)
    searcher = Searcher(provider, settings)
    rt = RoundTripSettings(window=(date(2027, 2, 5), date(2027, 2, 6)), stay_min=3, stay_max=3)
    result = await scan_round_trips(searcher, rt, ["ICN"], ["BKK", "DAD"], lambda *a: None)
    assert result.candidates == 4 and result.planned == 2 and result.truncated
    assert len(provider.asked) == 6 and searcher.used == 6   # 3 each; a third pair would need 3 more than the 1 left
    bkk = next(r for r in result.routes if r.destination == "BKK")
    assert bkk.best.best == (330000, TWO_ONEWAYS)


# ── price history ───────────────────────────────────────────────────────────────────

def seed(history, prices, days, trip="OW"):
    for i, price in enumerate(prices):
        when = NOW - timedelta(days=days - i % days, hours=1)
        history.record(when, [Observation("ICN", "BKK", trip, "2027-02-05", price, "KRW", "oneway")])


def test_no_judgement_until_enough_days_and_observations(tmp_path):
    history = PriceHistory(tmp_path / "h.db", DealRules(min_days=5, min_observations=10))
    assert DealRules() == DealRules(min_days=7, min_observations=7)
    seed(history, [200000] * 9, days=4)
    verdict = history.judge("ICN", "BKK", "OW", "KRW", 50000, NOW)
    assert verdict.status == "collecting" and verdict.day_number == 5 and verdict.observations == 9


def test_deal_needs_both_the_discount_and_the_low_quantile(tmp_path):
    history = PriceHistory(tmp_path / "h.db")
    seed(history, [200000, 210000, 190000, 205000, 195000, 220000, 180000, 200000, 215000, 185000], days=10)
    usual = history.judge("ICN", "BKK", "OW", "KRW", 190000, NOW)
    deal = history.judge("ICN", "BKK", "OW", "KRW", 160000, NOW)
    assert usual.status == "usual" and usual.median == 200000 and usual.below_pct == 5
    assert deal.status == "deal" and deal.below_pct == 20 and deal.is_new_deal
    assert history.judge("ICN", "BKK", "RT", "KRW", 10, NOW).status == "collecting"  # other trip type, no data


def test_the_same_deal_is_not_announced_twice_until_it_drops_further(tmp_path):
    history = PriceHistory(tmp_path / "h.db")
    seed(history, [200000] * 10, days=10)
    history.mark_alerted(NOW - timedelta(days=1), "ICN", "BKK", "OW", "KRW", 160000)
    again = history.judge("ICN", "BKK", "OW", "KRW", 158000, NOW)
    lower = history.judge("ICN", "BKK", "OW", "KRW", 150000, NOW)
    later = history.judge("ICN", "BKK", "OW", "KRW", 160000, NOW + timedelta(days=15))
    assert again.status == "deal" and not again.is_new_deal and again.suppressed_by == 160000
    assert lower.is_new_deal and later.is_new_deal


def test_this_runs_own_observations_never_move_the_baseline(tmp_path):
    history = PriceHistory(tmp_path / "h.db")
    seed(history, [200000] * 10, days=10)
    history.record(NOW, [Observation("ICN", "BKK", "OW", "2027-02-05", 10, "KRW", "oneway")] * 50)
    assert history.judge("ICN", "BKK", "OW", "KRW", 200000, NOW).median == 200000


def test_quantile():
    assert quantile([1, 2, 3, 4, 5], 0.25) == 2 and quantile([10], 0.2) == 10


# ── message ─────────────────────────────────────────────────────────────────────────

def test_verdict_lines_show_the_numbers(tmp_path):
    history = PriceHistory(tmp_path / "h.db")
    seed(history, [452300] * 10, days=10)
    deal = history.judge("ICN", "BKK", "OW", "KRW", 361000, NOW)
    line = verdict_line(deal, 361000, "KRW")
    assert "평소 45만원대 → 지금 ₩361,000 (20% 아래)" in line and "중앙값 ₩452,300" in line
    collecting = PriceHistory(tmp_path / "h2.db").judge("ICN", "BKK", "OW", "KRW", 1, NOW)
    assert "기준선 수집 중(1일째" in verdict_line(collecting, 1, "KRW")


def test_round_trip_lines_say_which_way_is_cheaper():
    route = RoundTripRoute("ICN", "BKK")
    route.trips = [TripPrice("2027-02-05", "2027-02-08", round_trip=offer("ICN", "BKK", 300000, number="TW101"),
                             outbound=offer("ICN", "BKK", 150000), inbound=offer("BKK", "ICN", 180000))]
    text = "\n".join(round_trip_lines(1, route))
    assert "왕복 1장" in text and "편도 2장이면 ₩330,000 → 왕복 1장이 ₩30,000 쌈" in text and "(TW101)" in text
    assert "2월 5일(금) → 2월 8일(월) · 3박" in text and "hl=ko" in text


def test_message_leaves_out_what_was_not_searched_and_never_mentions_blocks(tmp_path):
    from services.icn_roundtrip import RoundTripResult
    settings = ScanSettings(origins=["ICN"], destinations=["BKK", "PAR"], hubs=[], dates=["2027-02-05"])
    route = RouteResult("ICN", "BKK", "2027-02-05", cheapest=offer("ICN", "BKK", 150000))
    priced = RoundTripRoute("ICN", "BKK")
    priced.trips = [TripPrice("2027-02-05", "2027-02-08", round_trip=offer("ICN", "BKK", 300000))]
    rt = RoundTripResult(RoundTripSettings(window=(date(2027, 2, 5), date(2027, 2, 5)), stay_min=3, stay_max=3,
                                           stays_by_dest={"PAR": (6, 6)}),
                         [priced, RoundTripRoute("ICN", "PAR")], candidates=2, planned=1)
    verdict = PriceHistory(tmp_path / "h.db").judge("ICN", "BKK", "OW", "KRW", 150000, NOW)
    text = scan_message(ScanResult(settings, [route]), NOW, 20, rt, {("ICN", "BKK", "OW"): verdict}, searches=16)
    assert "기준선 수집 중(1일째)" in text and "🔁 왕복 3박, PAR 6박 · 출발 2월 5일(금)" in text
    assert "⇄ 방콕(BKK)" in text and "⇄ 파리(PAR)" not in text          # not priced: left out
    assert "분할발권" not in text                                          # split search didn't run
    assert "차단" not in text and "한도" not in text and "sgsync" not in text


def test_stays_per_destination_and_departure_on_the_one_way_day(monkeypatch):
    monkeypatch.setenv("STAY_NIGHTS", "3")
    monkeypatch.setenv("STAY_NIGHTS_BY_DEST", "PAR:6,rom:6")
    monkeypatch.setenv("DEPART_DAYS_AHEAD", "30")
    monkeypatch.setattr("services.icn_roundtrip.today_local", lambda: date(2027, 1, 2))
    rt = RoundTripSettings.from_env()
    assert rt.window == (date(2027, 2, 1), date(2027, 2, 1))
    assert rt.candidates("BKK") == [("2027-02-01", "2027-02-04")]
    assert rt.candidates("ROM") == [("2027-02-01", "2027-02-07")]


async def test_round_trips_reuse_the_one_way_search_and_rotate_destinations():
    provider = TableProvider({})
    settings = ScanSettings(origins=["ICN"], destinations=["A", "B", "C", "D"], hubs=[], dates=[], max_searches=8)
    searcher = Searcher(provider, settings)
    for dest in ["AAA", "BBB", "CCC", "DDD"]:                 # the one-way scan already searched these
        await searcher.search("ICN", dest, "2027-02-01")
    rt = RoundTripSettings(window=(date(2027, 2, 1), date(2027, 2, 1)), stay_min=3, stay_max=3)
    dests = ["AAA", "BBB", "CCC", "DDD"]
    day1 = await scan_round_trips(searcher, rt, ["ICN"], dests, lambda *a: None, today=date(2027, 1, 1))
    assert day1.planned == 2 and searcher.used == 8          # 2 searches each: round trip + one-way back
    first = {a[1] for a in provider.asked[4:] if a[0] == "ICN"}
    searcher2 = Searcher(TableProvider({}), settings)
    for dest in dests:
        await searcher2.search("ICN", dest, "2027-02-01")
    await scan_round_trips(searcher2, rt, ["ICN"], dests, lambda *a: None, today=date(2027, 1, 2))
    second = {a[1] for a in searcher2.provider.asked[4:] if a[0] == "ICN"}
    assert len(first) == 2 and len(second) == 2 and first != second


def test_old_round_trip_rows_are_keyed_by_stay_length(tmp_path):
    import sqlite3
    path = tmp_path / "h.db"
    PriceHistory(path).record(NOW - timedelta(days=1), [
        Observation("ICN", "BKK", "RT", "2027-02-05", 300000, "KRW", "roundtrip", return_date="2027-02-08")])
    rows = sqlite3.connect(path).execute("SELECT trip FROM observations").fetchall()
    assert rows == [("RT",)]
    PriceHistory(path)   # opening it again migrates
    assert sqlite3.connect(path).execute("SELECT trip FROM observations").fetchall() == [("RT3",)]


def test_silent_send_sets_disable_notification(monkeypatch):
    import httpx

    from tools import icn_deals
    sent = []

    def handler(request):
        import json
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    real_client = httpx.Client
    monkeypatch.setattr(icn_deals.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("DEAL_CHAT_ID", "-1001")
    monkeypatch.setenv("DEAL_SILENT", "1")
    assert icn_deals.send_telegram(["hi"]) == [7] and sent[0]["disable_notification"] is True
    monkeypatch.delenv("DEAL_SILENT")
    icn_deals.send_telegram(["hi"])
    assert sent[1]["disable_notification"] is False and "message_thread_id" not in sent[1]
