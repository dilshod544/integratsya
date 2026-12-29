"""SQL-запросы ИИ к базе: только чтение и только разрешённые колонки.

Главная защита — сама PostgreSQL: запрос выполняется от роли ai_reader, у которой есть
только SELECT на открытые колонки. Пароли, токены, ФИО и сырые ответы ей не выданы.
Поверх этого: транзакция READ ONLY, лимит времени и строк, список разрешённых функций
(иначе set_config мог бы сменить роль). Доступно только администратору: SQL не знает о
правах на отдельные разделы сайта.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import psycopg
from psycopg import sql as pgsql
from psycopg.rows import tuple_row

from .ai_data import DataError

log = logging.getLogger(__name__)

ROLE = "bank_ai_reader"
SCHEMAS = ("public", "atm_monitor")
MAX_ROWS = 100
MAX_SQL_CHARS = 6000
MAX_CELL = 300
TIMEOUT_MS = 10_000

# Таблицы, которых для ИИ не существует
CLOSED_TABLES = {"users", "roles", "btech_session", "ai_requests", "app_settings", "btech_encashment_sync", "dwh_sync_log"}
# Колонки: секреты, люди, счета, сырые ответы внешних систем
CLOSED_COLUMN = re.compile(
    r"password|passwd|secret|token|hash|salt|full_name|username|_by$|tab_number|employee_number|discipline|raw_|_raw|"
    r"metrics_json|acc_id|ci_acc|co_acc|phone|email|error|filename")

HINTS = {
    "atm_monitor.atms": "реестр банкоматов BTech; tid — номер для людей, id = atm_id в других таблицах",
    "atm_monitor.atm_snapshots": "опросы состояния и остатка: много строк, фильтруй по polled_at",
    "atm_monitor.atm_daily": "итоги по дням: снято, средний остаток, часы без денег",
    "atm_monitor.btech_encashments": "проведённые инкассации: загружено, выгружено, осталось",
    "atm_monitor.btech_turnover_daily": "выдано купюр по дням и номиналам: сумма = nominal * dispensed_count",
    "atm_monitor.btech_balance_daily": "остаток кассет по дням: сумма = nominal * count",
    "atm_monitor.cassette_snapshots": "кассеты по опросам, фильтруй по polled_at",
    "atm_monitor.recommendations": "план инкассаций; текущие строки — superseded_at IS NULL",
    "atm_monitor.atm_forecast_summary": "прогноз по банкомату; бери последний успешный forecast_runs",
    "public.atms": "справочник банкоматов сайта; terminal_id = tid",
    "public.branch_balance_history": "касса филиалов по дням",
    "public.branch_balances": "касса филиалов сейчас",
    "public.branch_ledger": "остатки по счетам филиалов по операционным дням",
    "public.cashier_reports": "кассиры по отчётам; отчёт — import_id → cashier_imports. home_branch — штатный филиал, worked_branch — где работал. ФИО здесь нет",
    "public.vash_operations": "операции обмена валют",
}

_FUNCTIONS = set("""
count sum avg min max stddev stddev_pop stddev_samp variance var_pop var_samp corr percentile_cont percentile_disc mode
bool_and bool_or every string_agg array_agg row_number rank dense_rank percent_rank cume_dist ntile lag lead first_value
last_value nth_value coalesce nullif greatest least round ceil ceiling floor trunc abs sign mod div power sqrt exp ln log
width_bucket date_trunc date_part extract age now make_date make_interval to_char to_date to_timestamp to_number date
justify_days justify_hours generate_series lower upper trim btrim ltrim rtrim length char_length left right substring
substr position strpos replace split_part concat concat_ws starts_with regexp_replace initcap cast unnest array_length
cardinality jsonb_array_length jsonb_array_elements jsonb_array_elements_text jsonb_extract_path_text jsonb_typeof
""".split())
# После этих слов скобка — не вызов функции
_WORDS = set("""
in values over filter and or not exists any all some as on using select from join where having when then else case by
union except intersect lateral group with materialized sets rollup cube distinct between like ilike is array limit offset
numeric decimal varchar char timestamp timestamptz time interval row recursive both leading trailing order partition
""".split())

_TOKEN = re.compile(r"""\s+|'(?:[^']|'')*'|"(?:[^"]|"")+"|[^\W\d]\w*|\d+(?:\.\d+)?|.""", re.S)

