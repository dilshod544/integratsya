"""Что загрузить и как объехать: план загрузки работающих банкоматов и рейсы по дорогам.

Стоимость выезда считается по времени работы машины (vehicle_hour_cost_uzs, по
умолчанию 166 000 сум/ч):

  * выезд к одному банкомату K = цена часа × (дорога от ближайшего филиала с
    «Инкассация = 1» туда и обратно + время на точке). Дорога — по OSRM, ближайший
    филиал — по времени в пути, а не по прямой;
  * K идёт в формулу цикла (incassation_plan.cycle_days): дальний банкомат дороже
    навещать, поэтому его выгоднее грузить на дольше, если хватает ёмкости, а
    стоимость денег ограничивает это с другой стороны.

Рейсы на сегодня:

  * обязательные — банкоматы, где деньги дойдут до страхового запаса в ближайшие
    MUST_HOURS часов (или уже дошли);
  * попутные — те, кому срок в ближайшие OPTIONAL_DAYS дней. Банкомат добавляется
    в рейс, если объезд дешевле, чем отдельный выезд позже: объезд + K × Δ/T < K,
    где Δ — на сколько дней раньше срока, T — цикл (раньше приехали — раньше
    понадобится следующий выезд);
  * рейсы от филиала: ближайший сосед + 2-opt по времени в пути, не дольше
    рабочего дня и не больше MAX_STOPS точек; линия маршрута — по дорогам OSRM.

Банкоматы, которым нужен техник (офлайн, не обслуживает, неисправен диспенсер),
в план не входят: деньги им не помогут."""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import connect, list_atms, list_branches_full
from .incassation_router import canonical_region, km, order_by_time, osrm_route_geometry, road_matrix, routing_status

log = logging.getLogger(__name__)

MUST_HOURS = 24          # срок в ближайшие сутки — едем сегодня
OPTIONAL_DAYS = 5        # дальше — попутно не берём
WORKDAY_MIN = 8 * 60     # рейс вместе с дорогой назад и временем на точках
MAX_STOPS = 12
BRANCH_CANDIDATES = 3    # для каждого банкомата дорожное время считаем до 3 ближайших филиалов
LEG_TTL = {"osrm": timedelta(days=30), "straight": timedelta(hours=12)}
START_HOUR = 9           # рейсы выезжают с 09:00 местного времени (или сейчас, если позже)
CACHE_SEC = 600
FRESH_SNAPSHOT = timedelta(hours=24)

_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()


# ── Хранилище дорожных отрезков ──────────────────────────────

