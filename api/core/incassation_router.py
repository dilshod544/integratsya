"""Region-first incassation routes.

ATM of a viloyat are served only by incassation branches of the same viloyat.
Example: Samarkand ATMs → only Samarkand branches, never Jizzakh.

Each eligible branch gets the ATMs nearest to it; each tour is NN + 2-opt.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import AVG_SPEED_KMH, DEFAULT_CAPACITY, LOW_CASH_PCT, ROAD_FACTOR

log = logging.getLogger(__name__)
OSRM_BASE = os.getenv("OSRM_URL", "https://router.project-osrm.org").rstrip("/")
_TASHKENT_TZ = timezone(timedelta(hours=5))

# ── Canonical viloyat names (same spelling as ATM registry) ──

CANONICAL_REGIONS = (
    "Тошкент шаҳри",
    "Тошкент вилояти",
    "Андижон вилояти",
    "Бухоро вилояти",
    "Жиззах вилояти",
    "Қашқадарё вилояти",
    "Навоий вилояти",
    "Наманган вилояти",
    "Самарқанд вилояти",
    "Сирдарё вилояти",
    "Сурхондарё вилояти",
    "Фарғона вилояти",
    "Хоразм вилояти",
    "Қорақалпоғистон Республикаси",
)

# Readable Cyrillic/Latin keys; they are passed through `_norm` at import.
_EXPLICIT_RAW: Tuple[Tuple[str, str], ...] = (
    ("қорақалпоғистон республикаси", "Қорақалпоғистон Республикаси"),
    ("қорақалпоғистон", "Қорақалпоғистон Республикаси"),
    ("каракалпакстан", "Қорақалпоғистон Республикаси"),
    ("тошкент шаҳри", "Тошкент шаҳри"),
    ("тошкент шахри", "Тошкент шаҳри"),
    ("tashkent city", "Тошкент шаҳри"),
    ("тошкент вилояти", "Тошкент вилояти"),
    ("андижон вилояти", "Андижон вилояти"),
    ("бухоро вилояти", "Бухоро вилояти"),
    ("жиззах вилояти", "Жиззах вилояти"),
    ("қашқадарё вилояти", "Қашқадарё вилояти"),
    ("кашкадарья вилояти", "Қашқадарё вилояти"),
    ("навоий вилояти", "Навоий вилояти"),
    ("наманган вилояти", "Наманган вилояти"),
    ("самарқанд вилояти", "Самарқанд вилояти"),
    ("самарканд вилояти", "Самарқанд вилояти"),
    ("сирдарё вилояти", "Сирдарё вилояти"),
    ("сурхондарё вилояти", "Сурхондарё вилояти"),
    ("фарғона вилояти", "Фарғона вилояти"),
    ("фергана вилояти", "Фарғона вилояти"),
    ("хоразм вилояти", "Хоразм вилояти"),
    ("андижон", "Андижон вилояти"),
    ("бухоро", "Бухоро вилояти"),
    ("жиззах", "Жиззах вилояти"),
    ("қашқадарё", "Қашқадарё вилояти"),
    ("навоий", "Навоий вилояти"),
    ("наманган", "Наманган вилояти"),
    ("самарқанд", "Самарқанд вилояти"),
    ("самарканд", "Самарқанд вилояти"),
    ("сирдарё", "Сирдарё вилояти"),
    ("сурхондарё", "Сурхондарё вилояти"),
    ("фарғона", "Фарғона вилояти"),
    ("хоразм", "Хоразм вилояти"),
)

# District / city → viloyat when the string has no explicit "вилояти".
_PLACE_RAW: Dict[str, str] = {
    # Toshkent shahri
    "yunusobod": "Тошкент шаҳри",
    "chilonzor": "Тошкент шаҳри",
    "uchtepa": "Тошкент шаҳри",
    "mirzoulugbek": "Тошкент шаҳри",
    "mirobod": "Тошкент шаҳри",
    "olmazor": "Тошкент шаҳри",
    "sergeli": "Тошкент шаҳри",
    "yakkasaroy": "Тошкент шаҳри",
    "yangihayot": "Тошкент шаҳри",
    "bektemir": "Тошкент шаҳри",
    "shayxontohur": "Тошкент шаҳри",
    "yashnobod": "Тошкент шаҳри",
    # Toshkent viloyati
    "angren": "Тошкент вилояти",
    "chirchiq": "Тошкент вилояти",
    "bekobod": "Тошкент вилояти",
    "olmaliq": "Тошкент вилояти",
    "nurafshon": "Тошкент вилояти",
    "buka": "Тошкент вилояти",
    "pskent": "Тошкент вилояти",
    "qibray": "Тошкент вилояти",
    "yangiyol": "Тошкент вилояти",
    "gazalkent": "Тошкент вилояти",
    "ohangaron": "Тошкент вилояти",
    "parkent": "Тошкент вилояти",
    "zangiota": "Тошкент вилояти",
    "bostanliq": "Тошкент вилояти",
    "quyichirchiq": "Тошкент вилояти",
    "yuqorichirchiq": "Тошкент вилояти",
    # Samarqand (never Jizzakh)
    "narpay": "Самарқанд вилояти",
    "urgut": "Самарқанд вилояти",
    "kattaqorgon": "Самарқанд вилояти",
    "payariq": "Самарқанд вилояти",
    "ishtixon": "Самарқанд вилояти",
    "pastdargom": "Самарқанд вилояти",
    "nurobod": "Самарқанд вилояти",
    "qushrabot": "Самарқанд вилояти",
    "bulungur": "Самарқанд вилояти",
    "toyloq": "Самарқанд вилояти",
    "oqdaryo": "Самарқанд вилояти",
    "jambay": "Самарқанд вилояти",
    # Jizzakh
    "gallaorol": "Жиззах вилояти",
    "zaamin": "Жиззах вилояти",
    "zomin": "Жиззах вилояти",
    "dustlik": "Жиззах вилояти",
    "paxtakor": "Жиззах вилояти",
    "baxmal": "Жиззах вилояти",
    "mirzachol": "Жиззах вилояти",
    "arnasoy": "Жиззах вилояти",
    # Qashqadaryo
    "shahrisabz": "Қашқадарё вилояти",
    "qarshi": "Қашқадарё вилояти",
    "koson": "Қашқадарё вилояти",
    "muborak": "Қашқадарё вилояти",
    "guzor": "Қашқадарё вилояти",
    "kitob": "Қашқадарё вилояти",
    "chiroqchi": "Қашқадарё вилояти",
    "yakkabog": "Қашқадарё вилояти",
    "qorovulbozor": "Бухоро вилояти",
    "kogon": "Бухоро вилояти",
    "gijduvon": "Бухоро вилояти",
    # Sirdaryo (Yangier is NOT Jizzakh)
    "guliston": "Сирдарё вилояти",
    "yangier": "Сирдарё вилояти",
    "baxt": "Сирдарё вилояти",
    "sardoba": "Сирдарё вилояти",
    "xovos": "Сирдарё вилояти",
    # Fargona
    "qokon": "Фарғона вилояти",
    "margilon": "Фарғона вилояти",
    "rishton": "Фарғона вилояти",
    "quva": "Фарғона вилояти",
    # Surxondaryo
    "termiz": "Сурхондарё вилояти",
    "sariosiyo": "Сурхондарё вилояти",
    "denov": "Сурхондарё вилояти",
    "jarqorgon": "Сурхондарё вилояти",
    # Namangan
    "yangiqorgon": "Наманган вилояти",
    "chust": "Наманган вилояти",
    # Xorazm
    "urganch": "Хоразм вилояти",
    "xiva": "Хоразм вилояти",
    "topraqqala": "Хоразм вилояти",
    # Qoraqalpogiston
    "nukus": "Қорақалпоғистон Республикаси",
    "taxiatosh": "Қорақалпоғистон Республикаси",
    "qongirot": "Қорақалпоғистон Республикаси",
    "qonlikol": "Қорақалпоғистон Республикаси",
    "ellikqala": "Қорақалпоғистон Республикаси",
    # Andijon
    "xonobod": "Андижон вилояти",
    "asaka": "Андижон вилояти",
    "асака": "Андижон вилояти",
    # Navoiy
    "zarafshon": "Навоий вилояти",
    "uchquduq": "Навоий вилояти",
    # Cyrillic duplicates for жойлашуви
    "юнусобод": "Тошкент шаҳри",
    "чилонзор": "Тошкент шаҳри",
    "учтепа": "Тошкент шаҳри",
    "мирзо улуғбек": "Тошкент шаҳри",
    "миробод": "Тошкент шаҳри",
    "олмазор": "Тошкент шаҳри",
    "сергели": "Тошкент шаҳри",
    "яккасарой": "Тошкент шаҳри",
    "ангрен": "Тошкент вилояти",
    "чирчиқ": "Тошкент вилояти",
    "бекобод": "Тошкент вилояти",
    "олмалиқ": "Тошкент вилояти",
    "нурафшон": "Тошкент вилояти",
    "нарпай": "Самарқанд вилояти",
    "шаҳрисабз": "Қашқадарё вилояти",
    "қарши": "Қашқадарё вилояти",
    "косон": "Қашқадарё вилояти",
    "янгиер": "Сирдарё вилояти",
    "гулистон": "Сирдарё вилояти",
    "қўқон": "Фарғона вилояти",
    "марғилон": "Фарғона вилояти",
    "термиз": "Сурхондарё вилояти",
    "сариосиё": "Сурхондарё вилояти",
    "денов": "Сурхондарё вилояти",
    "урганч": "Хоразм вилояти",
    "хива": "Хоразм вилояти",
    "нукус": "Қорақалпоғистон Республикаси",
    "хонобод": "Андижон вилояти",
}


def _norm(value: Any) -> str:
    text = str(value or "").lower()
    repl = {
        "ё": "е", "ў": "у", "қ": "к", "ғ": "г", "ҳ": "х",
        "'": "", "`": "", "’": "", "ʻ": "",
    }
    for src, dst in repl.items():
        text = text.replace(src, dst)
    return "".join(ch for ch in text if ch.isalnum())


_EXPLICIT_PHRASES: Tuple[Tuple[str, str], ...] = tuple(
    (_norm(key), name) for key, name in _EXPLICIT_RAW
)
_PLACE_TO_REGION: Dict[str, str] = {_norm(key): name for key, name in _PLACE_RAW.items()}


def canonical_region(*parts: Any) -> Optional[str]:
    """Map any region / city / address blob to one of 14 canonical viloyats."""
    blob = _norm(" ".join(str(p) for p in parts if p))
    if not blob:
        return None

    # Toshkent shahri vs viloyati must be decided before the generic "тошкент" token.
    if "тошкентшахри" in blob or "тошкентшахр" in blob:
        return "Тошкент шаҳри"
    if "тошкентвилояти" in blob or "тошкентвилоят" in blob:
        return "Тошкент вилояти"

    for phrase, name in _EXPLICIT_PHRASES:
        if phrase in blob:
            return name

    # City / tuman fallback. Prefer longer keys.
    for place in sorted(_PLACE_TO_REGION, key=len, reverse=True):
        if place in blob:
            return _PLACE_TO_REGION[place]

    if "тошкент" in blob or "ташкент" in blob or "toshkent" in blob or "tashkent" in blob:
        return "Тошкент шаҳри"
    return None


def km(a: Dict[str, Any], b: Dict[str, Any]) -> float:
    dlat = radians(b["lat"] - a["lat"])
    dlon = radians(b["lon"] - a["lon"])
    x = (
        sin(dlat / 2) ** 2
        + cos(radians(a["lat"])) * cos(radians(b["lat"])) * sin(dlon / 2) ** 2
    )
    return 6371 * 2 * asin(sqrt(min(1.0, x)))


def _closed_length(depot: Dict[str, Any], stops: Sequence[Dict[str, Any]]) -> float:
    if not stops:
        return 0.0
    dist = km(depot, stops[0])
    for i in range(len(stops) - 1):
        dist += km(stops[i], stops[i + 1])
    dist += km(stops[-1], depot)
    return dist


def nearest_neighbor(depot: Dict[str, Any], points: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    remaining = list(points)
    out: List[Dict[str, Any]] = []
    cur = depot
    while remaining:
        nxt = min(remaining, key=lambda x: km(cur, x))
        remaining.remove(nxt)
        out.append(nxt)
        cur = nxt
    return out


def two_opt(depot: Dict[str, Any], stops: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """2-opt improvement of a closed tour depot → stops → depot."""
    if len(stops) < 4:
        return stops
    route = list(stops)
    improved = True
    while improved:
        improved = False
        best = _closed_length(depot, route)
        for i in range(len(route) - 1):
            for j in range(i + 2, len(route)):
                candidate = route[:i] + list(reversed(route[i:j])) + route[j:]
                length = _closed_length(depot, candidate)
                if length + 1e-9 < best:
                    route = candidate
                    best = length
                    improved = True
                    break
            if improved:
                break
    return route


def optimize_tour(depot: Dict[str, Any], points: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return two_opt(depot, nearest_neighbor(depot, points))


def _split_by_capacity(
    depot: Dict[str, Any],
    points: List[Dict[str, Any]],
    max_stops: int,
) -> List[List[Dict[str, Any]]]:
    if max_stops <= 0 or len(points) <= max_stops:
        return [points] if points else []
    remaining = list(points)
    groups: List[List[Dict[str, Any]]] = []
    while remaining:
        seed = max(remaining, key=lambda p: km(depot, p))
        remaining.remove(seed)
        group = [seed]
        while remaining and len(group) < max_stops:
            last = group[-1]
            nxt = min(remaining, key=lambda p: km(last, p))
            remaining.remove(nxt)
            group.append(nxt)
        groups.append(group)
    return groups


def _item_region(item: Dict[str, Any]) -> Optional[str]:
    return canonical_region(
        item.get("region"),
        item.get("address"),
        item.get("branch"),
    )


def hours_to_low_cash(atm: Dict[str, Any]) -> Optional[float]:
    """Часы до порога LOW_CASH_PCT. Если для ATM есть прогноз снятий
    (atm_monitor/forecast.py, XGBoost по истории BTech) — по нему, иначе
    консервативная оценка расхода от текущей заполненности."""
    cap = atm.get("capacity") or DEFAULT_CAPACITY
    # Доступные деньги (без неисправных кассет), если известны.
    bal = atm.get("available_balance", atm.get("balance"))
    if bal is None or not cap:
        return None
    ml_per_day = atm.get("ml_withdrawal_per_day")
    if ml_per_day is not None:
        low = cap * LOW_CASH_PCT
        if bal <= low:
            return 0.0
        if ml_per_day <= 0:
            return None  # снятий не ожидается — инкассация не нужна
        return round((bal - low) / ml_per_day * 24, 1)
    pct = bal / cap
    burn_per_day = max(cap * 0.035, (1 - pct) * cap * 0.18)
    if burn_per_day <= 0:
        return None
    hours = (bal - cap * LOW_CASH_PCT) / burn_per_day * 24
    return round(max(0.0, hours), 1)


def _stop_payload(atm: Dict[str, Any]) -> Dict[str, Any]:
    cap = atm.get("capacity") or DEFAULT_CAPACITY
    bal = atm.get("balance")
    refill = 0
    if bal is None:
        refill = int(cap * 0.8)
    else:
        refill = max(0, int(cap * 0.8 - bal))
    return {
        "terminal_id": atm.get("terminal_id"),
        "atm_id": atm.get("terminal_id"),
        "name": atm.get("atm_number") or atm.get("terminal_id"),
        "bank": atm.get("branch") or "",
        "address": atm.get("address") or "",
        "lat": atm["lat"],
        "lon": atm["lon"],
        "status": atm.get("status") or "unknown",
        "balance": bal if bal is not None else 0,
        "balance_pct": atm.get("balance_pct") or 0,
        "refill_amount": refill,
        "hours_to_low_cash": hours_to_low_cash(atm),
    }


def build_regional_routes(
    atms: List[Dict[str, Any]],
    branches: List[Dict[str, Any]],
    status: str = "warning",
    speed_kmh: float = AVG_SPEED_KMH,
    max_stops: int = 12,
    snap_roads: bool = True,
) -> Dict[str, Any]:
    speed = speed_kmh or AVG_SPEED_KMH
    valid = [
        b for b in branches
        if int(b.get("incassation") or 0) == 1
        and b.get("lat") is not None
        and b.get("lon") is not None
    ]
    eligible = [a for a in atms if a.get("lat") is not None and a.get("lon") is not None]

    if status == "critical":
        targets = [a for a in eligible if a.get("status") == "critical"]
    elif status == "warning":
        targets = [a for a in eligible if a.get("status") in ("critical", "warning")]
    else:
        targets = list(eligible)

    # Норма / нет баланса → не заправляем. Никакого fallback на все ATM.

    depots_by_region: Dict[str, List[Dict[str, Any]]] = {}
    for b in valid:
        region = _item_region(b)
        if not region:
            continue
        b = dict(b)
        b["_canon_region"] = region
        depots_by_region.setdefault(region, []).append(b)

    groups: Dict[str, List[Dict[str, Any]]] = {}
    unmatched_region_atms: List[str] = []
    for a in targets:
        region = _item_region(a)
        if not region:
            unmatched_region_atms.append(str(a.get("terminal_id")))
            continue
        groups.setdefault(region, []).append(a)

    cars: List[Dict[str, Any]] = []
    unserved: List[Dict[str, Any]] = []

    for region, region_atms in groups.items():
        depots = depots_by_region.get(region) or []
        if not depots:
            unserved.append({
                "region": region,
                "atms": [a["terminal_id"] for a in region_atms],
                "reason": "В этом вилояте нет филиала с «Инкассация = 1»",
            })
            continue

        assignments: Dict[str, Dict[str, Any]] = {
            str(b.get("id") or b.get("local_code")): {"branch": b, "atms": []}
            for b in depots
        }
        for atm in region_atms:
            depot = min(depots, key=lambda d: km(d, atm))
            key = str(depot.get("id") or depot.get("local_code"))
            assignments[key]["atms"].append(atm)

        for part in assignments.values():
            branch, pts = part["branch"], part["atms"]
            if not pts:
                continue
            for chunk_i, chunk in enumerate(_split_by_capacity(branch, pts, max_stops)):
                seq = optimize_tour(branch, chunk)
                route_pts = [branch, *seq, branch]
                raw_km = sum(km(route_pts[i], route_pts[i + 1]) for i in range(len(route_pts) - 1))
                road_km = raw_km * ROAD_FACTOR
                minutes = round(road_km / speed * 60)
                stops = [_stop_payload(a) for a in seq]
                refill_total = sum(s["refill_amount"] for s in stops)
                code = branch.get("local_code") or branch.get("number") or ""
                label = f"{region} · {code}"
                if chunk_i:
                    label += f" · рейс {chunk_i + 1}"
                cars.append({
                    "region": region,
                    "label": label,
                    "departure_branch": {
                        "local_code": branch.get("local_code"),
                        "address": branch.get("address"),
                        "name": f"Филиал {code}",
                        "lat": branch["lat"],
                        "lon": branch["lon"],
                    },
                    "stops": stops,
                    "geometry": [{"lat": p["lat"], "lon": p["lon"]} for p in route_pts],
                    "distance_km": round(road_km, 2),
                    "total_dist_km": round(road_km, 2),
                    "est_time_min": minutes,
                    "refill_total": refill_total,
                })

    if unmatched_region_atms:
        unserved.append({
            "region": "Не указан",
            "atms": unmatched_region_atms,
            "reason": "Не удалось определить вилоят ATM",
        })

    cars.sort(key=lambda c: (c["region"], c["label"]))
    if snap_roads and cars:
        _snap_cars_to_roads(cars, speed)

    assign_calendar_dates(cars)

    return {
        "strategy": "Только ATM ниже нормы → свой вилоят → ближайший филиал → NN+2-opt → дороги OSRM → календарь",
        "cars": cars,
        "unserved_regions": unserved,
        "fallback_unknown_balances": False,
        "diagnostics": {
            "atms_total": len(atms),
            "atms_with_coordinates": len(eligible),
            "eligible_branches": len(valid),
            "target_atms": len(targets),
            "skipped_ok": sum(1 for a in eligible if a.get("status") == "ok"),
            "regions_with_targets": len(groups),
            "regions_with_depots": len(depots_by_region),
            "matched_regions": sorted(set(groups) & set(depots_by_region)),
        },
        "total_stops": sum(len(c["stops"]) for c in cars),
        "total_dist_km": round(sum(c["distance_km"] for c in cars), 2),
        "est_time_min": sum(c["est_time_min"] for c in cars),
    }


def assign_calendar_dates(cars: List[Dict[str, Any]], workday_min: int = 8 * 60) -> None:
    """Pack each viloyat's trips into working days starting today (UTC+5)."""
    today = datetime.now(_TASHKENT_TZ).date()
    by_region: Dict[str, List[Dict[str, Any]]] = {}
    for car in cars:
        by_region.setdefault(car["region"], []).append(car)

    for group in by_region.values():
        group.sort(key=lambda c: (
            0 if any(s.get("status") == "critical" for s in c["stops"]) else 1,
            -len(c["stops"]),
        ))
        day_offset = 0
        used = 0
        for car in group:
            dur = int(car.get("est_time_min") or 45)
            if used and used + dur > workday_min:
                day_offset += 1
                used = 0
            planned = today + timedelta(days=day_offset)
            car["planned_date"] = planned.isoformat()
            if any(s.get("status") == "critical" for s in car["stops"]):
                car["priority"] = "critical"
            elif any(s.get("status") == "warning" for s in car["stops"]):
                car["priority"] = "high"
            else:
                car["priority"] = "planned"
            used += dur


