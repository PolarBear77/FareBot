"""The destination list for the Incheon alert (tools/icn_deals.py), kept in a JSON file so cities can be
added and removed without editing .env: from the bot (/icn) or the command line (tools.icn_deals dest).

Codes are checked when they are added, not when they are searched: an airport must be a known IATA
airport (airportsdata, MIT, offline) and a city code one of the metropolitan codes below.
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Optional

import airportsdata

from config import BASE_DIR
from services.airports_data import MULTI_AIRPORT_CITIES
from services.split_ticket import CITY_AIRPORTS

DESTINATIONS_FILE = Path(os.getenv("ICN_DESTINATIONS_FILE", str(BASE_DIR / "data" / "icn_destinations.json")))
DEFAULT_DESTINATIONS = "TYO,OSA,BKK,DAD,TPE,SIN,PAR,ROM"

# IATA metropolitan-area codes Google Flights accepts as one place (TYO = HND + NRT).
METRO_CODES = frozenset(MULTI_AIRPORT_CITIES) | frozenset(CITY_AIRPORTS) | {"SPK", "BER", "YMQ", "BUH", "REK"}

CODE = re.compile(r"[A-Z]{3}")


class InvalidCode(ValueError):
    pass


@lru_cache(maxsize=1)
def _airports() -> dict:
    return airportsdata.load("IATA")


def describe(code: str) -> Optional[str]:
    """'Da Nang International Airport (Đà Nẵng, VN)', 'city code (HND, NRT)', or None if unknown."""
    code = code.upper()
    airport = _airports().get(code)
    if airport and code not in METRO_CODES:
        return f"{airport['name']} ({airport['city']}, {airport['country']})"
    if code in METRO_CODES:
        members = sorted((CITY_AIRPORTS.get(code) or set(MULTI_AIRPORT_CITIES.get(code, []))) - {code})
        return f"city code ({', '.join(members)})" if members else "city code"
    return None


def validate(raw: str) -> str:
    """The code in upper case, or InvalidCode saying why it was refused."""
    code = raw.strip().upper()
    if not CODE.fullmatch(code):
        raise InvalidCode(f"'{raw.strip()}' is not a 3-letter IATA code")
    if describe(code) is None:
        raise InvalidCode(f"'{code}' is not a known airport or city code")
    return code


def _from_env() -> list[str]:
    raw = os.getenv("DESTINATIONS", "") or DEFAULT_DESTINATIONS
    return [c.strip().upper() for c in raw.replace(";", ",").split(",") if c.strip()]


def load(path: Optional[Path] = None) -> list[str]:
    """The saved list; before anything was added or removed, DESTINATIONS from .env (or the defaults)."""
    path = path or DESTINATIONS_FILE
    if path.exists():
        return list(json.loads(path.read_text(encoding="utf-8"))["destinations"])
    return _from_env()


def _save(codes: list[str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"destinations": codes}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)  # never leaves a half-written list behind


def add(raw: str, path: Optional[Path] = None) -> tuple[str, bool]:
    """(code, added); added is False when it was already on the list. Raises InvalidCode."""
    code = validate(raw)
    path = path or DESTINATIONS_FILE
    codes = load(path)
    if code in codes:
        return code, False
    _save(codes + [code], path)
    return code, True


def remove(raw: str, path: Optional[Path] = None) -> tuple[str, bool]:
    """(code, removed); removed is False when it wasn't on the list."""
    code = raw.strip().upper()
    path = path or DESTINATIONS_FILE
    codes = load(path)
    if code not in codes:
        return code, False
    _save([c for c in codes if c != code], path)
    return code, True
