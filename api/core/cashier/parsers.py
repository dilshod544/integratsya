"""Excel and CSV parser for the monthly cashier KPI report."""
from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

from .helpers import (
    BACK_KEYWORDS,
    SUMMARY_KEYWORDS,
    clean_branch_name,
    norm,
    num,
    optional_text,
    parse_hr_status,
    sval,
)

_FIO_HEADER_KEYS = ('ф и ш', 'фиш', 'ф и о', 'фио', 'fish', 'fio', 'f i sh')
# Excel files keep their sheets in this order; the report sheet is found by its header.
_KPI_HEADER_KEYS = _FIO_HEADER_KEYS + ('табел', 'tabel')


def _rows_text(rows: list, limit: int = 30) -> List[str]:
    return [norm(' '.join(str(c or '') for c in r)) for r in rows[:limit]]


def _read_csv(path: Path) -> list:
    raw = path.read_bytes()
    for enc in ('utf-8-sig', 'cp1251'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError('Не удалось определить кодировку CSV. Сохраните файл в UTF-8 или как .xlsx.')
    lines = text.splitlines()
    sample = '\n'.join(lines[:30])
    delimiter = max((';', ',', '\t'), key=sample.count)
    return [tuple(row) for row in csv.reader(lines, delimiter=delimiter)]


def _read_rows(path: Path, header_keys: Tuple[str, ...]) -> list:
    """Rows of the sheet that contains the report header (active sheet preferred)."""
    suffix = path.suffix.lower()
    if suffix == '.csv':
        rows = _read_csv(path)
    elif suffix == '.xls':
        raise ValueError('Старый формат .xls не поддерживается. Откройте файл в Excel и сохраните как .xlsx.')
    else:
        try:
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError):
            raise ValueError('Файл повреждён или не является Excel-файлом (.xlsx).') from None
        try:
            sheets = [wb.active] + [ws for ws in wb.worksheets if ws is not wb.active]
            rows = []
            for ws in sheets:
                if ws is None:
                    continue
                ws_rows = list(ws.iter_rows(values_only=True))
                if any(k in t for t in _rows_text(ws_rows) for k in header_keys):
                    rows = ws_rows
                    break
                if not rows:
                    rows = ws_rows
        finally:
            wb.close()
    if not rows or not any(any(v not in (None, '') for v in r) for r in rows):
        raise ValueError('Файл пуст.')
    return rows


def _classify_op_group(op_name: str) -> str:
    """Classify an operation name into 'back', 'front', or 'summary'."""
    n = norm(op_name)
    if any(kw in n for kw in SUMMARY_KEYWORDS):
        return 'summary'
    if any(kw in n for kw in BACK_KEYWORDS):
        return 'back'
    return 'front'


def _find_header_rows(all_rows: list) -> Tuple[int, int, int]:
    """
    Scan the first 30 rows to find the main header row index (0-based),
    optional sub-header row with 'Сони'/'минутда', and the data start row index.
    Returns (header_idx, sub_header_idx_or_-1, data_start_idx).
    """
    header_idx = None
    for r_idx in range(min(30, len(all_rows))):
        row = all_rows[r_idx]
        row_text = norm(' '.join(str(c or '') for c in row))
        # Look for characteristic FIO/tab column headers
        if any(k in row_text for k in ('ф и ш', 'фиш', 'ф и о', 'фио', 'fish', 'fio', 'табел')):
            header_idx = r_idx
            break

    if header_idx is None:
        header_idx = 1  # fallback: second row

    # Check if the next row is a sub-header (Сони / минутда labels)
    sub_header_idx = -1
    if header_idx + 1 < len(all_rows):
        next_row = all_rows[header_idx + 1]
        next_text = norm(' '.join(str(c or '') for c in next_row))
        if any(w in next_text for w in ('сони', 'минут', 'count', 'minut')):
            sub_header_idx = header_idx + 1

    data_start_idx = sub_header_idx + 1 if sub_header_idx >= 0 else header_idx + 1
    # Skip a possible "totals" row (row 4 in Kassirlar.xlsx which has grand totals)
    if data_start_idx < len(all_rows):
        totals_row = all_rows[data_start_idx]
        non_empty = [v for v in totals_row if v not in (None, '')]
        # If the first non-empty cell is a large integer (>= 1000) it's a totals row
        first_val = non_empty[0] if non_empty else None
        if isinstance(first_val, (int, float)) and first_val >= 1000:
            data_start_idx += 1

    return header_idx, sub_header_idx, data_start_idx


