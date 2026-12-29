"""SQL для ИИ: читать можно, портить и подсматривать секреты — нет."""
import json

import psycopg
import pytest

from api.core import ai_assistant as ai
from api.core import ai_data, ai_privacy, ai_sql
from api.core.db import connect

ADMIN = {"username": "root", "is_admin": True, "pages": []}
USER = {"username": "an", "is_admin": False, "pages": ["ai_assistant", "atm_analytics"]}


@pytest.fixture
def base(pg_db):
    if not ai_sql.available(ADMIN):
        pytest.skip("у пользователя тестовой базы нет права создавать роли")
    with connect() as c:
        c.execute("INSERT INTO branches (number, local_code, region, address) VALUES ('1', '001', 'Тест', 'Пишите Тестов Тест на a@sqb.uz'), ('2', '002', 'Тест', 'Улица 2')")
        c.execute("INSERT INTO cashier_imports (id, period, filename, rows_count) VALUES (1, '2026-06', 'f.xlsx', 1)")
        c.execute("INSERT INTO cashier_reports (import_id, full_name, branch_name, operations_count) VALUES (1, 'Тестов Тест', 'БХМ 1', 500)")
    ai_privacy.reset_cache()
    yield
    ai_privacy.reset_cache()


def test_reads_joins_and_limits(base):
    r = ai_sql.run(ADMIN, "WITH b AS (SELECT region, count(*) AS n FROM branches GROUP BY region) SELECT region, n FROM b ORDER BY n;")
    assert r["rows"] == [{"region": "Тест", "n": 2}]
    r = ai_sql.run(ADMIN, "SELECT g AS n FROM generate_series(1, 500) AS g")
    assert len(r["rows"]) == ai_sql.MAX_ROWS and r["truncated_to"] == ai_sql.MAX_ROWS
    r = ai_sql.run(ADMIN, "SELECT operations_count, branch_name FROM cashier_reports WHERE branch_name LIKE '%БХМ%'")
    assert r["rows"] == [{"operations_count": 500, "branch_name": "БХМ 1"}]


@pytest.mark.parametrize("query", [
    "DELETE FROM branches", "SELECT 1; DELETE FROM branches", "WITH x AS (DELETE FROM branches RETURNING id) SELECT id FROM x",
    "SELECT id INTO copy FROM branches", "SELECT id FROM branches FOR UPDATE", "SELECT 1) AS a; DROP TABLE branches; --",
    "SELECT set_config('role', 'none', true)", "SELECT pg_read_file('/etc/passwd')", "SELECT \"set_config\"('role', 'none', true)",
    "SELECT pg_catalog.set_config('role','none',true)", "SELECT query_to_xml('select 1', true, true, '')", "SELECT pg_sleep(60)",
    "SELECT set_config/**/('role','none',true)", "SELECT $$a$$", r"SELECT E'\'' || set_config('role','none',true) || ''",
    "SELECT password_hash FROM users", "SELECT u FROM users u", "SELECT * FROM users", "SELECT token FROM atm_monitor.btech_session",
    "SELECT full_name FROM cashier_reports", "SELECT r FROM cashier_reports r", "SELECT * FROM cashier_reports",
    "SELECT 1 FROM cashier_reports WHERE full_name LIKE 'Т%'", "SELECT raw_json FROM atm_monitor.atm_snapshots", "SELECT question FROM ai_requests",
    "SELECT rolname FROM pg_roles", "SELECT table_name FROM information_schema.tables", "TABLE branches", "", "нет"])
def test_dangerous_queries_are_refused(base, query):
    with pytest.raises(ai_data.DataError):
        ai_sql.run(ADMIN, query)
    with connect() as c:
        assert c.execute("SELECT count(*) AS n FROM branches").fetchone()["n"] == 2
        assert c.execute("SELECT current_user = session_user AS same").fetchone()["same"]       # роль не прилипла к пулу


def test_database_itself_refuses_even_without_our_checks(base, monkeypatch):
    monkeypatch.setattr(ai_sql, "validate", lambda q: q)
    for q in ("SELECT password_hash FROM users", "SELECT full_name FROM cashier_reports", "DELETE FROM branches", "SELECT 1; SELECT 2"):
        with pytest.raises(ai_data.DataError):
            ai_sql.run(ADMIN, q)


def test_new_secret_columns_are_closed_by_default(base):
    with connect() as c:
        c.execute("CREATE TABLE new_table (id int, api_token text, amount float)")
    assert ai_sql.setup_reader()
    assert [c for c, _ in ai_sql._state["schema"]["public.new_table"]] == ["id", "amount"]


def test_too_wide_rights_switch_sql_off(base):
    with connect() as c:
        c.execute("GRANT SELECT ON users TO PUBLIC")
    assert not ai_sql.setup_reader() and not ai_sql.available(ADMIN)
    assert ai.tools_for(ADMIN) is ai.TOOLS


def test_no_right_to_create_role_does_not_break_the_site(base, monkeypatch):
    def denied(conn):
        raise psycopg.errors.InsufficientPrivilege("permission denied to create role")
    monkeypatch.setattr(ai_sql, "_grant", denied)
    assert ai_sql.setup_reader() is False


def test_only_admin_gets_sql(base):
    assert ai.tools_for(USER) is ai.TOOLS and "query_sql" not in ai.system_prompt(USER)
    prompt = ai.system_prompt(ADMIN)
    assert "public.branches" in prompt and "password" not in prompt and "full_name text" not in prompt
    with pytest.raises(ai_data.DataError):
        ai_sql.run(USER, "SELECT 1")
    with pytest.raises(ai_data.DataError):
        ai_data.export_xlsx(USER, {"sql": "SELECT id FROM branches"})
    assert ai_data.export_xlsx(ADMIN, {"sql": "SELECT id FROM branches"})[1].startswith("ai_sql_")


def test_people_and_contacts_inside_text_are_masked(base):
    out, label = ai.run_tool(ADMIN, ai_privacy.Masker(True), "query_sql", {"title": "адреса", "sql": "SELECT address FROM branches ORDER BY id"}, [])
    assert "Тестов" not in out and "a@sqb.uz" not in out and "Улица 2" in out and label == "База: адреса"
    action = ai.build_action(ADMIN, {"action": "export_table", "title": "Филиалы", "sql": "SELECT id FROM branches;"})
    assert action["query"] == {"sql": "SELECT id FROM branches"} and action["label"].endswith("Филиалы")
    assert "error" in json.loads(ai.run_tool(ADMIN, ai_privacy.Masker(True), "query_sql", {"sql": "SELECT nope FROM branches"}, [])[0])
