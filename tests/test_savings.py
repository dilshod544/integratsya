"""Экономия: оценка цикла и сводка по реальным загрузкам."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from api.core import economics, savings
from atm_monitor import history
from atm_monitor.db import connect
from tests_helpers import seed_snapshot

ECON = {"trip_cost_uzs": 500_000.0, "cost_of_funds_pct": 14.6, "withdrawal_income_pct": 1.0}


def test_evaluate_cycle_numbers():
    # 10 дней, сняли 100 млн (10 млн/сутки), банк держал в среднем 500 млн.
    # Система грузит 80 млн при запасе 1 день: хватит на (80−10)/10 = 7 дней, средний остаток 10 + 35 = 45 млн.
    ev = savings.evaluate_cycle(days=10, withdrawn=100e6, covered_hours=240, avg_available=500e6,
                                cashout_hours=5, system_load=80e6, system_safety_days=1, econ=ECON)
    assert ev["valid"]
    assert ev["system_cycle_days"] == 7
    assert ev["system_avg_cash"] == 45e6
    assert ev["freed_cash"] == 455e6
    r = 0.146 / 365
    bank = 500_000 / 10 + r * 500e6
    system = 500_000 / 7 + r * 45e6
    assert abs(ev["saving"] - (bank - system) * 10) < 1e-3
    assert abs(ev["lost_withdrawals"] - 5 * 10e6 / 24) < 1e-6
    assert abs(ev["lost_income"] - ev["lost_withdrawals"] * 0.01) < 1e-6


def test_evaluate_cycle_without_money_params_keeps_volumes():
    ev = savings.evaluate_cycle(days=10, withdrawn=100e6, covered_hours=240, avg_available=500e6,
                                cashout_hours=0, system_load=80e6, system_safety_days=1, econ={})
    assert ev["valid"] and ev["saving"] is None and ev["freed_cash"] == 455e6


def test_evaluate_cycle_skips_poor_coverage():
    ev = savings.evaluate_cycle(days=10, withdrawn=1e6, covered_hours=50, avg_available=1e8,
                                cashout_hours=0, system_load=1e8, system_safety_days=1, econ=ECON)
    assert not ev["valid"] and ev["skip_reason"] == "мало опросов за цикл"


def test_simulate_policy_loads_in_time_and_holds_less_cash():
    # Спрос 10 млн/сутки, выезд 100 тыс., 14 % годовых: формула просит ~5 дней, правило — не чаще раза в 10.
    sim = savings.simulate_policy(
        [10e6] * 30, warmup=[10e6] * 14, start_balance=500e6, capacity=1e9, trip_cost=100_000,
        cost_of_funds_pct=14, safety_days=1, min_cycle=10, max_cycle=15, default_cycle=7,
    )
    assert sim["empty_days"] == 0 and sim["unmet"] == 0
    # 500 млн хватает на 48 дней — за 30 дней ни одного выезда, деньги просто тают
    assert sim["trip_days"] == []
    sim = savings.simulate_policy(
        [10e6] * 30, warmup=[10e6] * 14, start_balance=30e6, capacity=1e9, trip_cost=100_000,
        cost_of_funds_pct=14, safety_days=1, min_cycle=10, max_cycle=15, default_cycle=7,
    )
    # грузим ŵ·10 + запас = 110 млн, едем, когда остаётся меньше ŵ + S = 20 млн
    assert sim["loads"][0] == 110e6 and len(sim["trip_days"]) == 3
    assert sim["empty_days"] == 0 and sim["avg_cash"] < 70e6


def test_simulate_policy_respects_capacity_and_counts_unmet():
    sim = savings.simulate_policy(
        [50e6, 50e6, 200e6], warmup=[50e6] * 14, start_balance=0, capacity=120e6, trip_cost=100_000,
        cost_of_funds_pct=14, safety_days=1, min_cycle=10, max_cycle=15, default_cycle=7,
    )
    assert max(sim["loads"]) <= 120e6
    assert sim["empty_days"] == 1 and sim["unmet"] > 0     # всплеск 200 млн не помещается в банкомат


def _seed_btech(conn, atm_id, days, today, bank_load_every=10, bank_load=900e6, demand=24e6):
    """Отчёты BTech: выдача demand в сутки, банк грузит до bank_load каждые bank_load_every дней."""
    conn.execute("INSERT INTO atms (id, tid) VALUES (%s, %s)", (atm_id, f"T{atm_id}"))
    conn.execute("INSERT INTO btech_encashment_sync (atm_id, last_success_at) VALUES (%s, now())", (atm_id,))
    bal = bank_load
    for k in range(days, 0, -1):
        d = today - timedelta(days=k)
        if k % bank_load_every == 0:
            bal = bank_load
            conn.execute(
                "INSERT INTO btech_encashments (id, atm_id, started_at, finished_at, loaded_uzs, raw_json) VALUES (%s, %s, %s, %s, %s, '{}')",
                (atm_id * 1000 + k, atm_id, datetime.combine(d, datetime.min.time(), timezone.utc) + timedelta(hours=5),
                 datetime.combine(d, datetime.min.time(), timezone.utc) + timedelta(hours=6), bank_load),
            )
        bal -= demand
        conn.execute(
            """INSERT INTO btech_turnover_daily (atm_id, day, currency, nominal, dispensed_count, presented_count, cash_in_count)
               VALUES (%s, %s, 'UZS', 100000, %s, %s, 0)""", (atm_id, d, int(demand / 1e5), int(demand / 1e5)))
        conn.execute(
            """INSERT INTO btech_balance_daily (atm_id, day, cassette_index, cassette_type, currency, nominal, count)
               VALUES (%s, %s, 1, 'BILLCASSETTE', 'UZS', 100000, %s)""", (atm_id, d, int(bal / 1e5)))


def test_summary_backtest_on_btech_days(pg_db):
    from zoneinfo import ZoneInfo

    economics.update_settings({"trip_cost_uzs": 500_000, "cost_of_funds_pct": 14.0, "vehicle_hour_cost_uzs": None,
                               "min_cycle_days": 10, "max_cycle_days": 15}, "test")
    today = datetime.now(ZoneInfo("Asia/Tashkent")).date()
    with connect() as conn:
        _seed_btech(conn, 1, 60, today)
    savings._CACHE.clear()
    out = savings.savings_summary(45)
    p = out["potential"]
    assert p["atms"] == 1 and p["bank_trips"] >= 4
    # банк держит в среднем ~790 млн, наша логика — около ŵ·T/2 + запас ≈ 150 млн
    assert p["freed_cash"] > 400e6
    assert p["saving"] > 0 and out["money_available"]
    assert p["system_empty_days"] == 0
    a = out["atms"][0]
    assert abs(a["demand_per_day"] - 24e6) < 1e3 and a["trip_cost"] == 500_000
    assert out["realized"]["cycles"] == 0


def test_cassette_removal_is_not_demand(pg_db):
    # Перед каждой загрузкой бригада снимает кассеты: остаток падает в ноль на час.
    # Это не снятия клиентов и не простой без денег — спрос остаётся 24 млн/сутки.
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(days=40)
    with connect() as conn:
        conn.execute("INSERT INTO atms (id, tid) VALUES (1, 'T1')")
        bal, t = 900e6, start
        while t <= now:
            if (t - start).days % 10 == 0 and t > start + timedelta(hours=12):
                if t.hour == 9:
                    bal = 0.0                     # кассеты сняты
                elif t.hour == 10:
                    bal = 900e6                   # загружены новые
            seed_snapshot(conn, 1, t, bal, [("OK", None, 100_000)])
            bal = max(0.0, bal - 1e6)
            t += timedelta(hours=1)
    history.process_history()
    valid = [c for c in savings.compute_cycles(60) if c["valid"]]
    assert len(valid) >= 2
    for c in valid:
        assert abs(c["demand_per_day"] - 24e6) < 2e6
        assert c["cashout_hours"] == 0