def create_route_tables(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS road_legs (
            src        TEXT NOT NULL,
            dst        TEXT NOT NULL,
            minutes    DOUBLE PRECISION NOT NULL,
            km         DOUBLE PRECISION NOT NULL,
            provider   TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (src, dst)
        )
    """)


def point_key(p: Dict[str, Any]) -> str:
    return f"{float(p['lat']):.5f},{float(p['lon']):.5f}"


def _has_coords(p: Dict[str, Any]) -> bool:
    try:
        return abs(float(p["lat"])) > 0.01 and abs(float(p["lon"])) > 0.01
    except (KeyError, TypeError, ValueError):
        return False


def branch_legs(atms: Sequence[Dict[str, Any]], branches: Sequence[Dict[str, Any]]) -> Dict[Any, Dict[str, Any]]:
    """Ближайший по времени в пути филиал для каждого банкомата.

    atms: {id, lat, lon}; branches: строки branches с координатами.
    Возвращает {atm_id: {branch, minutes, km, provider}} (минуты и км — в одну сторону)."""
    depots = [b for b in branches if _has_coords(b)]
    points = [a for a in atms if _has_coords(a)]
    if not depots or not points:
        return {}
    cand = {a["id"]: sorted(depots, key=lambda b: km(b, a))[:BRANCH_CANDIDATES] for a in points}
    now = datetime.now(timezone.utc)
    pairs = {(point_key(b), point_key(a)) for a in points for b in cand[a["id"]]}
    with connect() as conn:
        rows = conn.execute(
            "SELECT src, dst, minutes, km, provider, updated_at FROM road_legs WHERE src = ANY(%s)",
            (list({s for s, _ in pairs}),),
        ).fetchall()
    known = {
        (r["src"], r["dst"]): r for r in rows
        if now - _as_dt(r["updated_at"]) < LEG_TTL.get(r["provider"], timedelta(hours=12))
    }
    by_branch: Dict[str, List[Dict[str, Any]]] = {}
    branch_by_key = {point_key(b): b for b in depots}
    for a in points:
        for b in cand[a["id"]]:
            if (point_key(b), point_key(a)) not in known:
                by_branch.setdefault(point_key(b), []).append(a)
    fresh = []
    for bkey, targets in by_branch.items():
        uniq = list({point_key(a): a for a in targets}.values())
        minutes, kms, provider = road_matrix([branch_by_key[bkey]], uniq)
        for j, a in enumerate(uniq):
            row = {"src": bkey, "dst": point_key(a), "minutes": minutes[0][j], "km": kms[0][j], "provider": provider}
            known[(bkey, point_key(a))] = row
            fresh.append(row)
    if fresh:
        with connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO road_legs (src, dst, minutes, km, provider, updated_at)
                   VALUES (%(src)s, %(dst)s, %(minutes)s, %(km)s, %(provider)s, now())
                   ON CONFLICT (src, dst) DO UPDATE SET minutes = EXCLUDED.minutes, km = EXCLUDED.km,
                       provider = EXCLUDED.provider, updated_at = now()""",
                fresh,
            )
    out = {}
    for a in points:
        best = None
        for b in cand[a["id"]]:
            leg = known.get((point_key(b), point_key(a)))
            if leg and (best is None or leg["minutes"] < best["minutes"]):
                best = {"branch": b, "minutes": float(leg["minutes"]), "km": float(leg["km"]),
                        "provider": leg["provider"]}
        if best:
            out[a["id"]] = best
    return out


# ── Экономика ────────────────────────────────────────────────

def visit_cost(one_way_min: float, service_min: float, hour_cost: float) -> float:
    """Отдельный выезд к банкомату: дорога туда и обратно + время на точке."""
    return hour_cost * (2.0 * one_way_min + service_min) / 60.0


def attach_worth_it(detour_min: float, days_early: float, cycle: float, standalone_cost: float,
                    hour_cost: float) -> bool:
    """Брать ли банкомат попутно: объезд + сдвиг графика дешевле отдельного выезда позже."""
    if cycle <= 0 or days_early >= cycle:
        return False
    shift = standalone_cost * max(0.0, days_early) / cycle
    return hour_cost * detour_min / 60.0 + shift < standalone_cost


def trip_minutes(matrix: List[List[float]], seq: Sequence[int], service_min: float, depot: int = 0) -> float:
    path = [depot, *seq, depot]
    return sum(matrix[path[i]][path[i + 1]] for i in range(len(path) - 1)) + service_min * len(seq)


def split_trips(matrix: List[List[float]], seq: Sequence[int], service_min: float,
                workday_min: float = WORKDAY_MIN, max_stops: int = MAX_STOPS) -> List[List[int]]:
    """Режет упорядоченный объезд на рейсы, каждый укладывается в рабочий день."""
    trips: List[List[int]] = []
    cur: List[int] = []
    for k in seq:
        cand = cur + [k]
        if cur and (len(cand) > max_stops or trip_minutes(matrix, cand, service_min) > workday_min):
            trips.append(cur)
            cand = [k]
        cur = cand
    if cur:
        trips.append(cur)
    return [order_by_time(matrix, t) for t in trips]


def best_insertion(matrix: List[List[float]], trip: Sequence[int], k: int) -> Tuple[float, int]:
    """(доп. минуты в пути, позиция) — куда в рейс дешевле всего вставить точку k."""
    path = [0, *trip, 0]
    best = (float("inf"), 0)
    for i in range(len(path) - 1):
        extra = matrix[path[i]][k] + matrix[k][path[i + 1]] - matrix[path[i]][path[i + 1]]
        if extra < best[0]:
            best = (extra, i)
    return best


# ── План ─────────────────────────────────────────────────────

