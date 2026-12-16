"""Unit tests for refactored cashier analytics modules."""
from __future__ import annotations

import pytest

from api.core.cashier.helpers import clean_branch_name, norm, num, parse_hr_status, sval
from api.core.cashier.analytics import (
    _build_top_lists,
    _bxm_stats,
    _top_metric_value,
    apply_replacement_pairing,
    cashier_role,
    infer_absent_roles,
    is_uncovered_absence,
    pick_branch_staff_count,
    refresh_status_labels,
    staff_slots_by_branch,
    total_staff_slots,
    _enrich,
)
from api.core.cashier.parsers import _classify_op_group


def test_helpers_normalization():
    assert norm("  Ф.И.Ш  ") == "ф и ш"
    assert norm("Қабул") == "кабул"
    assert num("123,45") == 123.45
    assert num(" - ") == 0.0
    assert sval("  'test'  ") == "test"


def test_clean_branch_name():
    raw = '00123 - "O\'zsanoatqurilishbank" ATB Yunusobod BXM'
    cleaned = clean_branch_name(raw)
    assert "00123" not in cleaned
    assert "O'zsanoatqurilishbank" not in cleaned
    assert "Yunusobod" in cleaned


def test_parse_hr_status():
    st_vacant = parse_hr_status("вакант ставка")
    assert st_vacant["status_code"] == "vacant"

    st_dekret = parse_hr_status("декрет татили")
    assert st_dekret["status_code"] == "maternity"

    st_active = parse_hr_status("ишламокда")
    assert st_active["status_code"] == "active"


def test_cashier_role():
    assert cashier_role({"bek_count": 10, "front_count": 50}) == "front"
    assert cashier_role({"bek_count": 50, "front_count": 10}) == "back"
    assert cashier_role({"bek_count": 0, "front_count": 0}) is None


def test_enrich_uses_excel_load_and_std_days():
    row = {
        "operations_count": 100,
        "operations_minutes": 480,
        "days_worked": 23,
        "std_days": 22,
        "bek_count": 70,
        "front_count": 30,
        "load_percent": 85.5,
        "load_difference": 1.2,
        "employee_number": "42",
        "metrics_json": "{}",
        "branch_name": "",
    }
    enriched, _ = _enrich(row)
    assert enriched["load_percent"] == 85.5
    assert enriched["days_worked_pct"] == 104.5
    assert enriched["bek_pct"] == 70.0
    assert enriched["front_pct"] == 30.0
    assert enriched["employee_number"] == "42"
    assert "efficiency_score" not in enriched


def test_enrich_recomputes_load_when_missing():
    row = {
        "operations_count": 10,
        "operations_minutes": 240,
        "days_worked": 10,
        "std_days": 22,
        "bek_count": 10,
        "front_count": 0,
        "load_percent": 0,
        "metrics_json": "{}",
        "branch_name": "",
    }
    enriched, _ = _enrich(row)
    # 240 / (22 * 480) * 100 = 2.3
    assert enriched["load_percent"] == 2.3


def test_classify_op_group():
    assert _classify_op_group("Банкоматга пул қўйиш") == "back"
    assert _classify_op_group("Пластик карта тарқатиш") == "front"
    assert _classify_op_group("Жами БЕК") == "summary"






def test_top_metric_value_by_role():
    row = {"operations_count": 100, "bek_count": 70, "front_count": 30}
    assert _top_metric_value(row, None) == 100
    assert _top_metric_value(row, "back") == 70
    assert _top_metric_value(row, "front") == 30


def test_build_top_lists_role_aware():
    rows = [
        {"full_name": "A", "position": "Universal kassir", "operations_count": 100, "bek_count": 90, "front_count": 10},
        {"full_name": "B", "position": "Universal kassir", "operations_count": 80, "bek_count": 20, "front_count": 60},
        {"full_name": "C", "position": "Nazoratchi kassir", "operations_count": 50, "bek_count": 50, "front_count": 0},
        {"full_name": "D", "position": "Universal kassir", "operations_count": 0, "bek_count": 0, "front_count": 0},
    ]
    top_all, by_pos = _build_top_lists(rows, None)
    assert [x["full_name"] for x in top_all] == ["A", "B", "C"]

    top_front, _ = _build_top_lists(rows, "front")
    assert [x["full_name"] for x in top_front] == ["B", "A"]

    top_back, by_pos_back = _build_top_lists(rows, "back")
    assert [x["full_name"] for x in top_back] == ["A", "C", "B"]
    assert [x["full_name"] for x in by_pos_back["Universal kassir"]] == ["A", "B"]


