"""Рекомендации инкассации: сколько, когда и насколько срочно — по реальным данным BTech.

Для каждого банкомата по последнему снимку:

  * доступный остаток A — только исправные кассеты (atm_monitor/history.py);
  * спрос D (сум/сутки): прогноз XGBoost/запасной метод последнего прогона →
    фактические суточные снятия atm_daily за 14 дней → скорость BTech;
  * страховой запас S = safety_days × D, крайний срок due_at — когда A опустится до S;
  * цикл T: оптимальный (формула Уилсона) T* = √(2·K / (D·r)), где K — стоимость
    выезда, r — дневная стоимость денег; без этих параметров — default_cycle_days.
    Ограничен min/max_cycle_days;
  * загрузка L = min(ёмкость, D·T + S) — сколько должно быть в банкомате после
    инкассации, по номиналам в доле реальных выдач за 30 дней, пачками по 100 купюр;
  * срочность 1..10 — по часам до опустошения, с поправками на популярность
    банкомата и пиковые дни (выходные, дни зарплаты, праздники) до опустошения.

Каждая рекомендация пишется в журнал atm_monitor.recommendations и больше не
меняется (только статус) — с ней сравнивается фактическая загрузка
(api/core/savings.py). Новая строка появляется, только если план заметно
изменился, иначе журнал разрастался бы каждые 15 минут."""
from __future__ import annotations

import json
import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from atm_monitor import forecast as atm_forecast
from atm_monitor.config import settings as atm_settings
from atm_monitor.db import DATA_NOW_SQL, connect as atm_connect
from atm_monitor.history import BAD_CASSETTE_STATUSES, MAX_REAL_NOMINAL, MIN_REAL_NOMINAL, capacity_by_atm, is_uzs

from .config import DEFAULT_CAPACITY
from .economics import get_settings

log = logging.getLogger(__name__)

STALE_AFTER = timedelta(hours=6)       # снимок старше — данных нет, рекомендацию не строим
FORECAST_FRESH = timedelta(hours=36)
NOTE_PACK = 100                        # купюры грузят пачками по 100
CHANGE_SHARE = 0.10                    # новая запись в журнал, если загрузка изменилась больше чем на 10 %
REPEAT_AFTER = timedelta(hours=24)     # …или прошло больше суток
ACCEPTED_TTL = timedelta(hours=48)     # принятый план держится до инкассации или 48 ч
_DEVICE_OK = {None, "", "ONLINE", "BUSY", "NODEVICE"}

_lock = threading.Lock()


# ── Чистые функции ───────────────────────────────────────────

def base_score(hours_to_empty: Optional[float]) -> int:
    if hours_to_empty is None:
        return 1
    for limit, score in ((0, 10), (6, 9), (12, 8), (24, 7), (36, 6), (48, 5), (72, 4), (120, 3), (168, 2)):
        if hours_to_empty <= limit:
            return score
    return 1


def peak_days(now: datetime, until: datetime) -> List[str]:
    """Выходные, дни зарплаты и праздники между now и until (не дальше 7 дней)."""
    out = []
    day = now.date()
    last = min(until, now + timedelta(days=7)).date()
    while day <= last:
        if (day.month, day.day) in atm_forecast.HOLIDAYS:
            out.append(f"{day:%d.%m} праздник")
        elif day.day in atm_forecast.SALARY_DAYS:
            out.append(f"{day:%d.%m} день зарплаты")
        elif day.weekday() >= 5:
            out.append(f"{day:%d.%m} выходной")
        day += timedelta(days=1)
    return out


def urgency(
    hours_to_empty: Optional[float],
    demand_rank: Optional[float],
    peaks: Sequence[str],
) -> Tuple[int, List[str]]:
    """Срочность 1..10 и объяснение, из чего она сложилась."""
    score = base_score(hours_to_empty)
    reasons = []
    if hours_to_empty is None:
        reasons.append("снятий не ожидается — денег хватит надолго")
    elif hours_to_empty <= 0:
        reasons.append("денег для выдачи уже нет")
    else:
        reasons.append(f"деньги закончатся примерно через {_fmt_hours(hours_to_empty)}")
    if score >= 3 and score < 10 and demand_rank is not None and demand_rank >= 0.8:
        score += 1
        reasons.append(f"популярный банкомат: снятия выше, чем у {round(demand_rank * 100)} % сети (+1)")
    if score >= 3 and score < 10 and peaks:
        score += 1
        reasons.append("до опустошения пиковые дни: " + ", ".join(peaks[:3]) + " (+1)")
    return min(10, score), reasons


def cycle_days(
    demand_per_day: float,
    trip_cost: Optional[float],
    cost_of_funds_pct: Optional[float],
    default_days: float,
    min_days: float,
    max_days: float,
) -> Tuple[float, str]:
    """Оптимальный цикл T* = √(2K / (D·r)): чаще ездить — дороже выезды, реже —
    больше денег лежит без дела. Без K и r — default_days."""
    if trip_cost and cost_of_funds_pct and demand_per_day > 0:
        r = cost_of_funds_pct / 100.0 / 365.0
        t = math.sqrt(2.0 * trip_cost / (demand_per_day * r))
        return max(min_days, min(max_days, t)), "optimal"
    return max(min_days, min(max_days, default_days)), "default"