def _as_dt(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _blocked(item: Dict[str, Any]) -> Optional[str]:
    """Причина, по которой деньги банкомату сейчас не помогут (нужен техник), иначе None.

    Неисправные кассеты не мешают: их меняют при инкассации."""
    for r in item.get("reasons") or []:
        if str(r).startswith(("банкомат офлайн", "не обслуживает", "диспенсер")):
            return str(r)
    return None


def _branch_payload(b: Dict[str, Any]) -> Dict[str, Any]:
    code = b.get("local_code") or b.get("number") or ""
    return {"local_code": b.get("local_code"), "name": f"Филиал {code}", "address": b.get("address"),
            "region": b.get("region"), "lat": float(b["lat"]), "lon": float(b["lon"])}


def build_plan(now: Optional[datetime] = None, horizon_days: int = 7, snap_roads: bool = True) -> Dict[str, Any]:
    from atm_monitor.db import connect as atm_connect, data_now

    from . import incassation_plan
    from .economics import get_settings

    now = now or datetime.now(timezone.utc)
    tz = incassation_plan.local_tz()
    econ = get_settings()["values"]
    hour_cost = float(econ.get("vehicle_hour_cost_uzs") or 0)
    service = float(econ.get("stop_service_min") or 0)
    fallback_trip = float(econ.get("trip_cost_uzs") or 0)

    queue = incassation_plan.queue()["items"]
    from .atm_analytics import working_atm_ids

    with atm_connect() as conn:
        serials = {int(r["id"]): r["serial"] for r in conn.execute("SELECT id, serial FROM atms").fetchall()}
        working = working_atm_ids(conn)
        # Свежесть снимка — от последнего опроса BTech, а не от текущего времени
        data_ref = min(now, data_now(conn))
    # Как «Работают» в аналитике: только working/busy — офлайн и out_of_service в рейсы не берём
    queue = [it for it in queue if int(it["atm_id"]) in working]
    registry = {str(r["live_tid"]): r for r in list_atms(limit=5000) if r.get("live_tid")}
    branches = [b for b in list_branches_full(incassation=1, limit=5000) if _has_coords(b)]

    horizon_end = now + timedelta(days=horizon_days)
    items, blocked = [], {}
    for it in queue:
        reason = _blocked(it)
        if reason:
            blocked[int(it["atm_id"])] = reason
            continue
        if not it.get("load_uzs") or not it.get("amount_to_bring"):
            continue
        polled = _as_dt(it.get("polled_at"))
        if polled is None or data_ref - polled > FRESH_SNAPSHOT:
            continue   # банкомат давно не отвечал BTech — остаток и срок устарели
        due = _as_dt(it.get("due_at"))
        if due is None or due > horizon_end:
            continue
        reg = registry.get(str(it["tid"])) or {}
        lat, lon = it.get("lat"), it.get("lon")
        if not _has_coords({"lat": lat, "lon": lon}):      # BTech иногда отдаёт 0,0 — берём реестр
            lat, lon = reg.get("lat"), reg.get("lon")
        created = _as_dt(it.get("created_at")) or now
        hours = it.get("hours_to_empty")
        items.append({
            "rec_id": it["id"], "atm_id": it["atm_id"], "tid": it["tid"], "serial": serials.get(int(it["atm_id"])),
            "address": it.get("address") or reg.get("address"), "place": it.get("place"),
            "region": reg.get("region") or canonical_region(it.get("address")), "registry_branch": reg.get("branch"),
            "lat": lat, "lon": lon, "score": it["score"], "method": it.get("method"),
            "available_uzs": it.get("available_uzs"), "capacity_uzs": it.get("capacity_uzs"),
            "demand_per_day": it.get("demand_per_day"), "cycle_days": it.get("cycle_days"),
            "load_uzs": it["load_uzs"], "amount_to_bring": it["amount_to_bring"], "notes": it.get("notes") or {},
            "due_at": due, "empty_at": created + timedelta(hours=float(hours)) if hours is not None else None,
            "status": it.get("status"),
        })

    legs = {}
    try:
        legs = branch_legs([{"id": i["atm_id"], "lat": i["lat"], "lon": i["lon"]} for i in items], branches)
    except Exception:  # noqa: BLE001 — без дорог план всё равно нужен
        log.exception("Не удалось посчитать дорогу до филиалов")
    for i in items:
        leg = legs.get(i["atm_id"])
        i["branch"] = _branch_payload(leg["branch"]) if leg else None
        i["drive_min"] = round(leg["minutes"]) if leg else None
        i["drive_km"] = round(leg["km"], 1) if leg else None
        i["_cost"] = visit_cost(leg["minutes"], service, hour_cost) if leg and hour_cost else fallback_trip
        i["visit"] = None
        i["trip_label"] = None

    start = now.astimezone(tz)
    start = max(start, start.replace(hour=START_HOUR, minute=0, second=0, microsecond=0))
    must_until = now + timedelta(hours=MUST_HOURS)
    trips: List[Dict[str, Any]] = []
    by_branch: Dict[str, Dict[str, Any]] = {}
    for i in items:
        if i["branch"] is None or not _has_coords(i):
            continue
        key = str(i["branch"]["local_code"])
        grp = by_branch.setdefault(key, {"branch": i["branch"], "must": [], "optional": []})
        if i["due_at"] <= must_until:
            grp["must"].append(i)
        elif i["due_at"] <= now + timedelta(days=OPTIONAL_DAYS):
            grp["optional"].append(i)

    for key, grp in sorted(by_branch.items()):
        if not grp["must"]:
            continue
        optional = sorted(grp["optional"], key=lambda x: x["drive_min"] or 0)[: max(0, 89 - len(grp["must"]))]
        pts = [grp["branch"], *grp["must"], *optional]
        matrix, kms, provider = road_matrix(pts, pts)
        # Без sleep/повтор на каждый филиал: routing_status / circuit в road_matrix
        must_idx = list(range(1, 1 + len(grp["must"])))
        seqs = split_trips(matrix, order_by_time(matrix, must_idx), service)
        for x in sorted(range(1 + len(grp["must"]), len(pts)), key=lambda k: pts[k]["due_at"]):
            it = pts[x]
            best = None
            for t_i, seq in enumerate(seqs):
                if len(seq) >= MAX_STOPS:
                    continue
                extra, pos = best_insertion(matrix, seq, x)
                cand = seq[:pos] + [x] + seq[pos:]
                if trip_minutes(matrix, cand, service) > WORKDAY_MIN:
                    continue
                if best is None or extra < best[0]:
                    best = (extra, t_i, cand)
            if best is None:
                continue
            days_early = max(0.0, (it["due_at"] - now).total_seconds() / 86400.0)
            if attach_worth_it(best[0] + service, days_early, float(it["cycle_days"] or 0), it["_cost"], hour_cost):
                seqs[best[1]] = order_by_time(matrix, best[2])
                it["visit"] = "попутно"
                it["detour_min"] = round(best[0] + service)
        for n, seq in enumerate(seqs, 1):
            path = [0, *seq, 0]
            t, eta, stops = start, [], []
            for a, b in zip(path, path[1:]):
                t = t + timedelta(minutes=matrix[a][b])
                if b:
                    it = pts[b]
                    it["visit"] = it["visit"] or "срочно"
                    label = f"{grp['branch']['name']} · рейс {n}" if len(seqs) > 1 else grp["branch"]["name"]
                    it["trip_label"] = label
                    it["trip_key"] = f"{key}-{n}"
                    it["eta"] = t.isoformat()
                    it["leg_min"] = round(matrix[a][b])
                    it["leg_km"] = round(kms[a][b], 1)
                    stops.append(it)
                    t = t + timedelta(minutes=service)
            dist = sum(kms[path[i]][path[i + 1]] for i in range(len(path) - 1))
            trips.append({
                "key": f"{key}-{n}",
                "label": f"{grp['branch']['name']} · рейс {n}" if len(seqs) > 1 else grp["branch"]["name"],
                "branch": grp["branch"], "region": grp["branch"].get("region"),
                "stops": [{k: s.get(k) for k in ("rec_id", "atm_id", "tid", "serial", "address", "place", "lat", "lon",
                                                  "score", "amount_to_bring", "load_uzs", "notes", "available_uzs",
                                                  "capacity_uzs", "visit", "eta", "due_at", "empty_at",
                                                  "leg_min", "leg_km", "detour_min")} for s in stops],
                "return_min": round(matrix[path[-2]][0]), "return_km": round(kms[path[-2]][0], 1),
                "distance_km": round(dist, 1), "duration_min": round(trip_minutes(matrix, seq, service)),
                "drive_min": round(trip_minutes(matrix, seq, 0)),
                "start_at": start.isoformat(), "end_at": t.isoformat(),
                "amount_to_bring": sum(float(s["amount_to_bring"] or 0) for s in stops),
                "routing_provider": provider, "geometry": [{"lat": p["lat"], "lon": p["lon"]} for p in
                                                            [grp["branch"], *stops, grp["branch"]]],
            })

    if snap_roads and trips:
        # Без OSRM не дергаем сеть — оставляем прямую геометрию (быстрое открытие страницы)
        if not routing_status()["available"]:
            for tr in trips:
                tr["geometry_provider"] = "straight"
        else:
            def snap(tr):
                geom, _ = osrm_route_geometry(tr["geometry"])
                if geom:
                    tr["geometry"] = geom
                    tr["geometry_provider"] = "osrm"
                else:
                    tr["geometry_provider"] = "straight"
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(snap, trips))

    for i in items:
        if i["branch"] is None:
            i["visit"] = "без маршрута"
            i["visit_date"] = (start.date() if i["due_at"] <= must_until
                               else max((i["due_at"] - timedelta(hours=12)).astimezone(tz).date(),
                                        (start + timedelta(days=1)).date())).isoformat()
        elif i["visit"] is None:
            # Своим сроком: за сутки до страхового запаса, но не раньше завтрашнего утра.
            day = max((i["due_at"] - timedelta(hours=12)).astimezone(tz).date(), (start + timedelta(days=1)).date())
            i["visit"] = "по сроку"
            i["visit_date"] = day.isoformat()
        else:
            i["visit_date"] = start.date().isoformat()
        if i["branch"] is None:
            i["no_route_reason"] = ("нет координат банкомата" if not _has_coords(i)
                                    else "нет филиала с «Инкассация = 1» и координатами")
        i.pop("_cost", None)
        for f in ("due_at", "empty_at"):
            i[f] = i[f].isoformat() if i[f] else None
    for tr in trips:
        for s in tr["stops"]:
            s["due_at"] = s["due_at"] if isinstance(s["due_at"], str) else (s["due_at"].isoformat() if s["due_at"] else None)
            s["empty_at"] = s["empty_at"] if isinstance(s["empty_at"], str) or s["empty_at"] is None else s["empty_at"].isoformat()

    items.sort(key=lambda x: (x["visit_date"], x["due_at"] or ""))
    trips.sort(key=lambda t: (t["region"] or "", t["label"]))
    return {
        "generated_at": now.isoformat(),
        "horizon_days": horizon_days,
        "atms": items,
        "trips": trips,
        "blocked": blocked,
        "summary": {
            "atms": len(items),
            "amount_to_bring": sum(float(i["amount_to_bring"] or 0) for i in items),
            "today": sum(1 for i in items if i["visit"] in ("срочно", "попутно")),
            "today_amount": sum(float(i["amount_to_bring"] or 0) for i in items if i["visit"] in ("срочно", "попутно")),
            "attached": sum(1 for i in items if i["visit"] == "попутно"),
            "trips": len(trips),
            "distance_km": round(sum(t["distance_km"] for t in trips), 1),
            "duration_min": sum(t["duration_min"] for t in trips),
            "no_route": sum(1 for i in items if i["branch"] is None),
            "branches": len(branches),
        },
    }


_build_lock = threading.Lock()


def plan(horizon_days: int = 7, refresh: bool = False) -> Dict[str, Any]:
    """План из кэша. Устаревший кэш отдаём сразу, если пересчёт уже идёт в другом
    потоке (фоновый прогрев): страница не ждёт ~20 с расчёта маршрутов."""
    key = f"plan:{horizon_days}"
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not refresh and time.time() - hit[0] < CACHE_SEC:
            return hit[1]
    if hit and not refresh and _build_lock.locked():
        return hit[1]
    with _build_lock:
        with _cache_lock:   # пока ждали блокировку, план мог посчитать другой поток
            hit2 = _cache.get(key)
            if hit2 and hit2 is not hit and time.time() - hit2[0] < CACHE_SEC:
                return hit2[1]
        data = build_plan(horizon_days=horizon_days)
        with _cache_lock:
            _cache[key] = (time.time(), data)
    return data


def invalidate_cache() -> None:
    with _cache_lock:
        _cache.clear()