def _clean_osrm_points(points: Sequence[Dict[str, Any]]) -> List[Dict[str, float]]:
    cleaned: List[Dict[str, float]] = []
    for p in points or []:
        lat = p.get("lat") if p.get("lat") is not None else p.get("latitude")
        lon = p.get("lon") if p.get("lon") is not None else p.get("lng", p.get("longitude"))
        try:
            lat_f, lon_f = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if abs(lat_f) < 0.01 and abs(lon_f) < 0.01:
            continue
        if not (-90 <= lat_f <= 90 and -180 <= lon_f <= 180):
            continue
        cleaned.append({"lat": lat_f, "lon": lon_f})
    return cleaned


# Пути до OSRM по очереди: напрямую, затем через прокси банка (в закрытой сети банка
# интернет только через него). .env настраивать не нужно; OSRM_PROXY — по желанию.
BANK_PROXY = os.getenv("OSRM_PROXY", "http://172.25.42.94:8181")
CONNECT_TIMEOUT = 4          # сек на соединение: недоступный путь отсекается быстро
DOWN_FOR_SEC = 600           # все пути не работают — 10 мин не пробуем, считаем по запасной оценке

_working: Optional[Tuple[str, Optional[str]]] = None   # (метод urllib|curl, прокси) — что сработало
_down_until = 0.0
_down_reason: Optional[str] = None
_state_lock = __import__("threading").Lock()