_WORKED_MARKERS = ('ишлаган', 'ishlagan', 'работал', 'фактическ', 'haqiqat', 'хакикат')
_EMPTY_BRANCH = frozenset({'', '-', '—', 'none', 'null', 'nan'})


def _is_worked_branch_header(nh: str) -> bool:
    return any(k in nh for k in _WORKED_MARKERS)


def _is_branch_code_header(nh: str) -> bool:
    return any(k in nh for k in ('локал', 'lokal', 'local', 'мфо', 'mfo', 'код', 'kod', 'code'))


def _is_branch_name_header(nh: str) -> bool:
    return any(k in nh for k in ('бхм', 'bxm', 'bhm', 'филиал', 'номи', 'nomi', 'наименован', 'name'))


def _header_key(header_row, sub_row, idx: int) -> str:
    parts = []
    for row in (header_row, sub_row):
        if idx < len(row):
            parts.append(sval(row[idx]))
    return norm(' '.join(parts)).replace(' ', '')


def _detect_worked_branch_columns(fixed: dict, header_row, sub_row) -> None:
    """Columns after «Штат»: worked local code, then worked BXM name.

    Old files have neither column. A second «Локал код» / «БХМ номи» after штат
    is treated as the worked branch, so the first pair stays the home branch.
    """
    staff_idx = fixed.get('staff')
    if staff_idx is None:
        return
    n_cols = max(len(header_row), len(sub_row))
    assigned = {v for v in fixed.values() if v is not None}
    # New columns sit between штат and the workload columns. Do not scan into operations.
    stop_at = min(
        [i for i in (fixed.get('load'), fixed.get('std_days'), fixed.get('days')) if i is not None]
        or [n_cols]
    )
    if fixed.get('worked_bcode') is None or fixed.get('worked_bname') is None:
        for idx in range(staff_idx + 1, stop_at):
            if idx in assigned:
                continue
            nh = _header_key(header_row, sub_row, idx)
            if not nh:
                continue
            if fixed.get('worked_bcode') is None and _is_branch_code_header(nh) and not _is_branch_name_header(nh):
                fixed['worked_bcode'] = idx
                assigned.add(idx)
            elif fixed.get('worked_bname') is None and _is_branch_name_header(nh):
                fixed['worked_bname'] = idx
                assigned.add(idx)
            if fixed.get('worked_bcode') is not None and fixed.get('worked_bname') is not None:
                break
    # User layout: the two columns immediately after штат, even if the header
    # is only on the left cell of a merged «ходим ишлаган» group.
    if fixed.get('worked_bcode') is None and fixed.get('worked_bname') is None:
        code_idx, name_idx = staff_idx + 1, staff_idx + 2
        if name_idx < n_cols and code_idx not in assigned and name_idx not in assigned:
            code_h = _header_key(header_row, sub_row, code_idx)
            name_h = _header_key(header_row, sub_row, name_idx)
            group_h = _header_key(header_row, sub_row, staff_idx)
            looks_worked = (
                _is_worked_branch_header(code_h) or _is_worked_branch_header(name_h)
                or _is_worked_branch_header(group_h)
                or (_is_branch_code_header(code_h) and _is_branch_name_header(name_h))
            )
            if looks_worked:
                fixed['worked_bcode'] = code_idx
                fixed['worked_bname'] = name_idx


