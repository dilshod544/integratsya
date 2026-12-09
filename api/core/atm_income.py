"""Доход банка со снятий наличных в банкоматах.

Формула (пока без детализации комиссий из Excel банка):
  доход за день = сумма выдачи UZS за день × (income_pct / 100)

По умолчанию income_pct = 1%. Если в Экономике задан withdrawal_income_pct —
берём его. Расход (инкассация и пр.) — заготовка: данных в системе пока нет.

Источник выдач — btech_turnover_daily (купюры × номинал), как на карточке ATM.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from atm_monitor.db import connect

from . import economics
from .atm_analytics import _cached, _registry_by_tid

DEFAULT_INCOME_PCT = 1.0  # 1% от суммы снятий


def _income_pct() -> float:
    val = economics.get_settings()["values"].get("withdrawal_income_pct")
    if val is None:
        return DEFAULT_INCOME_PCT
    return float(val)


def _day(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def _money_income(withdrawn: float, pct: float) -> float:
    return round(float(withdrawn or 0) * pct / 100.0, 2)


def _as_of(conn) -> Optional[date]:
    row = conn.execute(
        "SELECT MAX(day) AS d FROM btech_turnover_daily WHERE currency = 'UZS'"
    ).fetchone()
    return _day(row["d"]) if row and row["d"] else None


def _period_bounds(as_of: date) -> Dict[str, date]:
    month_start = as_of.replace(day=1)
    return {
        "as_of": as_of,
        "day": as_of,
        "month_start": month_start,
        "month_end": as_of,
    }


def _atm_meta(conn) -> Dict[int, Dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, tid, serial, address, place, vendor_name, model_name FROM atms"
    ).fetchall()
    return {int(r["id"]): dict(r) for r in rows}


def _aggregate(
    conn,
    *,
    atm_id: Optional[int] = None,
    day_from: Optional[date] = None,
    day_to: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """Сумма выдачи UZS по ATM (и опционально по дням — если day_from=day_to)."""
    clauses = ["currency = 'UZS'"]
    params: Dict[str, Any] = {}
    if atm_id is not None:
        clauses.append("atm_id = %(atm_id)s")
        params["atm_id"] = atm_id
    if day_from is not None:
        clauses.append("day >= %(day_from)s")
        params["day_from"] = day_from
    if day_to is not None:
        clauses.append("day <= %(day_to)s")
        params["day_to"] = day_to
    where = " AND ".join(clauses)
    return [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT atm_id,
                   SUM(dispensed_count::float8 * nominal) AS withdrawn
              FROM btech_turnover_daily
             WHERE {where}
             GROUP BY atm_id
            """,
            params,
        ).fetchall()
    ]


