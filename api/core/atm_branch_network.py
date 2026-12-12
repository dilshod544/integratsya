"""Вся сеть банкоматов: расстояние по дорогам до своего / ближайшего филиала.

Режим «Все банкоматы» на плане инкассаций — не очередь на загрузку, а справочник:
каждый ATM Узбекистана → вилоят → филиал → км и минуты по дороге.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Dict, List, Optional, Sequence

from atm_monitor.db import connect as atm_connect

from .atm_analytics import operational_map
from .db import list_atms, list_branches_full
from .economics import get_settings
from .incassation_router import canonical_region, road_matrix
from .refill_plan import _has_coords, branch_legs

_CACHE: Dict[str, Any] = {}
_CACHE_SEC = 600  # 10 мин — OSRM/дорога тяжёлые, страница открывается из кэша


def _depot_payload(branch: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "local_code": branch.get("local_code"),
        "name": branch.get("name") or branch.get("address"),
        "address": branch.get("address"),
        "region": branch.get("region"),
        "lat": branch.get("lat"),
        "lon": branch.get("lon"),
        "incassation": int(branch.get("incassation") or 0),
    }


def _norm_code(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in ("none", "null", "way4", "-"):
        return None
    return s


def _passport_filial_code(it: Dict[str, Any]) -> str:
    """Код филиала из паспорта BTech: branch_number, иначе mfo."""
    return _norm_code(it.get("branch_number")) or _norm_code(it.get("mfo")) or "—"


def _own_branch_codes(it: Dict[str, Any]) -> List[str]:
    """Приоритет: паспорт филиал → МФО → local_code реестра."""
    out = []
    for c in (
        _norm_code(it.get("branch_number")),
        _norm_code(it.get("mfo")),
        _norm_code(it.get("local_code")),
        _norm_code(it.get("branch_code")),
    ):
        if c and c not in out:
            out.append(c)
    return out


def _attach_drive(items: List[Dict[str, Any]], branches: List[Dict[str, Any]], service_min: float) -> None:
    """Свой филиал по МФО/филиалу паспорта → иначе ближайший инкассационный."""
    points = [it for it in items if _has_coords(it)]
    by_code = {str(b["local_code"]).strip(): b for b in branches if b.get("local_code") and _has_coords(b)}
    assigned: set = set()
    by_own: Dict[str, List[Dict[str, Any]]] = {}
    for it in points:
        b = None
        matched = None
        for code in _own_branch_codes(it):
            b = by_code.get(code)
            if b:
                matched = code
                break
        if b and matched:
            by_own.setdefault(matched, []).append(it)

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
            it["depot_source"] = "passport"  # МФО / филиал из паспорта BTech
            it["fill_min"] = round(m + service_min, 1) if m is not None else None
            assigned.add(int(it["atm_id"]))

    rest = [{"id": int(it["atm_id"]), "lat": it["lat"], "lon": it["lon"]}
            for it in points if int(it["atm_id"]) not in assigned]
    if not rest:
        return
    depots = [b for b in branches if _has_coords(b) and int(b.get("incassation") or 0) == 1]
    if not depots:
        depots = [b for b in branches if _has_coords(b)]
    nearest = branch_legs(rest, depots)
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


def _build_tree(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Группировка: вилоят → МФО/филиал паспорта (не depot)."""
    regions: Dict[str, Dict[str, Any]] = {}
    for it in items:
        reg = it.get("region") or "Без вилоята"
        mfo = _norm_code(it.get("mfo")) or "—"
        filial = _passport_filial_code(it)
        key = f"{mfo}|{filial}"
        dep = it.get("depot_branch") or {}
        r = regions.setdefault(reg, {"region": reg, "branches": {}, "atm_count": 0})
        b = r["branches"].setdefault(key, {
            "mfo": mfo if mfo != "—" else None,
            "filial_code": filial if filial != "—" else None,
            "local_code": filial if filial != "—" else dep.get("local_code"),
            "address": dep.get("address") or it.get("branch") or "",
            "branch_region": dep.get("region"),
            "depot_source": it.get("depot_source"),
            "lat": dep.get("lat"), "lon": dep.get("lon"),
            "atms": [], "atm_count": 0,
        })
        b["atms"].append(it)
        b["atm_count"] += 1
        r["atm_count"] += 1
    out = []
    for reg_name in sorted(regions.keys()):
        r = regions[reg_name]
        branches = sorted(
            r["branches"].values(),
            key=lambda x: (x.get("mfo") or "", x.get("filial_code") or "", x.get("address") or ""),
        )
        for b in branches:
            b["atms"].sort(key=lambda a: (a.get("drive_km") is None, a.get("drive_km") or 0, str(a.get("tid"))))
        out.append({"region": reg_name, "atm_count": r["atm_count"], "branch_count": len(branches), "branches": branches})
    return out


