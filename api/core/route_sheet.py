"""Маршрутный лист рейса инкассации: подробный путь по дорогам и выгрузка для бригады.

Рейсы берутся из плана загрузки (refill_plan.plan): филиал с «Инкассация = 1» →
банкоматы в порядке, который дешевле всего по времени в пути по дорогам → обратно.
Здесь для выбранного рейса строится подробный путь OSRM (steps=true):

  * отрезки «филиал → банкомат 1 → … → филиал» с км и минутами;
  * пошаговые указания по-русски (поворот, круговое движение, съезд, улица);
  * ссылки для навигатора (Яндекс, Google) и Excel-лист для передачи инкассации.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from io import BytesIO
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import quote

from .incassation_router import OSRM_BASE, _fetch_json

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()
CACHE_SEC = 1800

_MOD = {
    "uturn": "развернитесь", "sharp right": "резко поверните направо", "right": "поверните направо",
    "slight right": "держитесь правее", "straight": "продолжайте прямо", "slight left": "держитесь левее",
    "left": "поверните налево", "sharp left": "резко поверните налево",
}
_DIRS = ("север", "северо-восток", "восток", "юго-восток", "юг", "юго-запад", "запад", "северо-запад")


def _road(step: Dict[str, Any]) -> str:
    name = (step.get("name") or "").strip()
    ref = (step.get("ref") or "").strip()
    if name and ref and ref not in name:
        return f"{name} ({ref})"
    return name or ref


def instruction(step: Dict[str, Any]) -> str:
    """Указание водителю по шагу OSRM, по-русски."""
    m = step.get("maneuver") or {}
    typ, mod = m.get("type") or "", m.get("modifier") or ""
    road = _road(step)
    on = f" на {road}" if road else ""
    along = f" по {road}" if road else ""
    if typ == "depart":
        bearing = m.get("bearing_after")
        d = _DIRS[int(((bearing or 0) + 22.5) // 45) % 8] if bearing is not None else None
        return f"Выезд{' на ' + d if d else ''}{along}".strip()
    if typ == "arrive":
        side = {"right": " (справа)", "left": " (слева)"}.get(mod, "")
        return f"Прибытие{side}"
    if typ in ("roundabout", "rotary"):
        ex = m.get("exit")
        return f"На круговом движении — {ex}-й съезд{on}" if ex else f"Круговое движение{on}"
    if typ == "exit roundabout":
        return f"Съезд с кругового движения{on}"
    if typ == "roundabout turn":
        return f"На кольце {_MOD.get(mod, 'продолжайте')}{on}"
    if typ in ("on ramp",):
        return f"Въезд на развязку{on}" + (f", {_MOD[mod]}" if mod in ("left", "right", "slight left", "slight right") else "")
    if typ in ("off ramp",):
        return f"Съезд{on}" + (f" ({_MOD[mod]})" if mod in _MOD and mod != "straight" else "")
    if typ == "fork":
        side = "правее" if "right" in mod else "левее" if "left" in mod else "прямо"
        return f"На развилке держитесь {side}{on}"
    if typ == "merge":
        return f"Перестройтесь{on}"
    if typ == "end of road":
        return f"В конце дороги {_MOD.get(mod, 'поверните')}{on}"
    if typ in ("new name", "continue"):
        if mod in ("straight", "") or typ == "new name":
            return f"Продолжайте прямо{along}"
        return f"{_MOD.get(mod, 'Продолжайте')}{on}".capitalize()
    if typ == "turn" or mod:
        return f"{_MOD.get(mod, 'Поверните')}{on}".capitalize()
    return f"Продолжайте{along}"


def _point_label(p: Dict[str, Any], i: int, n: int) -> str:
    if i == 0:
        return f"Выезд: {p.get('name') or 'филиал'}"
    if i == n - 1:
        return f"Возврат: {p.get('name') or 'филиал'}"
    return f"{i}. Банкомат {p.get('tid')}"


def nav_links(points: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Ссылки для навигатора: весь рейс одной ссылкой (Яндекс до 50 точек, Google — до 10)."""
    pts = [f"{float(p['lat']):.6f},{float(p['lon']):.6f}" for p in points]
    yandex = "https://yandex.uz/maps/?rtt=auto&rtext=" + quote("~".join(pts), safe=",~")
    g = pts[:1] + pts[1:-1][:8] + pts[-1:]
    google = ("https://www.google.com/maps/dir/?api=1&travelmode=driving"
              f"&origin={g[0]}&destination={g[-1]}" + (f"&waypoints={quote('|'.join(g[1:-1]), safe=',')}" if len(g) > 2 else ""))
    return {"yandex": yandex, "google": google, "google_truncated": len(pts) > 10}