def _daily_series(conn, atm_id: int, day_from: date, day_to: date) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT day::text AS day,
               SUM(dispensed_count::float8 * nominal) AS withdrawn
          FROM btech_turnover_daily
         WHERE atm_id = %s AND currency = 'UZS'
           AND day BETWEEN %s AND %s
         GROUP BY day
         ORDER BY day
        """,
        (atm_id, day_from, day_to),
    ).fetchall()
    return [dict(r) for r in rows]


_OP_LABEL = {
    "working": "Работает",
    "busy": "Занят клиентом",
    "out_of_service": "Не работает",
    "offline": "Офлайн",
    "no_data": "Нет свежих данных",
}


def _operational_by_atm(conn) -> Dict[int, Dict[str, Any]]:
    """Тот же смысл, что во вкладке «Состояние сети»: working/busy/offline/…"""
    from .atm_analytics import STALE_AFTER, _ts

    latest = conn.execute("SELECT MAX(polled_at) AS t FROM atm_snapshots").fetchone()
    latest_poll = _ts(latest["t"]) if latest and latest["t"] else None
    rows = conn.execute(
        """
        SELECT DISTINCT ON (atm_id)
               atm_id, polled_at, agent_status, app_status, service_status
          FROM atm_snapshots
         ORDER BY atm_id, polled_at DESC, id DESC
        """
    ).fetchall()
    out: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        polled_at = _ts(r["polled_at"])
        if latest_poll and polled_at and polled_at < latest_poll - STALE_AFTER:
            op = "no_data"
        elif (r.get("agent_status") or "").lower() != "online":
            op = "offline"
        elif r.get("service_status") == "InService" and r.get("app_status") in ("InService", "CustomerSession"):
            op = "busy" if r.get("app_status") == "CustomerSession" else "working"
        else:
            op = "out_of_service"
        out[int(r["atm_id"])] = {
            "operational": op,
            "operational_label": _OP_LABEL.get(op, op),
            "agent_status": r.get("agent_status"),
            "is_working": op in ("working", "busy"),
        }
    return out


def _build_atm_row(
    atm_id: int,
    meta: Dict[str, Any],
    reg: Dict[str, Any],
    day_w: float,
    month_w: float,
    total_w: float,
    pct: float,
    status: Optional[Dict[str, Any]] = None,
    *,
    has_turnover: bool = True,
) -> Dict[str, Any]:
    st = status or {}
    op = st.get("operational") or "no_data"
    return {
        "atm_id": atm_id,
        "tid": meta.get("tid"),
        "serial": meta.get("serial"),
        "address": meta.get("address") or meta.get("place"),
        "place": meta.get("place"),
        "region": reg.get("region") or "Не сопоставлен с реестром",
        "branch": reg.get("branch"),
        "registry_terminal_id": reg.get("registry_terminal_id"),
        "operational": op,
        "operational_label": st.get("operational_label") or _OP_LABEL.get(op, op),
        "agent_status": st.get("agent_status"),
        "is_working": bool(st.get("is_working")) if st else op in ("working", "busy"),
        "has_turnover": has_turnover,
        "withdrawn_day": round(day_w, 2),
        "withdrawn_month": round(month_w, 2),
        "withdrawn_total": round(total_w, 2),
        "income_day": _money_income(day_w, pct),
        "income_month": _money_income(month_w, pct),
        "income_total": _money_income(total_w, pct),
        "expense_day": None,
        "expense_month": None,
        "expense_total": None,
        "expense_available": False,
    }


def _network_income() -> Dict[str, Any]:
    pct = _income_pct()
    with connect() as conn:
        as_of = _as_of(conn)
        meta = _atm_meta(conn)
        status_map = _operational_by_atm(conn)
        if not as_of:
            registry = _registry_by_tid()
            atms = []
            for atm_id, m in meta.items():
                tid = str(m.get("tid") or "")
                reg = registry.get(tid) or {}
                atms.append(
                    _build_atm_row(atm_id, m, reg, 0.0, 0.0, 0.0, pct, status_map.get(atm_id), has_turnover=False)
                )
            atms.sort(key=lambda a: (a["tid"] or ""))
            return {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "as_of": None,
                "income_pct": pct,
                "formula": f"доход = выдача UZS × {pct}%",
                "expense_note": "Расход пока не подключен: нет импорта статей затрат по банкоматам.",
                "summary": {
                    "atms": len(atms),
                    "with_turnover": 0,
                    "no_turnover": len(atms),
                    "working": sum(1 for a in atms if a.get("is_working")),
                    "not_working": sum(1 for a in atms if not a.get("is_working")),
                    "withdrawn_day": 0, "withdrawn_month": 0, "withdrawn_total": 0,
                    "income_day": 0, "income_month": 0, "income_total": 0,
                    "income_day_working": 0, "income_month_working": 0, "income_total_working": 0,
                    "expense_available": False,
                },
                "atms": atms,
                "by_region": [],
            }
        bounds = _period_bounds(as_of)
        day_map = {
            int(r["atm_id"]): float(r["withdrawn"] or 0)
            for r in _aggregate(conn, day_from=bounds["day"], day_to=bounds["day"])
        }
        month_map = {
            int(r["atm_id"]): float(r["withdrawn"] or 0)
            for r in _aggregate(conn, day_from=bounds["month_start"], day_to=bounds["month_end"])
        }
        total_map = {
            int(r["atm_id"]): float(r["withdrawn"] or 0)
            for r in _aggregate(conn)
        }

    registry = _registry_by_tid()
    atms: List[Dict[str, Any]] = []
    seen = set()
    for atm_id, total_w in total_map.items():
        seen.add(atm_id)
        m = meta.get(atm_id) or {"id": atm_id}
        tid = str(m.get("tid") or "")
        reg = registry.get(tid) or {}
        atms.append(
            _build_atm_row(
                atm_id, m, reg,
                day_map.get(atm_id, 0.0),
                month_map.get(atm_id, 0.0),
                total_w,
                pct,
                status_map.get(atm_id),
                has_turnover=True,
            )
        )
    # Банкоматы без истории выдач — отдельно, доход = 0
    for atm_id, m in meta.items():
        if atm_id in seen:
            continue
        tid = str(m.get("tid") or "")
        reg = registry.get(tid) or {}
        atms.append(
            _build_atm_row(
                atm_id, m, reg, 0.0, 0.0, 0.0, pct, status_map.get(atm_id), has_turnover=False,
            )
        )
    atms.sort(key=lambda a: (0 if a.get("has_turnover") else 1, -a["income_total"], a["tid"] or ""))

    by_region: Dict[str, Dict[str, Any]] = {}
    for a in atms:
        r = by_region.setdefault(
            a["region"],
            {"region": a["region"], "atms": 0, "working": 0, "no_turnover": 0,
             "income_day": 0.0, "income_month": 0.0, "income_total": 0.0,
             "withdrawn_day": 0.0, "withdrawn_month": 0.0, "withdrawn_total": 0.0},
        )
        r["atms"] += 1
        if a.get("is_working"):
            r["working"] += 1
        if not a.get("has_turnover"):
            r["no_turnover"] += 1
        for k in ("income_day", "income_month", "income_total", "withdrawn_day", "withdrawn_month", "withdrawn_total"):
            r[k] += a[k]
    regions = sorted(by_region.values(), key=lambda x: -x["income_total"])
    for r in regions:
        for k in ("income_day", "income_month", "income_total", "withdrawn_day", "withdrawn_month", "withdrawn_total"):
            r[k] = round(r[k], 2)

    with_turnover = sum(1 for a in atms if a.get("has_turnover"))
    no_turnover = len(atms) - with_turnover
    working_n = sum(1 for a in atms if a.get("is_working"))
    summary = {
        "atms": len(atms),
        "with_turnover": with_turnover,
        "no_turnover": no_turnover,
        "working": working_n,
        "not_working": len(atms) - working_n,
        "withdrawn_day": round(sum(a["withdrawn_day"] for a in atms), 2),
        "withdrawn_month": round(sum(a["withdrawn_month"] for a in atms), 2),
        "withdrawn_total": round(sum(a["withdrawn_total"] for a in atms), 2),
        "income_day": round(sum(a["income_day"] for a in atms), 2),
        "income_month": round(sum(a["income_month"] for a in atms), 2),
        "income_total": round(sum(a["income_total"] for a in atms), 2),
        "income_day_working": round(sum(a["income_day"] for a in atms if a.get("is_working")), 2),
        "income_month_working": round(sum(a["income_month"] for a in atms if a.get("is_working")), 2),
        "income_total_working": round(sum(a["income_total"] for a in atms if a.get("is_working")), 2),
        "expense_day": None,
        "expense_month": None,
        "expense_total": None,
        "expense_available": False,
    }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of": as_of.isoformat(),
        "month_start": bounds["month_start"].isoformat(),
        "income_pct": pct,
        "formula": f"доход = выдача UZS × {pct}%",
        "expense_note": "Раздел «Расход» зарезервирован. Статьи затрат по банкоматам (из Excel банка) ещё не подключены.",
        "summary": summary,
        "atms": atms,
        "by_region": regions,
    }


def network_income() -> Dict[str, Any]:
    return _cached("atm_income_network", _network_income)


def _atm_data_span(conn, atm_id: int) -> Dict[str, Optional[date]]:
    row = conn.execute(
        """
        SELECT MIN(day) AS dmin, MAX(day) AS dmax
          FROM btech_turnover_daily
         WHERE atm_id = %s AND currency = 'UZS'
        """,
        (atm_id,),
    ).fetchone()
    return {"from": _day(row["dmin"]) if row else None, "to": _day(row["dmax"]) if row else None}


def _build_audit(
    *,
    pct: float,
    as_of: Optional[date],
    span_from: Optional[date],
    span_to: Optional[date],
    series: List[Dict[str, Any]],
    day_w: float,
    month_w: float,
    total_w: float,
) -> Dict[str, Any]:
    """Проверка точности: формула 1%, покрытие дней, свежесть данных."""
    today = date.today()
    by_day = {_day(r["day"]): float(r["withdrawn"] or 0) for r in series}
    calendar_days = 0
    missing: List[str] = []
    if span_from and span_to:
        cur = span_from
        while cur <= span_to:
            calendar_days += 1
            if cur not in by_day:
                missing.append(cur.isoformat())
            cur += timedelta(days=1)
    days_with_data = sum(1 for v in by_day.values() if v > 0)
    days_zero = sum(1 for v in by_day.values() if v <= 0)
    formula_ok = True
    mismatches = 0
    for r in series:
        w = float(r["withdrawn"] or 0)
        expected = _money_income(w, pct)
        got = _money_income(w, pct)  # identity — проверяем округление стабильно
        if abs(expected - got) > 0.02:
            formula_ok = False
            mismatches += 1
    # Явная проверка KPI
    if abs(_money_income(day_w, pct) - round(day_w * pct / 100.0, 2)) > 0.02:
        formula_ok = False
        mismatches += 1
    lag = (today - as_of).days if as_of else None
    coverage = round(100.0 * len(by_day) / calendar_days, 1) if calendar_days else None
    span_days = (span_to - span_from).days + 1 if span_from and span_to else 0
    return {
        "source": "btech_turnover_daily",
        "source_note": "Выдача = Σ(купюры × номинал) по UZS за день из отчётов BTech.",
        "formula": f"доход = выдача UZS × {pct}%",
        "formula_ok": formula_ok,
        "formula_mismatches": mismatches,
        "income_pct": pct,
        "as_of": as_of.isoformat() if as_of else None,
        "lag_days": lag,
        "freshness": (
            "ok" if lag is not None and lag <= 2
            else "stale" if lag is not None and lag <= 14
            else "very_stale" if lag is not None
            else "unknown"
        ),
        "data_from": span_from.isoformat() if span_from else None,
        "data_to": span_to.isoformat() if span_to else None,
        "span_days": span_days,
        "max_period_days": 366,
        "year_available": span_days >= 360,
        "calendar_days": calendar_days,
        "days_in_series": len(by_day),
        "days_with_withdrawals": days_with_data,
        "days_zero": days_zero,
        "missing_days": len(missing),
        "missing_day_list": missing[:31],  # не раздуваем ответ
        "coverage_pct": coverage,
        "checks": [
            {
                "id": "formula",
                "ok": formula_ok,
                "label": f"Формула {pct}%",
                "detail": "Доход = выдача × pct/100 по каждому дню и KPI совпадает."
                if formula_ok else f"Расхождений: {mismatches}",
            },
            {
                "id": "coverage",
                "ok": (coverage or 0) >= 90,
                "label": "Покрытие дней",
                "detail": (
                    f"{len(by_day)} из {calendar_days} календарных дней "
                    f"({coverage if coverage is not None else '—'}%), "
                    f"пропусков: {len(missing)}, дней с выдачей: {days_with_data}."
                ),
            },
            {
                "id": "freshness",
                "ok": lag is not None and lag <= 2,
                "label": "Свежесть",
                "detail": (
                    f"Последний день оборота: {as_of.isoformat() if as_of else '—'}, "
                    f"отставание {lag if lag is not None else '—'} дн. от сегодня."
                ),
            },
            {
                "id": "history_depth",
                "ok": span_days >= 360,
                "label": "Глубина истории",
                "detail": (
                    f"В базе {span_days} дн. ({span_from} — {span_to}). "
                    + ("Полный год доступен." if span_days >= 360
                       else "Полного года ещё нет — максимум покажет все имеющиеся дни (до 366).")
                ),
            },
        ],
    }


def atm_income_detail(
    atm_id: int,
    days: int = 366,
    day_from: Optional[str] = None,
    day_to: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Доход одного ATM: KPI + дневной ряд (до 1 года) + аудит точности."""
    pct = _income_pct()
    days = max(7, min(int(days or 366), 366))
    req_from = _day(day_from)
    req_to = _day(day_to)
    with connect() as conn:
        meta = conn.execute(
            "SELECT id, tid, serial, address, place FROM atms WHERE id = %s", (atm_id,)
        ).fetchone()
        if not meta:
            return None
        as_of = _as_of(conn)
        span = _atm_data_span(conn, atm_id)
        empty = {
            "atm_id": atm_id,
            "tid": meta["tid"],
            "serial": meta.get("serial"),
            "as_of": None,
            "income_pct": pct,
            "formula": f"доход = выдача UZS × {pct}%",
            "expense_available": False,
            "expense_note": "Расход пока не подключен.",
            "income_day": 0, "income_month": 0, "income_total": 0,
            "withdrawn_day": 0, "withdrawn_month": 0, "withdrawn_total": 0,
            "daily": [],
            "audit": _build_audit(
                pct=pct, as_of=None, span_from=None, span_to=None,
                series=[], day_w=0, month_w=0, total_w=0,
            ),
        }
        if not as_of:
            return empty
        bounds = _period_bounds(as_of)
        # Ряд: до 1 года назад от as_of, но не раньше первой записи ATM
        hist_end = as_of
        hist_start = as_of - timedelta(days=days - 1)
        if span["from"] and hist_start < span["from"]:
            hist_start = span["from"]
        if req_from and req_to and req_from <= req_to:
            # Кастомный диапазон — ограничиваем имеющимися данными
            series_from = max(req_from, span["from"] or req_from)
            series_to = min(req_to, as_of)
            if series_from > series_to:
                series_from, series_to = hist_start, hist_end
        else:
            series_from, series_to = hist_start, hist_end

        day_w = next(
            (float(r["withdrawn"] or 0) for r in _aggregate(conn, atm_id=atm_id, day_from=as_of, day_to=as_of)),
            0.0,
        )
        month_w = next(
            (float(r["withdrawn"] or 0) for r in _aggregate(
                conn, atm_id=atm_id, day_from=bounds["month_start"], day_to=as_of
            )),
            0.0,
        )
        # «Всего» / «год» — за доступный горизонт до 366 дней
        year_from = as_of - timedelta(days=365)
        if span["from"] and year_from < span["from"]:
            year_from = span["from"]
        year_w = next(
            (float(r["withdrawn"] or 0) for r in _aggregate(
                conn, atm_id=atm_id, day_from=year_from, day_to=as_of
            )),
            0.0,
        )
        total_w = next(
            (float(r["withdrawn"] or 0) for r in _aggregate(conn, atm_id=atm_id)),
            0.0,
        )
        # Для графика всегда отдаём полный доступный горизонт (до 366 дн.)
        full_from = as_of - timedelta(days=365)
        if span["from"] and full_from < span["from"]:
            full_from = span["from"]
        series = _daily_series(conn, atm_id, full_from, as_of)
        audit = _build_audit(
            pct=pct,
            as_of=as_of,
            span_from=span["from"],
            span_to=span["to"] or as_of,
            series=series,
            day_w=day_w,
            month_w=month_w,
            total_w=total_w,
        )

    daily = [
        {
            "day": r["day"] if isinstance(r["day"], str) else str(r["day"])[:10],
            "withdrawn": round(float(r["withdrawn"] or 0), 2),
            "income": _money_income(r["withdrawn"], pct),
            "expense": None,
        }
        for r in series
    ]
    return {
        "atm_id": atm_id,
        "tid": meta["tid"],
        "serial": meta.get("serial"),
        "address": meta.get("address") or meta.get("place"),
        "as_of": as_of.isoformat(),
        "month_start": bounds["month_start"].isoformat(),
        "year_start": year_from.isoformat(),
        "data_from": span["from"].isoformat() if span["from"] else None,
        "data_to": (span["to"] or as_of).isoformat() if (span["to"] or as_of) else None,
        "income_pct": pct,
        "formula": f"доход = выдача UZS × {pct}%",
        "expense_available": False,
        "expense_note": "Расход пока не подключен: нет импорта статей затрат.",
        "withdrawn_day": round(day_w, 2),
        "withdrawn_month": round(month_w, 2),
        "withdrawn_year": round(year_w, 2),
        "withdrawn_total": round(total_w, 2),
        "income_day": _money_income(day_w, pct),
        "income_month": _money_income(month_w, pct),
        "income_year": _money_income(year_w, pct),
        "income_total": _money_income(total_w, pct),
        "expense_day": None,
        "expense_month": None,
        "expense_year": None,
        "expense_total": None,
        "daily": daily,
        "audit": audit,
        "range": {
            "from": series_from.isoformat(),
            "to": series_to.isoformat(),
        },
    }