def network_distances(*, refresh: bool = False) -> Dict[str, Any]:
    """Работающие ATM сети + дорога до филиала (как аналитика «Работают»). Кэш ~2 мин."""
    if not refresh and _CACHE.get("data") and time.time() - _CACHE.get("ts", 0) < _CACHE_SEC:
        return _CACHE["data"]

    service_min = float(get_settings()["values"].get("stop_service_min") or 20.0)
    with atm_connect() as conn:
        rows = conn.execute(
            """
            SELECT id, tid, serial, address, place, latitude AS lat, longitude AS lon,
                   vendor_name, model_name, terminal_id, merchant_id, mfo, branch_number
              FROM atms
             ORDER BY tid
            """
        ).fetchall()
        op_map = operational_map(conn)

    registry_rows = list_atms(limit=5000)
    registry = {str(r["live_tid"]): r for r in registry_rows if r.get("live_tid")}
    by_term = {str(r["terminal_id"]): r for r in registry_rows if r.get("terminal_id")}

    items: List[Dict[str, Any]] = []
    skipped_not_working = 0
    for r in rows:
        op = op_map.get(int(r["id"]), "no_data")
        # Только «Работают»: working + busy — офлайн / нет связи / не обслуживает не берём
        if op not in ("working", "busy"):
            skipped_not_working += 1
            continue
        reg = registry.get(str(r["tid"])) or by_term.get(str(r.get("terminal_id") or "")) or {}
        lat = r["lat"] if r["lat"] is not None else reg.get("lat")
        lon = r["lon"] if r["lon"] is not None else reg.get("lon")
        region = reg.get("region") or canonical_region(r.get("address") or reg.get("address"))
        mfo = _norm_code(r.get("mfo"))
        branch_number = _norm_code(r.get("branch_number"))
        items.append({
            "atm_id": int(r["id"]),
            "tid": r["tid"],
            "serial": r.get("serial"),
            "address": r.get("address") or reg.get("address"),
            "place": r.get("place"),
            "lat": lat, "lon": lon,
            "model": " ".join(x for x in (r.get("vendor_name"), r.get("model_name")) if x) or None,
            "region": region,
            "branch": reg.get("branch"),
            "mfo": mfo,
            "branch_number": branch_number,
            "filial_code": branch_number or mfo,
            "local_code": reg.get("local_code"),
            "branch_code": reg.get("branch_code"),
            "registry_terminal_id": reg.get("terminal_id") or r.get("terminal_id"),
            "merchant_id": r.get("merchant_id"),
            "operational": op,
            "depot_branch": None,
            "drive_km": None, "drive_min": None, "fill_min": None,
            "drive_provider": None, "depot_source": None,
        })

    branches = list_branches_full(limit=5000)
    _attach_drive(items, branches, service_min)

    # Вилоят: реестр → адрес → регион/адрес филиала выезда → «Без вилоята»
    for it in items:
        if it.get("region"):
            continue
        dep = it.get("depot_branch") or {}
        region = canonical_region(
            it.get("address"), it.get("place"), it.get("branch"),
            dep.get("region"), dep.get("address"),
        )
        it["region"] = region or "Без вилоята"

    with_coords = sum(1 for i in items if _has_coords(i))
    with_drive = sum(1 for i in items if i.get("drive_km") is not None)
    tree = _build_tree(items)

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "network_distances",
        "summary": {
            "atms": len(items),
            "network_total": len(rows),
            "skipped_not_working": skipped_not_working,
            "with_coords": with_coords,
            "with_drive": with_drive,
            "without_drive": len(items) - with_drive,
            "working": len(items),
            "regions": len(tree),
            "branches": sum(r["branch_count"] for r in tree),
            "service_min": service_min,
        },
        "atms": items,
        "regions": tree,
    }
    _CACHE["data"] = data
    _CACHE["ts"] = time.time()
    return data


