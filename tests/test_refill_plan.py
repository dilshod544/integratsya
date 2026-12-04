from api.core import refill_plan
from api.core.incassation_plan import cycle_days
from api.core.incassation_router import order_by_time


def test_visit_cost_counts_round_trip_and_service():
    # 30 мин в одну сторону, 20 мин на точке: 80 мин × 166 000 сум/ч
    assert round(refill_plan.visit_cost(30, 20, 166_000)) == round(166_000 * 80 / 60)


def test_attach_only_when_detour_is_cheaper_than_separate_trip():
    k = refill_plan.visit_cost(60, 20, 166_000)          # отдельный выезд ≈ 387 тыс.
    assert refill_plan.attach_worth_it(10, 1, 10, k, 166_000)       # 10 мин объезда, на день раньше
    assert not refill_plan.attach_worth_it(150, 1, 10, k, 166_000)  # объезд дороже отдельного выезда
    assert not refill_plan.attach_worth_it(5, 10, 10, k, 166_000)   # раньше на целый цикл — смысла нет


def test_farther_atm_gets_longer_cycle():
    near = refill_plan.visit_cost(5, 20, 166_000)
    far = refill_plan.visit_cost(120, 20, 166_000)
    t_near, _ = cycle_days(20e6, near, 14, 10, 1, 60)
    t_far, _ = cycle_days(20e6, far, 14, 10, 1, 60)
    assert t_far > t_near


def test_split_trips_respects_workday():
    # депо 0 и 4 точки, по 100 мин между любыми двумя
    m = [[0 if i == j else 100 for j in range(5)] for i in range(5)]
    trips = refill_plan.split_trips(m, [1, 2, 3, 4], service_min=20, workday_min=480)
    assert sorted(k for t in trips for k in t) == [1, 2, 3, 4]
    assert all(refill_plan.trip_minutes(m, t, 20) <= 480 for t in trips)
    assert len(trips) == 2


def test_order_by_time_finds_short_loop():
    # точки на прямой: депо 0, затем 1, 2, 3 всё дальше
    pos = [0, 1, 2, 3]
    m = [[abs(a - b) for b in pos] for a in pos]
    assert order_by_time(m, [3, 1, 2]) in ([1, 2, 3], [3, 2, 1])


def test_best_insertion_picks_cheapest_gap():
    pos = [0, 1, 5, 2]   # точка 3 (координата 2) — между 1 и 5
    m = [[abs(a - b) for b in pos] for a in pos]
    extra, at = refill_plan.best_insertion(m, [1, 2], 3)
    assert extra == 0 and at == 1