def routing_status() -> Dict[str, Any]:
    """Для страницы: доступен ли сервис маршрутов и каким путём."""
    import time as _time
    down = _time.time() < _down_until
    return {
        "available": not down,
        "base": OSRM_BASE,
        "via": None if not _working else ("прокси " + _working[1] if _working[1] else "напрямую"),
        "error": _down_reason if down else None,
        "retry_in_sec": max(0, int(_down_until - _time.time())) if down else 0,
    }


def _try_urllib(url: str, proxy: Optional[str], timeout: int) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """(json, http_code). Ошибки соединения/TLS — исключение."""
    import ssl
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        ctx = ssl.create_default_context()  # системные сертификаты; проверку не отключаем
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, headers={"User-Agent": "bank-intelligence/1.0"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), resp.status
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8")), exc.code   # OSRM отдаёт ошибку JSON-ом (NoRoute и т.п.)
        except Exception:  # noqa: BLE001
            return None, exc.code


def _try_curl(url: str, proxy: Optional[str], timeout: int) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """Системный curl (есть в macOS, Linux и Windows 10+): нужен, когда TLS из Python
    не договаривается с сервером (старый LibreSSL в Python 3.9 на macOS)."""
    import subprocess
    cmd = ["curl", "-sS", "--connect-timeout", str(CONNECT_TIMEOUT), "--max-time", str(timeout),
           "-A", "bank-intelligence/1.0", "-w", "\n%{http_code}"]
    cmd += ["-x", proxy] if proxy else ["--noproxy", "*"]
    out = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5, check=False)
    if out.returncode:
        raise OSError(f"curl rc={out.returncode}: {out.stderr.strip()[:160]}")
    body, _, code = out.stdout.rpartition("\n")
    try:
        return json.loads(body), int(code)
    except (ValueError, json.JSONDecodeError):
        return None, int(code) if code.isdigit() else None