def split_notes(load: float, shares: Dict[int, float], capacity: float) -> Dict[str, int]:
    """Загрузка по номиналам в пропорции реальных выдач, пачками по NOTE_PACK купюр."""
    if load <= 0 or not shares:
        return {}
    total = sum(shares.values()) or 1.0
    up = {n: math.ceil(load * s / total / n / NOTE_PACK) * NOTE_PACK for n, s in shares.items()}
    if sum(c * n for n, c in up.items()) <= capacity:
        return {str(n): int(c) for n, c in sorted(up.items()) if c}
    down = {n: math.floor(load * s / total / n / NOTE_PACK) * NOTE_PACK for n, s in shares.items()}
    return {str(n): int(c) for n, c in sorted(down.items()) if c}


def notes_value(notes: Dict[str, int]) -> float:
    return float(sum(int(n) * c for n, c in notes.items()))


def _fmt_hours(h: float) -> str:
    if h < 24:
        return f"{max(1, round(h))} ч"
    return f"{int(h // 24)} д {int(h % 24)} ч"


def build_recommendation(
    *,
    available: float,
    total: Optional[float],
    capacity: float,
    demand_per_day: Optional[float],
    demand_rank: Optional[float],
    shares: Dict[int, float],
    econ: Dict[str, Optional[float]],
    now: datetime,
) -> Dict[str, Any]:
    safety_days = econ.get("safety_days") or 0.0
    if not demand_per_day or demand_per_day <= 0:
        hours = 0.0 if available <= 0 else None
        score, reasons = urgency(hours, demand_rank, [])
        return {"hours_to_empty": hours, "due_at": now if available <= 0 else None, "cycle_days": None,
                "cycle_source": None, "load_uzs": None, "notes": {}, "amount_to_bring": None,
                "score": score, "reasons": reasons + ["нет данных о спросе — сумму загрузки не рассчитать"]}

    per_hour = demand_per_day / 24.0
    hours = max(0.0, available / per_hour)
    safety = safety_days * demand_per_day
    due_at = now + timedelta(hours=max(0.0, (available - safety) / per_hour))
    peaks = peak_days(now, now + timedelta(hours=hours))
    score, reasons = urgency(hours, demand_rank, peaks)

    t, source = cycle_days(
        demand_per_day, econ.get("trip_cost_uzs"), econ.get("cost_of_funds_pct"),
        econ.get("default_cycle_days") or 7.0, econ.get("min_cycle_days") or 7.0, econ.get("max_cycle_days") or 20.0,
    )
    want = demand_per_day * t + safety
    load = min(capacity, want)
    if want > capacity:
        reasons.append(f"ёмкость ограничивает загрузку: хватит на {load / demand_per_day:.1f} дн. вместо {t:.1f}")
    notes = split_notes(load, shares, capacity)
    load_rounded = notes_value(notes) or load
    if total is not None and total - available >= 1_000_000:
        reasons.append(f"{(total - available) / 1e6:,.0f} млн в неисправных кассетах — не выдаются".replace(",", " "))
    return {
        "hours_to_empty": round(hours, 1),
        "due_at": due_at,
        "cycle_days": round(t, 2),
        "cycle_source": source,
        "load_uzs": load_rounded,
        "notes": notes,
        "amount_to_bring": max(0.0, load_rounded - available),
        "score": score,
        "reasons": reasons,
    }


# ── Данные ───────────────────────────────────────────────────

def _latest_snapshots(conn) -> List[Dict[str, Any]]:
    return conn.execute(
        """
        SELECT DISTINCT ON (s.atm_id) s.id AS snapshot_id, s.atm_id, s.polled_at, s.agent_status,
               s.service_status, s.app_status, s.cdm_total_uzs, s.cdm_available_uzs, s.dispenser_status,
               a.tid, a.address, a.place, a.latitude, a.longitude, a.vendor_name, a.model_name
          FROM atm_snapshots s JOIN atms a ON a.id = s.atm_id
         WHERE s.polled_at >= """ + DATA_NOW_SQL + """ - interval '2 days'
         ORDER BY s.atm_id, s.polled_at DESC, s.id DESC
        """
    ).fetchall()


