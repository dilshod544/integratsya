"""BXM Excel export must carry the same load, staff advice and worked branch as the screen."""
from io import BytesIO

from openpyxl import load_workbook

from api.core.cashier import repository
from api.core.cashier.analytics import export_cashier_analytics_xlsx
from api.core.cashier.parsers import parse_cashiers_xlsx
from tests.test_cashier_worked_branch import _person, _write


def _sheet(wb, name):
    ws = wb[name]
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    rows = [dict(zip(headers, row)) for row in ws.iter_rows(min_row=2, values_only=True)]
    return headers, rows


def test_bxm_export_includes_load_advice_and_worked_branch(pg_db, tmp_path):
    path = _write(tmp_path / 'kpi.xlsx', [
        _person(1, '100', 'TESTOVA ANNA', '11001', 'Барҳаёт БХМ', 4, '11088', 'Бунёдкор БХМ', 40, 120),
        _person(2, '101', 'TESTOVA MALIKA', '11088', 'Бунёдкор БХМ', 6, None, None, 20, 90),
        _person(3, '102', 'TESTOV ANVAR', '11001', 'Барҳаёт БХМ', 4, None, None, 15, 40),
    ])
    saved = repository.save_cashier_import('kpi.xlsx', parse_cashiers_xlsx(path), '2026-09')
    wb = load_workbook(BytesIO(export_cashier_analytics_xlsx(kind='all', import_id=saved['import_id'])))

    meta = {row[0]: row[1] for row in wb['Параметры'].iter_rows(min_row=2, values_only=True)}
    assert meta['Хорошо · 80%+'] == 1
    assert meta['Низкая · ниже 60%'] == 1

    headers, rows = _sheet(wb, 'БХМ')
    assert 'Оценка' in headers and 'Рекомендация' in headers and 'Кассиров_в_нагрузке' in headers
    by_name = {r['БХМ']: r for r in rows}
    bunyod = by_name['Бунёдкор БХМ']
    assert bunyod['Штат'] == 6
    assert bunyod['Нагрузка_%'] == 105
    assert bunyod['Оценка'] == 'Хорошо'
    assert bunyod['Сократить_штат'] is None
    assert 'Сокращение штата не предлагается' in bunyod['Рекомендация']

    home = by_name['Барҳаёт БХМ']
    assert home['Штат'] == 4
    assert home['Нагрузка_%'] == 40
    assert home['Оценка'] == 'Низкая'
    assert home['Сократить_штат'] == 3

    _, cashiers = _sheet(wb, 'Кассиры')
    moved = next(r for r in cashiers if r['ФИО'] == 'TESTOVA ANNA')
    assert moved['БХМ'] == 'Бунёдкор БХМ'
    assert moved['Штат_БХМ'] == 'Барҳаёт БХМ'
    assert moved['Ишлаган_БХМ'] == 'Бунёдкор БХМ'
