"""Данные сайта для ИИ-помощника: какие разделы, какие поля и по каким правам.

  * Наружу могут уйти только поля, перечисленные здесь. Новая колонка в базе или в
    ответе API сама в ИИ не попадёт — её нужно явно дописать в `Table.fields`.
  * У раздела есть `path` — путь API, по которому те же данные видны на сайте.
    Права проверяются по нему (`auth.user_can_access`), отдельных прав у ИИ нет.
  * Фильтры, группировки и итоги считает сервер: в модель уходит результат, а не вся таблица.
  * Поля с ФИО (`Table.people`) заменяются псевдонимами до отправки (см. ai_privacy).
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_ROWS = 60          # строк за один запрос модели
MAX_GROUPS = 100
MAX_EXPORT_ROWS = 20_000
MAX_TEXT = 160


class DataError(ValueError):
    """Ошибка запроса, текст которой можно показать модели и пользователю."""


@dataclass
class Table:
    rows: Callable[[Dict[str, Any]], List[Dict[str, Any]]]
    fields: Dict[str, str]
    people: Tuple[str, ...] = ()


@dataclass
class Dataset:
    label: str
    path: str                       # путь API: по нему проверяются права
    load: Callable[[Dict[str, Any]], Dict[str, Any]]
    tables: Dict[str, Table]
    summary: Tuple[str, ...] = ()   # ключи верхнего уровня, которые уходят целиком (итоги, даты)
    params: Dict[str, str] = field(default_factory=dict)


# ═══════════════════════════════════════════════════════════
# Загрузчики
# ═══════════════════════════════════════════════════════════

def _days(p: Dict[str, Any], default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(p.get("days") or default)))
    except (TypeError, ValueError):
        raise DataError("days должно быть целым числом") from None


def _day(p: Dict[str, Any]) -> Optional[date]:
    if not p.get("day"):
        return None
    try:
        return date.fromisoformat(str(p["day"]))
    except ValueError:
        raise DataError("day должен быть в формате ГГГГ-ММ-ДД") from None


def _load_status(p):
    from . import atm_analytics
    return atm_analytics.network_status()


def _load_forecast(p):
    from . import atm_analytics
    return atm_analytics.forecast_overview()


def _load_withdrawals(p):
    from . import atm_analytics
    return atm_analytics.withdrawals_history(_days(p, 30, 1, 180))


def _load_efficiency(p):
    from . import atm_analytics
    return atm_analytics.atm_efficiency(_days(p, 30, 7, 180), atm_analytics.NORM_DAYS)


def _load_income(p):
    from . import atm_income
    return atm_income.network_income()


def _load_encashments(p):
    from . import atm_encashments
    return atm_encashments.encashments_report(_day(p))


def _load_abc(p):
    from . import atm_abc
    return atm_abc.abc_report(_days(p, 30, 7, 120))


def _load_queue(p):
    from . import incassation_plan
    return incassation_plan.queue_with_routes(1, 5, 12, False, build_trips=False, working_only=False)


def _load_routes(p):
    from . import refill_plan
    return refill_plan.plan(horizon_days=7)


def _load_savings(p):
    from . import savings
    return savings.savings_summary(_days(p, 90, 7, 730))


def _load_branches(p):
    from .db import list_branches_full
    from .vash import vash_counts_by_local_code
    rows = list_branches_full(limit=5000)
    counts = vash_counts_by_local_code()
    for b in rows:
        b["vash_count"] = counts.get(str(b.get("local_code") or ""), 0)
    return {"total": len(rows), "branches": rows}


def _load_branch_cash(p):
    from .ledger_vash import ledger_cash_overview
    day = _day(p)
    return ledger_cash_overview(None, day.isoformat() if day else None, None)


def _load_vash_ops(p):
    from .ledger_vash import vash_operations_analytics
    day = _day(p)
    return vash_operations_analytics(None, day.isoformat() if day else None, None)


def _load_vash_points(p):
    from .vash import vash_by_branch
    return vash_by_branch()


def _load_equipment(p):
    from .cash_equipment import equipment_replacement_plan
    return equipment_replacement_plan(None)


def _load_rates(p):
    from .sqb_rates import latest_rates
    return latest_rates()


def _load_cashiers(p):
    from .cashier import cashier_analytics, list_cashier_imports
    from .cashier.analytics import build_cashier_rows
    from .db import connect
    imports = list_cashier_imports()
    period = str(p.get("period") or "").strip()
    periods = [str(i.get("period")) for i in imports if i.get("period")]
    info = next((i for i in imports if str(i.get("period")) == period), None) if period else (imports[0] if imports else None)
    if info is None:
        if period and imports:
            raise DataError(f"Нет отчёта за {period}. Есть: {', '.join(periods)}")
        return {"note": "Отчёты кассиров не загружены"}
    data = cashier_analytics(import_id=info["id"], page_size=1)
    with connect() as conn:
        rows = build_cashier_rows(conn, info["id"])
    return {"period": info.get("period_label"), "periods": periods, "summary": data["summary"],
            "cashiers": rows, "bxm": data["bxm_stats"], "operations": data["categories"]}


def _flat_status_atms(d):
    out = []
    for a in d.get("atms") or []:
        out.append({**a, "faults": ", ".join(
            str(f.get("label") or f.get("device") or "") + (f" ({f['status']})" if f.get("status") else "")
            if isinstance(f, dict) else str(f) for f in a.get("faults") or [])})
    return out


def _flat_encashments(d):
    out = []
    for i in d.get("items") or []:
        loaded, before = i.get("loaded") or {}, i.get("before") or {}
        amount = lambda src, cur: (src.get(cur) or {}).get("total") if isinstance(src.get(cur), dict) else src.get(cur)
        out.append({**i, "loaded_uzs": amount(loaded, "UZS"), "loaded_usd": amount(loaded, "USD"),
                    "before_uzs": amount(before, "UZS"), "before_usd": amount(before, "USD"),
                    "days_since_prev": (i.get("prev_cycle") or {}).get("days")})
    return out


def _flat_queue(d):
    return [{**i, "rec_id": i.get("id"), "reasons": "; ".join(map(str, i.get("reasons") or [])),
             "depot_code": (i.get("depot_branch") or {}).get("local_code"),
             "depot_name": (i.get("depot_branch") or {}).get("name")} for i in d.get("items") or []]


def _flat_trips(d):
    return [{**t, "trip_key": t.get("key"), "branch_code": (t.get("branch") or {}).get("local_code"),
             "branch_name": (t.get("branch") or {}).get("name"), "stops_count": len(t.get("stops") or []),
             "stops_tids": ", ".join(str(s.get("tid")) for s in t.get("stops") or [])} for t in d.get("trips") or []]


def _flat_route_atms(d):
    return [{**a, "branch_code": (a.get("branch") or {}).get("local_code"),
             "branch_name": (a.get("branch") or {}).get("name")} for a in d.get("atms") or []]


def _key(name: str) -> Callable[[Dict[str, Any]], List[Dict[str, Any]]]:
    return lambda d: d.get(name) or []


# ═══════════════════════════════════════════════════════════
# Разделы
# ═══════════════════════════════════════════════════════════

_ATM = {"tid": "TID банкомата", "address": "адрес", "place": "место", "region": "область", "branch": "филиал"}

DATASETS: Dict[str, Dataset] = {
    "atm_status": Dataset(
        "Состояние сети банкоматов сейчас (последний опрос BTech)", "/api/analytics/atm-status", _load_status,
        summary=("latest_poll_at", "summary", "out_of_service_reasons", "cash_by_nominal"),
        tables={
            "atms": Table(_flat_status_atms, {
                **_ATM, "atm_id": "id BTech", "serial": "серийный номер", "model": "модель",
                "operational": "working|busy|out_of_service|offline|no_data", "out_of_service_reason": "причина",
                "cash": "уровень наличных: empty|critical|warning|ok|unknown",
                "available": "доступно к выдаче, сум", "balance": "остаток, сум", "capacity": "вместимость, сум",
                "balance_pct": "заполнение, %", "faults": "неисправные устройства", "idle": "давно без снятий",
                "can_dispense": "может выдавать", "last_cash_out": "последнее снятие", "polled_at": "время опроса"}),
            "by_region": Table(_key("by_region"), {
                "region": "область", "total": "всего", "working": "работают", "busy": "заняты",
                "out_of_service": "не обслуживают", "offline": "нет связи", "no_data": "нет данных",
                "cash_empty": "пустые", "cash_low": "мало наличных", "with_faults": "с неисправностями",
                "total_cash": "наличных, сум", "availability_pct": "доступность, %"}),
            "faults": Table(_key("faults_by_device"), {"label": "устройство", "count": "банкоматов"}),
        }),
    "forecast": Dataset(
        "Прогноз снятий и когда банкоматы опустеют", "/api/analytics/forecast", _load_forecast,
        summary=("summary",),
        tables={
            "atms": Table(_key("atms"), {
                **_ATM, "balance": "остаток, сум", "withdrawal_24h": "прогноз снятий за 24 ч, сум",
                "withdrawal_horizon": "прогноз снятий за 7 дней, сум", "hours_to_low_cash": "часов до низкого остатка",
                "hours_to_cashout": "часов до опустошения", "low_cash_at": "когда станет мало",
                "cashout_at": "когда опустеет", "refill_uzs": "рекомендуемая загрузка, сум",
                "method": "метод прогноза", "history_days": "дней истории"}),
            "daily": Table(_key("daily"), {"date": "день", "withdrawal": "прогноз снятий, сум", "atms": "банкоматов"}),
        }),
    "withdrawals": Dataset(
        "Фактические снятия за период", "/api/analytics/withdrawals", _load_withdrawals,
        summary=("days", "total", "refills"), params={"days": "период в днях, 1–180, по умолчанию 30"},
        tables={
            "atms": Table(_key("atms"), {**_ATM, "withdrawal": "снято, сум", "refills": "пополнений",
                                          "avg_per_day": "в среднем за день, сум", "avg_per_hour": "в среднем за час, сум"}),
            "daily": Table(_key("daily"), {"date": "день", "withdrawal": "снято, сум", "refills": "пополнений", "atms": "банкоматов"}),
        }),
    "income": Dataset(
        "Доход банка со снятий", "/api/analytics/atm-income", _load_income,
        summary=("as_of", "month_start", "income_pct", "formula", "summary"),
        tables={
            "atms": Table(_key("atms"), {
                **_ATM, "operational_label": "состояние", "has_turnover": "есть оборот",
                "withdrawn_day": "снято за день, сум", "withdrawn_month": "снято за месяц, сум", "withdrawn_total": "снято всего, сум",
                "income_day": "доход за день, сум", "income_month": "доход за месяц, сум", "income_total": "доход всего, сум"}),
            "by_region": Table(_key("by_region"), {
                "region": "область", "atms": "банкоматов", "working": "работают", "no_turnover": "без оборота",
                "income_day": "доход за день, сум", "income_month": "доход за месяц, сум", "income_total": "доход всего, сум",
                "withdrawn_month": "снято за месяц, сум", "withdrawn_total": "снято всего, сум"}),
        }),
    "encashments": Dataset(
        "Проведённые инкассации за день и предыдущий день", "/api/analytics/encashments", _load_encashments,
        summary=("days", "last_sync_at"), params={"day": "день ГГГГ-ММ-ДД, по умолчанию последний с данными"},
        tables={"items": Table(_flat_encashments, {
            **_ATM, "day": "день", "at": "время", "type_label": "тип", "loaded_uzs": "загружено, сум", "loaded_usd": "загружено, USD",
            "before_uzs": "было до инкассации, сум", "before_usd": "было до инкассации, USD", "days_since_prev": "дней с прошлой загрузки"})}),
    "abc": Dataset(
        "Категории банкоматов A/B/C по спросу", "/api/analytics/abc", _load_abc,
        summary=("from", "to", "categories", "summary"), params={"days": "период в днях, 7–120, по умолчанию 30"},
        tables={"atms": Table(_key("atms"), {
            **_ATM, "category": "A|B|C", "monthly": "снятий в месяц, сум", "per_day": "в день, сум",
            "max_day": "максимум за день, сум", "zero_days": "дней без снятий", "total": "за период, сум"})}),
    "efficiency": Dataset(
        "Лишние деньги в банкоматах и нехватка запаса", "/api/analytics/atm-efficiency", _load_efficiency,
        summary=("norm_days", "cap_uzs", "data_until", "summary"), params={"days": "период в днях, 7–180, по умолчанию 30"},
        tables={"atms": Table(_key("atms"), {
            **_ATM, "balance": "остаток, сум", "withdrawn": "снято за период, сум", "avg_per_day": "снятий в день, сум",
            "cover_days": "на сколько дней хватит", "target": "норма остатка, сум", "excess": "лишние деньги, сум",
            "over_cap": "сверх лимита, сум", "status": "excess|low|ok|no_data", "segment": "сегмент",
            "low_demand": "низкий спрос", "high_demand": "высокий спрос"})}),
    "refill_queue": Dataset(
        "План инкассаций: какие банкоматы загрузить, срочность 1–10", "/api/incassation/queue", _load_queue,
        summary=("generated_at", "count", "working_count"),
        tables={"items": Table(_flat_queue, {
            **_ATM, "rec_id": "id рекомендации (для действия accept_plan)", "score": "срочность 1–10", "reasons": "причины",
            "needs_technician": "нужен техник", "status": "open|accepted", "operational": "состояние",
            "available_uzs": "доступно, сум", "capacity_uzs": "вместимость, сум", "demand_per_day": "спрос в день, сум",
            "hours_to_empty": "часов до опустошения", "due_at": "крайний срок", "load_uzs": "загрузить, сум",
            "amount_to_bring": "довезти, сум", "depot_code": "код филиала выезда", "depot_name": "филиал выезда",
            "drive_km": "км по дорогам", "drive_min": "минут в пути"})}),
    "routes": Dataset(
        "Рейсы инкассации по дорогам", "/api/incassation/route-plan", _load_routes,
        summary=("generated_at", "summary"),
        tables={
            "trips": Table(_flat_trips, {
                "trip_key": "ключ рейса (для export_route)", "label": "рейс", "branch_code": "код филиала", "branch_name": "филиал выезда",
                "region": "область", "stops_count": "остановок", "stops_tids": "TID по порядку объезда", "distance_km": "км",
                "duration_min": "длительность, мин", "drive_min": "в пути, мин", "start_at": "выезд", "end_at": "возврат",
                "amount_to_bring": "довезти, сум"}),
            "stops": Table(_flat_route_atms, {
                "tid": "TID", "address": "адрес", "region": "область", "trip_label": "рейс", "trip_key": "ключ рейса",
                "branch_code": "код филиала", "branch_name": "филиал выезда", "visit_date": "день визита", "eta": "прибытие",
                "score": "срочность 1–10", "load_uzs": "загрузить, сум", "amount_to_bring": "довезти, сум",
                "leg_km": "км от прошлой точки", "leg_min": "минут от прошлой точки", "empty_at": "когда опустеет"}),
        }),
    "savings": Dataset(
        "Экономия: факт банка против плана системы", "/api/savings/summary", _load_savings,
        summary=("period_days", "money_available", "params", "potential", "realized", "scenario_optimal", "now"),
        params={"days": "период в днях, 7–730, по умолчанию 90"},
        tables={
            "atms": Table(_key("atms"), {
                "tid": "TID", "address": "адрес", "saving": "экономия, сум", "freed_cash": "можно освободить, сум",
                "bank_avg_cash": "держит банк, сум", "system_avg_cash": "хватило бы, сум", "bank_trips": "выездов у банка",
                "sys_trips": "выездов по плану", "bank_empty_days": "дней без денег у банка", "system_empty_days": "дней без денег по плану",
                "demand_per_day": "спрос в день, сум", "bank_cost": "затраты банка, сум", "system_cost": "затраты по плану, сум"}),
            "by_month": Table(_key("by_month"), {
                "month": "месяц", "saving": "экономия, сум", "bank_cost": "затраты банка, сум", "system_cost": "затраты по плану, сум",
                "bank_trips": "выездов у банка", "system_trips": "выездов по плану"}),
        }),
    "branches": Dataset(
        "Реестр филиалов", "/api/branches", _load_branches, summary=("total",),
        tables={"branches": Table(_key("branches"), {
            "local_code": "код филиала", "number": "номер", "region": "область", "address": "название и адрес",
            "incassation": "1 — есть инкассация", "vash_count": "точек ВАШ"})}),
    "branch_cash": Dataset(
        "Касса филиалов: остатки и лимиты", "/api/branch-balances/analytics", _load_branch_cash,
        summary=("selected_day", "overall"), params={"day": "день ГГГГ-ММ-ДД, по умолчанию последний"},
        tables={
            "branches": Table(_key("branches"), {
                "local_code": "код филиала", "branch_name": "филиал", "region": "область", "balance_uzs": "остаток, сум",
                "usd_amount": "остаток, USD", "limit_uzs": "лимит, сум", "limit_usd": "минимум, USD",
                "usd_below_minimum": "долларов меньше минимума"}),
            "by_region": Table(_key("by_region"), {
                "region": "область", "branches": "филиалов", "balance_uzs": "остаток, сум", "usd_amount": "остаток, USD", "limit_uzs": "лимит, сум"}),
        }),
    "vash_operations": Dataset(
        "Операции пунктов ВАШ (обмен валют)", "/api/vash/operations/analytics", _load_vash_ops,
        summary=("operations", "from", "to", "high", "mid", "low", "none"), params={"day": "день ГГГГ-ММ-ДД, по умолчанию все"},
        tables={"points": Table(_key("points"), {
            "vash_number": "номер ВАШ", "obmen_punkt": "пункт", "branch": "филиал", "address": "адрес", "ops": "операций",
            "band": "активность: high|mid|low|none", "first_date": "первая операция", "last_date": "последняя операция"})}),
    "vash_points": Dataset(
        "Точки ВАШ по филиалам", "/api/vash/branches", _load_vash_points, summary=("total", "matched", "with_coords", "branches_count"),
        tables={"branches": Table(_key("branches"), {
            "local_code": "код филиала", "branch_name": "филиал", "region": "область", "count": "точек ВАШ", "with_coords": "с координатами"})}),
    "equipment": Dataset(
        "Кассовая техника и план её замены", "/api/cash-equipment/replacement", _load_equipment, summary=("today", "summary", "total"),
        tables={
            "items": Table(_key("items"), {
                "branch_local_code": "код филиала", "unit_name": "подразделение", "region": "область", "kind": "вид", "asset_name": "модель",
                "inventory_number": "инвентарный №", "commissioned_date": "введена", "writeoff_date": "дата списания",
                "replace_status": "written_off|soon|ok|unknown", "restoration_value": "стоимость, сум", "residual_value": "остаточная, сум"}),
            "branches": Table(_key("branches"), {
                "local_code": "код филиала", "unit_name": "подразделение", "region": "область", "total": "единиц",
                "written_off": "списаны", "soon": "скоро списание"}),
        }),
    "cashiers": Dataset(
        "Кассиры и БХМ: операции, нагрузка, штат", "/api/cashiers/analytics", _load_cashiers,
        summary=("note", "period", "periods", "summary"), params={"period": "месяц отчёта, по умолчанию последний"},
        tables={
            "cashiers": Table(_key("cashiers"), {
                "full_name": "кассир (псевдоним)", "position": "должность", "branch_name": "БХМ", "cashier_type": "back|front",
                "hr_status_label": "статус", "days_worked": "отработано дней", "std_days": "норма дней",
                "operations_count": "операций", "operations_minutes": "минут", "bek_count": "операций БЭК",
                "front_count": "операций ФРОНТ", "load_percent": "нагрузка, %"}, people=("full_name",)),
            "bxm": Table(_key("bxm"), {
                "branch_name": "БХМ", "operations": "операций", "bek_operations": "БЭК", "front_operations": "ФРОНТ",
                "cashiers": "кассиров", "working_cashiers": "работающих", "staff_count": "штат", "avg_load_percent": "нагрузка, %",
                "avg_per_cashier": "операций на кассира", "pct": "доля, %"}),
            "operations": Table(_key("operations"), {"name": "вид операции", "count": "количество", "minutes": "минут", "pct": "доля, %"}),
        }),
    "rates": Dataset(
        "Курсы валют SQB", "/api/sqb-rates", _load_rates, summary=("current_date", "prev_date"),
        tables={"rows": Table(_key("rows"), {
            "code": "валюта", "name_ru": "название", "buy": "покупка", "sell": "продажа", "diff_buy": "изменение покупки", "diff_sell": "изменение продажи"})}),
}


def allowed_datasets(user: Dict[str, Any]) -> Dict[str, Dataset]:
    from . import auth
    return {k: d for k, d in DATASETS.items() if auth.user_can_access(user, d.path)}


def catalog(user: Dict[str, Any]) -> str:
    """Описание доступных пользователю разделов — для системного промпта."""
    lines = []
    for key, d in allowed_datasets(user).items():
        lines.append(f"### {key} — {d.label}")
        if d.params:
            lines.append("параметры: " + "; ".join(f"{k} — {v}" for k, v in d.params.items()))
        for name, t in d.tables.items():
            lines.append(f"- таблица `{name}`: " + ", ".join(f"{f} ({desc})" for f, desc in t.fields.items()))
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════
# Запрос
# ═══════════════════════════════════════════════════════════

_OPS = ("eq", "ne", "contains", "gt", "gte", "lt", "lte", "in", "empty", "not_empty")
_FNS = ("sum", "avg", "min", "max", "count")


def _norm(v: Any) -> str:
    return " ".join(str(v).lower().replace("ё", "е").split())


def _number(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def _match(value: Any, op: str, target: Any) -> bool:
    if op == "empty":
        return value in (None, "", [])
    if op == "not_empty":
        return value not in (None, "", [])
    if op == "in":
        return any(_match(value, "eq", t) for t in (target if isinstance(target, list) else [target]))
    if op == "ne":
        return not _match(value, "eq", target)
    if value is None:
        return False
    if op == "contains":
        return _norm(target) in _norm(value)
    if op == "eq":
        if isinstance(value, bool):
            return value == (target if isinstance(target, bool) else _norm(target) in ("true", "1", "да"))
        a, b = _number(value), _number(target)
        return a == b if isinstance(value, (int, float)) and b is not None else _norm(value) == _norm(target)
    a, b = _number(value), _number(target)
    if a is None or b is None:            # даты и время — ISO-строки
        a, b = str(value), str(target)
    return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]


def _sort_key(v: Any):
    n = _number(v)
    return (0, n, "") if n is not None else (1, 0.0, _norm(v))


def _sorted(rows: List[Dict[str, Any]], by: str, desc: bool) -> List[Dict[str, Any]]:
    known = [r for r in rows if r.get(by) is not None]
    return sorted(known, key=lambda r: _sort_key(r[by]), reverse=desc) + [r for r in rows if r.get(by) is None]


def _clean(v: Any, depth: int = 0) -> Any:
    if isinstance(v, bool) or v is None or isinstance(v, int):
        return v
    if isinstance(v, float):
        return round(v) if abs(v) >= 1000 else round(v, 2)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, dict) and depth < 4:
        return {str(k): _clean(x, depth + 1) for k, x in v.items()}
    if isinstance(v, (list, tuple)) and depth < 4:
        return [_clean(x, depth + 1) for x in v[:30]]
    return str(v)[:MAX_TEXT]


def _resolve(user: Dict[str, Any], spec: Dict[str, Any]) -> Tuple[str, Dataset, str, Table]:
    from . import auth
    key = str(spec.get("dataset") or "")
    ds = DATASETS.get(key)
    if ds is None:
        raise DataError(f"Нет раздела «{key[:60]}»")
    if not auth.user_can_access(user, ds.path):
        raise DataError(f"У пользователя нет доступа к разделу «{ds.label}»")
    name = str(spec.get("table") or next(iter(ds.tables)))
    if name not in ds.tables:
        raise DataError(f"В разделе {key} нет таблицы «{name[:60]}». Есть: {', '.join(ds.tables)}")
    return key, ds, name, ds.tables[name]


def _need_field(table: Table, name: Any) -> str:
    if name not in table.fields:
        raise DataError(f"Нет поля «{str(name)[:60]}». Есть: {', '.join(table.fields)}")
    return str(name)


def run_query(user: Dict[str, Any], spec: Dict[str, Any], limit_cap: int = MAX_ROWS) -> Dict[str, Any]:
    """Выполнить запрос с настоящими значениями. Обезличивание — на стороне ai_privacy."""
    key, ds, name, table = _resolve(user, spec)
    params = {k: v for k, v in (spec.get("params") or {}).items() if k in ds.params}
    data = ds.load(params)
    rows = [{f: r.get(f) for f in table.fields} for r in table.rows(data)]
    total = len(rows)

    filters = spec.get("filters") or []
    if not isinstance(filters, list):
        raise DataError("filters должен быть списком")
    hint: Dict[str, List[Any]] = {}
    for f in filters[:12]:
        if not isinstance(f, dict):
            raise DataError("Фильтр — объект {field, op, value}")
        fld, op = _need_field(table, f.get("field")), str(f.get("op") or "eq")
        if op not in _OPS:
            raise DataError(f"Нет операции «{op[:30]}». Есть: {', '.join(_OPS)}")
        if op == "eq" and fld in table.people:
            op = "contains"                                    # в вопросе часто только фамилия
        left = [r for r in rows if _match(r[fld], op, f.get("value"))]
        if rows and not left and fld not in table.people:      # подсказать, какие значения бывают
            values = sorted({str(r[fld]) for r in rows if r[fld] is not None})
            if len(values) <= 40:
                hint[fld] = values
        rows = left

    result: Dict[str, Any] = {
        "dataset": key, "table": name,
        "summary": {k: _clean(data[k]) for k in ds.summary if data.get(k) is not None},
        "rows_in_table": total, "matched": len(rows),
    }
    if hint:
        result["values_available"] = hint
    desc = spec.get("desc")
    if desc is None:
        # «Меньше 24 часов» → первыми самые маленькие; в остальных случаях первыми самые большие.
        desc = not any(isinstance(f, dict) and f.get("field") == spec.get("sort_by") and f.get("op") in ("lt", "lte")
                       for f in spec.get("filters") or [])
    desc = bool(desc)
    people: Tuple[str, ...] = table.people

    if spec.get("group_by") or spec.get("metrics"):
        group = _need_field(table, spec["group_by"]) if spec.get("group_by") else None
        metrics = spec.get("metrics") or [{"fn": "count"}]
        if not isinstance(metrics, list):
            raise DataError("metrics должен быть списком")
        buckets: Dict[Any, List[Dict[str, Any]]] = {}
        for r in rows:
            buckets.setdefault(r[group] if group else None, []).append(r)
        out = []
        for g, items in buckets.items():
            row: Dict[str, Any] = {group: g} if group else {}
            for m in metrics[:8]:
                fn = str((m or {}).get("fn") or "count")
                if fn not in _FNS:
                    raise DataError(f"Нет функции «{fn[:30]}». Есть: {', '.join(_FNS)}")
                if fn == "count":
                    row["count"] = len(items)
                    continue
                fld = _need_field(table, m.get("field"))
                nums = [n for n in (_number(i[fld]) for i in items) if n is not None]
                row[f"{fn}_{fld}"] = None if not nums else {
                    "sum": sum, "min": min, "max": max, "avg": lambda x: sum(x) / len(x)}[fn](nums)
            out.append(row)
        cols = list(out[0]) if out else []
        sort_by = spec.get("sort_by") if spec.get("sort_by") in cols else (cols[-1] if cols else None)
        rows = _sorted(out, sort_by, desc) if sort_by else out
        limit = min(limit_cap if limit_cap > MAX_ROWS else MAX_GROUPS, int(_number(spec.get("limit")) or MAX_GROUPS))
        people = tuple(p for p in people if p == group)
    else:
        if spec.get("sort_by"):
            rows = _sorted(rows, _need_field(table, spec["sort_by"]), desc)
        cols = [_need_field(table, f) for f in spec.get("fields") or []] or list(table.fields)
        rows = [{c: r[c] for c in cols} for r in rows]
        limit = min(limit_cap, int(_number(spec.get("limit")) or (20 if limit_cap <= MAX_ROWS else limit_cap)))
    limit = max(1, limit)
    if len(rows) > limit:
        result["truncated_to"] = limit
    result["columns"] = {c: table.fields.get(c, c) for c in (rows[0] if rows else [])}
    result["rows"] = [{k: _clean(v) for k, v in r.items()} for r in rows[:limit]]
    result["_people"] = people
    return result


# ═══════════════════════════════════════════════════════════
# Карточка банкомата
# ═══════════════════════════════════════════════════════════

CARD_PATH = "/api/atm-monitor/card"


def _pick(src: Any, keys: str) -> Dict[str, Any]:
    return {k: _clean(src[k]) for k in keys.split() if isinstance(src, dict) and src.get(k) is not None}


def atm_card(user: Dict[str, Any], tid: Any = None, atm_id: Any = None) -> Dict[str, Any]:
    from atm_monitor import api as monitor

    from . import atm_income, auth
    if not auth.user_can_access(user, CARD_PATH):
        raise DataError("У пользователя нет доступа к карточкам банкоматов")
    if atm_id is None:
        atm_id = next(iter(monitor.atm_ids_by_tid(str(tid or "").strip())), None)
    card = monitor.atm_card_data(int(atm_id)) if atm_id is not None else None
    if not card:
        raise DataError(f"Банкомат {str(tid or atm_id)[:30]} не найден")
    rec = card.get("recommendation") or {}
    out = {
        "atm": _pick(card.get("atm"), "id tid serial model_name vendor_name address place status first_seen_at last_seen_at"),
        "now": _pick(card.get("snapshot"), "polled_at agent_status service_status app_status dispenser_status acceptor_status epp_status "
                     "card_reader_status printer_status last_transaction_cash_out cdm_total_uzs cdm_available_uzs cdm_total_usd"),
        "cassettes": [_pick(c, "cassette_index cassette_type status count currency nominal") for c in card.get("cassettes") or []],
        "recommendation": {**_pick(rec, "score needs_technician status available_uzs demand_per_day hours_to_empty due_at load_uzs notes reasons"),
                           **({"rec_id": rec["id"]} if rec.get("id") else {})},
        "last_encashments": [_pick(e, "started_at loaded_uzs left_uzs dispensed_uzs") for e in (card.get("encashments") or [])[:6]],
        "daily": [_pick(d, "day withdrawn min_available cashout_hours offline_hours")
                  for d in sorted(card.get("daily") or [], key=lambda d: str(d.get("day")))[-21:]],
        "last_events": [_pick(e, "at kind old_value new_value") for e in (card.get("events") or [])[:15]],
    }
    if auth.user_can_access(user, "/api/analytics/atm-income"):
        out["income"] = _pick(atm_income.atm_income_detail(int(card["atm"]["id"]), days=366) or {},
                              "as_of withdrawn_day withdrawn_month withdrawn_total income_day income_month income_total")
    return out


# ═══════════════════════════════════════════════════════════
# Excel
# ═══════════════════════════════════════════════════════════

def export_xlsx(user: Dict[str, Any], spec: Dict[str, Any]) -> Tuple[bytes, str]:
    """Excel по запросу ИИ: собирается на сервере с настоящими именами, в модель не уходит."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    if spec.get("sql"):
        from . import ai_sql
        res = ai_sql.run(user, spec["sql"], cap=MAX_EXPORT_ROWS)
        res.update(dataset="sql", columns={c: c for c in res["columns"]})
    else:
        res = run_query(user, {**spec, "limit": MAX_EXPORT_ROWS}, limit_cap=MAX_EXPORT_ROWS)
    if not res["rows"]:
        raise DataError("По этому запросу нет строк")
    wb = Workbook()
    ws = wb.active
    ws.title = res["dataset"][:31]
    cols = list(res["columns"])
    ws.append([res["columns"][c] for c in cols])
    for c in ws[1]:
        c.font = Font(bold=True)
    for r, row in enumerate(res["rows"], start=2):
        for i, c in enumerate(cols, start=1):
            v = row[c]
            cell = ws.cell(row=r, column=i, value=v if isinstance(v, (int, float, bool)) or v is None else str(v))
            if isinstance(v, str):
                cell.data_type = "s"          # текст «=…» из данных не должен стать формулой
    for i, c in enumerate(cols, start=1):
        width = max([len(str(res["columns"][c]))] + [len(str(row[c] or "")) for row in res["rows"][:200]])
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = min(60, width + 2)
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), f"ai_{res['dataset']}_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