_lock = threading.Lock()
_state: Dict[str, Any] = {"schema": None}


# ═══════════════════════════════════════════════════════════
# Роль и права
# ═══════════════════════════════════════════════════════════

def is_closed(table: str, column: str) -> bool:
    return table in CLOSED_TABLES or bool(CLOSED_COLUMN.search(column))


def setup_reader() -> bool:
    """Создаёт роль и заново выдаёт ей права. False — SQL для ИИ выключен, остальное работает."""
    from .db import connect
    with _lock:
        _state["schema"] = None
        try:
            with connect() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(7340002)")
                _grant(conn)
                schema = _check(conn)
        except psycopg.Error as e:
            log.warning("ИИ: запросы к базе выключены, не удалось настроить роль %s: %s", ROLE, str(e).splitlines()[0] if str(e) else e)
            return False
        except RuntimeError as e:
            log.error("ИИ: запросы к базе выключены: %s", e)
            return False
        _state["schema"] = schema
        return True


def _columns(conn) -> List[Dict[str, Any]]:
    return conn.execute(
        """SELECT n.nspname AS s, c.relname AS t, a.attname AS c, format_type(a.atttypid, a.atttypmod) AS type
           FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND a.attnum > 0 AND NOT a.attisdropped
           ORDER BY 1, 2, a.attnum""", (list(SCHEMAS),)).fetchall()


def _grant(conn) -> None:
    role = pgsql.Identifier(ROLE)
    if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone():
        # Роль общая на весь сервер PostgreSQL: её мог только что создать другой процесс.
        conn.execute(pgsql.SQL("""DO $$ BEGIN CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                                  EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$""").format(role))
    if not conn.execute("SELECT pg_has_role(current_user, %s, 'MEMBER') AS ok", (ROLE,)).fetchone()["ok"]:
        conn.execute(pgsql.SQL("GRANT {} TO CURRENT_USER").format(role))
    tables: Dict[Tuple[str, str], List[str]] = {}
    for r in _columns(conn):
        cols = tables.setdefault((r["s"], r["t"]), [])
        if not is_closed(r["t"], r["c"]):
            cols.append(r["c"])
    for s in {s for s, _ in tables}:
        conn.execute(pgsql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(pgsql.Identifier(s), role))
    for (s, t), cols in tables.items():
        # REVOKE на таблицу снимает и права на её колонки
        conn.execute(pgsql.SQL("REVOKE ALL ON {} FROM {}").format(pgsql.Identifier(s, t), role))
        if cols:
            conn.execute(pgsql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                pgsql.SQL(", ").join(map(pgsql.Identifier, cols)), pgsql.Identifier(s, t), role))