def _reachable(url: str, proxy: Optional[str]) -> bool:
    """Открывается ли TCP до сервера (или до прокси) за CONNECT_TIMEOUT — чтобы не ждать
    полный таймаут запроса на заведомо закрытом пути."""
    import socket
    from urllib.parse import urlsplit
    u = urlsplit(proxy or url)
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname, port), timeout=CONNECT_TIMEOUT):
            return True
    except OSError:
        return False


def osrm_is_down() -> bool:
    """Совместимость: True, если circuit breaker (routing_status) закрыт."""
    return not routing_status()["available"]


def mark_osrm_down(seconds: float = DOWN_FOR_SEC) -> None:
    """Продлить cooldown после явного сбоя table/route."""
    global _down_until, _down_reason
    import time as _time
    with _state_lock:
        _down_until = max(_down_until, _time.time() + seconds)
        _down_reason = _down_reason or "cooldown"
    log.warning("OSRM cooldown %.0fs — используем оценку по прямой", seconds)



def _fetch_json(url: str, timeout: int = 15, attempts: int = 3) -> Optional[Dict[str, Any]]:
    """GET JSON с OSRM. Пробует пути (напрямую / прокси банка) × (urllib / curl) и
    запоминает сработавший. Если не сработал ни один — DOWN_FOR_SEC сразу отвечает None,
    чтобы страница не ждала таймаутов десятков запросов. 429/5xx — повтор с паузой."""
    global _working, _down_until, _down_reason
    import time as _time

    if _time.time() < _down_until:
        return None
    options: List[Tuple[str, Optional[str]]] = []
    if _working:
        options.append(_working)
    for proxy in (None, BANK_PROXY or None):
        for method in ("urllib", "curl"):
            if (method, proxy) not in options:
                options.append((method, proxy))

    errors: List[str] = []
    closed: set = set()
    for method, proxy in options:
        if proxy in closed:
            continue
        if (method, proxy) != _working and not _reachable(url, proxy):
            closed.add(proxy)
            errors.append(f"нет соединения {'с прокси ' + proxy if proxy else 'с ' + OSRM_BASE} за {CONNECT_TIMEOUT} с")
            continue
        fn = _try_urllib if method == "urllib" else _try_curl
        for attempt in range(attempts):
            if attempt:
                _time.sleep(1.0 * attempt)
            try:
                payload, code = fn(url, proxy, timeout)
            except Exception as exc:  # noqa: BLE001 — путь не работает: пробуем следующий
                errors.append(f"{method}{' через ' + proxy if proxy else ' напрямую'}: {str(exc)[:120]}")
                break
            if code in (429, 502, 503, 504):
                errors.append(f"{method}: HTTP {code}")
                continue                      # тот же путь, повтор
            if payload is None:
                errors.append(f"{method}{' через ' + proxy if proxy else ''}: HTTP {code}, не JSON")
                break                          # прокси ответил своей страницей — следующий путь
            with _state_lock:
                if _working != (method, proxy):
                    log.info("OSRM: работает %s %s", method, "через " + proxy if proxy else "напрямую")
                _working = (method, proxy)
                _down_reason = None
            return payload
        else:
            if errors and "HTTP 429" in errors[-1]:
                return None                    # сервис жив, просто ограничил частоту
    with _state_lock:
        _working = None
        _down_until = _time.time() + DOWN_FOR_SEC
        _down_reason = "; ".join(errors[-4:]) or "нет ответа"
    log.warning("OSRM недоступен ни напрямую, ни через прокси — %s мин считаем по прямой. %s",
                DOWN_FOR_SEC // 60, _down_reason)
    return None


def _osrm_geometry(points: Sequence[Dict[str, Any]], timeout: int = 15) -> Tuple[Optional[List[Dict[str, float]]], Optional[float]]:
    pts = _clean_osrm_points(points)
    if len(pts) < 2:
        return None, None
    coords = ";".join(f"{p['lon']},{p['lat']}" for p in pts)
    payload = _fetch_json(f"{OSRM_BASE}/route/v1/driving/{coords}?overview=full&geometries=geojson&steps=false", timeout)
    if not payload or payload.get("code") != "Ok" or not payload.get("routes"):
        return None, None
    route = payload["routes"][0]
    geometry = [
        {"lat": lat, "lon": lon}
        for lon, lat in route["geometry"]["coordinates"]
    ]
    return geometry, route.get("distance", 0) / 1000.0


def osrm_route_geometry(points: Sequence[Dict[str, Any]], timeout: int = 15) -> Tuple[Optional[List[Dict[str, float]]], Optional[float]]:
    """Snap waypoints to driving roads. Chunks long tours so OSRM URL stays valid."""
    pts = _clean_osrm_points(points)
    if len(pts) < 2:
        return None, None
    chunk_size = 24
    if len(pts) <= chunk_size:
        return _osrm_geometry(pts, timeout=timeout)

    geom_all: List[Dict[str, float]] = []
    dist_all = 0.0
    i = 0
    while i < len(pts) - 1:
        chunk = pts[i : i + chunk_size]
        if len(chunk) < 2:
            break
        geom, dist = _osrm_geometry(chunk, timeout=timeout)
        if not geom:
            return None, None
        if geom_all:
            geom_all.extend(geom[1:])
        else:
            geom_all.extend(geom)
        dist_all += float(dist or 0)
        i += chunk_size - 1
    return geom_all or None, dist_all if geom_all else None


OSRM_TABLE_MAX = 90   # публичный OSRM принимает до 100 точек в одном запросе таблицы


def _osrm_get(url: str, timeout: int) -> Optional[Dict[str, Any]]:
    payload = _fetch_json(url, timeout)
    return payload if payload and payload.get("code") == "Ok" else None


def straight_leg(a: Dict[str, Any], b: Dict[str, Any], speed_kmh: float = AVG_SPEED_KMH) -> Tuple[float, float]:
    """Запасная оценка без OSRM: (минуты, км) по прямой × ROAD_FACTOR."""
    d = km(a, b) * ROAD_FACTOR
    return d / (speed_kmh or AVG_SPEED_KMH) * 60.0, d


def road_matrix(
    sources: Sequence[Dict[str, Any]],
    destinations: Sequence[Dict[str, Any]],
    timeout: int = 3,
) -> Tuple[List[List[float]], List[List[float]], str]:
    """Время (мин) и расстояние (км) по дорогам от каждой точки sources до каждой destinations.

    OSRM table, порциями до OSRM_TABLE_MAX точек. Пара, которую OSRM не посчитал, и весь
    расчёт без связи с OSRM — по прямой × ROAD_FACTOR. Третий элемент — "osrm" или "straight".

    Если OSRM недоступен (DNS/таймаут) — сразу прямая оценка, без повторных долгих ожиданий."""
    n, m = len(sources), len(destinations)
    minutes = [[0.0] * m for _ in range(n)]
    kms = [[0.0] * m for _ in range(n)]
    for i, a in enumerate(sources):
        for j, b in enumerate(destinations):
            minutes[i][j], kms[i][j] = straight_leg(a, b)
    if not n or not m:
        return minutes, kms, "straight"
    if osrm_is_down():
        return minutes, kms, "straight"
    provider = "osrm"
    src_step = max(1, min(n, OSRM_TABLE_MAX // 2))
    dst_step = max(1, OSRM_TABLE_MAX - src_step)
    for si in range(0, n, src_step):
        src = list(sources[si:si + src_step])
        for di in range(0, m, dst_step):
            if osrm_is_down():
                provider = "straight"
                break
            dst = list(destinations[di:di + dst_step])
            pts = src + dst
            coords = ";".join(f"{float(p['lon']):.6f},{float(p['lat']):.6f}" for p in pts)
            s_idx = ";".join(str(k) for k in range(len(src)))
            d_idx = ";".join(str(len(src) + k) for k in range(len(dst)))
            # Одна попытка, короткий timeout — иначе страница «План» висит десятки секунд
            payload = _fetch_json(
                f"{OSRM_BASE}/table/v1/driving/{coords}?sources={s_idx}&destinations={d_idx}"
                "&annotations=duration,distance",
                timeout=timeout,
                attempts=1,
            )
            if not payload or payload.get("code") != "Ok":
                provider = "straight"
                mark_osrm_down()
                continue
            for i, row in enumerate(payload.get("durations") or []):
                for j, sec in enumerate(row):
                    dist = (payload.get("distances") or [[None] * len(row)] * len(src))[i][j]
                    if sec is not None and dist is not None:
                        minutes[si + i][di + j] = float(sec) / 60.0
                        kms[si + i][di + j] = float(dist) / 1000.0
    return minutes, kms, provider


def order_by_time(matrix: List[List[float]], stops: List[int], depot: int = 0) -> List[int]:
    """Порядок объезда stops (индексы матрицы времени) из depot и обратно: ближайший сосед + 2-opt."""
    if len(stops) <= 1:
        return list(stops)
    rest, cur, seq = set(stops), depot, []
    while rest:
        nxt = min(rest, key=lambda k: matrix[cur][k])
        seq.append(nxt)
        rest.remove(nxt)
        cur = nxt

    def length(s: List[int]) -> float:
        path = [depot, *s, depot]
        return sum(matrix[path[i]][path[i + 1]] for i in range(len(path) - 1))

    best, improved = length(seq), True
    while improved:
        improved = False
        # 2-opt: разворот участка
        for i in range(len(seq) - 1):
            for j in range(i + 1, len(seq)):
                cand = seq[:i] + seq[i:j + 1][::-1] + seq[j + 1:]
                c = length(cand)
                if c < best - 1e-9:
                    seq, best, improved = cand, c, True
        # Or-opt: перенос цепочки из 1–3 точек в другое место (в обоих направлениях).
        # Время в пути по дорогам несимметрично (односторонние улицы, развороты),
        # поэтому одного 2-opt мало.
        for size in (1, 2, 3):
            for i in range(len(seq) - size + 1):
                seg, rest_ = seq[i:i + size], seq[:i] + seq[i + size:]
                for j in range(len(rest_) + 1):
                    if j == i:
                        continue
                    for piece in (seg, seg[::-1]) if size > 1 else (seg,):
                        cand = rest_[:j] + piece + rest_[j:]
                        c = length(cand)
                        if c < best - 1e-9:
                            seq, best, improved = cand, c, True
                            break
                    if improved:
                        break
                if improved:
                    break
            if improved:
                break
    return seq


def _snap_cars_to_roads(cars: List[Dict[str, Any]], speed_kmh: float) -> None:
    speed = speed_kmh or AVG_SPEED_KMH

    def _job(car: Dict[str, Any]):
        geom, dist = osrm_route_geometry(car.get("geometry") or [])
        return car, geom, dist

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_job, car) for car in cars]
        for fut in as_completed(futures):
            car, geom, dist = fut.result()
            if not geom or not dist:
                car["routing_provider"] = "straight"
                continue
            car["geometry"] = geom
            car["distance_km"] = round(dist, 2)
            car["total_dist_km"] = round(dist, 2)
            car["est_time_min"] = round(dist / speed * 60)
            car["routing_provider"] = "osrm"