def test_uncovered_absence_requires_empty_seat():
    empty = {
        "hr_status_code": "maternity",
        "operations_count": 0,
        "has_replacement": 0,
        "replaced_by_full_name": None,
    }
    worked = {
        "hr_status_code": "vacation",
        "operations_count": 11090,
        "has_replacement": 0,
        "replaced_by_full_name": None,
    }
    covered = {
        "hr_status_code": "maternity",
        "operations_count": 0,
        "has_replacement": 1,
        "replaced_by_full_name": "TEMP",
    }
    assert is_uncovered_absence(empty) is True
    assert is_uncovered_absence(worked) is False
    assert is_uncovered_absence(covered) is False


def test_replacement_pairing_skips_working_leave():
    rows = [
        {"id": 1, "full_name": "TEMP A", "hr_status_code": "temporary",
         "operations_count": 100, "branch_name": "BXM-1", "position": "Kassir"},
        {"id": 2, "full_name": "LEAVE WORKED", "hr_status_code": "vacation",
         "operations_count": 5000, "branch_name": "BXM-1", "position": "Kassir"},
        {"id": 3, "full_name": "DEKRET EMPTY", "hr_status_code": "maternity",
         "operations_count": 0, "branch_name": "BXM-1", "position": "Kassir"},
        {"id": 4, "full_name": "DEKRET NO TEMP", "hr_status_code": "maternity",
         "operations_count": 0, "branch_name": "BXM-2", "position": "Kassir"},
    ]
    apply_replacement_pairing(rows)
    by_name = {r["full_name"]: r for r in rows}
    assert by_name["TEMP A"]["replacing_full_name"] == "DEKRET EMPTY"
    assert by_name["DEKRET EMPTY"]["has_replacement"] == 1
    assert by_name["LEAVE WORKED"]["has_replacement"] == 0
    assert is_uncovered_absence(by_name["LEAVE WORKED"]) is False
    assert is_uncovered_absence(by_name["DEKRET EMPTY"]) is False
    assert is_uncovered_absence(by_name["DEKRET NO TEMP"]) is True


def test_infer_absent_roles_from_replacement():
    rows = [
        {"id": 1, "full_name": "TEMP BEK", "hr_status_code": "temporary", "operations_count": 100,
         "cashier_type": "back", "branch_name": "BXM-1", "position": "Kassir"},
        {"id": 2, "full_name": "DEKRET A", "hr_status_code": "maternity", "operations_count": 0,
         "cashier_type": None, "branch_name": "BXM-1", "position": "Kassir"},
        {"id": 3, "full_name": "TEMP FRONT", "hr_status_code": "temporary", "operations_count": 50,
         "cashier_type": "front", "branch_name": "BXM-2", "position": "Kassir"},
        {"id": 4, "full_name": "DEKRET B", "hr_status_code": "maternity", "operations_count": 0,
         "cashier_type": None, "branch_name": "BXM-2", "position": "Kassir"},
        {"id": 5, "full_name": "DEKRET NO TEMP", "hr_status_code": "maternity", "operations_count": 0,
         "cashier_type": None, "branch_name": "BXM-3", "position": "Kassir"},
        {"id": 6, "full_name": "ACTIVE", "hr_status_code": "active", "operations_count": 10,
         "cashier_type": "front", "branch_name": "BXM-3", "position": "Kassir"},
    ]
    apply_replacement_pairing(rows)
    infer_absent_roles(rows)
    by_name = {r["full_name"]: r for r in rows}
    assert by_name["DEKRET A"]["cashier_type"] == "back"
    assert by_name["DEKRET A"]["cashier_type_inferred"] is True
    assert by_name["DEKRET B"]["cashier_type"] == "front"
    assert by_name["DEKRET NO TEMP"]["cashier_type"] is None
    assert by_name["ACTIVE"]["cashier_type"] == "front"
    assert by_name["ACTIVE"]["cashier_type_inferred"] is False


