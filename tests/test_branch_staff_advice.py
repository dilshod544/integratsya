"""Staff advice must not invent a cut when load or штат is missing."""
from api.core.cashier.analytics import branch_staff_advice


def _uni(load, ops=100):
    return {
        'position': 'Universal kassir',
        'hr_status_code': 'active',
        'operations_count': ops,
        'load_percent': load,
    }


def test_good_and_normal_do_not_recommend_cut():
    good = branch_staff_advice([_uni(80), _uni(100)], 'Тест БХМ', 6, 1000)
    assert good['load_status'] == 'good'
    assert good['staff_cut'] is None
    normal = branch_staff_advice([_uni(60), _uni(70)], 'Тест БХМ', 6, 1000)
    assert normal['load_status'] == 'normal'
    assert normal['staff_cut'] is None


def test_missing_load_or_staff_does_not_invent_a_cut():
    unknown = branch_staff_advice([
        {'position': 'Nazoratchi kassir', 'hr_status_code': 'active', 'operations_count': 50, 'load_percent': 120},
    ], 'Тест БХМ', 4, 50)
    assert unknown['load_status'] == 'unknown'
    assert unknown['staff_cut'] is None

    low = branch_staff_advice([_uni(30), _uni(30)], 'Тест БХМ', 0, 200)
    assert low['load_status'] == 'low'
    assert low['staff_cut'] is None
    assert low['staff_needed'] == 1


def test_low_load_cut_is_staff_minus_needed_at_60():
    # 4 cashiers at 30% -> needed ceil(4*30/60)=2; staff 6 -> cut 4
    advice = branch_staff_advice([_uni(30)] * 4, 'Тест БХМ', 6, 400)
    assert advice['load_status'] == 'low'
    assert advice['staff_needed'] == 2
    assert advice['staff_cut'] == 4