def _forecast_demand(conn) -> Tuple[Optional[int], Dict[int, Tuple[float, str]]]:
    run = conn.execute(
        "SELECT id, started_at, horizon_days FROM forecast_runs WHERE status = 'success' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not run or not run["horizon_days"]:
        return None, {}
    started = run["started_at"]
    if isinstance(started, str):
        started = datetime.fromisoformat(started)
    if datetime.now(timezone.utc) - started > FORECAST_FRESH:
        return None, {}
    rows = conn.execute(
        "SELECT atm_id, method, withdrawal_horizon FROM atm_forecast_summary WHERE run_id = %s", (run["id"],)
    ).fetchall()
    out = {int(r["atm_id"]): (float(r["withdrawal_horizon"]) / float(run["horizon_days"]), r["method"])
           for r in rows if r["withdrawal_horizon"] is not None}
    return int(run["id"]), out


def _history_demand(conn) -> Dict[int, float]:
    rows = conn.execute(
        """SELECT atm_id, AVG(withdrawn * 24.0 / LEAST(covered_hours, 24)) AS per_day
             FROM atm_daily WHERE day >= current_date - 14 AND covered_hours >= 12
            GROUP BY atm_id"""
    ).fetchall()
    return {int(r["atm_id"]): float(r["per_day"]) for r in rows if r["per_day"] is not None}


def _btech_demand(conn) -> Dict[int, float]:
    rows = conn.execute(
        """SELECT DISTINCT ON (atm_id) atm_id, dispense_amount_rate FROM turnover_snapshots
            WHERE polled_at >= """ + DATA_NOW_SQL + """ - interval '2 days' AND (currency IS NULL OR UPPER(currency) IN ('UZS', '860'))
            ORDER BY atm_id, polled_at DESC, id DESC"""
    ).fetchall()
    return {int(r["atm_id"]): float(r["dispense_amount_rate"]) * 24.0
            for r in rows if r["dispense_amount_rate"] and r["dispense_amount_rate"] > 0}


def _note_shares(conn) -> Dict[int, Dict[int, float]]:
    """atm → {номинал: сумма, реально выданная за 30 дней} по уменьшению купюр в кассетах."""
    rows = conn.execute(
        """
        WITH c AS (
            SELECT atm_id, cassette_index, nominal, currency, polled_at, count,
                   LAG(count) OVER (PARTITION BY atm_id, cassette_index ORDER BY polled_at, id) AS prev_count,
                   LAG(nominal) OVER (PARTITION BY atm_id, cassette_index ORDER BY polled_at, id) AS prev_nominal
              FROM cassette_snapshots
             WHERE polled_at >= now() - interval '30 days' AND cassette_type = 'BILLCASSETTE'
               AND nominal BETWEEN %s AND %s
        )
        SELECT atm_id, nominal, SUM((prev_count - count)::double precision * nominal) AS dispensed
          FROM c
         WHERE prev_count > count AND prev_nominal = nominal
           AND (currency IS NULL OR UPPER(currency) IN ('', 'UZS', '860'))
         GROUP BY atm_id, nominal
        """,
        (MIN_REAL_NOMINAL, MAX_REAL_NOMINAL),
    ).fetchall()
    out: Dict[int, Dict[int, float]] = {}
    for r in rows:
        out.setdefault(int(r["atm_id"]), {})[int(r["nominal"])] = float(r["dispensed"])
    return out


def _current_cassettes(conn, snapshot_ids: List[int]) -> Dict[int, List[Dict[str, Any]]]:
    out: Dict[int, List[Dict[str, Any]]] = {}
    if not snapshot_ids:
        return out
    for c in conn.execute(
        """SELECT atm_snapshot_id, cassette_index, cassette_type, status, count, nominal, currency
             FROM cassette_snapshots WHERE atm_snapshot_id = ANY(%s) ORDER BY cassette_index""",
        (snapshot_ids,),
    ).fetchall():
        out.setdefault(int(c["atm_snapshot_id"]), []).append(c)
    return out


def _shares_for(history_shares: Dict[int, float], cassettes: List[Dict[str, Any]]) -> Dict[int, float]:
    """Номиналы, которые стоят в банкомате; доли — по выдачам, иначе поровну по сумме."""
    nominals = sorted({
        int(c["nominal"]) for c in cassettes
        if c.get("cassette_type") == "BILLCASSETTE" and c.get("nominal")
        and MIN_REAL_NOMINAL <= int(c["nominal"]) <= MAX_REAL_NOMINAL and is_uzs(c.get("currency"))
        and (c.get("status") or "").upper() != "MISSING"
    }) or sorted(history_shares)
    if not nominals:
        return {}
    shares = {n: history_shares.get(n, 0.0) for n in nominals}
    if sum(shares.values()) <= 0:
        shares = {n: 1.0 for n in nominals}
    return shares


def _tech_issues(snap: Dict[str, Any], cassettes: List[Dict[str, Any]]) -> List[str]:
    issues = []
    if (snap.get("agent_status") or "").lower() != "online":
        issues.append("банкомат офлайн")
    elif not (snap.get("service_status") == "InService" and snap.get("app_status") in ("InService", "CustomerSession")):
        issues.append(f"не обслуживает клиентов ({snap.get('app_status') or snap.get('service_status')})")
    if (snap.get("dispenser_status") or "").upper() not in _DEVICE_OK:
        issues.append(f"диспенсер: {snap.get('dispenser_status')}")
    bad = [c for c in cassettes if c.get("cassette_type") == "BILLCASSETTE"
           and (c.get("status") or "").upper() in BAD_CASSETTE_STATUSES - {"MISSING"} and (c.get("count") or 0) > 0]
    if bad:
        issues.append("неисправные кассеты: " + ", ".join(f"№{c['cassette_index']}" for c in bad))
    return issues


def _rank(values: Dict[int, float]) -> Dict[int, float]:
    ordered = sorted(values.items(), key=lambda kv: kv[1])
    n = len(ordered)
    return {k: (i / (n - 1) if n > 1 else 0.5) for i, (k, _) in enumerate(ordered)}


# ── Пересчёт и журнал ────────────────────────────────────────

def _link_incassations(conn) -> int:
    """Фактическая загрузка ↔ рекомендация, действовавшая на тот момент.
    Принятые до загрузки планы становятся done, остальные открытые — superseded."""
    incs = conn.execute(
        "SELECT id, atm_id, at FROM atm_incassations WHERE recommendation_id IS NULL ORDER BY at"
    ).fetchall()
    for inc in incs:
        rec = conn.execute(
            """SELECT id, status, accepted_at FROM recommendations
                WHERE atm_id = %s AND created_at <= %s AND created_at >= %s::timestamptz - interval '7 days'
                ORDER BY (status = 'accepted') DESC, created_at DESC LIMIT 1""",
            (inc["atm_id"], inc["at"], inc["at"]),
        ).fetchone()
        followed = bool(rec and rec["status"] == "accepted" and rec["accepted_at"] is not None)
        # 0 — «рекомендации не было» (загрузка до запуска системы), чтобы не искать её снова.
        conn.execute(
            "UPDATE atm_incassations SET recommendation_id = %s, followed_plan = %s WHERE id = %s",
            (rec["id"] if rec else 0, followed, inc["id"]),
        )
        conn.execute(
            """UPDATE recommendations SET status = CASE WHEN status = 'accepted' THEN 'done' ELSE 'superseded' END,
                      superseded_at = %s
                WHERE atm_id = %s AND created_at <= %s AND status IN ('open', 'accepted')""",
            (inc["at"], inc["atm_id"], inc["at"]),
        )
    return len(incs)


def _trip_costs(econ: Dict[str, Optional[float]]) -> Dict[int, float]:
    """Стоимость отдельного выезда к каждому банкомату по времени машины от ближайшего филиала.

    Пусто, если цена часа машины не задана или дорогу посчитать не удалось: тогда в
    формуле цикла остаётся фиксированная trip_cost_uzs."""
    hour_cost = econ.get("vehicle_hour_cost_uzs")
    if not hour_cost:
        return {}
    from .db import list_branches_full
    from .refill_plan import branch_legs, visit_cost

    try:
        with atm_connect() as conn:
            atms = conn.execute(
                "SELECT id, latitude AS lat, longitude AS lon FROM atms WHERE latitude IS NOT NULL"
            ).fetchall()
        legs = branch_legs(atms, list_branches_full(incassation=1, limit=5000))
    except Exception:  # noqa: BLE001 — план нужен и без дорог
        log.exception("Не удалось посчитать стоимость выездов по дорогам")
        return {}
    service = float(econ.get("stop_service_min") or 0)
    return {int(a): visit_cost(leg["minutes"], service, float(hour_cost)) for a, leg in legs.items()}


def refresh_plan(now: Optional[datetime] = None) -> Dict[str, int]:
    """Пересчитывает рекомендации по свежим снимкам и пишет изменившиеся в журнал."""
    if not _lock.acquire(blocking=False):
        return {"written": 0, "busy": 1}
    try:
        now = now or datetime.now(timezone.utc)
        econ = get_settings()["values"]
        trip_costs = _trip_costs(econ)
        written = 0
        with atm_connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(7340102)")
            linked = _link_incassations(conn)
            snaps = _latest_snapshots(conn)
            if not snaps:
                return {"written": 0, "linked": linked}
            latest_poll = max(_as_dt(s["polled_at"]) for s in snaps)
            run_id, fc = _forecast_demand(conn)
            hist = _history_demand(conn)
            btech = _btech_demand(conn)
            shares_hist = _note_shares(conn)
            caps = capacity_by_atm(conn, 0)
            cass = _current_cassettes(conn, [int(s["snapshot_id"]) for s in snaps])
            last = {int(r["atm_id"]): r for r in conn.execute(
                """SELECT DISTINCT ON (atm_id) * FROM recommendations
                    WHERE status IN ('open', 'accepted') ORDER BY atm_id, created_at DESC, id DESC"""
            ).fetchall()}

            demand: Dict[int, Tuple[float, str]] = {}
            for s in snaps:
                a = int(s["atm_id"])
                if a in fc:
                    demand[a] = fc[a]
                elif a in hist:
                    demand[a] = (hist[a], "history")
                elif a in btech:
                    demand[a] = (btech[a], "btech")
            ranks = _rank({a: d for a, (d, _) in demand.items()})

            for s in snaps:
                a = int(s["atm_id"])
                if _as_dt(s["polled_at"]) < latest_poll - STALE_AFTER:
                    continue
                total = s["cdm_total_uzs"]
                available = s["cdm_available_uzs"] if s["cdm_available_uzs"] is not None else total
                if available is None or (total or 0) > atm_forecast.MAX_PLAUSIBLE_UZS:
                    continue
                cs = cass.get(int(s["snapshot_id"]), [])
                d, method = demand.get(a, (None, None))
                capacity = caps.get(a) or float(DEFAULT_CAPACITY)
                rec = build_recommendation(
                    available=float(available), total=total, capacity=capacity,
                    demand_per_day=d, demand_rank=ranks.get(a),
                    shares=_shares_for(shares_hist.get(a, {}), cs),
                    econ=dict(econ, trip_cost_uzs=trip_costs[a]) if a in trip_costs else econ, now=now,
                )
                issues = _tech_issues(s, cs)
                if not caps.get(a):
                    rec["reasons"].append("ёмкость не известна по истории — взята по умолчанию")
                if method in ("btech", "mean_7d") or method is None:
                    rec["reasons"].append("прогноз спроса приблизительный (мало истории)" if d else "")
                rec["reasons"] = [r for r in rec["reasons"] if r]

                prev = last.get(a)
                if prev is not None and not _changed(prev, rec, now, d):
                    continue
                if prev is not None and prev["status"] == "accepted" and now - _as_dt(prev["accepted_at"]) < ACCEPTED_TTL:
                    continue   # принятый план не перебиваем, пока его не выполнили
                conn.execute(
                    """INSERT INTO recommendations (atm_id, created_at, snapshot_id, forecast_run_id, method,
                           available_uzs, capacity_uzs, demand_per_day, hours_to_empty, due_at, cycle_days,
                           load_uzs, notes, score, reasons, needs_technician)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (a, now, s["snapshot_id"], run_id if a in fc else None,
                     method, available, capacity, d, rec["hours_to_empty"], rec["due_at"], rec["cycle_days"],
                     rec["load_uzs"], json.dumps(rec["notes"]), rec["score"],
                     json.dumps(rec["reasons"] + issues, ensure_ascii=False), bool(issues)),
                )
                if prev is not None:
                    conn.execute(
                        "UPDATE recommendations SET status = 'superseded', superseded_at = %s WHERE id = %s",
                        (now, prev["id"]),
                    )
                written += 1
        from .refill_plan import invalidate_cache

        invalidate_cache()
        return {"written": written, "linked": linked}
    finally:
        _lock.release()


def safe_refresh_plan() -> None:
    try:
        refresh_plan()
    except Exception:  # noqa: BLE001
        log.exception("Не удалось пересчитать план инкассаций")


def _as_dt(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v))


def _changed(prev: Dict[str, Any], rec: Dict[str, Any], now: datetime, demand: Optional[float] = None) -> bool:
    if now - _as_dt(prev["created_at"]) >= REPEAT_AFTER:
        return True
    # Новый прогноз спроса (переобучение XGBoost) меняет срок, даже если загрузка упёрлась в ёмкость.
    pd_, nd = prev.get("demand_per_day"), demand
    if (pd_ is None) != (nd is None) or (pd_ and nd and abs(pd_ - nd) / max(pd_, nd) > CHANGE_SHARE):
        return True
    if int(prev["score"]) != int(rec["score"]):
        return True
    a, b = prev.get("load_uzs"), rec.get("load_uzs")
    if (a is None) != (b is None):
        return True
    if a and b and abs(a - b) / max(a, b) > CHANGE_SHARE:
        return True
    return False


# ── Очередь для страницы ─────────────────────────────────────

def set_status(rec_id: int, status: str, user: Optional[str]) -> Optional[Dict[str, Any]]:
    """accepted — бригада берёт план в работу; open — отменить принятие."""
    if status not in ("accepted", "open"):
        raise ValueError("status должен быть accepted или open")
    with atm_connect() as conn:
        row = conn.execute(
            """UPDATE recommendations
                  SET status = %s,
                      accepted_at = CASE WHEN %s = 'accepted' THEN now() ELSE NULL END,
                      accepted_by = CASE WHEN %s = 'accepted' THEN %s ELSE NULL END
                WHERE id = %s AND status IN ('open', 'accepted')
            RETURNING id, status, accepted_at, accepted_by""",
            (status, status, status, user, rec_id),
        ).fetchone()
    return row


def queue(min_score: int = 1) -> Dict[str, Any]:
    """Текущие рекомендации (последняя открытая/принятая по каждому банкомату)."""
    with atm_connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (r.atm_id) r.*, a.tid, a.address, a.place, a.latitude, a.longitude,
                   a.vendor_name, a.model_name, s.polled_at, s.cdm_total_uzs AS balance_now,
                   COALESCE(s.cdm_available_uzs, s.cdm_total_uzs) AS available_now
              FROM recommendations r
              JOIN atms a ON a.id = r.atm_id
              LEFT JOIN atm_snapshots s ON s.id = r.snapshot_id
             WHERE r.status IN ('open', 'accepted')
             ORDER BY r.atm_id, r.created_at DESC, r.id DESC
            """
        ).fetchall()
    items = []
    for r in rows:
        if int(r["score"]) < min_score:
            continue
        load = r["load_uzs"]
        avail = r["available_uzs"]
        items.append({
            "id": r["id"], "atm_id": r["atm_id"], "tid": r["tid"],
            "address": r["address"], "place": r["place"],
            "lat": r["latitude"], "lon": r["longitude"],
            "model": " ".join(x for x in (r["vendor_name"], r["model_name"]) if x) or None,
            "created_at": r["created_at"], "polled_at": r["polled_at"],
            "score": int(r["score"]), "reasons": r["reasons"] or [],
            "needs_technician": bool(r["needs_technician"]),
            "status": r["status"], "accepted_at": r["accepted_at"], "accepted_by": r["accepted_by"],
            "method": r["method"], "available_uzs": avail, "balance_uzs": r["balance_now"],
            "capacity_uzs": r["capacity_uzs"], "demand_per_day": r["demand_per_day"],
            "hours_to_empty": r["hours_to_empty"], "due_at": r["due_at"], "cycle_days": r["cycle_days"],
            "load_uzs": load, "notes": r["notes"] or {},
            "amount_to_bring": max(0.0, float(load) - float(avail or 0)) if load is not None else None,
        })
    items.sort(key=lambda x: (-x["score"], x["hours_to_empty"] if x["hours_to_empty"] is not None else 1e9))
    return {"items": items, "count": len(items), "generated_at": datetime.now(timezone.utc).isoformat(),
            "timezone": atm_settings.TIMEZONE}


def local_tz() -> ZoneInfo:
    return ZoneInfo(atm_settings.TIMEZONE)


def _depot_payload(branch: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "local_code": branch.get("local_code"),
        "name": branch.get("name") or branch.get("address"),
        "address": branch.get("address"),
        "region": branch.get("region"),
        "lat": branch.get("lat"),
        "lon": branch.get("lon"),
    }


def _attach_operational(items: List[Dict[str, Any]], working_only: bool) -> Dict[str, Any]:
    """Статус как в аналитике «Состояние банкоматов»; по умолчанию оставляем только «Работают»."""
    from .atm_analytics import operational_map

    with atm_connect() as conn:
        op_map = operational_map(conn)
    for it in items:
        it["operational"] = op_map.get(int(it["atm_id"]), "no_data")
    before = len(items)
    if working_only:
        items[:] = [it for it in items if it.get("operational") in ("working", "busy")]
    return {
        "working_filter": working_only,
        "working_count": sum(1 for it in items if it.get("operational") in ("working", "busy")),
        "excluded_not_working": (before - len(items)) if working_only else 0,
    }


def _attach_branch_drive(items: List[Dict[str, Any]], branches: List[Dict[str, Any]], service_min: float) -> None:
    """Дорога до филиала: сначала свой local_code из реестра, иначе ближайший инкассационный."""
    from .incassation_router import road_matrix
    from .refill_plan import _has_coords, branch_legs

    points = [it for it in items if _has_coords(it)]
    by_code = {
        str(b["local_code"]): b for b in branches
        if b.get("local_code") and _has_coords(b)
    }
    assigned: set = set()
    by_own: Dict[str, List[Dict[str, Any]]] = {}
    for it in points:
        code = it.get("local_code") or it.get("branch_code")
        b = by_code.get(str(code)) if code else None
        if b:
            by_own.setdefault(str(b["local_code"]), []).append(it)

    for code, atms in by_own.items():
        b = by_code[code]
        minutes, kms, provider = road_matrix([b], atms)
        for j, it in enumerate(atms):
            m = float(minutes[0][j]) if minutes and minutes[0][j] is not None else None
            k = float(kms[0][j]) if kms and kms[0][j] is not None else None
            it["depot_branch"] = _depot_payload(b)
            it["drive_min"] = round(m, 1) if m is not None else None
            it["drive_km"] = round(k, 2) if k is not None else None
            it["drive_provider"] = provider
            it["depot_source"] = "registry"
            it["fill_min"] = round(m + service_min, 1) if m is not None else None
            assigned.add(int(it["atm_id"]))

    rest = [{"id": int(it["atm_id"]), "lat": it["lat"], "lon": it["lon"]}
            for it in points if int(it["atm_id"]) not in assigned]
    if not rest:
        return
    nearest = branch_legs(rest, branches)
    by_id = {int(it["atm_id"]): it for it in points}
    for atm_id, leg in nearest.items():
        it = by_id.get(int(atm_id))
        if not it:
            continue
        b = leg["branch"]
        m = float(leg["minutes"])
        it["depot_branch"] = _depot_payload(b)
        it["drive_min"] = round(m, 1)
        it["drive_km"] = round(float(leg["km"]), 2)
        it["drive_provider"] = leg.get("provider")
        it["depot_source"] = "nearest"
        it["fill_min"] = round(m + service_min, 1)


def queue_with_routes(
    min_score: int = 1,
    route_min_score: int = 5,
    max_stops: int = 12,
    roads: bool = False,
    build_trips: bool = True,
    working_only: bool = True,
) -> Dict[str, Any]:
    """Очередь + рейсы: только «Работают» (как аналитика), дорога до филиала, вилоят → рейсы."""
    from .branch_balance import balances_by_local_code_map
    from .db import list_atms, list_branches_full
    from .incassation_router import build_regional_routes, canonical_region
    from .ledger_vash import apply_ledger_to_branches

    data = queue(min_score)
    registry = {str(r["live_tid"]): r for r in list_atms(limit=5000) if r.get("live_tid")}
    for it in data["items"]:
        reg = registry.get(str(it["tid"])) or {}
        it["region"] = reg.get("region") or canonical_region(it.get("address"))
        it["branch"] = reg.get("branch")
        it["local_code"] = reg.get("local_code")
        it["branch_code"] = reg.get("branch_code")
        it["registry_terminal_id"] = reg.get("terminal_id")
        if it.get("lat") is None and reg.get("lat") is not None:
            it["lat"], it["lon"] = reg.get("lat"), reg.get("lon")

    stats = _attach_operational(data["items"], working_only)
    data.update(stats)

    econ = get_settings()["values"]
    service_min = float(econ.get("stop_service_min") or 20.0)
    branches = list_branches_full(incassation=1, limit=5000)
    _attach_branch_drive(data["items"], branches, service_min)

    def blocked(it):  # инкассация не поможет, пока банкомат не починят
        return any(r.startswith(("банкомат офлайн", "не обслуживает", "диспенсер")) for r in it["reasons"])

    if not build_trips:
        data["trips"], data["unserved_regions"], data["route_min_score"] = [], [], route_min_score
        data["blocked"] = [it["id"] for it in data["items"] if blocked(it)]
        data["count"] = len(data["items"])
        return data

    targets = [it for it in data["items"]
               if it["score"] >= route_min_score and it.get("lat") is not None and it.get("load_uzs") and not blocked(it)]
    by_tid = {str(it["tid"]): it for it in targets}
    pseudo = [{
        "terminal_id": str(it["tid"]), "atm_number": str(it["tid"]), "branch": it.get("branch") or "",
        "region": it.get("region"), "address": it.get("address") or "", "lat": it["lat"], "lon": it["lon"],
        "status": "critical" if it["score"] >= 8 else "warning", "capacity": it.get("capacity_uzs"),
        "balance": it.get("available_uzs"), "available_balance": it.get("available_uzs"),
    } for it in targets]

    bal_map = balances_by_local_code_map()
    for b in branches:
        code = str(b.get("local_code") or "")
        if code in bal_map:
            b["cash"] = dict(bal_map[code])
    apply_ledger_to_branches(branches)
    cash_by_code = {str(b.get("local_code")): (b.get("cash") or {}) for b in branches}

    routes = build_regional_routes(pseudo, branches, "all", max_stops=max_stops, snap_roads=roads) if pseudo else {
        "cars": [], "unserved_regions": [], "diagnostics": {}}
    trips = []
    for car in routes.get("cars") or []:
        stops = []
        for st in car.get("stops") or []:
            it = by_tid.get(str(st.get("terminal_id")))
            if not it:
                continue
            it["trip_label"] = car.get("label")
            stops.append({
                "rec_id": it["id"], "tid": it["tid"], "address": it.get("address"), "lat": st["lat"], "lon": st["lon"],
                "score": it["score"], "amount_to_bring": it.get("amount_to_bring"), "load_uzs": it.get("load_uzs"),
                "notes": it.get("notes"), "due_at": it.get("due_at"),
                "drive_km": it.get("drive_km"), "drive_min": it.get("drive_min"), "fill_min": it.get("fill_min"),
            })
        dep = car.get("departure_branch") or {}
        need = sum(float(s["amount_to_bring"] or 0) for s in stops)
        need_full = sum(float(s["load_uzs"] or 0) for s in stops)
        cash = cash_by_code.get(str(dep.get("local_code"))) or {}
        branch_cash = cash.get("balance_uzs")
        trips.append({
            "label": car.get("label"), "region": car.get("region"), "planned_date": car.get("planned_date"),
            "priority": car.get("priority"), "max_score": max((s["score"] for s in stops), default=0),
            "departure_branch": dep, "stops": stops, "geometry": car.get("geometry") or [],
            "distance_km": car.get("distance_km"), "est_time_min": car.get("est_time_min"),
            "routing_provider": car.get("routing_provider", "straight"),
            "amount_to_bring": need, "load_total": need_full,
            "branch_cash_uzs": branch_cash,
            "branch_cash_source": cash.get("balance_source") or ("kassa" if branch_cash is not None else None),
            "branch_cash_short": (branch_cash is not None and float(branch_cash) < need),
        })
    trips.sort(key=lambda t: (-t["max_score"], t["planned_date"] or "", t["label"] or ""))
    data["trips"] = trips
    data["unserved_regions"] = routes.get("unserved_regions") or []
    data["route_min_score"] = route_min_score
    data["blocked"] = [it["id"] for it in data["items"] if blocked(it)]
    data["count"] = len(data["items"])
    return data


def export_queue_xlsx(
    items: Sequence[Dict[str, Any]],
    *,
    region: Optional[str] = None,
    filter_label: Optional[str] = None,
) -> bytes:
    """Очередь инкассации + дорога до филиала → Excel."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    meta = wb.active
    meta.title = "Сводка"
    thin = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )
    head_fill = PatternFill("solid", fgColor="E8EEF7")
    head_font = Font(bold=True, color="1E293B")
    label_font = Font(bold=True, color="334155")

    meta.append(["Параметр", "Значение"])
    for cell in meta[1]:
        cell.fill = head_fill
        cell.font = head_font
        cell.border = thin
    for label, value in [
        ("Отчёт", "План инкассаций — очередь"),
        ("Сформирован", datetime.now().strftime("%d.%m.%Y %H:%M")),
        ("Регион", region or "Все вилояты"),
        ("Фильтр", filter_label or "Работают (как в аналитике)"),
        ("Банкоматов", len(items)),
        ("Срочность ≥ 8", sum(1 for i in items if int(i.get("score") or 0) >= 8)),
        ("Срочность ≥ 5", sum(1 for i in items if int(i.get("score") or 0) >= 5)),
        ("Довезти всего UZS", sum(float(i.get("amount_to_bring") or 0) for i in items)),
    ]:
        meta.append([label, value])
        meta.cell(meta.max_row, 1).font = label_font
        for col in (1, 2):
            meta.cell(meta.max_row, col).border = thin
    if meta.max_row >= 8:
        meta.cell(8, 2).number_format = "#,##0"

    ws = wb.create_sheet("Очередь", 0)
    headers = [
        "Срочность", "TID", "Вилоят", "Адрес", "Филиал (реестр)", "Филиал выезда",
        "Код филиала", "Источник филиала", "Расстояние км (дорога)", "В пути мин",
        "Дозаправка мин (дорога+точка)", "Провайдер маршрута", "Остаток UZS", "Ёмкость UZS",
        "Довезти UZS", "Загрузить до UZS", "Цикл дн.", "Деньги кончатся (ч)", "Крайний срок",
        "Спрос/сутки UZS", "Метод спроса", "Статус ATM", "Нужен техник", "Статус плана",
        "Рейс", "Причины",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = head_fill
        cell.font = head_font
        cell.border = thin
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{ws.cell(1, len(headers)).coordinate}"

    op_label = {"working": "Работает", "busy": "Занят клиентом", "out_of_service": "Не работает",
                "offline": "Офлайн", "no_data": "Нет данных"}
    for it in items:
        dep = it.get("depot_branch") or {}
        due = it.get("due_at")
        if hasattr(due, "isoformat"):
            due = due.isoformat(sep=" ", timespec="minutes")
        ws.append([
            it.get("score"),
            it.get("tid"),
            it.get("region") or "",
            it.get("address") or "",
            it.get("branch") or "",
            dep.get("address") or dep.get("name") or "",
            dep.get("local_code") or "",
            {"registry": "свой из реестра", "nearest": "ближайший по дороге"}.get(it.get("depot_source"), it.get("depot_source") or ""),
            it.get("drive_km"),
            it.get("drive_min"),
            it.get("fill_min"),
            it.get("drive_provider") or "",
            it.get("available_uzs"),
            it.get("capacity_uzs"),
            it.get("amount_to_bring"),
            it.get("load_uzs"),
            it.get("cycle_days"),
            it.get("hours_to_empty"),
            due,
            it.get("demand_per_day"),
            it.get("method") or "",
            op_label.get(it.get("operational"), it.get("operational") or ""),
            "да" if it.get("needs_technician") else "нет",
            it.get("status") or "",
            it.get("trip_label") or "",
            "; ".join(it.get("reasons") or []),
        ])
        for col in range(1, len(headers) + 1):
            ws.cell(ws.max_row, col).border = thin
        for col in (9, 10, 11, 13, 14, 15, 16, 17, 18, 20):
            cell = ws.cell(ws.max_row, col)
            if isinstance(cell.value, (int, float)):
                cell.number_format = "#,##0.0" if col in (9, 10, 11, 17, 18) else "#,##0"

    for col in range(1, len(headers) + 1):
        letter = get_column_letter(col)
        width = max(len(str(headers[col - 1])), 10)
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col, max_row=min(ws.max_row, 80)):
            width = max(width, min(len(str(row[0].value or "")), 42))
        ws.column_dimensions[letter].width = width + 2
    for col in range(1, 3):
        meta.column_dimensions[get_column_letter(col)].width = 28 if col == 1 else 40

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