def trip_points(trip: Dict[str, Any]) -> List[Dict[str, Any]]:
    b = trip["branch"]
    dep = {"kind": "branch", "name": b.get("name"), "address": b.get("address"), "lat": b["lat"], "lon": b["lon"],
           "local_code": b.get("local_code")}
    stops = [{"kind": "atm", **s} for s in trip["stops"]]
    return [dep, *stops, {**dep}]


def directions(trip: Dict[str, Any]) -> Dict[str, Any]:
    """Подробный путь рейса по дорогам: отрезки, указания, геометрия."""
    pts = trip_points(trip)
    key = ";".join(f"{float(p['lon']):.5f},{float(p['lat']):.5f}" for p in pts)
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SEC:
            return hit[1]
    coords = ";".join(f"{float(p['lon']):.6f},{float(p['lat']):.6f}" for p in pts)
    payload = _fetch_json(
        f"{OSRM_BASE}/route/v1/driving/{coords}?overview=full&geometries=geojson&steps=true&continue_straight=default",
        timeout=25,
    )
    legs_out: List[Dict[str, Any]] = []
    geometry: List[Dict[str, float]] = []
    provider = "straight"
    total_km = total_min = 0.0
    if payload and payload.get("code") == "Ok" and payload.get("routes"):
        provider = "osrm"
        route = payload["routes"][0]
        geometry = [{"lat": lat, "lon": lon} for lon, lat in route["geometry"]["coordinates"]]
        for i, leg in enumerate(route.get("legs") or []):
            steps = []
            for st in leg.get("steps") or []:
                dist = float(st.get("distance") or 0)
                typ = (st.get("maneuver") or {}).get("type")
                if dist < 1 and typ not in ("depart", "arrive"):
                    continue
                steps.append({"text": instruction(st), "km": round(dist / 1000.0, 2),
                              "min": round(float(st.get("duration") or 0) / 60.0, 1), "road": _road(st)})
            # Склеиваем подряд идущие «продолжайте прямо» по одной и той же дороге
            merged: List[Dict[str, Any]] = []
            for st in steps:
                if merged and st["text"].startswith("Продолжайте прямо") and merged[-1]["road"] == st["road"] \
                        and merged[-1]["text"].startswith(("Продолжайте прямо", "Выезд")):
                    merged[-1]["km"] = round(merged[-1]["km"] + st["km"], 2)
                    merged[-1]["min"] = round(merged[-1]["min"] + st["min"], 1)
                    continue
                merged.append(st)
            km_ = float(leg.get("distance") or 0) / 1000.0
            min_ = float(leg.get("duration") or 0) / 60.0
            total_km += km_
            total_min += min_
            legs_out.append({"from": _point_label(pts[i], i, len(pts)), "to": _point_label(pts[i + 1], i + 1, len(pts)),
                             "to_address": pts[i + 1].get("address"), "km": round(km_, 1), "min": round(min_),
                             "steps": merged})
    else:
        from .incassation_router import straight_leg
        for i in range(len(pts) - 1):
            mins, kms = straight_leg(pts[i], pts[i + 1])
            total_km += kms
            total_min += mins
            legs_out.append({"from": _point_label(pts[i], i, len(pts)), "to": _point_label(pts[i + 1], i + 1, len(pts)),
                             "to_address": pts[i + 1].get("address"), "km": round(kms, 1), "min": round(mins),
                             "steps": [], "estimated": True})
        geometry = [{"lat": float(p["lat"]), "lon": float(p["lon"])} for p in pts]
    out = {
        "key": trip.get("key"), "label": trip.get("label"), "provider": provider,
        "points": pts, "legs": legs_out, "geometry": geometry,
        "distance_km": round(total_km, 1), "drive_min": round(total_min),
        "links": nav_links(pts),
    }
    if provider == "osrm":
        with _lock:
            _cache[key] = (time.time(), out)
    return out


# ── Excel для бригады ────────────────────────────────────────

def _fmt_time(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).strftime("%H:%M")
    except ValueError:
        return ""


def _notes_text(notes: Optional[Dict[str, Any]]) -> str:
    if not notes:
        return ""
    return ", ".join(f"{int(float(n)):,}".replace(",", " ") + f" × {int(c)}"
                     for n, c in sorted(notes.items(), key=lambda x: -float(x[0])) if int(c))