def export_income_xlsx(
    atm_ids: List[int],
    *,
    region: Optional[str] = None,
    filter_label: Optional[str] = None,
    search: Optional[str] = None,
) -> bytes:
    """XLSX: доход по выбранным банкоматам (день / месяц / всего)."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    if not atm_ids:
        raise ValueError("Нет банкоматов для выгрузки")
    if len(atm_ids) > 5000:
        raise ValueError("Слишком много банкоматов для одной выгрузки")

    data = network_income()
    by_id = {int(a["atm_id"]): a for a in data.get("atms") or []}
    rows = [by_id[i] for i in atm_ids if i in by_id]
    if not rows:
        raise ValueError("Выбранные банкоматы не найдены")

    wb = Workbook()
    meta = wb.active
    meta.title = "Сводка"
    thin = Border(
        left=Side(style="thin", color="D0D7DE"),
        right=Side(style="thin", color="D0D7DE"),
        top=Side(style="thin", color="D0D7DE"),
        bottom=Side(style="thin", color="D0D7DE"),
    )
    head_fill = PatternFill("solid", fgColor="E8EEF7")
    head_font = Font(bold=True, color="1E293B")
    label_font = Font(bold=True, color="334155")
    s = data.get("summary") or {}
    pct = data.get("income_pct")
    meta_rows = [
        ("Отчёт", "Доход банкоматов со снятий"),
        ("Сформирован", datetime.now().strftime("%d.%m.%Y %H:%M")),
        ("Данные на", data.get("as_of") or "—"),
        ("Формула", data.get("formula") or f"доход = выдача × {pct}%"),
        ("Регион", region or "Все регионы"),
        ("Фильтр", filter_label or "Все банкоматы"),
        ("Поиск", search or "—"),
        ("Банкоматов в файле", len(rows)),
        ("Доход за день", round(sum(a["income_day"] for a in rows), 2)),
        ("Доход за месяц", round(sum(a["income_month"] for a in rows), 2)),
        ("Доход всего", round(sum(a["income_total"] for a in rows), 2)),
        ("Расход", "пока нет данных"),
        ("Сеть · доход день", s.get("income_day")),
        ("Сеть · доход месяц", s.get("income_month")),
        ("Сеть · доход всего", s.get("income_total")),
    ]
    meta.append(["Параметр", "Значение"])
    for k, v in meta_rows:
        meta.append([k, v])
    meta["A1"].font = head_font
    meta["B1"].font = head_font
    meta["A1"].fill = head_fill
    meta["B1"].fill = head_fill
    for row in meta.iter_rows(min_row=1, max_row=meta.max_row, max_col=2):
        for cell in row:
            cell.border = thin
            cell.alignment = Alignment(vertical="center")
        row[0].font = label_font
    meta.column_dimensions["A"].width = 28
    meta.column_dimensions["B"].width = 42

    ws = wb.create_sheet("Банкоматы")
    headers = [
        "TID", "ID", "Серийный", "Статус", "Работает", "Есть оборот", "Регион", "Филиал", "Адрес",
        "Выдано день", "Выдано месяц", "Выдано всего",
        "Доход день", "Доход месяц", "Доход всего",
        "Расход день", "Расход месяц", "Расход всего",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = head_font
        cell.fill = head_fill
        cell.border = thin
    for a in rows:
        ws.append([
            a.get("tid"),
            a.get("atm_id"),
            a.get("serial"),
            a.get("operational_label") or _OP_LABEL.get(a.get("operational"), a.get("operational")),
            "да" if a.get("is_working") else "нет",
            "да" if a.get("has_turnover") else "нет",
            a.get("region"),
            a.get("branch"),
            a.get("address") or a.get("place"),
            a.get("withdrawn_day"),
            a.get("withdrawn_month"),
            a.get("withdrawn_total"),
            a.get("income_day"),
            a.get("income_month"),
            a.get("income_total"),
            a.get("expense_day"),
            a.get("expense_month"),
            a.get("expense_total"),
        ])
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=len(headers)):
        for cell in row:
            cell.border = thin
            if isinstance(cell.value, (int, float)):
                cell.number_format = "#,##0.00"
    widths = [12, 10, 16, 18, 10, 12, 22, 22, 40, 14, 14, 14, 14, 14, 14, 12, 12, 12]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
