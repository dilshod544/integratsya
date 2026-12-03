"""История банкомата по дням из отчётов BTech (те же данные, что на вкладке «Статистика»).

balanceHistory — остаток каждой кассеты на конец дня; turnoverHistory — выдачи по номиналам.
В turnoverHistory одна кассета встречается за день несколько раз, строки суммируются.
Первый день в ответе BTech неполный (начало диапазона попадает в его середину), он отбрасывается.

Снято (withdrawn) = падение остатка bill-кассет относительно предыдущего дня в ряду
(не день загрузки). Рядом отдаём presented / dispensed / rejected из turnover BTech.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set
from zoneinfo import ZoneInfo

from .utils import parse_dt, parse_int

MIN_NOMINAL = 1000
MAX_NOMINAL = 200_000


def _day(item: Dict[str, Any]) -> str:
    return str(item.get("date"))[:10]


def _without_first_day(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    days = {_day(i) for i in items}
    if not days:
        return []
    first = min(days)
    return [i for i in items if _day(i) != first]


def balance_rows(items: List[Dict[str, Any]], atm_id: int) -> List[Dict[str, Any]]:
    return [
        {
            "atm_id": atm_id,
            "day": _day(i),
            "cassette_index": i["index"],
            "unit_id": i.get("unitId"),
            "cassette_type": i.get("type"),
            "currency": i.get("currency"),
            "nominal": parse_int(i.get("values")),
            "count": parse_int(i.get("count")),
        }
        for i in _without_first_day(items)
    ]


def turnover_rows(items: List[Dict[str, Any]], atm_id: int) -> List[Dict[str, Any]]:
    totals: Dict[tuple, Dict[str, Any]] = {}
    for i in _without_first_day(items):
        key = (_day(i), i.get("currency") or "", parse_int(i.get("values")) or 0)
        row = totals.setdefault(key, {
            "atm_id": atm_id, "day": key[0], "currency": key[1], "nominal": key[2],
            "dispensed_count": 0, "presented_count": 0, "cash_in_count": 0,
        })
        row["dispensed_count"] += parse_int(i.get("dispensedCount")) or 0
        row["presented_count"] += parse_int(i.get("presentedCount")) or 0
        row["cash_in_count"] += parse_int(i.get("cashInCount")) or 0
    return list(totals.values())


def daily_series(
    balances: Iterable[Dict[str, Any]],
    turnovers: Iterable[Dict[str, Any]],
    load_days: Set[str],
) -> List[Dict[str, Any]]:
    """Ряд для графика: остаток UZS на конец дня и расход из кассет за день.

    withdrawn — сколько ушло из bill-кассет (prev_balance − balance), не в день загрузки.
    presented / dispensed — из turnover BTech; rejected ≈ dispensed − presented.
    withdrawn_gap — между соседними точками ряда больше одного календарного дня.
    withdrawn_estimated — устаревший флаг: True, если BTech не дал presented (для UI).
    """
    days: Dict[str, Dict[str, Any]] = {}
    for b in balances:
        day = str(b["day"])[:10]
        row = days.setdefault(day, {"day": day, "balance": 0.0, "notes": {}, "presented": None, "dispensed": None, "cash_in": None})
        nominal = b.get("nominal") or 0
        if b.get("cassette_type") == "BILLCASSETTE" and b.get("currency") == "UZS" and MIN_NOMINAL <= nominal <= MAX_NOMINAL:
            count = b.get("count") or 0
            row["balance"] += count * nominal
            row["notes"][str(nominal)] = row["notes"].get(str(nominal), 0) + count
    for t in turnovers:
        row = days.get(str(t["day"])[:10])
        if row is None or t.get("currency") != "UZS":
            continue
        for src, dst in (("presented_count", "presented"), ("dispensed_count", "dispensed"), ("cash_in_count", "cash_in")):
            row[dst] = (row[dst] or 0) + (t.get(src) or 0) * (t.get("nominal") or 0)

    series = [days[d] for d in sorted(days)]
    previous: Optional[Dict[str, Any]] = None
    for row in series:
        row["load"] = row["day"] in load_days
        row["rejected"] = None
        if row["dispensed"] is not None and row["presented"] is not None:
            row["rejected"] = max(0.0, row["dispensed"] - row["presented"])

        row["withdrawn"] = None
        row["withdrawn_gap"] = False
        row["withdrawn_estimated"] = row["presented"] is None
        if previous is not None and not row["load"]:
            try:
                d0 = date.fromisoformat(previous["day"])
                d1 = date.fromisoformat(row["day"])
                row["withdrawn_gap"] = (d1 - d0) != timedelta(days=1)
            except ValueError:
                row["withdrawn_gap"] = True
            row["withdrawn"] = max(0.0, previous["balance"] - row["balance"])
        previous = row
    return series


def snapshot_hourly_series(
    snapshots: Iterable[Dict[str, Any]],
    tz_name: str = "Asia/Tashkent",
    max_gap_hours: float = 3.0,
) -> List[Dict[str, Any]]:
    """Ряд по часам из наших опросов (atm_snapshots): остаток и падение к предыдущей точке.

    BTech hourly не отдаёт — только то, что успел собрать коллектор (~15 мин).
    На каждый локальный час берём последний снимок. presented/rejected здесь нет.
    """
    tz = ZoneInfo(tz_name)
    by_hour: Dict[str, Dict[str, Any]] = {}
    for s in snapshots:
        bal = s.get("cdm_total_uzs")
        at = parse_dt(s.get("polled_at"))
        if bal is None or at is None:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        local = at.astimezone(tz)
        key = local.replace(minute=0, second=0, microsecond=0).isoformat()
        prev = by_hour.get(key)
        if prev is None or local >= prev["_local"]:
            by_hour[key] = {
                "day": key[:16].replace("T", " "),  # YYYY-MM-DD HH:MM for axis/tip
                "at": at.isoformat(),
                "balance": float(bal),
                "presented": None,
                "dispensed": None,
                "rejected": None,
                "notes": {},
                "_local": local,
            }

    series = [by_hour[k] for k in sorted(by_hour)]
    previous: Optional[Dict[str, Any]] = None
    for row in series:
        local: datetime = row.pop("_local")
        row["load"] = False
        row["withdrawn"] = None
        row["withdrawn_gap"] = False
        row["withdrawn_estimated"] = True
        if previous is not None:
            prev_local: datetime = previous["_local_keep"]
            gap_h = (local - prev_local).total_seconds() / 3600.0
            row["withdrawn_gap"] = gap_h > max_gap_hours
            jump = row["balance"] - previous["balance"]
            if jump >= 10_000_000 and row["balance"] >= previous["balance"] * 1.15:
                row["load"] = True
            else:
                row["withdrawn"] = max(0.0, previous["balance"] - row["balance"])
        row["_local_keep"] = local
        previous = row
    for row in series:
        row.pop("_local_keep", None)
    return series
