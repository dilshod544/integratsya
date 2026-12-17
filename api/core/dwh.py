"""Oracle DWH ulanishi — filial kassa qoldiqlari (10101 saldo).

Bank tarmog'ida loyiha serveri → DWH (masalan 172.25.43.27:1522, service DWH).
Credentiallar faqat .env da (gitga tushmaydi).
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

log = logging.getLogger(__name__)


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _cfg() -> Dict[str, Any]:
    return {
        "host": _env("DWH_HOST"),
        "port": int(_env("DWH_PORT", "1522") or "1522"),
        "service": _env("DWH_SERVICE", "DWH") or "DWH",
        "user": _env("DWH_USER"),
        "password": os.getenv("DWH_PASSWORD") or "",
        "view": _env("DWH_VIEW", "DWH_PSB.V_OPER_BLOK_10101_SALDO")
        or "DWH_PSB.V_OPER_BLOK_10101_SALDO",
        "enabled": _env("DWH_SYNC_ENABLED", "0").lower() in ("1", "true", "yes"),
        "sync_hours": float(_env("DWH_SYNC_HOURS", "6") or "6"),
        "sync_days": int(_env("DWH_SYNC_DAYS", "7") or "7"),
    }


# Orqaga moslik (import qiluvchilar uchun)
def __getattr__(name: str):
    c = _cfg()
    mapping = {
        "DWH_HOST": c["host"],
        "DWH_PORT": c["port"],
        "DWH_SERVICE": c["service"],
        "DWH_USER": c["user"],
        "DWH_PASSWORD": c["password"],
        "DWH_VIEW": c["view"],
        "DWH_SYNC_ENABLED": c["enabled"],
        "DWH_SYNC_HOURS": c["sync_hours"],
        "DWH_SYNC_DAYS": c["sync_days"],
    }
    if name in mapping:
        return mapping[name]
    raise AttributeError(name)


def configured() -> bool:
    c = _cfg()
    return bool(c["host"] and c["service"] and c["user"] and c["password"])


def status_public() -> Dict[str, Any]:
    c = _cfg()
    return {
        "enabled": c["enabled"],
        "configured": configured(),
        "host": c["host"] or None,
        "port": c["port"],
        "service": c["service"] or None,
        "user": c["user"] or None,
        "view": c["view"],
        "sync_hours": c["sync_hours"],
        "sync_days": c["sync_days"],
        "password_set": bool(c["password"]),
    }


def _connect():
    c = _cfg()
    if not (c["host"] and c["service"] and c["user"] and c["password"]):
        raise RuntimeError(
            "DWH sozlanmagan: .env da DWH_HOST, DWH_SERVICE, DWH_USER, DWH_PASSWORD kerak"
        )
    try:
        import oracledb
    except ImportError as e:
        raise RuntimeError(
            "oracledb o‘rnatilmagan. Bank serverda: pip install oracledb"
        ) from e
    return oracledb.connect(
        user=c["user"],
        password=c["password"],
        host=c["host"],
        port=c["port"],
        service_name=c["service"],
    )


def test_connection() -> Dict[str, Any]:
    """Tezkor tekshiruv: ulanish + view dan 1 qator."""
    c = _cfg()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM DUAL")
            cur.fetchone()
            cur.execute(
                f"""SELECT oper_day, coa_code, code, code_currency, acc_id, branch_id, saldo_out
                    FROM {c['view']} WHERE ROWNUM <= 1"""
            )
            row = cur.fetchone()
    return {
        "ok": True,
        "host": c["host"],
        "port": c["port"],
        "service": c["service"],
        "view": c["view"],
        "sample": bool(row),
    }


def _as_date(v: Any) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _text(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _amount(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_ledger_rows(
    *,
    days: Optional[int] = None,
    day_from: Optional[date] = None,
    day_to: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """View dan branch_ledger formatidagi qatorlar."""
    c = _cfg()
    days = c["sync_days"] if days is None else int(days)
    if day_to is None:
        day_to = date.today()
    if day_from is None:
        day_from = day_to - timedelta(days=max(0, days - 1))

    sql = f"""
        SELECT oper_day, coa_code, code, code_currency, acc_id, branch_id, saldo_out
          FROM {c['view']}
         WHERE oper_day >= :d_from
           AND oper_day <= :d_to
    """
    records: List[Dict[str, Any]] = []
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, {"d_from": day_from, "d_to": day_to})
            cols = [d[0].lower() for d in cur.description]
            for raw in cur:
                row = dict(zip(cols, raw))
                oper_day = _as_date(row.get("oper_day"))
                branch_id = _text(row.get("branch_id"))
                if not oper_day or not branch_id:
                    continue
                records.append({
                    "oper_day": oper_day,
                    "coa_code": _text(row.get("coa_code")),
                    "code": _text(row.get("code")),
                    "code_currency": _text(row.get("code_currency")),
                    "acc_id": _text(row.get("acc_id")),
                    "branch_id": branch_id,
                    "saldo_out": _amount(row.get("saldo_out")),
                })
    log.info(
        "DWH fetch: %s qator, %s…%s (%s)",
        len(records), day_from, day_to, c["view"],
    )
    return records