def test_temp_covers_the_seat_below_and_label_follows_pairing():
    def row(i, name, status, ops=0):
        return {"id": i, "full_name": name, "hr_status_code": status, "operations_count": ops,
                "branch_name": "BXM-1", "position": "Universal kassir", "source": "kpi",
                "hr_status_label": "stale label"}

    rows = [
        row(1, "DEKRET A", "maternity"),
        row(2, "VAKT B", "temporary", 500),
        row(3, "DEKRET C", "maternity"),
    ]
    apply_replacement_pairing(rows)
    refresh_status_labels(rows)
    a, b, c = rows
    assert b["replacing_full_name"] == "DEKRET C"
    assert c["replaced_by_full_name"] == "VAKT B"
    assert a["replaced_by_full_name"] is None and is_uncovered_absence(a)
    assert a["hr_status_label"] == "🟣 В декрете (без замены!)"
    assert c["hr_status_label"] == "🟣 В декрете (замена: VAKT B)"
    assert b["hr_status_label"] == "🟡 Временный (замещает DEKRET C)"


def test_pick_branch_staff_once_not_summed():
    # Excel repeats 12 on every Bunyodkor row — never 12 * N
    assert pick_branch_staff_count([12, 12, 12, 12, 12, 12, 12, 12]) == 12
    assert pick_branch_staff_count([12, 12, 0, 12]) == 12
    assert pick_branch_staff_count([6, 6, 12, 6]) == 6  # majority
    assert pick_branch_staff_count([6, 12]) == 12  # tie → larger


def test_total_staff_slots_unique_per_branch():
    rows = [
        {"branch_name": "Бунёдкор БХМ", "staff_count": 12},
        {"branch_name": "Бунёдкор БХМ", "staff_count": 12},
        {"branch_name": "Бунёдкор БХМ", "staff_count": 12},
        {"branch_name": "Хонобод БХМ", "staff_count": 6},
        {"branch_name": "Хонобод БХМ", "staff_count": 6},
        {"branch_name": "Барҳаёт БХМ", "staff_count": 1},
    ]
    by = staff_slots_by_branch(rows)
    assert by["Бунёдкор БХМ"] == 12
    assert by["Хонобод БХМ"] == 6
    assert by["Барҳаёт БХМ"] == 1
    assert total_staff_slots(rows) == 19  # 12+6+1, not 12*3+6*2+1


def test_bxm_stats_sorted_desc_with_share():
    rows = [
        {"branch_name": "Yunusobod BXM", "operations_count": 100, "bek_count": 40, "front_count": 60, "staff_count": 10},
        {"branch_name": "Yunusobod BXM", "operations_count": 50, "bek_count": 20, "front_count": 30, "staff_count": 10},
        {"branch_name": "Chilonzor BXM", "operations_count": 200, "bek_count": 80, "front_count": 120, "staff_count": 8},
        {"branch_name": "", "operations_count": 10, "bek_count": 0, "front_count": 10, "staff_count": 0},
    ]
    stats = _bxm_stats(rows)
    assert [s["branch_name"] for s in stats] == ["Chilonzor BXM", "Yunusobod BXM", "Не указан"]
    assert stats[0]["operations"] == 200 and stats[0]["cashiers"] == 1
    assert stats[0]["staff_count"] == 8
    assert stats[0]["bek_operations"] == 80 and stats[0]["front_operations"] == 120
    assert stats[1]["operations"] == 150 and stats[1]["cashiers"] == 2 and stats[1]["avg_per_cashier"] == 75
    assert stats[1]["staff_count"] == 10  # once, not 20
    assert stats[0]["pct"] == 55.6  # 200/360


def test_bxm_stats_role_back_hides_front_channel():
    rows = [
        {"branch_name": "A", "operations_count": 100, "bek_count": 70, "front_count": 30},
        {"branch_name": "B", "operations_count": 50, "bek_count": 10, "front_count": 40},
    ]
    stats = _bxm_stats(rows, role="back")
    assert stats[0]["branch_name"] == "A"
    assert stats[0]["operations"] == 70
    assert stats[0]["bek_operations"] == 70
    assert stats[0]["front_operations"] == 0
    assert stats[1]["operations"] == 10
    assert stats[1]["front_operations"] == 0
