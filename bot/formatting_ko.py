"""Korean HTML message for one Incheon fare scan (tools/icn_deals.py). Lines are self-contained, so
the message can be split on newlines like bot/formatting.py's."""
from __future__ import annotations

from datetime import date, datetime
from html import escape
from typing import Optional

from bot.formatting import MAX_MESSAGE_LENGTH, link
from providers.base import FlightOffer
from providers.fast_flights import build_google_flights_url
from services.icn_roundtrip import ROUND_TRIP, round_trip_url
from services.icn_scan import RouteResult, ScanResult
from services.price_history import StoredTrip, Verdict
from services.split_ticket import RISK_LABELS_KO, Risk, SplitItinerary

PLACE_NAMES_KO = {
    "ICN": "인천", "GMP": "김포", "PUS": "부산", "SEL": "서울",
    "TYO": "도쿄", "HND": "도쿄 하네다", "NRT": "도쿄 나리타", "OSA": "오사카", "KIX": "오사카 간사이",
    "ITM": "오사카 이타미", "BKK": "방콕", "DMK": "방콕 돈므앙", "DAD": "다낭", "TPE": "타이베이",
    "TSA": "타이베이 쑹산", "SIN": "싱가포르", "HKG": "홍콩", "PVG": "상하이 푸둥", "SHA": "상하이",
    "MNL": "마닐라", "CRK": "클라크", "PAR": "파리", "CDG": "파리 샤를드골", "ORY": "파리 오를리",
    "ROM": "로마", "FCO": "로마 피우미치노", "CIA": "로마 참피노", "LON": "런던", "LHR": "런던 히드로",
    "FUK": "후쿠오카", "CTS": "삿포로", "OKA": "오키나와", "CEB": "세부", "HAN": "하노이", "SGN": "호찌민",
    "KUL": "쿠알라룸푸르", "DPS": "발리", "DXB": "두바이", "IST": "이스탄불", "FRA": "프랑크푸르트",
    "BCN": "바르셀로나", "MAD": "마드리드", "PRG": "프라하", "VIE": "빈", "LAX": "로스앤젤레스", "NYC": "뉴욕",
}
WEEKDAYS_KO = "월화수목금토일"
SELF_TRANSFER_WARNING = (
    "⚠️ <b>자가환승(분할발권) 주의</b>: 두 구간은 <b>서로 다른 표</b>입니다. 첫 비행기가 늦어 다음 비행기를 "
    "놓쳐도 항공사가 책임지지 않으며, 두 번째 표는 환불·대체 없이 날아갈 수 있습니다. 경유지에서 "
    "입국심사·짐 찾기·재위탁·재보안검색을 직접 해야 하고, 경유국 비자/입국 요건도 직접 확인하세요."
)


def place(code: str) -> str:
    name = PLACE_NAMES_KO.get(code.upper())
    return f"{name}({code})" if name else code


def krw(amount: float) -> str:
    return f"₩{round(amount):,}"


def money(amount: float, currency: str) -> str:
    return krw(amount) if currency == "KRW" else f"{amount:,.0f} {currency}"


def day_label(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d.month}월 {d.day}일({WEEKDAYS_KO[d.weekday()]})"


def booking_url(offer: FlightOffer, searched_destination: Optional[str] = None) -> str:
    """Google Flights for the same route and day, in Korean and the offer's currency."""
    url = build_google_flights_url(offer.origin, searched_destination or offer.destination, offer.departure_date,
                                   currency=offer.currency)
    if "hl=&" in url:
        return url.replace("hl=&", "hl=ko&", 1)
    return f"{url}&hl=ko" if "?" in url and "hl=" not in url else url


def times(offer: FlightOffer) -> str:
    if not offer.departure_time or not offer.arrival_time:
        return "시간 미확인"
    plus = f"(+{offer.day_offset}일)" if offer.day_offset else ""
    return f"{offer.departure_time}→{offer.arrival_time}{plus}"


def stops(offer: FlightOffer) -> str:
    return "직항" if offer.is_direct else "경유"