def _branch_label(code: str, name: str) -> str:
    code = (code or '').strip()
    name = (name or '').strip()
    if code and name:
        return f"{code} - {name}"
    return name or code


def _branch_cell(value) -> str:
    text = sval(value).strip()
    return '' if text.lower() in _EMPTY_BRANCH else text


def _apply_worked_branch(records: list) -> None:
    """Operations and load belong to the BXM where the cashier actually worked.

    Empty worked code and worked name mean the cashier did not move: branch stays
    the home (штат) branch. Штат itself stays on the home branch.
    """
    catalog = {}
    for r in records:
        code = (r.get('home_branch_code') or '').strip()
        if code and r.get('home_branch_name'):
            catalog.setdefault(code, r['home_branch_name'])

    for r in records:
        worked_code = (r.get('worked_branch_code') or '').strip()
        worked_name = (r.get('worked_branch_name') or '').strip()
        if not worked_code and not worked_name:
            r['worked_branch_code'] = None
            r['worked_branch_name'] = None
            r['branch_reassigned'] = False
            continue
        if worked_code and worked_code in catalog:
            label = catalog[worked_code]
        else:
            # worked_branch_name may already be "code - name" from the row builder
            raw_name = worked_name
            if worked_code and raw_name.startswith(worked_code):
                raw_name = raw_name[len(worked_code):].lstrip(' -')
            label = _branch_label(worked_code, raw_name or worked_name)
        r['worked_branch_code'] = worked_code or None
        r['worked_branch_name'] = label
        r['branch_code'] = worked_code or r.get('home_branch_code')
        r['branch_name'] = label or r.get('home_branch_name') or ''
        home_code = (r.get('home_branch_code') or '').strip()
        home_name = clean_branch_name(r.get('home_branch_name') or '')
        same = bool(
            (worked_code and home_code and worked_code == home_code)
            or (home_name and clean_branch_name(label) == home_name)
        )
        r['branch_reassigned'] = bool(label) and not same