def _check(conn) -> Dict[str, List[Tuple[str, str]]]:
    """Проверяем не то, что выдали, а то, что роль может на самом деле (например, через PUBLIC)."""
    r = conn.execute("SELECT rolsuper OR rolbypassrls OR rolcreaterole AS bad FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone()
    if r["bad"]:
        raise RuntimeError(f"у роли {ROLE} лишние полномочия")
    out: Dict[str, List[Tuple[str, str]]] = {}
    for r in conn.execute(
            """SELECT x.s, x.t, x.c, x.type,
                      has_column_privilege(%(role)s, x.oid, x.c, 'SELECT') AS can_read,
                      has_any_column_privilege(%(role)s, x.oid, 'INSERT, UPDATE')
                        OR has_table_privilege(%(role)s, x.oid, 'DELETE, TRUNCATE') AS can_write
               FROM (SELECT n.nspname AS s, c.relname AS t, c.oid, a.attname AS c, format_type(a.atttypid, a.atttypmod) AS type, a.attnum
                     FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_t%%'
                       AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND a.attnum > 0 AND NOT a.attisdropped) x
               ORDER BY x.s, x.t, x.attnum""", {"role": ROLE}).fetchall():
        if r["can_write"] or (r["can_read"] and (r["s"] not in SCHEMAS or is_closed(r["t"], r["c"]))):
            raise RuntimeError(f"роли {ROLE} доступно лишнее: {r['s']}.{r['t']}.{r['c']}")
        if r["can_read"]:
            out.setdefault(f"{r['s']}.{r['t']}", []).append((r["c"], r["type"]))
    return out


def available(user: Dict[str, Any]) -> bool:
    return bool(user.get("is_admin")) and bool(_state["schema"])


def schema_text() -> str:
    short = {"timestamp with time zone": "timestamptz", "double precision": "float", "bigint": "int", "integer": "int", "smallint": "int"}
    return "\n".join(
        f"- {name}" + (f" — {HINTS[name]}" if name in HINTS else "") + ": " + ", ".join(f"{c} {short.get(t, t)}" for c, t in cols)
        for name, cols in (_state["schema"] or {}).items())


# ═══════════════════════════════════════════════════════════
# Запрос
# ═══════════════════════════════════════════════════════════

def validate(query: Any) -> str:
    q = str(query or "").strip().rstrip(";").strip()
    if not q or len(q) > MAX_SQL_CHARS:
        raise DataError(f"Нужен один запрос SELECT до {MAX_SQL_CHARS} символов")
    tokens = [m.group(0) for m in _TOKEN.finditer(q) if not m.group(0).isspace()]
    if tokens[0].lower() not in ("select", "with"):
        raise DataError("Можно только читать: запрос должен начинаться с SELECT или WITH")
    pairs = re.sub(r"'(?:[^']|'')*'", "''", q)
    if "--" in pairs or "/*" in pairs:
        raise DataError("Без комментариев в SQL")
    for i, t in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        low = t.lower()
        if t in (";", "$", "\\", "'", '"', "\x00"):
            raise DataError("Недопустимый символ в SQL: нужен один обычный запрос SELECT")
        if low.strip('"').startswith("pg_") or low.strip('"') == "information_schema":
            raise DataError("Служебные таблицы базы недоступны; список таблиц есть в описании")
        if low in ("e", "u", "b", "x", "n") and nxt.startswith("'"):
            raise DataError("Используй обычные строки в одинарных кавычках")
        if nxt == "(":
            if t.startswith('"') or (re.match(r"[^\W\d]", t) and low not in _FUNCTIONS and low not in _WORDS):
                raise DataError(f"Функция или конструкция «{t[:40]}(…)» недоступна")
    return q


def _cell(v: Any) -> Any:
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float):
        return round(v, 4) if v == v and abs(v) != float("inf") else None
    if v is None or isinstance(v, (int, bool)):
        return v
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, timedelta):
        return str(v)
    return str(v)[:MAX_CELL]


def run(user: Dict[str, Any], query: Any, cap: int = MAX_ROWS) -> Dict[str, Any]:
    if not available(user):
        raise DataError("Запросы к базе недоступны: они открыты только администратору")
    q = validate(query)
    from .db import connect
    try:
        with connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(f"SET LOCAL statement_timeout = {TIMEOUT_MS}")
            conn.execute("SET LOCAL lock_timeout = 2000")
            conn.execute("SET LOCAL timezone = 'Asia/Tashkent'")
            conn.execute(pgsql.SQL("SET LOCAL ROLE {}").format(pgsql.Identifier(ROLE)))
            with conn.cursor(row_factory=tuple_row) as cur:
                # Подзапрос допускает только чтение, а PREPARE — только одну команду.
                cur.execute(f"SELECT * FROM (\n{q}\n) AS ai_result LIMIT {int(cap) + 1}", prepare=True)  # noqa: S608
                names: List[str] = []
                for d in cur.description or []:
                    names.append(d.name if d.name not in names else f"{d.name}_{len(names) + 1}")
                rows = cur.fetchall()
    except psycopg.errors.QueryCanceled:
        raise DataError("Запрос слишком долгий: ограничь период или сгруппируй раньше") from None
    except psycopg.errors.InsufficientPrivilege:
        raise DataError("Эта таблица или колонка закрыта. Перечисли нужные колонки из описания явно, без SELECT *") from None
    except psycopg.Error as e:
        raise DataError("Ошибка SQL: " + (e.diag.message_primary or type(e).__name__)[:300]) from None
    res: Dict[str, Any] = {"columns": names, "rows": [{n: _cell(v) for n, v in zip(names, r)} for r in rows[:cap]]}
    if len(rows) > cap:
        res["truncated_to"] = cap
    return res


def title(value: Optional[Any]) -> str:
    text = " ".join(str(value or "").split())[:60]
    return text or "Запрос к базе"
