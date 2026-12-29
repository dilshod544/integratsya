"""Cashiers who worked in another BXM must count there, not at their staff branch."""
from __future__ import annotations

import openpyxl

from api.core.cashier import repository
from api.core.cashier.analytics import _bxm_stats, build_cashier_rows, staff_slots_by_branch
from api.core.cashier.parsers import parse_cashiers_xlsx
from api.core.db import connect

HEADER = [
    '№', 'Табел рақами', 'Лавозим', 'Ф.И.Ш', 'Изох', 'Локал код', 'БХМ номи',
    'Штатлари сони', 'Ходим ишлаган локал коди', 'Ходим ишлаган БХМ номи',
    'Интизомий жазо тури', 'Сана ва буйруқ рақами', 'Интизомий жазо сабаблари',
    'Кассир иш хажми (юклама)', 'Иш куни', 'Ишлаган куни',
    'Купюра санаш', None,
]
SUB = [None] * 16 + ['Сони', 'минутда']


def _write(path, people):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEADER)
    ws.append(SUB)
    for row in people:
        ws.append(row)
    wb.save(path)
    return path


def _person(num, tab, name, code, branch, staff, worked_code, worked_name, ops, load):
    return [
        num, tab, 'Universal kassir', name, None, code, branch, staff,
        worked_code, worked_name, None, None, None, load, 22, 22, ops, ops * 2,
    ]


def test_empty_worked_columns_keep_home_branch(tmp_path):
    path = _write(tmp_path / 'kpi.xlsx', [
        _person(1, '100', 'TESTOVA ANNA', '11001', 'Барҳаёт БХМ', 4, None, None, 10, 80),
    ])
    rec = parse_cashiers_xlsx(path)['records'][0]
    assert rec['branch_name'] == '11001 - Барҳаёт БХМ'
    assert rec['home_branch_name'] == '11001 - Барҳаёт БХМ'
    assert rec['branch_reassigned'] is False
    assert rec['worked_branch_name'] is None


def test_worked_branch_moves_cashier_and_keeps_home_staff(tmp_path):
    path = _write(tmp_path / 'kpi.xlsx', [
        _person(1, '100', 'TESTOVA ANNA', '11001', 'Барҳаёт БХМ', 4, '11088', 'Бунёдкор БХМ', 40, 120),
        _person(2, '101', 'TESTOVA MALIKA', '11088', 'Бунёдкор БХМ', 6, None, None, 20, 90),
        _person(3, '102', 'TESTOV ANVAR', '11001', 'Барҳаёт БХМ', 4, None, '', 15, 70),
    ])
    recs = {r['full_name']: r for r in parse_cashiers_xlsx(path)['records']}
    moved = recs['TESTOVA ANNA']
    assert moved['home_branch_name'] == '11001 - Барҳаёт БХМ'
    assert moved['branch_name'] == '11088 - Бунёдкор БХМ'
    assert moved['branch_code'] == '11088'
    assert moved['branch_reassigned'] is True
    assert moved['staff_count'] == 4
    assert moved['operations_count'] == 40
    assert recs['TESTOVA MALIKA']['branch_name'] == '11088 - Бунёдкор БХМ'
    assert recs['TESTOV ANVAR']['branch_reassigned'] is False


def test_old_file_without_new_columns_still_imports(tmp_path):
    from tests.test_cashier_import_robustness import _kpi_rows, _write_xlsx
    rec = parse_cashiers_xlsx(_write_xlsx(tmp_path / 'old.xlsx', _kpi_rows()))['records'][0]
    assert rec['branch_name'] == '11088 - Бунёдкор БХМ'
    assert rec['home_branch_name'] == rec['branch_name']
    assert rec['branch_reassigned'] is False


def test_import_counts_operations_and_load_at_worked_branch(pg_db, tmp_path):
    path = _write(tmp_path / 'kpi.xlsx', [
        _person(1, '100', 'TESTOVA ANNA', '11001', 'Барҳаёт БХМ', 4, '11088', 'Бунёдкор БХМ', 40, 120),
        _person(2, '101', 'TESTOVA MALIKA', '11088', 'Бунёдкор БХМ', 6, None, None, 20, 90),
        _person(3, '102', 'TESTOV ANVAR', '11001', 'Барҳаёт БХМ', 4, None, None, 15, 70),
    ])
    parsed = parse_cashiers_xlsx(path)
    saved = repository.save_cashier_import('kpi.xlsx', parsed, '2026-09')
    with connect() as conn:
        rows = build_cashier_rows(conn, saved['import_id'])
    by_branch = {}
    for row in rows:
        by_branch.setdefault(row['branch_name'], []).append(row)
    assert {r['full_name'] for r in by_branch['Бунёдкор БХМ']} == {'TESTOVA ANNA', 'TESTOVA MALIKA'}
    assert {r['full_name'] for r in by_branch['Барҳаёт БХМ']} == {'TESTOV ANVAR'}

    staff = staff_slots_by_branch(rows)
    assert staff['Барҳаёт БХМ'] == 4
    assert staff['Бунёдкор БХМ'] == 6

    stats = {s['branch_name']: s for s in _bxm_stats(rows, staff_by_branch=staff)}
    assert stats['Бунёдкор БХМ']['operations'] == 60
    assert stats['Барҳаёт БХМ']['operations'] == 15
    assert stats['Бунёдкор БХМ']['staff_count'] == 6
    assert stats['Барҳаёт БХМ']['staff_count'] == 4
    assert stats['Бунёдкор БХМ']['avg_load_percent'] == 105.0  # (120+90)/2
    assert stats['Барҳаёт БХМ']['avg_load_percent'] == 70.0