def _build_op_column_map(all_rows: list, header_idx: int, sub_header_idx: int) -> Dict[str, Any]:
    """Build a mapping of operation columns from the multi-row header."""
    header_row = all_rows[header_idx]
    sub_row = all_rows[sub_header_idx] if sub_header_idx >= 0 else [None] * len(header_row)

    n_cols = max(len(header_row), len(sub_row))
    header_row = list(header_row) + [None] * (n_cols - len(header_row))
    sub_row = list(sub_row) + [None] * (n_cols - len(sub_row))

    cur_group = ''
    col_label = [''] * n_cols  # final label for each column
    col_is_soni = [False] * n_cols
    col_is_minut = [False] * n_cols

    for idx in range(n_cols):
        hv = sval(header_row[idx])
        sv = sval(sub_row[idx])
        ns = norm(sv)

        if hv:
            cur_group = hv
        col_label[idx] = cur_group

        if 'сони' in ns or 'count' in ns or ('soni' in ns and 'ish' not in ns):
            col_is_soni[idx] = True
        if 'минут' in ns or 'minut' in ns:
            col_is_minut[idx] = True

    # Fixed columns (name, branch, days…) all sit left of the first operation column;
    # scanning further would match words inside operation names ("Купюра санаш").
    first_soni = next((i for i in range(n_cols) if col_is_soni[i]), n_cols)

    fixed = {}
    for idx, hv in enumerate(header_row[:first_soni]):
        hv_s = sval(hv)
        nh = norm(hv_s).replace(' ', '')
        if not nh:
            continue

        if '№' in hv_s or nh in ('', 'nomer', '№') and idx == 0:
            fixed.setdefault('num', idx)
        elif any(k in nh for k in ('табел', 'tabel')):
            fixed.setdefault('tab', idx)
        elif any(k in nh for k in ('лавозим', 'lavozim', 'должность', 'position')):
            fixed.setdefault('pos', idx)
        elif any(k in nh for k in _FIO_HEADER_KEYS):
            fixed.setdefault('fio', idx)
        elif any(k in nh for k in ('изох', 'izox', 'примечание', 'note', 'статус')):
            fixed.setdefault('note', idx)
        elif _is_worked_branch_header(nh) and _is_branch_code_header(nh):
            fixed.setdefault('worked_bcode', idx)
        elif _is_worked_branch_header(nh) and _is_branch_name_header(nh):
            fixed.setdefault('worked_bname', idx)
        elif any(k in nh for k in ('локалкод', 'мфо', 'mfo', 'кодфилиал', 'localcod')):
            fixed.setdefault('bcode', idx)
        elif any(k in nh for k in ('бхмноми', 'bhm', 'филиалноми', 'наименованиефилиал', 'bhmnomi')):
            fixed.setdefault('bname', idx)
        elif any(k in nh for k in (
            'штатларисони', 'штатларсони', 'shtatlarsoni', 'shtatlasoni',
            'штатсони', 'shtatsoni', 'штатлари', 'shtatlari',
        )):
            # «Штатлари сони» — approved headcount for the branch (same on every row)
            fixed.setdefault('staff', idx)
        elif any(k in nh for k in ('интизомий', 'jazoturi', 'jazatur', 'жазотури', 'jazoning', 'intizomiy', 'жазо', 'jazo', 'тур')):
            fixed.setdefault('disc_type', idx)
        elif any(k in nh for k in ('сана', 'sana', 'буйрук', 'buyruq', 'приказ', 'дата')):
            fixed.setdefault('disc_date_order', idx)
        elif any(k in nh for k in ('сабаб', 'sabab', 'причина')):
            fixed.setdefault('disc_reason', idx)
        elif any(k in nh for k in ('юклама', 'yuklama', 'хажми', 'hazmi')):
            fixed.setdefault('load', idx)
        elif any(k in nh for k in ('ишкуни', 'ishkuni')) and 'ишлаган' not in nh and 'ishlagan' not in nh:
            fixed.setdefault('std_days', idx)
        elif any(k in nh for k in ('ишлагакуни', 'ишлаганкуни', 'ishlagankuni', 'ishlagan')):
            fixed.setdefault('days', idx)

    # Worked-branch columns must be recognised before discipline is guessed by position,
    # otherwise a repeated «Локал код» after штат would be read as a reprimand.
    _detect_worked_branch_columns(fixed, header_row, sub_row)

    # Positional auto-resolution if discipline columns are between bname and load
    # Exclude already-recognised columns (e.g. «Штатлари сони» = staff) so headcount
    # is never mistaken for a disciplinary reprimand.
    bname_idx = fixed.get('bname')
    load_idx = fixed.get('load')

    if bname_idx is not None and load_idx is not None and load_idx > bname_idx + 1:
        assigned = {v for v in fixed.values() if v is not None}
        between_cols = [c for c in range(bname_idx + 1, load_idx) if c not in assigned]
        if len(between_cols) >= 3:
            fixed.setdefault('disc_type', between_cols[0])
            fixed.setdefault('disc_date_order', between_cols[1])
            fixed.setdefault('disc_reason', between_cols[2])

    # No positional guessing: a column that is not recognised by its header stays
    # unread, so a changed layout is rejected instead of silently mixing columns.
    if 0 not in fixed.values():
        fixed.setdefault('num', 0)
    for key in ('num', 'tab', 'pos', 'fio', 'note', 'bcode', 'bname', 'staff',
                'worked_bcode', 'worked_bname', 'disc_type',
                'disc_date_order', 'disc_reason', 'load', 'std_days', 'days'):
        fixed.setdefault(key, None)

    ops = []
    bek_total_cnt = None
    bek_total_min = None
    front_total_cnt = None
    front_total_min = None

    first_op_col = max([v for v in fixed.values() if v is not None], default=-1) + 1
    i = first_op_col
    while i < n_cols:
        label = col_label[i]
        n_label = norm(label)

        if any(k in n_label for k in ('жами бек офис', 'jami bek ofis', 'жами бек', 'jami bek')):
            if col_is_soni[i]:
                bek_total_cnt = i
            elif col_is_minut[i]:
                bek_total_min = i
            if i + 1 < n_cols and col_is_minut[i + 1] and norm(col_label[i + 1]) == n_label:
                if bek_total_cnt is None:
                    bek_total_cnt = i
                bek_total_min = i + 1
                i += 2
                continue
        elif any(k in n_label for k in ('жами фронт офис', 'jami front ofis', 'жами фронт', 'jami front')):
            if col_is_soni[i]:
                front_total_cnt = i
            elif col_is_minut[i]:
                front_total_min = i
            if i + 1 < n_cols and col_is_minut[i + 1] and norm(col_label[i + 1]) == n_label:
                if front_total_cnt is None:
                    front_total_cnt = i
                front_total_min = i + 1
                i += 2
                continue

        if label and col_is_soni[i] and not any(k in n_label for k in ('жами', 'jami')):
            cnt_col = i
            min_col = i + 1 if (i + 1 < n_cols and col_is_minut[i + 1]) else None
            group = _classify_op_group(label)
            ops.append({
                'name': label,
                'group': group,
                'cnt_col': cnt_col,
                'min_col': min_col,
            })
            i += 2 if min_col is not None else 1
            continue

        i += 1

    fixed['bek_total_cnt'] = bek_total_cnt
    fixed['bek_total_min'] = bek_total_min
    fixed['front_total_cnt'] = front_total_cnt
    fixed['front_total_min'] = front_total_min

    return {'fixed': fixed, 'ops': ops}


