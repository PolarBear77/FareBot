from datetime import date, datetime, timedelta

import pytest

from bot.formatting_ko import observed_ago, scan_message, stored_trip_lines, verdict_line
from providers.base import FlightOffer
from services import destinations
from services.icn_roundtrip import (ROUND_TRIP, TWO_ONEWAYS, Combo, Cursor, RoundTripSettings, TripPrice, collect,
                                    combos)
from services.icn_scan import RouteResult, ScanResult, ScanSettings, Searcher
from services.price_history import DealRules, Observation, PriceHistory, StoredTrip, quantile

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


def test_stays_per_destination_and_departure_on_the_one_way_day(monkeypatch):
    monkeypatch.setenv("STAY_NIGHTS", "3")
    monkeypatch.setenv("STAY_NIGHTS_BY_DEST", "PAR:6,rom:6")
    monkeypatch.setenv("DEPART_DAYS_AHEAD", "30")
    monkeypatch.setattr("services.icn_roundtrip.today_local", lambda: date(2027, 1, 2))
    rt = RoundTripSettings.from_env()
    assert rt.window == (date(2027, 2, 1), date(2027, 2, 1))
    assert rt.candidates("BKK") == [("2027-02-01", "2027-02-04")]
    assert rt.candidates("ROM") == [("2027-02-01", "2027-02-07")]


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


# ── collecting round trips ──────────────────────────────────────────────────────────

RT = RoundTripSettings(window=(date(2027, 2, 1), date(2027, 2, 1)), stay_min=3, stay_max=3, stays_by_dest={"PAR": (6, 6)})
DESTS = ["TYO", "OSA", "BKK", "DAD", "TPE", "SIN", "PAR", "ROM"]


def test_combos_are_one_per_route_and_stay_in_a_stable_order():
    found = combos(RT, ["ICN"], DESTS)
    assert [c.destination for c in found] == DESTS
    assert found[6] == Combo("ICN", "PAR", "2027-02-01", "2027-02-07") and found[7].nights == 3


class PricedProvider(TableProvider):
    """Every search finds one fare, except for places listed in blocked."""

    def __init__(self, blocked=()):
        super().__init__({})
        self.blocked = set(blocked)

    async def search_flights(self, origin, destination, day, currency="KRW", single_ticket_only=False,
                             expand_city=True, return_date=None):
        self.asked.append((origin, destination, day, return_date))
        if destination in self.blocked or origin in self.blocked:
            from providers.base import FlightSearchError
            raise FlightSearchError("blocked")
        return [offer(origin, destination, 300000 if return_date else 160000, day=day)]


async def test_collect_prices_the_next_combinations_and_cycles_through_all(tmp_path):
    cursor = Cursor(tmp_path / "rotation.json")
    settings = ScanSettings(origins=["ICN"], destinations=DESTS, hubs=[], dates=[], max_searches=6)
    seen = []
    for _ in range(5):
        provider = PricedProvider()
        result = await collect(Searcher(provider, settings), RT, ["ICN"], DESTS, cursor)
        assert len(provider.asked) == 6 and len(result.priced) == 2    # 2 combinations x 3 searches
        seen.append([c.destination for c, _ in result.priced])
    assert seen[:4] == [["TYO", "OSA"], ["BKK", "DAD"], ["TPE", "SIN"], ["PAR", "ROM"]]
    assert seen[4] == ["TYO", "OSA"] and result.total == 8           # a cycle is 4 runs


async def test_a_blocked_combination_stays_at_the_cursor(tmp_path):
    cursor = Cursor(tmp_path / "rotation.json")
    settings = ScanSettings(origins=["ICN"], destinations=DESTS, hubs=[], dates=[], max_searches=6)
    result = await collect(Searcher(PricedProvider(blocked={"OSA"}), settings), RT, ["ICN"], DESTS, cursor)
    assert [c.destination for c, _ in result.priced] == ["TYO"] and result.next == 1 and cursor.load() == 1


class PricedProviderWithStats(PricedProvider):
    concurrency = 1

    def stats(self):
        from providers.base import ProviderStats
        return ProviderStats(google_requests=len(self.asked))

    async def close(self):
        pass


