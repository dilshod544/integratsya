"""Analytics calculation engine for cashier performance, workload, and report generation."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional

from ..db import connect
from .helpers import clean_branch_name, norm, optional_text, search_fold
from .parsers import _classify_op_group
from .repository import get_cashier_import, list_cashier_imports


def cashier_role(row: Dict[str, Any]) -> Optional[str]:
    """Determine cashier role from operation counts. None if the cashier has no ops."""
    b = float(row.get('bek_count', 0) or 0)
    f = float(row.get('front_count', 0) or 0)
    if b == 0 and f == 0:
        return None
    return 'front' if f > b else 'back'


def _is_true_absent(row: Dict[str, Any]) -> bool:
    """Person is on maternity/vacation and did not work — the seat is empty."""
    if row.get('hr_status_code') not in ('maternity', 'vacation'):
        return False
    return float(row.get('operations_count') or 0) <= 0


def is_uncovered_absence(row: Dict[str, Any]) -> bool:
    """Empty seat: absent and no temporary replacement assigned."""
    if not _is_true_absent(row):
        return False
    if row.get('replaced_by_full_name'):
        return False
    return int(row.get('has_replacement') or 0) == 0


def apply_replacement_pairing(rows: List[Dict[str, Any]]) -> None:
    """Pair вакт. temps only to empty seats (0 operations). Mutates rows in place."""
    for x in rows:
        st = x.get('hr_status_code')
        if st == 'temporary':
            x['replacing_full_name'] = None
        elif st in ('maternity', 'vacation'):
            x['replaced_by_full_name'] = None
            x['has_replacement'] = 0

    def pair(temp: Dict[str, Any], absent: Dict[str, Any]) -> None:
        temp['replacing_full_name'] = absent.get('full_name')
        absent['replaced_by_full_name'] = temp.get('full_name')
        absent['has_replacement'] = 1

    # In the KPI report the вакт. row sits directly above the seat it covers, so that
    # direction is paired over the whole list first; "absent above temp" only fills
    # what is left (otherwise "декрет / вакт. / декрет" pairs the wrong neighbour).
    ordered = sorted(rows, key=lambda z: (int(z.get('id') or 0), z.get('full_name') or ''))
    for temp_first in (True, False):
        for i in range(len(ordered) - 1):
            temp, absent = (ordered[i], ordered[i + 1]) if temp_first else (ordered[i + 1], ordered[i])
            if (
                temp.get('hr_status_code') == 'temporary'
                and _is_true_absent(absent)
                and not temp.get('replacing_full_name')
                and not absent.get('replaced_by_full_name')
            ):
                pair(temp, absent)

    def _zip_pair(groups: dict) -> None:
        for lst in groups.values():
            temps = [
                x for x in lst
                if x.get('hr_status_code') == 'temporary' and not x.get('replacing_full_name')
            ]
            absents = [x for x in lst if _is_true_absent(x) and not x.get('replaced_by_full_name')]
            for temp, absent in zip(temps, absents):
                pair(temp, absent)

    by_branch_pos: dict[tuple[str, str], list] = defaultdict(list)
    for x in rows:
        by_branch_pos[
            (_staff_branch(x), (x.get('position') or '').strip())
        ].append(x)
    _zip_pair(by_branch_pos)

    by_branch: dict[str, list] = defaultdict(list)
    for x in rows:
        by_branch[_staff_branch(x)].append(x)
    _zip_pair(by_branch)


_ABSENCE_LABELS = {'maternity': '🟣 В декрете', 'vacation': '🔵 В отпуске'}


def refresh_status_labels(rows: List[Dict[str, Any]]) -> None:
    """Rebuild status labels from the final pairing so the text never contradicts
    the counters (labels saved at import time reflect the parser's own pairing)."""
    for x in rows:
        st = x.get('hr_status_code')
        if st == 'temporary':
            rep = x.get('replacing_full_name')
            x['hr_status_label'] = f"🟡 Временный (замещает {rep})" if rep else '🟡 Временный сотрудник'
        elif st in _ABSENCE_LABELS:
            base = _ABSENCE_LABELS[st]
            if not _is_true_absent(x):
                x['hr_status_label'] = base
            elif x.get('replaced_by_full_name'):
                x['hr_status_label'] = f"{base} (замена: {x['replaced_by_full_name']})"
            else:
                x['hr_status_label'] = f"{base} (без замены!)"


def infer_absent_roles(rows: List[Dict[str, Any]]) -> None:
    """Give empty-seat absentees the BEK/FRONT role of the temp covering their seat.

    Run after apply_replacement_pairing. Absentees without a working replacement keep
    cashier_type=None. Mutates rows in place.
    """
    temps = {
        x.get('replacing_full_name'): x
        for x in rows
        if x.get('hr_status_code') == 'temporary' and x.get('replacing_full_name')
    }
    for x in rows:
        x['cashier_type_inferred'] = False
        if x.get('cashier_type') or not _is_true_absent(x):
            continue
        temp = temps.get(x.get('full_name'))
        if temp and temp.get('cashier_type'):
            x['cashier_type'] = temp['cashier_type']
            x['cashier_type_inferred'] = True


def _top_metric_value(row: Dict[str, Any], role: Optional[str] = None) -> float:
    """Value used for Top-10 ranking: BEK / FRONT count, or total ops."""
    r = str(role or '').strip().lower()
    if r == 'back':
        return float(row.get('bek_count', 0) or 0)
    if r == 'front':
        return float(row.get('front_count', 0) or 0)
    return float(row.get('operations_count', 0) or 0)


def _build_top_lists(
    rows: List[Dict[str, Any]],
    role: Optional[str] = None,
    limit: int = 10,
) -> tuple[list[Dict[str, Any]], dict[str, list]]:
    """Build global Top-N and per-position Top-N using the role-aware metric."""
    ranked = sorted(rows, key=lambda z: _top_metric_value(z, role), reverse=True)
    top_cashiers = [x for x in ranked if _top_metric_value(x, role) > 0][:limit]

    pos_groups: dict[str, list] = {}
    for x in rows:
        pos = (x.get('position') or '').strip() or 'Прочее'
        pos_groups.setdefault(pos, []).append(x)

    top_by_position = {
        p: [
            x for x in sorted(lst, key=lambda z: _top_metric_value(z, role), reverse=True)
            if _top_metric_value(x, role) > 0
        ][:limit]
        for p, lst in pos_groups.items()
    }
    return top_cashiers, top_by_position


_NORM_DAYS_FALLBACK = 22.0
_MINUTES_PER_DAY = 480.0


def _enrich(x: dict, detail: bool = False):
    """Enrich a cashier report row in-place and return (x, ops_dict)."""
    ops_cnt = float(x.get('operations_count', 0) or 0)
    ops_min = float(x.get('operations_minutes', 0) or 0)
    days = float(x.get('days_worked', 0) or 0)
    std_days = float(x.get('std_days', 0) or 0)
    norm_days = std_days or _NORM_DAYS_FALLBACK

    x['avg_seconds_per_operation'] = round(ops_min * 60 / ops_cnt, 1) if ops_cnt else 0
    x['operations_per_day'] = round(ops_cnt / days, 1) if days else 0

    raw = x.get('metrics_json') or {}
    ops = raw.get('operations') if isinstance(raw, dict) and 'operations' in raw else (raw if isinstance(raw, dict) else {})
    if not x.get('employee_number'):
        x['employee_number'] = raw.get('employee_number', '') if isinstance(raw, dict) else ''
    x['branch_name'] = clean_branch_name(x.get('branch_name', ''))
    home_raw = x.get('home_branch_name') or x.get('branch_name') or ''
    x['home_branch_name'] = clean_branch_name(home_raw) or x['branch_name']
    if x.get('worked_branch_name'):
        x['worked_branch_name'] = clean_branch_name(x.get('worked_branch_name'))
    x['branch_reassigned'] = bool(
        x['home_branch_name'] and x['branch_name'] and x['home_branch_name'] != x['branch_name']
    )
    x['staff_count'] = _staff_value(x)
    if x.get('branch_code') is not None:
        x['branch_code'] = str(x.get('branch_code') or '').strip() or None
    if x.get('home_branch_code') is not None:
        x['home_branch_code'] = str(x.get('home_branch_code') or '').strip() or None

    # Prefer Excel load_percent persisted on the row; recompute only if missing.
    lp = float(x.get('load_percent') or 0)
    if 0 < lp <= 1.0:
        lp = round(lp * 100, 1)
    if lp == 0 and days > 0 and ops_min > 0:
        denom = std_days or days
        lp = round((ops_min / (denom * _MINUTES_PER_DAY)) * 100, 1)
    x['load_percent'] = round(lp, 1)
    x['load_difference'] = float(x.get('load_difference') or 0)
    x['std_days'] = std_days

    x['cashier_type'] = cashier_role(x)

    bek_cnt = float(x.get('bek_count', 0) or 0)
    front_cnt = float(x.get('front_count', 0) or 0)
    split_total = bek_cnt + front_cnt
    x['bek_pct'] = round((bek_cnt / split_total) * 100, 1) if split_total else 0.0
    x['front_pct'] = round(100.0 - x['bek_pct'], 1) if split_total else 0.0
    x['days_worked_pct'] = round((days / norm_days) * 100, 1) if days else 0.0

    x['hours_worked'] = round(ops_min / 60, 1)
    mins = int(ops_min)
    x['hours_str'] = f"{mins // 60} ч {mins % 60} мин"

    _EXCLUDE_KEYWORDS = ('жамибек', 'jamibek', 'жамифронт', 'jamfront',
                          'жамиамали', 'bekfark', 'frontfark', 'жами')
    real_metrics = {
        n: v for n, v in ops.items()
        if isinstance(v, dict) and not any(k in norm(n).replace(' ', '') for k in _EXCLUDE_KEYWORDS)
    }
    real_ops_total = sum(v.get('count', 0) for v in real_metrics.values()) or ops_cnt or 1

    x['metrics'] = [
        {
            'name': n,
            'section': ('БЭК-операции' if _classify_op_group(n) == 'back' else 'ФРОНТ-операции'),
            'count': v.get('count', 0),
            'minutes': v.get('minutes', 0),
            'pct': round(v.get('count', 0) / real_ops_total * 100, 1),
        }
        for n, v in real_metrics.items()
    ]
    x['metrics'].sort(key=lambda m: m['count'], reverse=True)
    x['top_direction'] = x['metrics'][0]['name'] if x['metrics'] else '—'

    # Discipline / punishment data (pass-through from DB)
    x['discipline_type'] = optional_text(x.get('discipline_type'))
    x['discipline_date_order'] = optional_text(x.get('discipline_date_order'))
    x['discipline_reason'] = optional_text(x.get('discipline_reason'))
    x['has_discipline'] = bool(x['discipline_type'] or x['discipline_date_order'] or x['discipline_reason'])

    return x, ops


_VACANT_KEYWORDS = ('вакант', 'вакансия', 'vakant', 'vakansiya', 'бош урин', 'буш урин', 'свобод')
_SUMMARY_OP_KEYS = ('жамибек', 'jamibek', 'жамифронт', 'jamfront', 'жамиамали',
                    'бекфарк', 'фронтфарк', 'bekfark', 'frontfark', 'жами')


def _branch_key(branch: Any) -> str:
    return search_fold(clean_branch_name(str(branch or '')))


def build_cashier_rows(conn, import_id: int) -> List[Dict[str, Any]]:
    """All cashiers of one monthly import, fully enriched and before any UI filter.

    Every list, counter and the detail view are derived from this single set, so the
    numbers agree no matter which filters are selected.
    """
    rows = conn.execute('SELECT * FROM cashier_reports WHERE import_id=%s ORDER BY id', (import_id,)).fetchall()

    for x in rows:
        _enrich(x)
        if any(w in norm(x['full_name']) for w in _VACANT_KEYWORDS):
            x['hr_status_code'] = 'vacant'
            x['hr_status_label'] = '⚪ Вакант (Свободная ставка)'
            x['full_name'] = f"ВАКАНСИЯ ({x.get('position') or 'Кассир'})"
        else:
            x['hr_status_code'] = x.get('hr_status_code') or 'active'
            x['hr_status_label'] = x.get('hr_status_label') or '🟢 Работает'
        if not x.get('branch_name'):
            x['branch_name'] = 'Не указан'

    apply_replacement_pairing(rows)
    refresh_status_labels(rows)
    infer_absent_roles(rows)
    return rows


def _filter_rows(
    rows: List[Dict[str, Any]],
    branches: List[str],
    role: Optional[str] = None,
    search: Optional[str] = None,
    position: Optional[str] = None,
    status: Optional[str] = None,
    branch: Optional[str] = None,
) -> List[Dict[str, Any]]:
    role_q = str(role or '').strip().lower()
    if role_q in ('back', 'front'):
        rows = [x for x in rows if x.get('cashier_type') == role_q]
    elif role_q == 'none':
        rows = [x for x in rows if not x.get('cashier_type')]

    pos_q = str(position or '').strip().lower()
    if pos_q:
        rows = [x for x in rows if (x.get('position') or '').strip().lower() == pos_q]

    br_q = _branch_key(branch)
    if br_q:
        exact = {b for b in branches if _branch_key(b) == br_q}
        if exact:
            rows = [x for x in rows if x.get('branch_name') in exact]
        else:
            rows = [x for x in rows if br_q in _branch_key(x.get('branch_name'))]

    st_q = str(status or '').strip().lower()
    if st_q == 'no_replacement':
        rows = [x for x in rows if is_uncovered_absence(x)]
    elif st_q == 'maternity':
        rows = [x for x in rows if x.get('hr_status_code') == 'maternity' and not is_uncovered_absence(x)]
    elif st_q == 'disciplined':
        rows = [x for x in rows if x.get('has_discipline')]
    elif st_q in ('active', 'vacation', 'temporary', 'vacant', 'sick'):
        rows = [x for x in rows if x.get('hr_status_code') == st_q]

    q_words = search_fold(search).split()
    if q_words:
        def haystack(x):
            return search_fold(' '.join(str(x.get(k) or '') for k in (
                'full_name', 'position', 'tab_number', 'employee_number', 'hr_status_label',
                'branch_name', 'home_branch_name', 'raw_note', 'replaced_by_full_name', 'replacing_full_name',
            )))
        rows = [x for x in rows if all(w in haystack(x) for w in q_words)]
    return rows


def _operation_totals(rows: List[Dict[str, Any]], role_q: str):
    """Category breakdown and BEK/FRONT totals for the rows on screen.

    When role_q is back|front, only that channel is counted in totals and categories.
    """
    cats: dict[str, dict] = {}
    allowed_group = role_q if role_q in ('back', 'front') else None
    bek_tot = front_tot = 0.0
    for x in rows:
        m_json = x.get('metrics_json') or {}
        ops_data = m_json.get('operations') if isinstance(m_json, dict) and 'operations' in m_json else (m_json if isinstance(m_json, dict) else {})
        row_has_ops = False
        for n, v in ops_data.items():
            if not isinstance(v, dict):
                continue
            if any(k in norm(n).replace(' ', '') for k in _SUMMARY_OP_KEYS):
                continue
            cnt = float(v.get('count', 0) or 0)
            mins = float(v.get('minutes', 0) or 0)
            op_group = _classify_op_group(n)
            if op_group == 'back':
                row_has_ops = True
                if allowed_group in (None, 'back'):
                    bek_tot += cnt
            elif op_group == 'front':
                row_has_ops = True
                if allowed_group in (None, 'front'):
                    front_tot += cnt
            if allowed_group is not None and op_group != allowed_group:
                continue
            a = cats.setdefault(n, {'name': n, 'count': 0, 'minutes': 0})
            a['count'] += cnt
            a['minutes'] += mins
        if not row_has_ops:
            if allowed_group == 'back':
                bek_tot += float(x.get('bek_count', 0) or 0)
            elif allowed_group == 'front':
                front_tot += float(x.get('front_count', 0) or 0)
            else:
                bek_tot += float(x.get('bek_count', 0) or 0)
                front_tot += float(x.get('front_count', 0) or 0)

    tot_cat_count = sum(c['count'] for c in cats.values()) or 1
    categories = []
    for c_item in sorted(cats.values(), key=lambda item: item['count'], reverse=True):
        c_item['pct'] = round(c_item['count'] / tot_cat_count * 100, 1)
        categories.append(c_item)
    return categories, bek_tot, front_tot


_SURXONDARYO_KEYS = ('сурхондар', 'сурхандар', 'surxondar', 'surxandar', 'surkhandar')


def is_24_7_branch(branch_name: Optional[str]) -> bool:
    """Surxondaryo BXO/BXM works 24/7 and keeps legacy load calculation."""
    low = (branch_name or '').strip().lower()
    return any(k in low for k in _SURXONDARYO_KEYS)


def _is_universal_position(position: Optional[str]) -> bool:
    low = (position or '').strip().lower()
    return 'universal' in low or 'универсал' in low


def branch_load_sample(rows: List[Dict[str, Any]], branch_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Cashiers whose load_percent enters the branch average."""
    if is_24_7_branch(branch_name):
        return [x for x in rows if float(x.get('operations_count') or 0) > 0]
    return [
        x for x in rows
        if not _is_true_absent(x)
        and _is_universal_position(x.get('position'))
        and float(x.get('load_percent') or 0) > 0
    ]


def branch_staff_advice(
    rows: List[Dict[str, Any]],
    branch_name: Optional[str],
    staff_count: int,
    operations: int,
) -> Dict[str, Any]:
    """Load band and a staffing hint. Never invents a cut when the inputs are incomplete.

    Bands: >=80 good, 60–79.9 normal, <60 low.
    A штат reduction is estimated only when load is measured, штат is known,
    and the same Universal cashiers scaled to 60% would need fewer slots.
    The result is an orientation for review, not an order to release people.
    """
    import math

    sample = branch_load_sample(rows, branch_name)
    load = compute_branch_load_percent(rows, branch_name)
    base = {
        'load_sample': len(sample),
        'load_measured': bool(sample) and load > 0,
        'staff_cut': None,
        'staff_needed': None,
    }
    if not sample or load <= 0:
        base.update({
            'load_status': 'unknown',
            'load_status_label': 'Нет данных',
            'staff_advice': 'Нагрузка не рассчитана: нет кассира, чья нагрузка входит в среднее филиала. Сокращение штата не предлагается.',
        })
        return base
    if load >= 80:
        base.update({
            'load_status': 'good',
            'load_status_label': 'Хорошо',
            'staff_advice': 'Нагрузка 80% и выше. Сокращение штата не предлагается.',
        })
        return base
    if load >= 60:
        base.update({
            'load_status': 'normal',
            'load_status_label': 'Норма',
            'staff_advice': 'Нагрузка от 60% до 79%. Сокращение штата не предлагается.',
        })
        return base

    needed = max(1, math.ceil(len(sample) * load / 60.0 - 1e-9))
    base['staff_needed'] = needed
    base['load_status'] = 'low'
    base['load_status_label'] = 'Низкая'
    if not staff_count:
        base['staff_advice'] = (
            f'Нагрузка {load:.1f}% ниже 60%. Операций: {operations}. '
            f'Штат в файле не указан, поэтому на сколько сокращать — не рассчитано. '
            f'Ориентир по кассирам в расчёте нагрузки: {needed} при цели 60%.'
        )
        return base
    cut = max(0, int(staff_count) - needed)
    base['staff_cut'] = cut
    if cut <= 0:
        base['staff_advice'] = (
            f'Нагрузка {load:.1f}% ниже 60%, но штат ({staff_count}) уже не больше ориентира {needed}. '
            f'Сокращение не предлагается: низкая нагрузка может быть из-за отсутствий или неполного месяца.'
        )
    else:
        base['staff_advice'] = (
            f'Нагрузка {load:.1f}% ниже 60%. Операций: {operations}. '
            f'Ориентир штата при цели 60%: {needed}. Сейчас штат {staff_count}, разница {cut}. '
            f'Это оценка для проверки, не решение об освобождении сотрудника.'
        )
    return base


def compute_branch_load_percent(rows: List[Dict[str, Any]], branch_name: Optional[str] = None) -> float:
    """Branch workload %:
    - Surxondaryo (24/7): legacy average over rows with operations_count > 0.
    - All other branches: average load_percent of working Universal cashiers
      with load_percent > 0 (0% rows are strictly excluded).
    """
    sample = branch_load_sample(rows, branch_name)
    if not sample:
        return 0.0
    return round(sum(float(x.get('load_percent') or 0) for x in sample) / len(sample), 1)


def _summary(
    rows: List[Dict[str, Any]],
    bek_tot: float,
    front_tot: float,
    role: Optional[str],
    ops_rows: Optional[List[Dict[str, Any]]] = None,
    branch: Optional[str] = None,
    staff_slots: Optional[int] = None,
) -> Dict[str, Any]:
    role_q = str(role or '').strip().lower()
    if role_q == 'back':
        total_ops = bek_tot
        front_tot = 0.0
    elif role_q == 'front':
        total_ops = front_tot
        bek_tot = 0.0
    else:
        total_ops = bek_tot + front_tot
    # Minutes follow the same channel as operations (BЭК minutes for back, ФРОНТ for front).
    base = ops_rows if ops_rows is not None else rows
    min_key = {'back': 'bek_minutes', 'front': 'front_minutes'}.get(role_q, 'operations_minutes')
    total_min = sum(float(x.get(min_key, 0) or 0) for x in base)
    working = [x for x in rows if float(x.get('operations_count') or 0) > 0]
    if branch:
        avg_load = compute_branch_load_percent(base, branch)
    else:
        tot_load = sum(float(x.get('load_percent', 0) or 0) for x in working)
        avg_load = round(tot_load / len(working), 1) if working else 0.0
    maternity_all = [x for x in rows if x.get('hr_status_code') == 'maternity']
    maternity = [x for x in maternity_all if not is_uncovered_absence(x)]
    count = lambda pred: sum(1 for x in rows if pred(x))
    staff_total = staff_slots if staff_slots is not None else total_staff_slots(rows)
    return {
        'cashiers': len(rows),
        'working_cashiers': len(working),
        'staff_slots': staff_total,
        'staff_count': staff_total,  # alias for UI
        'operations': round(total_ops),
        'minutes': round(total_min),
        'hours': round(total_min / 60, 1),
        'avg_seconds_per_operation': round(total_min * 60 / total_ops, 1) if total_ops else 0,
        'avg_load_percent': avg_load,
        'is_24_7': is_24_7_branch(branch) if branch else False,
        'bek_operations': round(bek_tot),
        'bek_pct': round(bek_tot / total_ops * 100, 1) if total_ops else 0,
        'front_operations': round(front_tot),
        'front_pct': round(front_tot / total_ops * 100, 1) if total_ops else 0,
        'back_cashiers': count(lambda x: x.get('cashier_type') == 'back'),
        'front_cashiers': count(lambda x: x.get('cashier_type') == 'front'),
        'no_role_cashiers': count(lambda x: not x.get('cashier_type')),
        'active_cashiers': count(lambda x: x.get('hr_status_code') == 'active'),
        'vacation_cashiers': count(lambda x: x.get('hr_status_code') == 'vacation'),
        'maternity_cashiers': len(maternity),
        'maternity_back': sum(1 for x in maternity if x.get('cashier_type') == 'back'),
        'maternity_front': sum(1 for x in maternity if x.get('cashier_type') == 'front'),
        'maternity_unknown': sum(1 for x in maternity if not x.get('cashier_type')),
        'maternity_no_replacement': len(maternity_all) - len(maternity),
        'temporary_cashiers': count(lambda x: x.get('hr_status_code') == 'temporary'),
        'sick_cashiers': count(lambda x: x.get('hr_status_code') == 'sick'),
        'vacant_positions': count(lambda x: x.get('hr_status_code') == 'vacant'),
        'no_replacement_cashiers': count(is_uncovered_absence),
        'disciplined_cashiers': count(lambda x: x.get('has_discipline')),
        'active_filter': role or 'all',
    }


def _staff_value(row: Dict[str, Any]) -> int:
    try:
        n = int(round(float(row.get('staff_count') or 0)))
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def pick_branch_staff_count(values: List[int]) -> int:
    """One штат per branch: Excel repeats the same number on every cashier row.

    Never sum/multiply by headcount. If values conflict, take the most common;
    on a tie prefer the larger figure (safer for approved slots).
    """
    vals = [int(v) for v in values if v and int(v) > 0]
    if not vals:
        return 0
    counts = Counter(vals)
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _staff_branch(row: Dict[str, Any]) -> str:
    """Штат belongs to the home branch, even if the cashier worked elsewhere."""
    home = (row.get('home_branch_name') or '').strip()
    return home or (row.get('branch_name') or '').strip() or 'Не указан'


def staff_slots_by_branch(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """branch_name → approved staff slots (Штатлари сони), once per home branch."""
    by: dict[str, list[int]] = {}
    for x in rows:
        by.setdefault(_staff_branch(x), []).append(_staff_value(x))
    return {name: pick_branch_staff_count(vals) for name, vals in by.items()}


def total_staff_slots(rows: List[Dict[str, Any]]) -> int:
    """Sum of unique-per-branch штат across the given rows."""
    return int(sum(staff_slots_by_branch(rows).values()))


def _bxm_stats(
    rows: List[Dict[str, Any]],
    role: Optional[str] = None,
    count_rows: Optional[List[Dict[str, Any]]] = None,
    staff_by_branch: Optional[Dict[str, int]] = None,
    include_staff_only: bool = False,
) -> List[Dict[str, Any]]:
    """Операции по каждому БХМ: сумма по убыванию + доля от общей суммы.

    rows — все кассиры с операциями (для суммы БЭК/ФРОНТ по каналу).
    count_rows — кассиры выбранного типа (для поля «кассиров»); по умолчанию = rows.
    role=back|front → operations and channel totals only for that side.
    staff_count is taken once per branch (Excel «Штатлари сони»), never summed by rows.
    """
    role_q = str(role or '').strip().lower()
    counted = count_rows if count_rows is not None else rows
    cashier_counts: dict[str, int] = {}
    for x in counted:
        cname = (x.get('branch_name') or '').strip() or 'Не указан'
        cashier_counts[cname] = cashier_counts.get(cname, 0) + 1

    buckets: dict[str, dict[str, Any]] = {}
    for x in rows:
        name = (x.get('branch_name') or '').strip() or 'Не указан'
        b = buckets.setdefault(name, {
            'operations': 0.0, 'bek': 0.0, 'front': 0.0,
            'staff_vals': [], 'working': 0, 'rows': [],
        })
        b['operations'] += _top_metric_value(x, role)
        bek = float(x.get('bek_count', 0) or 0)
        front = float(x.get('front_count', 0) or 0)
        if role_q == 'back':
            b['bek'] += bek
        elif role_q == 'front':
            b['front'] += front
        else:
            b['bek'] += bek
            b['front'] += front
        if float(x.get('operations_count') or 0) > 0:
            b['working'] += 1
        b['rows'].append(x)
        b['staff_vals'].append(_staff_value(x))
    if role_q in ('back', 'front'):
        # Kanal bo‘yicha operatsiyasi yo‘q filiallarni ro‘yxatdan chiqarib tashlaymiz
        buckets = {k: v for k, v in buckets.items() if v['operations'] > 0}
    total_ops = sum(v['operations'] for v in buckets.values()) or 0.0
    out = []
    for name, v in buckets.items():
        ops = round(v['operations'])
        cashiers = cashier_counts.get(name, 0)
        if staff_by_branch is not None:
            staff = int(staff_by_branch.get(name) or 0)
        else:
            staff = pick_branch_staff_count(v['staff_vals'])
        out.append({
            'branch_name': name,
            'operations': ops,
            'cashiers': cashiers,
            'working_cashiers': v['working'],
            'staff_count': staff,
            'avg_load_percent': compute_branch_load_percent(v['rows'], name),
            'is_24_7': is_24_7_branch(name),
            **branch_staff_advice(v['rows'], name, staff, ops),
            'bek_operations': round(v['bek']),
            'front_operations': round(v['front']),
            'avg_per_cashier': round(ops / cashiers) if cashiers else 0,
            'pct': round(100.0 * v['operations'] / total_ops, 1) if total_ops else 0.0,
        })
    if include_staff_only and staff_by_branch and role_q not in ('back', 'front'):
        seen = {z['branch_name'] for z in out}
        for name, staff in staff_by_branch.items():
            if name in seen or not staff:
                continue
            out.append({
                'branch_name': name,
                'operations': 0,
                'cashiers': 0,
                'working_cashiers': 0,
                'staff_count': int(staff),
                'avg_load_percent': 0.0,
                'is_24_7': is_24_7_branch(name),
                **branch_staff_advice([], name, int(staff), 0),
                'bek_operations': 0,
                'front_operations': 0,
                'avg_per_cashier': 0,
                'pct': 0.0,
            })
    out.sort(key=lambda z: (-z['operations'], z['branch_name']))
    return out


_EMPTY_RESPONSE = {
    'summary': {}, 'cashiers': [], 'top_cashiers': [], 'categories': [], 'positions': [],
    'branches': [], 'bxm_stats': [], 'bxm_top10': [], 'top_by_position': {},
    'import': None, 'imports': [],
    'page': 1, 'page_size': 25, 'total_pages': 1, 'total': 0,
}


def cashier_analytics(
    import_id: Optional[int] = None,
    page: int = 1,
    page_size: int = 25,
    role: Optional[str] = None,
    search: Optional[str] = None,
    position: Optional[str] = None,
    status: Optional[str] = None,
    branch: Optional[str] = None,
    by_channel: bool = False,
) -> Dict[str, Any]:
    """Filtered, paginated analytics for one monthly import (latest month by default).

    by_channel=True (BXM филиал): при role=back|front список кассиров — все, у кого есть
    операции в этом канале (включая универсальных), и сумма колонки = итог филиала.
    По умолчанию список = кассиры выбранного типа (как на странице кассиров).
    """
    imports = list_cashier_imports()
    info = next((i for i in imports if i['id'] == import_id), None) if import_id else (imports[0] if imports else None)
    if not info:
        return {**_EMPTY_RESPONSE, 'imports': imports}

    with connect() as c:
        universe = build_cashier_rows(c, info['id'])

    positions_list = sorted({(x.get('position') or '').strip() or 'Прочее' for x in universe})
    branches_list = sorted({
        name
        for x in universe
        for name in ((x.get('branch_name') or '').strip(), (x.get('home_branch_name') or '').strip())
        if name
    })

    role_q = str(role or '').strip().lower()
    # Kassir jadvali: role (back/front) = kassir turi (asosiy yo‘nalishi) — kassirlar soni uchun.
    rows = _filter_rows(universe, branches_list, role, search, position, status, branch)
    # Operatsiyalar: kanal bo‘yicha (BЭК yoki ФРОНТ) — kassir turiga qaramay, barcha kassirlar
    # bo‘yicha. Shunda «Только ФРОНТ» hamma front operatsiyalarni ko‘rsatadi.
    ops_rows = _filter_rows(universe, branches_list, None, search, position, status, branch)

    top_cashiers, top_by_position = _build_top_lists(ops_rows, role_q)
    list_rows = rows
    if by_channel and role_q in ('back', 'front'):
        list_rows = [x for x in ops_rows if _top_metric_value(x, role_q) > 0]
    list_rows = sorted(list_rows, key=lambda z: (-_top_metric_value(z, role_q), z.get('full_name') or ''))
    rows = sorted(rows, key=lambda z: (-_top_metric_value(z, role_q), z.get('full_name') or ''))
    categories_list, bek_tot, front_tot = _operation_totals(ops_rows, role_q)
    staff_map = staff_slots_by_branch(universe)
    bxm_stats = _bxm_stats(
        ops_rows, role_q, count_rows=rows,
        staff_by_branch=staff_map,
        include_staff_only=not branch and not search and not position and not status,
    )
    bxm_top10 = [b for b in bxm_stats if b['operations'] > 0][:10]

    total = len(list_rows)
    page_size = min(max(1, page_size), 200)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(1, page), total_pages)
    start = (page - 1) * page_size

    return {
        'import': info,
        'imports': imports,
        'summary': _summary(
            rows, bek_tot, front_tot, role, ops_rows=ops_rows, branch=branch,
            staff_slots=(
                staff_map.get(next((b for b in branches_list if _branch_key(b) == _branch_key(branch)), ''), 0)
                if branch else sum(staff_map.values())
            ),
        ),
        'cashiers': list_rows[start:start + page_size],
        'top_cashiers': top_cashiers,
        'categories': categories_list,
        'positions': positions_list,
        'branches': branches_list,
        'bxm_stats': bxm_stats,
        'bxm_top10': bxm_top10,
        'top_by_position': top_by_position,
        'page': page,
        'page_size': page_size,
        'total': total,
        'total_pages': total_pages,
    }


def export_cashier_analytics_xlsx(
    kind: str = 'bxm',
    import_id: Optional[int] = None,
    role: Optional[str] = None,
    search: Optional[str] = None,
    position: Optional[str] = None,
    status: Optional[str] = None,
    branch: Optional[str] = None,
) -> bytes:
    """Excel: clean column tables only (no mixed vertical dump)."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    kind = (kind or 'bxm').strip().lower()
    if kind not in {'bxm', 'categories', 'top', 'all'}:
        raise ValueError("kind: bxm | categories | top | all")

    role_q = str(role or '').strip().lower()
    role_label = {'back': 'Только БЭК', 'front': 'Только ФРОНТ'}.get(role_q, 'Все (БЭК + ФРОНТ)')

    data = cashier_analytics(
        import_id=import_id, page=1, page_size=1,
        role=role, search=search, position=position, status=status, branch=branch,
    )
    if not data.get('import'):
        raise ValueError('Нет загруженных отчётов кассиров')

    cashiers_all: list = []
    page_i = 1
    while True:
        chunk = cashier_analytics(
            import_id=import_id, page=page_i, page_size=200,
            role=role, search=search, position=position, status=status, branch=branch,
        )
        cashiers_all.extend(chunk.get('cashiers') or [])
        if page_i >= int(chunk.get('total_pages') or 1):
            break
        page_i += 1
    cashiers_all.sort(key=lambda z: (-_top_metric_value(z, role), z.get('full_name') or ''))

    s = data.get('summary') or {}
    imp = data.get('import') or {}
    cats = data.get('categories') or []
    bxm = data.get('bxm_stats') or []
    top10 = data.get('bxm_top10') or []

    wb = Workbook()
    head_font = Font(bold=True, color='FFFFFF', name='Calibri', size=11)
    head_fill = PatternFill('solid', fgColor='0F766E')
    thin = Border(
        left=Side(style='thin', color='CBD5E1'),
        right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'),
        bottom=Side(style='thin', color='CBD5E1'),
    )
    zebra = PatternFill('solid', fgColor='F8FAFC')

    def autosize(ws, widths=None, max_w=40):
        if widths:
            for col, w in widths.items():
                ws.column_dimensions[col].width = w
            return
        for idx, col in enumerate(ws.columns, start=1):
            width = 0
            for c in col:
                if c.value is None:
                    continue
                width = max(width, len(str(c.value)))
            ws.column_dimensions[get_column_letter(idx)].width = min(max_w, max(10, width + 2))

    def style_header(ws, ncol: int):
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = f'A1:{get_column_letter(ncol)}{max(1, ws.max_row)}'
        for cell in ws[1]:
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = Alignment(vertical='center', horizontal='center', wrap_text=True)
            cell.border = thin
        ws.row_dimensions[1].height = 22

    def write_table(title: str, headers, rows: list, num_cols=None):
        """One sheet = one clean table. Row 1 headers, data from row 2."""
        ws = wb.create_sheet(title[:31])
        ws.append(headers)
        for row in rows:
            ws.append(list(row))
        ncol = len(headers)
        style_header(ws, ncol)
        num_cols = num_cols or set()
        for r_i, row_cells in enumerate(ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=ncol), start=2):
            for c_i, cell in enumerate(row_cells, start=1):
                cell.border = thin
                cell.alignment = Alignment(vertical='center')
                if r_i % 2 == 0:
                    cell.fill = zebra
                if c_i in num_cols and isinstance(cell.value, (int, float)):
                    cell.number_format = '#,##0.0' if isinstance(cell.value, float) else '#,##0'
                    cell.alignment = Alignment(vertical='center', horizontal='right')
        autosize(ws)
        return ws

    def op_section(name: str) -> str:
        g = _classify_op_group(name or '')
        return {'back': 'БЭК', 'front': 'ФРОНТ'}.get(g, '—')

    # —— Параметры (2 columns) ——
    meta = wb.active
    meta.title = 'Параметры'
    meta.append(['Параметр', 'Значение'])
    for row in [
        ('Период', imp.get('period_label') or ''),
        ('Файл', imp.get('filename') or ''),
        ('Тип выгрузки', kind),
        ('Фильтр роль', role_label),
        ('Фильтр БХМ', branch or 'все'),
        ('Фильтр должность', position or 'все'),
        ('Фильтр статус', status or 'все'),
        ('Поиск', search or ''),
        ('Кассиров', len(cashiers_all)),
        ('Филиалов', len(bxm)),
        ('Видов операций', len(cats)),
        ('Хорошо · 80%+', sum(1 for b in bxm if b.get('load_status') == 'good')),
        ('Норма · 60–79%', sum(1 for b in bxm if b.get('load_status') == 'normal')),
        ('Низкая · ниже 60%', sum(1 for b in bxm if b.get('load_status') == 'low')),
        ('Нет данных', sum(1 for b in bxm if b.get('load_status') == 'unknown')),
        ('Оценка штата', 'Ориентир для проверки. Если нагрузка не посчитана или штат не указан, сокращение не предлагается.'),
    ]:
        meta.append(list(row))
    style_header(meta, 2)
    for r_i, row_cells in enumerate(meta.iter_rows(min_row=2, max_row=meta.max_row, max_col=2), start=2):
        for cell in row_cells:
            cell.border = thin
            cell.alignment = Alignment(vertical='center')
            if r_i % 2 == 0:
                cell.fill = zebra
    autosize(meta, {'A': 28, 'B': 48})

    # —— KPI as ONE row of columns (import-friendly) ——
    kpi_headers = [
        'Период', 'БХМ', 'Роль',
        'Всего_операций', 'БЭК_операций', 'ФРОНТ_операций', 'Доля_БЭК_%', 'Доля_ФРОНТ_%',
        'Кассиров', 'Работают', 'Ср_нагрузка_%',
        'Минут', 'Часов', 'Ср_сек_на_операцию',
        'Активных', 'В_отпуске', 'В_декрете', 'Без_замены',
        'Временные', 'Вакантные', 'С_выговором',
    ]
    kpi_row = [
        imp.get('period_label') or '',
        branch or 'все',
        role_label,
        s.get('operations'),
        s.get('bek_operations'),
        s.get('front_operations'),
        s.get('bek_pct'),
        s.get('front_pct'),
        s.get('cashiers'),
        s.get('working_cashiers'),
        s.get('avg_load_percent'),
        s.get('minutes'),
        s.get('hours'),
        s.get('avg_seconds_per_operation'),
        s.get('active_cashiers'),
        s.get('vacation_cashiers'),
        s.get('maternity_cashiers'),
        s.get('no_replacement_cashiers'),
        s.get('temporary_cashiers'),
        s.get('vacant_positions'),
        s.get('disciplined_cashiers'),
    ]
    if role_q == 'back':
        drop = {'ФРОНТ_операций', 'Доля_ФРОНТ_%'}
        keep = [i for i, h in enumerate(kpi_headers) if h not in drop]
        kpi_headers = [kpi_headers[i] for i in keep]
        kpi_row = [kpi_row[i] for i in keep]
    elif role_q == 'front':
        drop = {'БЭК_операций', 'Доля_БЭК_%'}
        keep = [i for i, h in enumerate(kpi_headers) if h not in drop]
        kpi_headers = [kpi_headers[i] for i in keep]
        kpi_row = [kpi_row[i] for i in keep]

    write_table('KPI', kpi_headers, [kpi_row], num_cols=set(range(4, len(kpi_headers) + 1)))

    def export_staff(b):
        staff = b.get('staff_count')
        return staff if staff not in (None, '', 0, 0.0) else None

    def export_load(b):
        return b.get('avg_load_percent') if b.get('load_measured') else None

    # —— БХМ ——
    if kind in {'bxm', 'all'}:
        if role_q == 'back':
            headers = ['№', 'БХМ', '24/7', 'Операций', 'БЭК', 'Штат', 'Работают', 'Кассиров', 'Нагрузка_%', 'Кассиров_в_нагрузке', 'Оценка', 'Сократить_штат', 'Рекомендация', 'Среднее_на_кассира', 'Доля_%']
            def bxm_tuple(i, b):
                return (
                    i, b['branch_name'], '24/7' if b.get('is_24_7') else '', b['operations'], b.get('bek_operations'),
                    export_staff(b), b.get('working_cashiers'), b['cashiers'],
                    export_load(b), b.get('load_sample'), b.get('load_status_label'), b.get('staff_cut'),
                    b.get('staff_advice'), b.get('avg_per_cashier'), b['pct'],
                )
            num = {1, 4, 5, 6, 7, 8, 9, 10, 12, 14, 15}
        elif role_q == 'front':
            headers = ['№', 'БХМ', '24/7', 'Операций', 'ФРОНТ', 'Штат', 'Работают', 'Кассиров', 'Нагрузка_%', 'Кассиров_в_нагрузке', 'Оценка', 'Сократить_штат', 'Рекомендация', 'Среднее_на_кассира', 'Доля_%']
            def bxm_tuple(i, b):
                return (
                    i, b['branch_name'], '24/7' if b.get('is_24_7') else '', b['operations'], b.get('front_operations'),
                    export_staff(b), b.get('working_cashiers'), b['cashiers'],
                    export_load(b), b.get('load_sample'), b.get('load_status_label'), b.get('staff_cut'),
                    b.get('staff_advice'), b.get('avg_per_cashier'), b['pct'],
                )
            num = {1, 4, 5, 6, 7, 8, 9, 10, 12, 14, 15}
        else:
            headers = ['№', 'БХМ', '24/7', 'Операций', 'БЭК', 'ФРОНТ', 'Штат', 'Работают', 'Кассиров', 'Нагрузка_%', 'Кассиров_в_нагрузке', 'Оценка', 'Сократить_штат', 'Рекомендация', 'Среднее_на_кассира', 'Доля_%']
            def bxm_tuple(i, b):
                return (
                    i, b['branch_name'], '24/7' if b.get('is_24_7') else '', b['operations'],
                    b.get('bek_operations'), b.get('front_operations'),
                    export_staff(b), b.get('working_cashiers'), b['cashiers'],
                    export_load(b), b.get('load_sample'), b.get('load_status_label'), b.get('staff_cut'),
                    b.get('staff_advice'), b.get('avg_per_cashier'), b['pct'],
                )
            num = {1, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 16}
        rows = [bxm_tuple(i, b) for i, b in enumerate(bxm, start=1)]
        write_table('БХМ', headers, rows, num_cols=num)

        write_table(
            'Топ10_БХМ',
            headers,
            [bxm_tuple(i, b) for i, b in enumerate(top10, start=1)],
            num_cols=num,
        )

    # —— Операции ——
    if kind in {'categories', 'all'}:
        write_table(
            'Операции',
            ['№', 'Операция', 'Раздел', 'Количество', 'Минут', 'Часов', 'Доля_%'],
            [
                (
                    i, c.get('name'), op_section(c.get('name') or ''),
                    c.get('count'), c.get('minutes'),
                    round(float(c.get('minutes') or 0) / 60, 1),
                    c.get('pct'),
                )
                for i, c in enumerate(cats, start=1)
            ],
            num_cols={1, 4, 5, 6, 7},
        )

    # —— Кассиры ——
    if kind in {'top', 'all'}:
        def worked_label(t):
            if t.get('branch_reassigned'):
                return t.get('worked_branch_name') or t.get('branch_name') or ''
            return ''

        if role_q == 'back':
            ch = ['№', 'ФИО', 'Таб_номер', 'Таб_сотрудника', 'БХМ', 'Штат_БХМ', 'Ишлаган_БХМ', 'Должность', 'Статус',
                  'БЭК', 'Нагрузка_%', 'Минут', 'Часов', 'Дней_работы', 'Норма_дней']
            def crow(i, t):
                mins = float(t.get('operations_minutes') or 0)
                return (
                    i, t.get('full_name'), t.get('tab_number'), t.get('employee_number'),
                    t.get('branch_name'), t.get('home_branch_name'), worked_label(t), t.get('position'), t.get('hr_status_label'),
                    t.get('bek_count'), t.get('load_percent'),
                    round(mins), round(mins / 60, 1), t.get('days_worked'), t.get('std_days'),
                )
            nset = {1, 10, 11, 12, 13, 14, 15}
        elif role_q == 'front':
            ch = ['№', 'ФИО', 'Таб_номер', 'Таб_сотрудника', 'БХМ', 'Штат_БХМ', 'Ишлаган_БХМ', 'Должность', 'Статус',
                  'ФРОНТ', 'Нагрузка_%', 'Минут', 'Часов', 'Дней_работы', 'Норма_дней']
            def crow(i, t):
                mins = float(t.get('operations_minutes') or 0)
                return (
                    i, t.get('full_name'), t.get('tab_number'), t.get('employee_number'),
                    t.get('branch_name'), t.get('home_branch_name'), worked_label(t), t.get('position'), t.get('hr_status_label'),
                    t.get('front_count'), t.get('load_percent'),
                    round(mins), round(mins / 60, 1), t.get('days_worked'), t.get('std_days'),
                )
            nset = {1, 10, 11, 12, 13, 14, 15}
        else:
            ch = ['№', 'ФИО', 'Таб_номер', 'Таб_сотрудника', 'БХМ', 'Штат_БХМ', 'Ишлаган_БХМ', 'Должность', 'Роль', 'Статус',
                  'Операций', 'БЭК', 'ФРОНТ', 'Нагрузка_%', 'Минут', 'Часов', 'Дней_работы', 'Норма_дней']
            def crow(i, t):
                mins = float(t.get('operations_minutes') or 0)
                role_name = {'back': 'БЭК', 'front': 'ФРОНТ'}.get(t.get('cashier_type') or '', '—')
                return (
                    i, t.get('full_name'), t.get('tab_number'), t.get('employee_number'),
                    t.get('branch_name'), t.get('home_branch_name'), worked_label(t), t.get('position'), role_name, t.get('hr_status_label'),
                    t.get('operations_count'), t.get('bek_count'), t.get('front_count'),
                    t.get('load_percent'), round(mins), round(mins / 60, 1),
                    t.get('days_worked'), t.get('std_days'),
                )
            nset = {1, 11, 12, 13, 14, 15, 16, 17, 18}

        if kind in {'top', 'all'}:
            top_src = data.get('top_cashiers') or cashiers_all[:10]
            write_table('Топ_кассиров', ch, [crow(i, t) for i, t in enumerate(top_src, start=1)], num_cols=nset)
        if kind == 'all':
            write_table('Кассиры', ch, [crow(i, t) for i, t in enumerate(cashiers_all, start=1)], num_cols=nset)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()



def cashier_detail(report_id: int) -> Optional[Dict[str, Any]]:
    """One cashier, computed exactly like in the list (status, replacement, role)."""
    with connect() as c:
        r = c.execute('SELECT import_id FROM cashier_reports WHERE id=%s', (report_id,)).fetchone()
    if not r:
        return None
    info = get_cashier_import(r['import_id'])
    if not info:
        return None
    with connect() as c:
        rows = build_cashier_rows(c, info['id'])

    x = next((z for z in rows if z['id'] == report_id), None)
    if not x:
        return None
    x['filename'] = info.get('filename')
    x['imported_at'] = info.get('imported_at')
    x['period'] = info.get('period')
    x['period_label'] = info.get('period_label')
    return x
