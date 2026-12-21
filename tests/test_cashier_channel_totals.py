"""Channel totals (BЭК / ФРОНТ) must not depend on the cashier's main type."""
from __future__ import annotations

from api.core.cashier.analytics import _bxm_stats, _summary


def _row(name, branch, bek, front, staff=0, ctype=None):
    return {
        'full_name': name,
        'branch_name': branch,
        'bek_count': bek,
        'front_count': front,
        'operations_count': bek + front,
        'operations_minutes': (bek + front) * 2.0,
        'bek_minutes': bek * 2.0,
        'front_minutes': front * 2.0,
        'staff_count': staff,
        'cashier_type': ctype,
        'hr_status_code': 'active',
        'metrics_json': {},
    }


# Universal kassir: mostly BЭК, but 300 FRONT operations. Classified as 'back'.
ROWS = [
    _row('Universal', 'A BXM', bek=700, front=300, staff=3, ctype='back'),
    _row('Front only', 'A BXM', bek=0, front=200, staff=3, ctype='front'),
    _row('Back only', 'B BXM', bek=500, front=0, staff=2, ctype='back'),
]


def test_front_channel_counts_front_ops_of_back_typed_cashiers():
    stats = _bxm_stats(ROWS, 'front', count_rows=[ROWS[1]])
    total = sum(s['operations'] for s in stats)
    assert total == 500  # 300 (universal) + 200 (front only), not 200


def test_back_channel_total_is_all_bek_ops():
    stats = _bxm_stats(ROWS, 'back', count_rows=[ROWS[0], ROWS[2]])
    assert sum(s['operations'] for s in stats) == 1200  # 700 + 500


def test_cashier_counts_follow_type_not_channel():
    stats = _bxm_stats(ROWS, 'front', count_rows=[ROWS[1]])
    a = next(s for s in stats if s['branch_name'] == 'A BXM')
    assert a['cashiers'] == 1          # only the front-typed cashier is counted
    assert a['operations'] == 500      # but the channel ops include all of A


def test_branch_sum_equals_total_in_every_channel():
    for role, count in (('back', ROWS), ('front', ROWS), (None, ROWS)):
        stats = _bxm_stats(ROWS, role, count_rows=count)
        assert sum(s['operations'] for s in stats) == sum(
            r['bek_count'] if role == 'back' else r['front_count'] if role == 'front'
            else r['operations_count'] for r in ROWS
        )


def test_summary_front_uses_front_minutes_and_channel_ops():
    summary = _summary(
        [ROWS[1]], bek_tot=0.0, front_tot=500.0, role='front', ops_rows=ROWS,
    )
    assert summary['operations'] == 500
    assert summary['front_operations'] == 500
    assert summary['bek_operations'] == 0
    assert summary['cashiers'] == 1
    # minutes = front_minutes across all rows (500 * 2)
    assert summary['minutes'] == 1000