async def test_collect_only_never_calls_telegram(monkeypatch, tmp_path):
    from tools import icn_deals
    monkeypatch.setattr(icn_deals, "CURSOR_FILE", tmp_path / "rotation.json")
    monkeypatch.setattr(icn_deals, "RUN_LOG", tmp_path / "runs.log")
    monkeypatch.setattr(icn_deals, "PriceHistory", lambda rules=None: PriceHistory(tmp_path / "h.db", rules))
    monkeypatch.setattr(icn_deals, "FastFlightsProvider", lambda: PricedProviderWithStats())
    monkeypatch.setattr(icn_deals, "send_telegram", lambda chunks: pytest.fail("collect-only sent to Telegram"))
    monkeypatch.setattr(icn_deals.httpx, "Client", lambda **kw: pytest.fail("collect-only opened an HTTP client"))
    monkeypatch.setenv("STAY_NIGHTS", "3")
    monkeypatch.setenv("COLLECT_SEARCHES_PER_RUN", "6")
    monkeypatch.setenv("GOOGLE_REQUEST_INTERVAL", "0")
    assert await icn_deals.collect_only() == 0
    rows = PriceHistory(tmp_path / "h.db").conn.execute("SELECT trip, COUNT(*) FROM observations GROUP BY trip").fetchall()
    assert dict(rows) == {"RT3": 2, "OW": 2}
    log = (tmp_path / "runs.log").read_text()
    assert "mode=collect" in log and "cursor=0->2 cycle=8" in log and "completed=yes" in log


# ── round trips in the alert ────────────────────────────────────────────────────────

def stored(price=865000, kind=ROUND_TRIP, hours_ago=5):
    details = {"round_trip": 865000, "two_oneways": 1052247, "rt_out": {"airline": "Lufthansa", "flight": "LH719+LH1872"},
               "out": {"price": 431400, "airline": "Etihad", "flight": "EY823+EY85"},
               "back": {"price": 620847, "airline": "ITA", "flight": "AZ758"}}
    return StoredTrip("ICN", "ROM", "RT6", "2027-02-01", "2027-02-07", price, "KRW", kind,
                      NOW - timedelta(hours=hours_ago), details)


def test_stored_round_trip_lines_say_how_old_they_are():
    text = "\n".join(stored_trip_lines(1, stored(), NOW))
    assert "2월 1일(월) → 2월 7일(일) · 6박 · 🕘 5시간 전 관측" in text
    assert "왕복 1장" in text and "편도 2장이면 ₩1,052,247 → 왕복 1장이 ₩187,247 쌈" in text and "LH719+LH1872" in text
    two = "\n".join(stored_trip_lines(1, stored(1052247, TWO_ONEWAYS, hours_ago=50), NOW))
    assert "2일 전 관측" in two and "① 가는 편 ₩431,400 · Etihad(EY823+EY85)" in two
    assert observed_ago(NOW - timedelta(minutes=2), NOW) == "방금 관측"


def test_latest_round_trip_per_stay_skips_old_and_departed(tmp_path):
    history = PriceHistory(tmp_path / "h.db")

    def rt(price, depart="2027-02-01", trip="RT3"):
        return Observation("ICN", "BKK", trip, depart, price, "KRW", "roundtrip", return_date="2027-02-04",
                           details={"round_trip": price})

    history.record(NOW - timedelta(days=2), [rt(400000)])
    history.record(NOW - timedelta(hours=3), [rt(380000)])
    history.record(NOW - timedelta(days=9), [rt(100000, trip="RT5")])                     # too old
    history.record(NOW - timedelta(hours=1), [rt(1, depart="2027-01-19", trip="RT4")])     # already departed
    (trip,) = history.latest_round_trips("ICN", "BKK", NOW)
    assert trip.price == 380000 and trip.nights == 3 and trip.details == {"round_trip": 380000}
    assert history.latest_round_trips("ICN", "TYO", NOW) == []


def test_alert_shows_stored_round_trips_and_leaves_out_routes_without_any():
    settings = ScanSettings(origins=["ICN"], destinations=["BKK", "ROM"], hubs=[], dates=["2027-02-01"])
    routes = [RouteResult("ICN", "BKK", "2027-02-01", cheapest=offer("ICN", "BKK", 150000)),
              RouteResult("ICN", "ROM", "2027-02-01", cheapest=offer("ICN", "ROM", 431400))]
    text = scan_message(ScanResult(settings, routes), NOW, 8, RT, [stored()], {}, searches=8)
    assert "⇄ 로마(ROM)" in text and "5시간 전 관측" in text and "⇄ 방콕(BKK)" not in text
    assert "분할발권" not in text and "차단" not in text and "한도" not in text


def test_rows_stored_before_details_still_render():
    old = StoredTrip("ICN", "TYO", "RT3", "2027-02-01", "2027-02-04", 386528, "KRW", TWO_ONEWAYS,
                     NOW - timedelta(minutes=20), {}, "Air Seoul")
    text = "\n".join(stored_trip_lines(1, old, NOW))
    assert "편도 2장</b>(따로 예약) · 가는 편 Air Seoul" in text and "20분 전 관측" in text
