"""Every fare the Incheon alert sees, kept in SQLite, and the "cheaper than usual" judgement built on it.

A route is (origin, destination, trip): trip is "OW" (one-way) or "RT<nights>" such as "RT3" (a round trip
of that many nights, at the cheaper of one round-trip ticket and two one-ways). Its baseline is the median of
that route's observations over the last BASELINE_DAYS, across all travel dates, so it keeps growing while
the travel dates move forward every day. Why this rule is in README ("Cheaper than usual").
"""
from __future__ import annotations

import json
import os
import sqlite3
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from config import BASE_DIR

HISTORY_DB = Path(os.getenv("ICN_HISTORY_DB", str(BASE_DIR / "data" / "price_history.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    run_at TEXT NOT NULL,          -- ISO time of the run, Asia/Seoul
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    trip TEXT NOT NULL,            -- OW, or RT<nights> such as RT3
    depart_date TEXT NOT NULL,
    return_date TEXT,              -- RT only
    price REAL NOT NULL,
    currency TEXT NOT NULL,
    fare_kind TEXT NOT NULL,       -- oneway, roundtrip (one ticket) or two_oneways
    airline TEXT,
    details TEXT                   -- round trips: JSON with both ways of booking, for the alert
);
CREATE INDEX IF NOT EXISTS observations_route ON observations (origin, destination, trip, currency, run_at);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    alerted_at TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    trip TEXT NOT NULL,
    currency TEXT NOT NULL,
    price REAL NOT NULL
);
"""


@dataclass(frozen=True)
class DealRules:
    baseline_days: int = 30        # observations older than this don't count
    min_days: int = 7              # distinct days with observations before any judgement
    min_observations: int = 7
    discount: float = 0.15         # a deal is at least this far under the median...
    quantile: float = 0.20         # ...and at or under this quantile of the observations
    cooldown_days: int = 14        # after an alert, the same route is quiet for this long...
    redrop: float = 0.05           # ...unless the price falls this much further under the last alert

    @classmethod
    def from_env(cls) -> "DealRules":
        def number(name, default, kind=float):
            raw = os.getenv(name, "").strip()
            return kind(raw) if raw else default
        return cls(
            baseline_days=number("BASELINE_DAYS", 30, int), min_days=number("BASELINE_MIN_DAYS", 7, int),
            min_observations=number("BASELINE_MIN_OBSERVATIONS", 7, int),
            discount=number("DEAL_DISCOUNT", 0.15), quantile=number("DEAL_QUANTILE", 0.20),
            cooldown_days=number("ALERT_COOLDOWN_DAYS", 14, int), redrop=number("REALERT_DROP", 0.05),
        )


@dataclass
class Observation:
    origin: str
    destination: str
    trip: str
    depart_date: str
    price: float
    currency: str
    fare_kind: str
    return_date: Optional[str] = None
    airline: Optional[str] = None
    details: Optional[dict] = None


@dataclass
class StoredTrip:
    """A round trip as a collect run stored it, for the alert to show with its age."""
    origin: str
    destination: str
    trip: str                      # RT3, RT6...
    depart_date: str
    return_date: str
    price: float
    currency: str
    fare_kind: str
    observed_at: datetime
    details: dict
    airline: Optional[str] = None

    @property
    def nights(self) -> int:
        return int(self.trip[2:])


@dataclass
class Verdict:
    """What the alert says about one route's price."""
    status: str                    # collecting, usual or deal
    days: int                      # distinct days with observations (before this run)
    observations: int
    rules: DealRules
    day_number: int = 1            # which day of collecting this is, today included
    price: float = 0.0             # the price judged
    median: Optional[float] = None
    threshold: Optional[float] = None
    below_pct: Optional[int] = None    # how far under the median, when under it
    suppressed_by: Optional[float] = None  # an earlier alert at this price or lower keeps this deal quiet
    suppressed_at: Optional[str] = None

    @property
    def is_new_deal(self) -> bool:
        return self.status == "deal" and self.suppressed_by is None


def quantile(values: list[float], q: float) -> float:
    """Linear-interpolated quantile, q in [0, 1]."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


class PriceHistory:
    def __init__(self, path: Path = HISTORY_DB, rules: Optional[DealRules] = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(observations)")}
        if "details" not in columns:
            self.conn.execute("ALTER TABLE observations ADD COLUMN details TEXT")
        with self.conn:  # rows from before round trips were keyed by stay length: "RT" -> "RT3"
            self.conn.execute("UPDATE observations SET trip = 'RT' || CAST(julianday(return_date) - "
                              "julianday(depart_date) AS INTEGER) WHERE trip = 'RT' AND return_date IS NOT NULL")
        self.rules = rules or DealRules()

    def close(self) -> None:
        self.conn.close()

    def record(self, run_at: datetime, observations: list[Observation]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO observations (run_at, origin, destination, trip, depart_date, return_date, price,"
                " currency, fare_kind, airline, details) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(run_at.isoformat(timespec="seconds"), o.origin, o.destination, o.trip, o.depart_date,
                  o.return_date, o.price, o.currency, o.fare_kind, o.airline,
                  json.dumps(o.details, ensure_ascii=False) if o.details else None) for o in observations])

    def latest_round_trips(self, origin: str, destination: str, now: datetime,
                           max_age_days: int = 7) -> list[StoredTrip]:
        """The newest stored round trip per stay length for a route, if it's recent and hasn't departed."""
        since = (now - timedelta(days=max_age_days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT trip, depart_date, return_date, price, currency, fare_kind, run_at, details, airline"
            " FROM observations o"
            " WHERE origin=? AND destination=? AND trip LIKE 'RT%' AND run_at >= ? AND depart_date > ?"
            " AND run_at = (SELECT MAX(run_at) FROM observations i WHERE i.origin=o.origin"
            " AND i.destination=o.destination AND i.trip=o.trip) ORDER BY trip",
            (origin, destination, since, now.date().isoformat())).fetchall()
        return [StoredTrip(origin, destination, trip, dep, ret, price, currency, kind,
                           datetime.fromisoformat(run_at), json.loads(details) if details else {}, airline)
                for trip, dep, ret, price, currency, kind, run_at, details, airline in rows]

    def judge(self, origin: str, destination: str, trip: str, currency: str, price: float,
              now: datetime) -> Verdict:
        """The verdict for price, against observations before now (so this run never moves its own baseline)."""
        r = self.rules
        since = (now - timedelta(days=r.baseline_days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT run_at, price FROM observations WHERE origin=? AND destination=? AND trip=? AND currency=?"
            " AND run_at >= ? AND run_at < ?",
            (origin, destination, trip, currency, since, now.isoformat(timespec="seconds"))).fetchall()
        prices = [p for _, p in rows]
        seen_days = {run_at[:10] for run_at, _ in rows}
        days = len(seen_days)
        day_number = len(seen_days | {now.date().isoformat()})
        if days < r.min_days or len(prices) < r.min_observations:
            return Verdict("collecting", days, len(prices), r, day_number, price)
        median = statistics.median(prices)
        threshold = min(median * (1 - r.discount), quantile(prices, r.quantile))
        below = round((median - price) / median * 100) if price < median else None
        verdict = Verdict("deal" if price <= threshold else "usual", days, len(prices), r, day_number, price,
                          median, threshold, below)
        if verdict.status == "deal":
            cooldown = (now - timedelta(days=r.cooldown_days)).isoformat(timespec="seconds")
            row = self.conn.execute(
                "SELECT price, alerted_at FROM alerts WHERE origin=? AND destination=? AND trip=? AND currency=?"
                " AND alerted_at >= ? ORDER BY price LIMIT 1", (origin, destination, trip, currency, cooldown)).fetchone()
            if row and price > row[0] * (1 - r.redrop):
                verdict.suppressed_by, verdict.suppressed_at = row
        return verdict

    def mark_alerted(self, now: datetime, origin: str, destination: str, trip: str, currency: str,
                     price: float) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO alerts (alerted_at, origin, destination, trip, currency, price)"
                              " VALUES (?, ?, ?, ?, ?, ?)",
                              (now.isoformat(timespec="seconds"), origin, destination, trip, currency, price))