def export_network_xlsx(
    items: Sequence[Dict[str, Any]],
    *,
    region: Optional[str] = None,
) -> bytes:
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
        ("Отчёт", "Все банкоматы — расстояние до филиала по дорогам"),
        ("Сформирован", datetime.now().strftime("%d.%m.%Y %H:%M")),
        ("Регион", region or "Все вилояты"),
        ("Банкоматов", len(items)),
        ("С дистанцией", sum(1 for i in items if i.get("drive_km") is not None)),
        ("Без дистанции", sum(1 for i in items if i.get("drive_km") is None)),
    ]:
        meta.append([label, value])
        meta.cell(meta.max_row, 1).font = label_font
        for col in (1, 2):
            meta.cell(meta.max_row, col).border = thin

    ws = wb.create_sheet("Банкоматы", 0)
    headers = [
        "Вилоят", "TID", "Terminal ID", "Серийный номер", "Адрес ATM",
        "МФО (паспорт)", "Филиал код (паспорт)", "Филиал (реестр)",
        "Код филиала выезда", "Адрес филиала выезда", "Вилоят филиала",
        "Источник филиала", "Расстояние км (дорога)", "В пути мин",
        "До точки (дорога+сервис) мин", "Провайдер", "Статус ATM",
        "Широта", "Долгота",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = head_fill
        cell.font = head_font
        cell.border = thin
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{ws.cell(1, len(headers)).coordinate}"

    op_label = {
        "working": "Работает", "busy": "Занят клиентом", "out_of_service": "Не работает",
        "offline": "Офлайн", "no_data": "Нет данных",
    }
    src_label = {
        "passport": "МФО/филиал паспорта",
        "registry": "реестр",
        "nearest": "ближайший по дороге",
    }
    ordered = sorted(
        items,
        key=lambda a: (
            a.get("region") or "",
            a.get("mfo") or "",
            a.get("branch_number") or a.get("filial_code") or "",
            a.get("drive_km") is None,
            a.get("drive_km") or 0,
            str(a.get("tid")),
        ),
    )
    for it in ordered:
        dep = it.get("depot_branch") or {}
        ws.append([
            it.get("region") or "",
            it.get("tid"),
            it.get("registry_terminal_id") or "",
            it.get("serial") or "",
            it.get("address") or "",
            it.get("mfo") or "",
            it.get("branch_number") or it.get("filial_code") or "",
            it.get("branch") or "",
            dep.get("local_code") or "",
            dep.get("address") or "",
            dep.get("region") or "",
            src_label.get(it.get("depot_source"), it.get("depot_source") or ""),
            it.get("drive_km"),
            it.get("drive_min"),
            it.get("fill_min"),
            it.get("drive_provider") or "",
            op_label.get(it.get("operational"), it.get("operational") or ""),
            it.get("lat"),
            it.get("lon"),
        ])
        for col in range(1, len(headers) + 1):
            ws.cell(ws.max_row, col).border = thin
        for col in (13, 14, 15, 18, 19):
            cell = ws.cell(ws.max_row, col)
            if isinstance(cell.value, (int, float)):
                cell.number_format = "#,##0.00" if col in (13, 18, 19) else "#,##0.0"

    for col in range(1, len(headers) + 1):
        letter = get_column_letter(col)
        width = max(len(str(headers[col - 1])), 10)
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col, max_row=min(ws.max_row, 100)):
            width = max(width, min(len(str(row[0].value or "")), 40))
        ws.column_dimensions[letter].width = width + 2
    for col in range(1, 3):
        meta.column_dimensions[get_column_letter(col)].width = 28 if col == 1 else 48

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