def export_xlsx(trips: List[Dict[str, Any]], with_steps: bool = True) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    head = PatternFill("solid", fgColor="1F3A8A")
    sub = PatternFill("solid", fgColor="EEF2FF")
    thin = Side(style="thin", color="D0D5DD")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")
    money = '#,##0'

    ws = wb.active
    ws.title = "Сводка"
    ws.append(["Маршрутные листы инкассации", "", "", "", "", "", "", ""])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Сформировано {datetime.now().strftime('%d.%m.%Y %H:%M')} · маршруты по дорогам (OSRM)"])
    ws.append([])
    cols = ["Рейс", "Филиал выезда", "Выезд", "Возврат", "Банкоматов", "Км по дорогам", "В пути, мин", "Довезти, сум"]
    ws.append(cols)
    for c in ws[4]:
        c.font, c.fill, c.border = Font(bold=True, color="FFFFFF"), head, box
    details: List[Optional[Dict[str, Any]]] = [None] * len(trips)
    if with_steps:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as pool:   # публичный OSRM не любит много параллельных запросов
            details = list(pool.map(directions, trips))
    for tr, d in zip(trips, details):
        ws.append([tr["label"], tr["branch"].get("address") or tr["branch"].get("name"), _fmt_time(tr.get("start_at")),
                   _fmt_time(tr.get("end_at")), len(tr["stops"]),
                   (d or tr)["distance_km"], (d or {}).get("drive_min", tr.get("drive_min")), tr.get("amount_to_bring")])
        for c in ws[ws.max_row]:
            c.border = box
        ws.cell(ws.max_row, 8).number_format = money
    for col, w in zip("ABCDEFGH", (34, 60, 9, 9, 11, 14, 12, 18)):
        ws.column_dimensions[col].width = w

    used = set()
    for tr, d in zip(trips, details):
        name = (tr.get("key") or tr["label"])[:28]
        base, k = name, 2
        while name in used:
            name = f"{base[:25]}-{k}"
            k += 1
        used.add(name)
        sh = wb.create_sheet(name.replace("/", "-").replace(":", "-"))
        sh.append([f"Маршрутный лист: {tr['label']}"])
        sh["A1"].font = Font(bold=True, size=14)
        b = tr["branch"]
        sh.append([f"Выезд из филиала {b.get('local_code') or ''}: {b.get('address') or ''}"])
        km_ = (d or tr)["distance_km"]
        sh.append([f"Старт {_fmt_time(tr.get('start_at'))} · возврат ~{_fmt_time(tr.get('end_at'))} · "
                   f"{km_} км по дорогам · {len(tr['stops'])} банкоматов · довезти {round(float(tr.get('amount_to_bring') or 0)):,} сум".replace(",", " ")])
        if d:
            sh.append([f"Навигатор (Яндекс): {d['links']['yandex']}"])
            sh.cell(sh.max_row, 1).hyperlink = d["links"]["yandex"]
            sh.cell(sh.max_row, 1).font = Font(color="1D4ED8", underline="single")
        sh.append([])
        hdr = ["№", "TID", "Серийный", "Адрес", "Приезд", "Отрезок, км", "Отрезок, мин", "Довезти, сум",
               "Загрузить до, сум", "Купюры (номинал × шт)", "Срок", "Координаты", "Отметка бригады"]
        sh.append(hdr)
        hr = sh.max_row
        for c in sh[hr]:
            c.font, c.fill, c.border, c.alignment = Font(bold=True, color="FFFFFF"), head, box, wrap
        legs = (d or {}).get("legs") or []
        for i, s in enumerate(tr["stops"], 1):
            leg = legs[i - 1] if i - 1 < len(legs) else {}
            sh.append([i, s.get("tid"), s.get("serial") or "", s.get("address") or "", _fmt_time(s.get("eta")),
                       leg.get("km"), leg.get("min"), s.get("amount_to_bring"), s.get("load_uzs"),
                       _notes_text(s.get("notes")), "срочно" if s.get("visit") == "срочно" else (s.get("visit") or ""),
                       f"{float(s['lat']):.6f}, {float(s['lon']):.6f}", ""])
            for c in sh[sh.max_row]:
                c.border, c.alignment = box, wrap
            sh.cell(sh.max_row, 8).number_format = money
            sh.cell(sh.max_row, 9).number_format = money
        if legs:
            sh.append(["", "Возврат в филиал", "", b.get("address") or "", _fmt_time(tr.get("end_at")),
                       legs[-1].get("km"), legs[-1].get("min")])
            for c in sh[sh.max_row]:
                c.border, c.alignment, c.fill = box, wrap, sub
        for col, w in zip("ABCDEFGHIJKLM", (5, 11, 12, 44, 8, 11, 11, 15, 15, 26, 10, 22, 18)):
            sh.column_dimensions[col].width = w
        sh.freeze_panes = sh.cell(hr + 1, 1)
        if with_steps and legs:
            sh.append([])
            sh.append(["Подробный маршрут по дорогам"])
            sh.cell(sh.max_row, 1).font = Font(bold=True, size=12)
            for leg in legs:
                sh.append([f"{leg['from']} → {leg['to']}  ·  {leg['km']} км, ~{leg['min']} мин"])
                sh.cell(sh.max_row, 1).font = Font(bold=True)
                sh.cell(sh.max_row, 1).fill = sub
                for n, st in enumerate(leg["steps"], 1):
                    sh.append(["", n, "", st["text"], "", st["km"], st["min"]])
                    sh.cell(sh.max_row, 4).alignment = wrap
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