def parse_cashiers_xlsx(path: str | Path) -> dict:
    """Parse KPI Excel report. Returns dict with 'records' list and metadata."""
    all_rows = _read_rows(Path(path), _KPI_HEADER_KEYS)

    header_idx, sub_header_idx, data_start_idx = _find_header_rows(all_rows)
    col_map = _build_op_column_map(all_rows, header_idx, sub_header_idx)
    fx = col_map['fixed']
    ops_def = col_map['ops']

    missing = []
    if fx['fio'] is None:
        missing.append('«Ф.И.Ш»')
    if fx['pos'] is None:
        missing.append('«Лавозим»')
    if fx['bname'] is None and fx['bcode'] is None:
        missing.append('«БХМ номи» или «Локал код»')
    if not ops_def and fx.get('bek_total_cnt') is None and fx.get('front_total_cnt') is None:
        missing.append('колонки операций («Сони» / «минутда»)')
    if missing:
        raise ValueError(
            'Файл не похож на месячный отчёт KPI кассиров: не найдены колонки '
            + ', '.join(missing)
            + f' (строка шапки {header_idx + 1}). Проверьте, что загружается итоговый отчёт '
            'в том же формате, что и предыдущие месяцы.'
        )

    records = []
    errors = []
    SKIP_NAMES = frozenset({
        'жами', 'итого', 'total', 'всего', 'сони', 'минут',
        'фиш', 'фио', 'ф и ш', 'ф и о', 'жами сони',
    })
    SKIP_TABS = frozenset({'жами', 'итого', 'total', 'всего', 'номер', '№'})

    for rn in range(data_start_idx, len(all_rows)):
        row = all_rows[rn]
        if not row or not any(v not in (None, '') for v in row):
            continue

        def get(col_idx):
            if col_idx is None or col_idx >= len(row):
                return None
            return row[col_idx]

        name = sval(get(fx['fio']))
        tab_num = sval(get(fx['tab'])) or sval(get(fx['num']))
        pos = sval(get(fx['pos']))
        note = sval(get(fx['note'])) if fx.get('note') is not None else ''
        bcode = _branch_cell(get(fx['bcode'])) if fx.get('bcode') is not None else ''
        bname = _branch_cell(get(fx['bname'])) if fx.get('bname') is not None else ''
        worked_bcode = _branch_cell(get(fx['worked_bcode'])) if fx.get('worked_bcode') is not None else ''
        worked_bname = _branch_cell(get(fx['worked_bname'])) if fx.get('worked_bname') is not None else ''
        staff_raw = num(get(fx['staff'])) if fx.get('staff') is not None else 0.0
        staff_count = int(round(staff_raw)) if staff_raw > 0 else 0

        n_name = norm(name).replace(' ', '')
        n_tab = norm(tab_num).replace(' ', '')
        if n_name in SKIP_NAMES or n_tab in SKIP_TABS:
            continue
        if not name or name in ('-', '—', 'None', 'null', 'nan'):
            continue
        if re.match(r'^\d+$', name):
            continue

        load_raw = num(get(fx['load']))
        if 0 < load_raw <= 1.0:
            load_pct = round(load_raw * 100, 1)
        else:
            load_pct = round(load_raw, 1)

        std_days = num(get(fx.get('std_days')))
        days_worked = num(get(fx['days'])) or std_days

        branch_str = _branch_label(bcode, bname)

        hr = parse_hr_status(note, pos, name)

        metrics = {}
        bek_ops_cnt = 0.0
        bek_ops_min = 0.0
        front_ops_cnt = 0.0
        front_ops_min = 0.0

        for op in ops_def:
            cnt = num(get(op['cnt_col']))
            mins = num(get(op['min_col'])) if op['min_col'] is not None else 0.0
            op_name = op['name']
            metrics[op_name] = {'count': cnt, 'minutes': mins}
            if op['group'] == 'back':
                bek_ops_cnt += cnt
                bek_ops_min += mins
            elif op['group'] == 'front':
                front_ops_cnt += cnt
                front_ops_min += mins

        bek_cnt_raw = num(get(fx.get('bek_total_cnt')))
        bek_min_raw = num(get(fx.get('bek_total_min')))
        front_cnt_raw = num(get(fx.get('front_total_cnt')))
        front_min_raw = num(get(fx.get('front_total_min')))

        bek_count = bek_cnt_raw if bek_cnt_raw > 0 else bek_ops_cnt
        bek_minutes = bek_min_raw if bek_min_raw > 0 else bek_ops_min
        front_count = front_cnt_raw if front_cnt_raw > 0 else front_ops_cnt
        front_minutes = front_min_raw if front_min_raw > 0 else front_ops_min

        ops_count = bek_count + front_count
        ops_minutes = bek_minutes + front_minutes

        computed_load = 0.0
        load_denom = std_days or days_worked
        if load_denom > 0 and ops_minutes > 0:
            computed_load = round((ops_minutes / (load_denom * 480)) * 100, 1)
        if load_pct == 0 and computed_load:
            load_pct = computed_load
        load_difference = round(abs(load_pct - computed_load), 1) if load_pct and computed_load else 0.0

        disc_type = optional_text(get(fx.get('disc_type')))
        disc_date_order = optional_text(get(fx.get('disc_date_order')))
        disc_reason = optional_text(get(fx.get('disc_reason')))

        rec = {
            'full_name': name,
            'tab_number': tab_num,
            'position': pos,
            'days_worked': days_worked,
            'std_days': std_days,
            'branch_name': branch_str,
            'branch_code': bcode or None,
            'home_branch_name': branch_str,
            'home_branch_code': bcode or None,
            'worked_branch_name': worked_bname or None,
            'worked_branch_code': worked_bcode or None,
            'branch_reassigned': False,
            'staff_count': staff_count,
            'raw_note': note,
            'hr_status_code': hr['status_code'],
            'hr_status_label': hr['status_label'],
            'has_replacement': hr['has_replacement'],
            'replacing_full_name': None,
            'replaced_by_full_name': None,
            'operations_count': ops_count,
            'operations_minutes': ops_minutes,
            'bek_count': bek_count,
            'bek_minutes': bek_minutes,
            'front_count': front_count,
            'front_minutes': front_minutes,
            'load_percent': load_pct,
            'load_difference': load_difference,
            'employee_number': sval(get(fx['num'])),
            'metrics': metrics,
            'discipline_type': disc_type or None,
            'discipline_date_order': disc_date_order or None,
            'discipline_reason': disc_reason or None,
        }
        records.append(rec)

    if not records:
        raise ValueError(
            f'После строки шапки {header_idx + 1} не найдено валидных строк кассиров.'
        )

    def _empty_seat(r: dict) -> bool:
        return r.get('hr_status_code') in ('maternity', 'vacation') and float(r.get('operations_count') or 0) <= 0

    # Adjacent correlation (вакт. directly above empty-seat декрет/мехнат.тат.)
    for i in range(len(records) - 1):
        r_curr = records[i]
        r_next = records[i + 1]
        if (r_curr['hr_status_code'] == 'temporary'
                and _empty_seat(r_next)
                and not r_curr.get('replacing_full_name')
                and not r_next.get('replaced_by_full_name')):
            r_curr['replacing_full_name'] = r_next['full_name']
            r_next['replaced_by_full_name'] = r_curr['full_name']
            r_next['has_replacement'] = 1
            r_curr['hr_status_label'] = f"🟡 Временный (замещает {r_next['full_name']})"
            if r_next['hr_status_code'] == 'maternity':
                r_next['hr_status_label'] = f"🟣 В декрете (замещает {r_curr['full_name']})"
            elif r_next['hr_status_code'] == 'vacation':
                r_next['hr_status_label'] = f"🔵 В отпуске (замещает {r_curr['full_name']})"

    # Filial-group correlation
    branch_groups: dict[str, list] = {}
    for r in records:
        b_key = r.get('branch_name') or 'Default'
        branch_groups.setdefault(b_key, []).append(r)

    for b_key, b_recs in branch_groups.items():
        unmatched_temps = [r for r in b_recs if r['hr_status_code'] == 'temporary' and not r.get('replacing_full_name')]
        unmatched_absents = [r for r in b_recs if _empty_seat(r) and not r.get('replaced_by_full_name')]
        for temp_r, abs_r in zip(unmatched_temps, unmatched_absents):
            temp_r['replacing_full_name'] = abs_r['full_name']
            abs_r['replaced_by_full_name'] = temp_r['full_name']
            abs_r['has_replacement'] = 1
            temp_r['hr_status_label'] = f"🟡 Временный (замещает {abs_r['full_name']})"
            if abs_r['hr_status_code'] == 'maternity':
                abs_r['hr_status_label'] = f"🟣 В декрете (замещает {temp_r['full_name']})"
            elif abs_r['hr_status_code'] == 'vacation':
                abs_r['hr_status_label'] = f"🔵 В отпуске (замещает {temp_r['full_name']})"

        for abs_r in b_recs:
            if not _empty_seat(abs_r) or abs_r.get('replaced_by_full_name'):
                continue
            abs_r['has_replacement'] = 0
            if abs_r['hr_status_code'] == 'maternity':
                abs_r['hr_status_label'] = '🟣 В декрете (без замены!)'
            elif abs_r['hr_status_code'] == 'vacation':
                abs_r['hr_status_label'] = '🔵 В отпуске (без замены!)'

    # Pair replacements on the home branch first, then move ops/load to the worked BXM.
    _apply_worked_branch(records)

    return {
        'records': records,
        'errors': errors,
        'header_rows': [header_idx + 1, sub_header_idx + 1 if sub_header_idx >= 0 else header_idx + 1],
        'columns': [op['name'] for op in ops_def],
    }