def duration(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    return f"{hours}시간 {mins}분" if mins else f"{hours}시간"


def carrier(offer: FlightOffer) -> str:
    airline = escape(offer.airline or "항공사 미확인")
    return f"{airline}({escape(offer.flight_number)})" if offer.flight_number else airline


def offer_line(offer: FlightOffer, with_price: bool = True) -> str:
    text = f"{carrier(offer)} · {stops(offer)} · {times(offer)}"
    return f"{money(offer.price, offer.currency)} · {text}" if with_price else text


def manwon(amount: float, currency: str) -> str:
    """'45만원' for ₩452,300: the "usual price band" the owner reads at a glance."""
    return f"{int(amount // 10000)}만원" if currency == "KRW" and amount >= 10000 else money(amount, currency)


def verdict_line(verdict: Optional[Verdict], price: float, currency: str) -> Optional[str]:
    """The evidence behind "cheaper than usual", or why there is no judgement yet."""
    if verdict is None:
        return None
    r = verdict.rules
    if verdict.status == "collecting":
        return (f"   📊 기준선 수집 중({verdict.day_number}일째, 쌓인 관측 {verdict.observations}건) — "
                f"{r.min_days}일·{r.min_observations}건이 쌓이기 전에는 특가 판정 안 함")
    median = money(verdict.median, currency)
    basis = f"최근 {r.baseline_days}일 관측 {verdict.observations}건의 중앙값 {median}"
    if verdict.status == "deal":
        line = (f"   🔥 <b>평소 {manwon(verdict.median, currency)}대 → 지금 {money(price, currency)} "
                f"({verdict.below_pct}% 아래)</b> · {basis}")
        if verdict.suppressed_by is not None:
            line += (f" · {verdict.suppressed_at[5:10].replace('-', '/')}에 {money(verdict.suppressed_by, currency)}로 "
                     "이미 알린 가격대라 다시 알리지 않음")
        return line
    if verdict.below_pct:
        return (f"   📊 평소 {manwon(verdict.median, currency)}대 → 지금 {money(price, currency)} "
                f"({verdict.below_pct}% 아래, 특가 기준 {money(verdict.threshold, currency)} 이하는 아님) · {basis}")
    return f"   📊 평소 {manwon(verdict.median, currency)}대 → 지금 {money(price, currency)} (평소 수준 이상) · {basis}"


def typical_note(offer: FlightOffer) -> str:
    if offer.typical_min and offer.typical_max:
        return (f" (구글 기준 평소 {money(offer.typical_min, offer.currency)}~"
                f"{money(offer.typical_max, offer.currency)})")
    return ""


def route_lines(index: int, route: RouteResult, verdict: Optional[Verdict] = None) -> list[str]:
    head = f"{index}. <b>{place(route.origin)} → {place(route.destination)}</b> · {day_label(route.date)}"
    if route.error:
        return [head, "   조회 실패 (Google Flights 응답 없음)"]
    if not route.cheapest:
        return [head, "   이 날짜에 항공편 없음"]
    offer = route.cheapest
    lines = [head, f"   💰 {offer_line(offer)}{typical_note(offer)}"]
    if route.lowest_price and route.lowest_price < offer.price:
        lines.append(f"   ℹ️ 구글 요약에는 {money(route.lowest_price, offer.currency)}도 보임 (항공사·시간 미표시, 링크에서 확인)")
    direct = route.cheapest_direct
    if direct and direct is not offer:
        lines.append(f"   ✈️ 직항 최저 {offer_line(direct)}")
    evidence = verdict_line(verdict, offer.price, offer.currency)
    if evidence:
        lines.append(evidence)
    lines.append(f"   🔗 {link('Google Flights에서 보기', booking_url(offer, route.destination))}")
    return lines


def observed_ago(observed: datetime, now: datetime) -> str:
    """'방금 관측', '5시간 전 관측', '2일 전 관측': a stored round trip never reads as a live price."""
    minutes = int((now - observed).total_seconds() // 60)
    if minutes < 5:
        return "방금 관측"
    if minutes < 60:
        return f"{minutes}분 전 관측"
    if minutes < 24 * 60:
        return f"{minutes // 60}시간 전 관측"
    return f"{minutes // (24 * 60)}일 전 관측"


def _leg(leg: Optional[dict]) -> str:
    if not leg:
        return ""
    airline = escape(leg.get("airline") or "항공사 미확인")
    flight = f"({escape(leg['flight'])})" if leg.get("flight") else ""
    return f"{airline}{flight}"


def stored_trip_lines(index: int, trip: StoredTrip, now: datetime, verdict: Optional[Verdict] = None) -> list[str]:
    """A round trip from the price history, with when it was priced."""
    d, currency = trip.details, trip.currency
    lines = [f"{index}. <b>{place(trip.origin)} ⇄ {place(trip.destination)}</b> · {day_label(trip.depart_date)} → "
             f"{day_label(trip.return_date)} · {trip.nights}박 · 🕘 {observed_ago(trip.observed_at, now)}"]
    rt, pair = d.get("round_trip"), d.get("two_oneways")
    # Rows stored before the details were kept have only the airline of the outbound flight.
    first_leg = _leg(d.get("rt_out") or d.get("out")) or escape(trip.airline or "항공사 미확인")
    if trip.fare_kind == ROUND_TRIP:
        lines.append(f"   💰 <b>{money(trip.price, currency)}</b> · <b>왕복 1장</b> · 가는 편 {first_leg}")
        if pair is not None:
            lines.append(f"   ↔️ 편도 2장이면 {money(pair, currency)} → 왕복 1장이 {money(pair - trip.price, currency)} 쌈")
    elif d.get("out") and d.get("back"):
        lines.append(f"   💰 <b>{money(trip.price, currency)}</b> · <b>편도 2장</b>(따로 예약)")
        lines.append(f"   ① 가는 편 {money(d['out']['price'], currency)} · {_leg(d['out'])}")
        lines.append(f"   ② 오는 편 {money(d['back']['price'], currency)} · {_leg(d['back'])}")
    else:
        lines.append(f"   💰 <b>{money(trip.price, currency)}</b> · <b>편도 2장</b>(따로 예약) · 가는 편 {first_leg}")
    if trip.fare_kind != ROUND_TRIP and rt is not None:
        lines.append(f"   ↔️ 왕복 1장이면 {money(rt, currency)} → 편도 2장이 {money(rt - trip.price, currency)} 쌈")
    evidence = verdict_line(verdict, trip.price, currency)
    if evidence:
        lines.append(evidence)
    if trip.fare_kind == ROUND_TRIP:
        url = round_trip_url(trip.origin, trip.destination, trip.depart_date, trip.return_date, currency)
        lines.append(f"   🔗 {link('왕복 Google Flights에서 보기', url)}")
    else:
        out_url = build_google_flights_url(trip.origin, trip.destination, trip.depart_date, currency=currency)
        back_url = build_google_flights_url(trip.destination, trip.origin, trip.return_date, currency=currency)
        lines.append(f"   🔗 {link('가는 편', out_url.replace('hl=&', 'hl=ko&'))} · "
                     f"{link('오는 편', back_url.replace('hl=&', 'hl=ko&'))}")
    return lines


def split_lines(index: int, route: RouteResult, split: SplitItinerary) -> list[str]:
    pct = round(split.saving / split.through_price * 100)
    risk = RISK_LABELS_KO[split.risk]
    minutes = int(split.transfer.total_seconds() // 60)
    currency = split.first.currency
    return [
        f"{index}. 🧩 <b>{place(route.origin)} → {place(route.destination)}</b> · {place(split.hub)} "
        f"<b>자가환승</b> · {day_label(route.date)}",
        f"   합계 <b>{money(split.total, currency)}</b> — 한 장짜리 최저 {money(split.through_price, currency)}보다 "
        f"<b>{money(split.saving, currency)}({pct}%) 저렴</b>",
        f"   ① 1번 표 {place(split.first.origin)}→{place(split.first.destination)}: {offer_line(split.first)}",
        f"      🔗 {link('1번 표 예약', booking_url(split.first))}",
        f"   ② 2번 표 {place(split.second.origin)}→{place(split.second.destination)}: {offer_line(split.second)}",
        f"      🔗 {link('2번 표 예약', booking_url(split.second, route.destination))}",
        f"   ⏱ 경유지 대기 {duration(minutes)} · 연결 위험도 <b>{risk}</b>"
        + (" (짐 찾고 다시 부치기 빠듯할 수 있음)" if split.risk is Risk.MEDIUM else ""),
    ]


def _stays_label(rt) -> str:
    def one(low: int, high: int) -> str:
        return f"{low}박" if low == high else f"{low}~{high}박"
    parts = [one(rt.stay_min, rt.stay_max)]
    parts += [f"{code} {one(*stay)}" for code, stay in sorted(rt.stays_by_dest.items())]
    return ", ".join(parts)


def scan_message(result: ScanResult, sent_at: datetime, google_requests: Optional[int] = None,
                 rt_settings=None, stored_trips: Optional[list[StoredTrip]] = None,
                 verdicts: Optional[dict[tuple, Verdict]] = None, searches: Optional[int] = None) -> str:
    """The alert. What Google blocked or the budget left out is logged, not sent (the owner's choice):
    routes with no stored round trip and a split search that didn't run are simply absent. Round trips
    come from the collect runs' history, each labelled with its age."""
    s = result.settings
    verdicts = verdicts or {}
    origins = ", ".join(place(o) for o in s.origins)
    dates = ", ".join(day_label(d) for d in s.dates)
    lines = [
        f"✈️ <b>{escape(origins)} 출발 항공권 최저가</b>",
        f"📅 편도 출발 {dates} · 성인 1명 · {escape(s.currency)}",
    ]
    if rt_settings and rt_settings.is_scan:
        lines.append(f"🔁 왕복 {_stays_label(rt_settings)} · 하루 여러 번 나눠 조회한 최근 가격")
    lines += [f"🕘 조회 {sent_at:%Y-%m-%d %H:%M} (서울) · Google Flights 표시 가격", ""]

    deals = [(key, v) for key, v in verdicts.items() if v.is_new_deal]
    lines.append("🔥 <b>평소보다 싼 항공권</b>")
    if deals:
        for (origin, dest, trip), verdict in deals:
            round_trip = trip.startswith("RT")
            kind = f"왕복 {trip[2:]}박" if round_trip else "편도"
            lines.append(f"• <b>{place(origin)} {'⇄' if round_trip else '→'} {place(dest)}</b> ({kind}, 자세한 건 아래)")
            lines.append(verdict_line(verdict, verdict.price, s.currency))
    elif verdicts and all(v.status == "collecting" for v in verdicts.values()):
        day = max(v.day_number for v in verdicts.values())
        lines.append(f"기준선 수집 중({day}일째). 노선별 관측이 충분히 쌓이기 전에는 특가 판정을 하지 않습니다.")
    else:
        lines.append("이번 조회에서 새로 알릴 특가는 없습니다.")
    lines.append("")

    lines.append("🎫 <b>편도 한 장짜리(통짜) 최저가</b>")
    routes = sorted(result.routes, key=lambda r: (r.cheapest is None, r.cheapest.price if r.cheapest else 0))
    for i, route in enumerate(routes, 1):
        lines += route_lines(i, route, verdicts.get((route.origin, route.destination, "OW")))
    lines.append("")

    if stored_trips:
        lines.append("🔁 <b>왕복 최저가</b> (왕복 1장과 편도 2장 중 싼 쪽, 관측 시각 표시)")
        for i, trip in enumerate(sorted(stored_trips, key=lambda t: t.price), 1):
            lines += stored_trip_lines(i, trip, sent_at, verdicts.get((trip.origin, trip.destination, trip.trip)))
        lines.append("")

    if result.splits_searched:
        splits = sorted(((r, sp) for r in result.routes for sp in r.splits), key=lambda pair: -pair[1].saving)
        rules = s.rules
        lines.append("🧩 <b>분할발권(자가환승) 후보</b>")
        lines.append(f"기준: 경유지 대기 최소 {rules.min_hours:g}시간~최대 {rules.max_hours:g}시간, 같은 공항, "
                     f"한 장짜리보다 {money(s.min_saving, s.currency)} 이상 저렴한 조합만 표시")
        if splits:
            lines.append(SELF_TRANSFER_WARNING)
            for i, (route, split) in enumerate(splits, 1):
                lines += split_lines(i, route, split)
        else:
            lines.append(f"이번 조회에서는 조건을 만족하면서 한 장짜리보다 싼 조합이 없었습니다 "
                         f"(경유지×목적지 {result.split_pairs_checked}개 확인).")
        lines.append("")
    footer = (f"가격은 조회 시점 기준이며 예약 단계에서 바뀔 수 있습니다. "
              f"검색 {searches if searches is not None else result.searches}건")
    if google_requests is not None:
        footer += f"(Google 요청 {google_requests}회)"
    lines.append(footer + ".")
    return "\n".join(lines)


def split_message(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split on line boundaries so no HTML tag is cut."""
    chunks, current = [], ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks
