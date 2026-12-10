"""Сколько денег система экономит банку — по реальным циклам инкассации.

Цикл — время между двумя фактическими загрузками банкомата (atm_incassations).
Для каждого завершённого цикла по снимкам BTech известно:

  * D — длина цикла, дней; W — реально снятые деньги; w = W / D — спрос;
  * средний доступный остаток в банкомате (сколько денег банк держал);
  * часы, когда банкомат был онлайн, но без денег (cash-out).

Политика банка (факт): 1 выезд за D дней, средний остаток — измеренный.

Политика системы: загрузка L из рекомендации, записанной ДО этой загрузки
(method = recorded). Для циклов до запуска системы — бэктест той же формулой,
но только по спросу за 14 дней ДО начала цикла (method = backtest), без
заглядывания в будущее. Затем L проверяется на РЕАЛЬНОМ спросе цикла: деньги
расходуются со скоростью w до страхового запаса S, то есть хватает на
T = (L − S) / w дней, средний остаток ≈ S + (L − S) / 2.

Затраты в день (классическая модель запаса):  K / T + r · средний остаток,
K — стоимость выезда, r — дневная стоимость денег. Пока банк не задал K и r,
считаются только натуральные величины: сколько денег можно освободить и
сколько выездов в месяц сэкономить — они не зависят от параметров.

«Реализовано» — циклы, начатые загрузкой по принятому плану системы:
их фактические затраты сравниваются с затратами банка на этом же банкомате
в циклах без плана (медиана), а если таких нет — с медианой сети."""
from __future__ import annotations

import statistics
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from atm_monitor.db import DATA_NOW_SQL, connect as atm_connect
from atm_monitor.history import capacity_by_atm

from .economics import get_settings
from .incassation_plan import cycle_days as optimal_cycle

MIN_CYCLE_DAYS = 0.5
MIN_COVERAGE = 0.5        # меньше половины цикла под наблюдением — цикл не оцениваем
MAX_GAP_H = 3
BACKTEST_DAYS = 14


def evaluate_cycle(
    *,
    days: float,
    withdrawn: float,
    covered_hours: float,
    avg_available: float,
    cashout_hours: float,
    system_load: Optional[float],
    system_safety_days: float,
    econ: Dict[str, Optional[float]],
) -> Dict[str, Any]:
    """Сравнение одного цикла: факт банка vs загрузка системы на реальном спросе."""
    out: Dict[str, Any] = {"days": days, "valid": False}
    hours = days * 24.0
    coverage = covered_hours / hours if hours else 0.0
    out["coverage"] = round(min(1.0, coverage), 3)
    if days < MIN_CYCLE_DAYS or coverage < MIN_COVERAGE:
        out["skip_reason"] = "цикл короче 12 ч" if days < MIN_CYCLE_DAYS else "мало опросов за цикл"
        return out
    w = withdrawn * min(1.0 / coverage, 2.0) / days    # спрос/сутки, приведённый к полному циклу
    out["demand_per_day"] = w
    if w <= 0:
        out["skip_reason"] = "снятий не было"
        return out
    if not system_load:
        out["skip_reason"] = "нет рекомендации"
        return out
    safety = system_safety_days * w
    t_sys = (system_load - safety) / w
    if t_sys <= 0.1:
        out["skip_reason"] = "рекомендация меньше страхового запаса"
        return out
    avg_sys = safety + (system_load - safety) / 2.0

    k, pct, inc_pct = econ.get("trip_cost_uzs"), econ.get("cost_of_funds_pct"), econ.get("withdrawal_income_pct")
    r = pct / 100.0 / 365.0 if pct is not None else None
    out.update({
        "valid": True,
        "bank_avg_cash": avg_available,
        "system_avg_cash": avg_sys,
        "freed_cash": avg_available - avg_sys,            # сколько меньше денег держала бы система
        "bank_trips_per_30d": 30.0 / days,
        "system_trips_per_30d": 30.0 / t_sys,
        "system_cycle_days": t_sys,
        "cashout_hours": cashout_hours,
        "lost_withdrawals": cashout_hours * w / 24.0,
    })
    out["lost_income"] = out["lost_withdrawals"] * inc_pct / 100.0 if inc_pct is not None else None
    if k is not None and r is not None:
        bank_day = k / days + r * avg_available
        sys_day = k / t_sys + r * avg_sys
        out.update({"bank_cost": bank_day * days, "system_cost": sys_day * days,
                    "saving": (bank_day - sys_day) * days})
    else:
        out.update({"bank_cost": None, "system_cost": None, "saving": None})
    # Стоимость хранения денег отдельно — её можно посчитать, даже если не задана стоимость выезда.
    out["carrying_saving"] = (avg_available - avg_sys) * r * days if r is not None else None
    out["trip_saving"] = (30.0 / days - 30.0 / t_sys) * days / 30.0 * k if k is not None else None
    return out


_CYCLES_SQL = """
WITH inc AS (
    SELECT i.*, LEAD(i.at) OVER (PARTITION BY i.atm_id ORDER BY i.at, i.id) AS next_at,
           LEAD(i.available_before) OVER (PARTITION BY i.atm_id ORDER BY i.at, i.id) AS left_at_end,
           LEAD(i.before_snapshot_id) OVER (PARTITION BY i.atm_id ORDER BY i.at, i.id) AS next_before_id
      FROM atm_incassations i
     WHERE i.atm_id = ANY(%(atms)s) OR %(all)s
), cyc AS (
    -- Опросы цикла — до снимка «до» следующей загрузки: снятие кассет бригадой
    -- (остаток падает в ноль) — не снятия клиентов и не простой без денег.
    SELECT inc.*, COALESCE(b.polled_at, inc.next_at) AS cut_at
      FROM inc LEFT JOIN atm_snapshots b ON b.id = inc.next_before_id
     WHERE inc.next_at IS NOT NULL AND inc.next_at >= %(since)s
), s AS (
    SELECT atm_id, polled_at,
           COALESCE(cdm_available_uzs, cdm_total_uzs) AS avail, cdm_total_uzs AS bal,
           LOWER(COALESCE(agent_status, '')) = 'online' AS online,
           LAG(cdm_total_uzs) OVER w AS prev_bal,
           LAG(COALESCE(cdm_available_uzs, cdm_total_uzs)) OVER w AS prev_avail,
           LAG(LOWER(COALESCE(agent_status, '')) = 'online') OVER w AS prev_online,
           LAG(polled_at) OVER w AS prev_at
      FROM atm_snapshots
     WHERE polled_at >= %(snap_since)s AND cdm_total_uzs IS NOT NULL AND cdm_total_uzs <= 3e9
    WINDOW w AS (PARTITION BY atm_id ORDER BY polled_at, id)
)
SELECT c.id, c.atm_id, c.at, c.next_at, c.available_after, c.balance_after, c.left_at_end,
       c.recommendation_id, c.followed_plan,
       COALESCE(SUM(CASE WHEN EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600 <= %(gap)s AND s.prev_bal > s.bal
                    THEN s.prev_bal - s.bal END), 0) AS withdrawn,
       COALESCE(SUM(EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600)
                FILTER (WHERE EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600 <= %(gap)s), 0) AS covered_hours,
       SUM(s.prev_avail * EXTRACT(EPOCH FROM s.polled_at - s.prev_at))
           FILTER (WHERE EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600 <= %(gap)s)
         / NULLIF(SUM(EXTRACT(EPOCH FROM s.polled_at - s.prev_at))
           FILTER (WHERE EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600 <= %(gap)s), 0) AS avg_available,
       COALESCE(SUM(EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600)
                FILTER (WHERE EXTRACT(EPOCH FROM s.polled_at - s.prev_at) / 3600 <= %(gap)s
                          AND s.prev_online AND s.prev_avail <= 0), 0) AS cashout_hours
  FROM cyc c
  LEFT JOIN s ON s.atm_id = c.atm_id AND s.polled_at > c.at AND s.polled_at <= c.cut_at AND s.prev_at >= c.at
 GROUP BY c.id, c.atm_id, c.at, c.next_at, c.available_after, c.balance_after, c.left_at_end,
          c.recommendation_id, c.followed_plan
 ORDER BY c.at
"""


def _ts(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v))


def _backtest_demand(conn, atm_id: int, before: datetime) -> Optional[float]:
    row = conn.execute(
        """SELECT AVG(withdrawn * 24.0 / LEAST(covered_hours, 24)) AS per_day
             FROM atm_daily WHERE atm_id = %s AND covered_hours >= 12
              AND day < (%s::timestamptz)::date AND day >= (%s::timestamptz)::date - %s""",
        (atm_id, before, before, BACKTEST_DAYS),
    ).fetchone()
    return float(row["per_day"]) if row and row["per_day"] else None


def compute_cycles(days: int = 90, atm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    econ = get_settings()["values"]
    safety_days = econ.get("safety_days") or 0.0
    since = datetime.now(timezone.utc) - timedelta(days=days)
    with atm_connect() as conn:
        rows = conn.execute(_CYCLES_SQL, {
            "atms": [atm_id] if atm_id else [], "all": atm_id is None, "since": since,
            "snap_since": since - timedelta(days=60), "gap": MAX_GAP_H,
        }).fetchall()
        recs = {}
        rec_ids = [int(r["recommendation_id"]) for r in rows if r["recommendation_id"]]
        if rec_ids:
            recs = {int(r["id"]): r for r in conn.execute(
                "SELECT id, load_uzs, cycle_days, demand_per_day, created_at, status FROM recommendations WHERE id = ANY(%s)",
                (rec_ids,),
            ).fetchall()}
        tids = {int(r["id"]): r for r in conn.execute("SELECT id, tid, address FROM atms").fetchall()}
        caps = capacity_by_atm(conn, 0)

        out = []
        for r in rows:
            t0, t1 = _ts(r["at"]), _ts(r["next_at"])
            d = (t1 - t0).total_seconds() / 86400
            rec = recs.get(int(r["recommendation_id"] or 0))
            if rec and rec["load_uzs"]:
                method, load = "recorded", float(rec["load_uzs"])
            else:
                w_prev = _backtest_demand(conn, int(r["atm_id"]), t0)
                load, method = None, "backtest"
                if w_prev:
                    t, _ = optimal_cycle(w_prev, econ.get("trip_cost_uzs"), econ.get("cost_of_funds_pct"),
                                         econ.get("default_cycle_days") or 7, econ.get("min_cycle_days") or 7,
                                         econ.get("max_cycle_days") or 20)
                    load = w_prev * t + safety_days * w_prev
                    if caps.get(int(r["atm_id"])):
                        load = min(load, caps[int(r["atm_id"])])
            ev = evaluate_cycle(
                days=d, withdrawn=float(r["withdrawn"] or 0), covered_hours=float(r["covered_hours"] or 0),
                avg_available=float(r["avg_available"] if r["avg_available"] is not None else (r["available_after"] or 0)),
                cashout_hours=float(r["cashout_hours"] or 0), system_load=load,
                system_safety_days=safety_days, econ=econ,
            )
            a = tids.get(int(r["atm_id"])) or {}
            out.append({
                "incassation_id": r["id"], "atm_id": r["atm_id"], "tid": a.get("tid"), "address": a.get("address"),
                "start": t0.isoformat(), "end": t1.isoformat(), "method": method,
                "followed_plan": bool(r["followed_plan"]),
                "bank_loaded": r["available_after"], "left_at_end": r["left_at_end"],
                "system_load": load, "withdrawn": float(r["withdrawn"] or 0), **ev,
            })
    return out


def _median(xs: List[float]) -> Optional[float]:
    return statistics.median(xs) if xs else None


# ─────────────────────────── Бэктест: факт банка vs наша логика ───────────────────────────
#
# По каждому банкомату берём реальные дни из отчётов BTech:
#   d_t — сколько выдано за день; факт банка — остаток на конец дня и дни выездов.
# Затем прогоняем на тех же днях нашу политику, ничего не зная о будущем:
#   ŵ_t — средний спрос за 14 дней ДО дня t; запас S = safety_days · ŵ_t;
#   цикл T = √(2K / (ŵ·r)) в границах [min_cycle_days, max_cycle_days]  (K — выезд к ЭТОМУ банкомату
#   по дорогам от филиала, r — дневная ставка); загрузка L = ŵ·T + S, не больше вместимости;
#   утром дня t едем, только если до конца дня денег может не хватить: остаток < ŵ_t + S.
# Если у банка банкомат стоял пустым, реальный спрос был больше выданного — для системы в такие дни
# спрос берём max(d_t, ŵ_t), чтобы не выигрывать на «урезанных» днях.
# Затраты: выезды × K + стоимость денег r × остаток за каждый день (+ упущенный доход, если задан).

WARMUP_DAYS = 14
OPTIMAL_MIN_CYCLE = 3.0     # сценарий «по формуле»: ездим так часто, как выгодно, но не чаще раза в 3 дня
MIN_WARMUP = 7
MIN_SIM_DAYS = 21
LOAD_JUMP = 0.05             # рост остатка за день > 5 % вместимости — была загрузка
BROKEN_SHARE = 0.05
BROKEN_DAYS_SHARE = 0.10
EMPTY_SHARE = 0.01            # остаток на конец дня < 1 % вместимости — банкомат пустой
_CACHE: Dict[str, Any] = {}
_CACHE_SEC = 600


def simulate_policy(
    demand: List[float],
    *,
    warmup: List[float],
    start_balance: Optional[float],
    capacity: float,
    trip_cost: float,
    cost_of_funds_pct: float,
    safety_days: float,
    min_cycle: float,
    max_cycle: float,
    default_cycle: float,
    bank_empty: Optional[List[bool]] = None,
) -> Dict[str, Any]:
    """Как грузила бы наша система на реальном спросе по дням. Возвращает остатки, выезды, пустые дни."""
    hist = list(warmup)
    b = start_balance
    ends: List[float] = []
    trip_days: List[int] = []
    loads: List[float] = []
    unmet = 0.0
    empty_days = 0
    for i, d in enumerate(demand):
        recent = hist[-WARMUP_DAYS:]
        w = sum(recent) / len(recent) if recent else d
        safety = safety_days * w
        if b is None or b < w + safety:
            t, _ = optimal_cycle(w, trip_cost, cost_of_funds_pct, default_cycle, min_cycle, max_cycle)
            load = min(capacity, w * t + safety) if w > 0 else min(capacity, safety)
            if b is None or load > b:
                b = load
                trip_days.append(i)
                loads.append(load)
        need = max(d, w) if bank_empty and bank_empty[i] else d
        if need > b:
            unmet += need - b
            empty_days += 1
            b = 0.0
        else:
            b -= need
        ends.append(b)
        hist.append(need)
    return {"ends": ends, "trip_days": trip_days, "loads": loads, "unmet": unmet, "empty_days": empty_days,
            "avg_cash": sum(ends) / len(ends) if ends else 0.0}


_BANK_SQL = """
SELECT atm_id, day, SUM(count::float8 * nominal) AS balance
  FROM btech_balance_daily
 WHERE currency = 'UZS' AND cassette_type = 'BILLCASSETTE' AND day >= %(since)s AND day < %(until)s
 GROUP BY 1, 2
"""
_TRIPS_SQL = """
SELECT atm_id, (started_at AT TIME ZONE %(tz)s)::date AS day, MAX(loaded_uzs) AS loaded
  FROM btech_encashments
 WHERE started_at >= %(since_ts)s AND (finished_at IS NULL OR finished_at - started_at >= interval '30 minutes')
 GROUP BY 1, 2
"""


def _as_date(v):
    from datetime import date as _date
    return v if isinstance(v, _date) and not isinstance(v, datetime) else _date.fromisoformat(str(v)[:10])


def _backtest(days: int, min_cycle: Optional[float] = None) -> Dict[str, Any]:
    from datetime import date as _date
    from zoneinfo import ZoneInfo

    from atm_monitor.config import settings as atm_settings
    from atm_monitor.forecast import turnover_history

    import pandas as pd

    from .incassation_plan import _trip_costs

    settings_ = get_settings()
    econ = settings_["values"]
    pct = econ.get("cost_of_funds_pct")
    r_day = pct / 100.0 / 365.0 if pct else 0.0
    inc_pct = econ.get("withdrawal_income_pct")
    safety_days = float(econ.get("safety_days") or 0.0)
    min_c = float(min_cycle if min_cycle is not None else (econ.get("min_cycle_days") or 10))
    max_c = float(econ.get("max_cycle_days") or 15)
    default_c = float(econ.get("default_cycle_days") or 7)

    tz = ZoneInfo(atm_settings.TIMEZONE)
    today = pd.Timestamp(datetime.now(tz).date())
    with atm_connect() as conn:
        turnover = turnover_history(conn, days + WARMUP_DAYS, today)
        since = (today - pd.Timedelta(days=days + WARMUP_DAYS)).date()
        bank = conn.execute(_BANK_SQL, {"since": since, "until": today.date()}).fetchall()
        trips = conn.execute(_TRIPS_SQL, {"tz": atm_settings.TIMEZONE,
                                          "since_ts": datetime.now(timezone.utc) - timedelta(days=days + WARMUP_DAYS + 1)}).fetchall()
        caps = capacity_by_atm(conn, 0)
        meta = {int(r["id"]): r for r in conn.execute("SELECT id, tid, address, place FROM atms").fetchall()}

    road = _trip_costs(econ)
    fixed = econ.get("trip_cost_uzs")
    median_road = statistics.median(road.values()) if road else None
    window_start = today - pd.Timedelta(days=days)

    bal: Dict[int, Dict[_date, float]] = {}
    for r in bank:
        bal.setdefault(int(r["atm_id"]), {})[_as_date(r["day"])] = float(r["balance"] or 0)
    trip_set: Dict[int, set] = {}
    max_loaded: Dict[int, float] = {}
    for r in trips:
        trip_set.setdefault(int(r["atm_id"]), set()).add(_as_date(r["day"]))
        if r["loaded"]:
            max_loaded[int(r["atm_id"])] = max(max_loaded.get(int(r["atm_id"]), 0.0), float(r["loaded"]))

    atms, skipped = [], {}
    months: Dict[str, Dict[str, float]] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for atm_id, g in (turnover.groupby("atm_id") if not turnover.empty else []):
        atm_id = int(atm_id)
        series = {ts.date(): float(v) for ts, v in zip(g["day"], g["withdrawal"])}
        b = bal.get(atm_id, {})
        warm = [series[d] for d in sorted(series) if pd.Timestamp(d) < window_start]
        sim_days = [d for d in sorted(series) if pd.Timestamp(d) >= window_start and d in b]
        if len(warm) < MIN_WARMUP:
            # мало истории до окна — первые дни окна уходят на разгон оценки спроса
            extra = sim_days[:MIN_WARMUP - len(warm)]
            warm += [series[d] for d in extra]
            sim_days = sim_days[len(extra):]
        if len(sim_days) < MIN_SIM_DAYS:
            skip("мало дней в отчётах BTech")
            continue
        demand = [series[d] for d in sim_days]
        if sum(demand) <= 0:
            skip("снятий не было")
            continue
        bank_end = [b[d] for d in sim_days]
        cap = max(caps.get(atm_id) or 0.0, max_loaded.get(atm_id, 0.0), max(bank_end))
        if cap <= 0:
            skip("неизвестна вместимость")
            continue
        k = road.get(atm_id) or median_road or fixed
        if not k:
            skip("нет стоимости выезда")
            continue
        prev_day = sim_days[0] - timedelta(days=1)
        # Остаток BTech должен сходиться с выдачей: нельзя выдать больше, чем было, без загрузки.
        # У рециклеров и банкоматов с кассетами без номинала цепочка не сходится — их не сравниваем.
        prev, broken = b.get(prev_day), 0
        for end, out in zip(bank_end, demand):
            if prev is not None and prev - out < -BROKEN_SHARE * cap and end <= EMPTY_SHARE * cap:
                broken += 1
            prev = end
        if broken > BROKEN_DAYS_SHARE * len(sim_days):
            skip("остаток в отчётах BTech не сходится с выдачей (рециркуляция или кассеты без номинала)")
            continue
        bank_empty = [x <= EMPTY_SHARE * cap for x in bank_end]
        sim = simulate_policy(
            demand, warmup=warm, start_balance=b.get(prev_day, bank_end[0] + demand[0]), capacity=cap,
            trip_cost=k, cost_of_funds_pct=pct, safety_days=safety_days,
            min_cycle=min_c, max_cycle=max_c, default_cycle=default_c, bank_empty=bank_empty,
        )
        n = len(sim_days)
        # Выезды банка: инкассации BTech + дни, когда в банкомат явно доложили деньги
        # (остаток к концу дня вырос больше, чем на 5 % вместимости, с учётом выданного за день).
        loaded_days = set(trip_set.get(atm_id, set()))
        prev = b.get(prev_day)
        for d, end, out in zip(sim_days, bank_end, demand):
            if prev is not None and end - prev + out > LOAD_JUMP * cap:
                loaded_days.add(d)
            prev = end
        trip_set[atm_id] = loaded_days
        bank_trip_days = [d for d in sim_days if d in loaded_days]
        # упущенный спрос банка: в пустые дни клиенты хотели примерно столько же, сколько обычно
        hist = list(warm)
        bank_unmet = 0.0
        for d_, empty in zip(demand, bank_empty):
            w = sum(hist[-WARMUP_DAYS:]) / len(hist[-WARMUP_DAYS:]) if hist else d_
            if empty:
                bank_unmet += max(0.0, w - d_)
            hist.append(max(d_, w) if empty else d_)
        lost = (lambda u: u * inc_pct / 100.0) if inc_pct else (lambda u: 0.0)
        bank_carry = r_day * sum(bank_end)
        sys_carry = r_day * sum(sim["ends"])
        bank_cost = len(bank_trip_days) * k + bank_carry + lost(bank_unmet)
        sys_cost = len(sim["trip_days"]) * k + sys_carry + lost(sim["unmet"])
        for i, d in enumerate(sim_days):
            m = months.setdefault(d.strftime("%Y-%m"), {"month": d.strftime("%Y-%m"), "bank_cost": 0.0, "system_cost": 0.0,
                                                       "bank_trips": 0, "system_trips": 0, "freed_cash_days": 0.0, "days": 0})
            m["bank_cost"] += r_day * bank_end[i] + (k if d in trip_set.get(atm_id, set()) else 0.0)
            m["system_cost"] += r_day * sim["ends"][i] + (k if i in sim["trip_days"] else 0.0)
            m["bank_trips"] += 1 if d in trip_set.get(atm_id, set()) else 0
            m["system_trips"] += 1 if i in sim["trip_days"] else 0
            m["freed_cash_days"] += bank_end[i] - sim["ends"][i]
            m["days"] += 1
        a = meta.get(atm_id) or {}
        atms.append({
            "atm_id": atm_id, "tid": a.get("tid"), "address": a.get("address") or a.get("place"),
            "days": n, "capacity": cap, "trip_cost": k, "trip_cost_source": "road" if atm_id in road else "median",
            "demand_per_day": sum(demand) / n,
            "bank_avg_cash": sum(bank_end) / n, "system_avg_cash": sim["avg_cash"],
            "freed_cash": sum(bank_end) / n - sim["avg_cash"],
            "bank_trips": len(bank_trip_days), "sys_trips": len(sim["trip_days"]),
            "system_avg_load": sum(sim["loads"]) / len(sim["loads"]) if sim["loads"] else None,
            "bank_empty_days": sum(bank_empty), "system_empty_days": sim["empty_days"],
            "bank_unmet": bank_unmet, "system_unmet": sim["unmet"],
            "bank_trip_cost": len(bank_trip_days) * k, "system_trip_cost": len(sim["trip_days"]) * k,
            "bank_carry": bank_carry, "system_carry": sys_carry,
            "bank_cost": bank_cost, "system_cost": sys_cost, "saving": bank_cost - sys_cost,
            "cycles": len(bank_trip_days),
        })
    atms.sort(key=lambda x: -x["saving"])
    return {"atms": atms, "skipped": skipped, "months": months, "econ": econ, "settings": settings_,
            "inc_pct": inc_pct, "road_atms": len(road)}


def savings_summary(days: int = 90) -> Dict[str, Any]:
    key = f"summary:{days}"
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_SEC:
        return hit[1]
    bt = _backtest(days)
    atms, econ = bt["atms"], bt["econ"]
    # Что было бы без правила «не чаще раза в N дней»: цикл только по формуле (от 3 дней).
    alt_min = OPTIMAL_MIN_CYCLE
    alt = _backtest(days, min_cycle=alt_min) if float(econ.get("min_cycle_days") or 10) > alt_min else None
    tot = lambda f: sum(a[f] for a in atms)
    atm_days = tot("days") if atms else 0
    potential = {
        "atms": len(atms),
        "cycles": tot("bank_trips"),
        "atm_days": atm_days,
        "bank_avg_cash": tot("bank_avg_cash"),
        "system_avg_cash": tot("system_avg_cash"),
        "freed_cash": tot("freed_cash"),
        "bank_trips": tot("bank_trips"),
        "system_trips": tot("sys_trips"),
        "bank_trip_cost": tot("bank_trip_cost"),
        "system_trip_cost": tot("system_trip_cost"),
        "bank_carry": tot("bank_carry"),
        "system_carry": tot("system_carry"),
        "carrying_saving": tot("bank_carry") - tot("system_carry"),
        "trip_saving": tot("bank_trip_cost") - tot("system_trip_cost"),
        "bank_cost": tot("bank_cost"),
        "system_cost": tot("system_cost"),
        "saving": tot("saving"),
        "bank_empty_days": tot("bank_empty_days"),
        "system_empty_days": tot("system_empty_days"),
        "bank_unmet": tot("bank_unmet"),
        "system_unmet": tot("system_unmet"),
        "lost_income_saving": (tot("bank_unmet") - tot("system_unmet")) * bt["inc_pct"] / 100.0 if bt["inc_pct"] else None,
        "avg_trip_cost": tot("trip_cost") / len(atms) if atms else None,
        "road_atms": sum(1 for a in atms if a["trip_cost_source"] == "road"),
    }
    period = max((a["days"] for a in atms), default=0)
    potential["period_days"] = period
    potential["saving_per_month"] = potential["saving"] / period * 30 if period else None
    potential["saving_per_year"] = potential["saving"] / period * 365 if period else None
    by_month = []
    for m in sorted(bt["months"].values(), key=lambda x: x["month"]):
        by_month.append({**{k: v for k, v in m.items() if k != "freed_cash_days"},
                         "saving": m["bank_cost"] - m["system_cost"],
                         "avg_freed_cash_per_atm": m["freed_cash_days"] / m["days"] if m["days"] else 0.0})
    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": "backtest_btech_daily",
        "period_days": days,
        "settings": bt["settings"],
        "money_available": bool(econ.get("cost_of_funds_pct")) and bool(potential["avg_trip_cost"]),
        "params": {
            "cost_of_funds_pct": econ.get("cost_of_funds_pct"), "vehicle_hour_cost_uzs": econ.get("vehicle_hour_cost_uzs"),
            "stop_service_min": econ.get("stop_service_min"), "safety_days": econ.get("safety_days"),
            "min_cycle_days": econ.get("min_cycle_days"), "max_cycle_days": econ.get("max_cycle_days"),
            "withdrawal_income_pct": econ.get("withdrawal_income_pct"),
        },
        "potential": potential,
        "realized": _realized_summary(days),
        "scenario_optimal": None if alt is None else {
            "min_cycle_days": alt_min, "max_cycle_days": econ.get("max_cycle_days"),
            "saving": sum(a["saving"] for a in alt["atms"]),
            "saving_per_year": sum(a["saving"] for a in alt["atms"]) / period * 365 if period else None,
            "system_trips": sum(a["sys_trips"] for a in alt["atms"]),
            "system_avg_cash": sum(a["system_avg_cash"] for a in alt["atms"]),
            "system_empty_days": sum(a["system_empty_days"] for a in alt["atms"]),
            "atms": len(alt["atms"]),
        },
        "by_month": by_month,
        "atms": atms[:500],
        "skipped": bt["skipped"],
        "now": _current_cash_vs_plan(),
    }
    _CACHE[key] = (time.time(), out)
    return out


def _realized_summary(days: int) -> Dict[str, Any]:
    with atm_connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM atm_incassations WHERE followed_plan AND at >= now() - %s * interval '1 day'",
            (days,),
        ).fetchone()["n"]
    if not n:
        return {"cycles": 0, "saving": None, "freed_cash": None, "note": "Ещё нет инкассаций, выполненных по принятому плану."}
    cycles = compute_cycles(days)
    valid = [c for c in cycles if c["valid"]]
    money = get_settings()["values"].get("cost_of_funds_pct") is not None
    return _realized(valid, money)


def _realized(valid: List[Dict[str, Any]], money: bool) -> Dict[str, Any]:
    followed = [c for c in valid if c["followed_plan"]]
    if not followed:
        return {"cycles": 0, "saving": None, "freed_cash": None, "note": "Ещё нет инкассаций, выполненных по принятому плану."}

    def per_day(c):  # затраты банка в день: деньги, иначе — средний остаток
        return (c["bank_cost"] / c["days"]) if money else c["bank_avg_cash"]

    baseline_atm: Dict[int, List[float]] = {}
    baseline_all: List[float] = []
    for c in valid:
        if not c["followed_plan"]:
            baseline_atm.setdefault(int(c["atm_id"]), []).append(per_day(c))
            baseline_all.append(per_day(c))
    total = 0.0
    used = 0
    days = 0.0
    for c in followed:
        base = _median(baseline_atm.get(int(c["atm_id"]), [])) or _median(baseline_all)
        if base is None:
            continue
        total += (base - per_day(c)) * c["days"]
        days += c["days"]
        used += 1
    return {
        "cycles": len(followed),
        "compared": used,
        "saving": total if money else None,
        # без денежных параметров — на сколько меньше наличных в среднем держали банкоматы по плану
        "freed_cash": (total / days if days else None) if not money else None,
        "note": "Сравнение с медианой циклов этого же банкомата без плана (или медианой сети).",
    }


def _current_cash_vs_plan() -> Dict[str, Any]:
    """Сейчас в банкоматах vs средний остаток, который держала бы политика системы."""
    with atm_connect() as conn:
        row = conn.execute(
            """
            WITH last AS (
                SELECT DISTINCT ON (atm_id) atm_id, COALESCE(cdm_available_uzs, cdm_total_uzs) AS avail
                  FROM atm_snapshots WHERE polled_at >= """ + DATA_NOW_SQL + """ - interval '6 hours' AND cdm_total_uzs <= 3e9
                 ORDER BY atm_id, polled_at DESC, id DESC
            ), rec AS (
                SELECT DISTINCT ON (atm_id) atm_id, load_uzs, demand_per_day, cycle_days
                  FROM recommendations WHERE status IN ('open', 'accepted')
                 ORDER BY atm_id, created_at DESC
            )
            SELECT COUNT(*) AS atms, SUM(l.avail) AS cash_now,
                   -- Средний остаток по плану: (L + S) / 2, S — страховой запас (не больше загрузки).
                   -- У банкоматов без плана берём текущий остаток, чтобы суммы были сравнимы.
                   SUM(CASE WHEN r.load_uzs IS NOT NULL AND r.demand_per_day > 0
                            THEN (r.load_uzs + LEAST(r.load_uzs, r.demand_per_day * %(safety)s)) / 2.0
                            ELSE l.avail END) AS plan_avg_cash,
                   COUNT(r.atm_id) FILTER (WHERE r.load_uzs IS NOT NULL) AS with_plan
              FROM last l LEFT JOIN rec r ON r.atm_id = l.atm_id
            """,
            {"safety": float(get_settings()["values"].get("safety_days") or 0.0)},
        ).fetchone()
    return {"atms": row["atms"], "cash_now": row["cash_now"], "plan_avg_cash": row["plan_avg_cash"],
            "with_plan": row["with_plan"]}
