"""ИИ-помощник: в модель уходят только разрешённые поля, без ФИО, и только то, что можно самому пользователю."""
import io
import json

import pytest

from api.core import ai_assistant as ai
from api.core import ai_data, ai_privacy, auth

ADMIN = {"username": "root", "is_admin": True, "pages": []}
CASHIERS = {"username": "hr", "is_admin": False, "pages": ["ai_assistant", "hr_cashiers"]}
ANALYST = {"username": "an", "is_admin": False, "pages": ["ai_assistant", "atm_analytics"]}
PERSON = "Каримов Азиз Бахтиёрович"
OTHER = "Собирова Нилуфар"

STATUS = {"latest_poll_at": "2026-01-01T10:00", "summary": {"total": 3}, "secret_total": 777, "atms": [
    {"tid": "T1", "address": "Чиланзар", "region": "Тошкент шаҳри", "available": 5e6, "hw_uid": "HW-SECRET", "operational": "working"},
    {"tid": "T2", "address": "=HYPERLINK(1)", "region": "Тошкент шаҳри", "available": 9e6, "operational": "offline"},
    {"tid": "T3", "address": "Регистан", "region": "Самарқанд вилояти", "available": None, "operational": "working"}]}
CASHIER_DATA = {"period": "Июнь 2026", "summary": {"cashiers": 2}, "bxm": [], "operations": [], "cashiers": [
    {"full_name": PERSON, "tab_number": "TAB-991", "raw_note": "личное", "branch_name": "БХМ 1", "operations_count": 500, "load_percent": 91.5},
    {"full_name": OTHER, "tab_number": "TAB-992", "branch_name": "БХМ 2", "operations_count": 100, "load_percent": 20}]}


@pytest.fixture
def world(monkeypatch):
    """Выдуманные данные, модель по сценарию; sent — всё, что ушло бы наружу."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(ai_privacy, "_load_people", lambda: {PERSON, OTHER, "Каримов", "Собирова"})
    ai_privacy.reset_cache()
    ai._hits.clear()
    monkeypatch.setattr(ai, "_route", ai._UNKNOWN)
    monkeypatch.setattr(ai_data.DATASETS["atm_status"], "load", lambda p: STATUS)
    monkeypatch.setattr(ai_data.DATASETS["cashiers"], "load", lambda p: CASHIER_DATA)
    journal = []
    monkeypatch.setattr(ai, "_journal", lambda *a: journal.append(a))
    sent, script = [], []

    class Resp:
        status_code, ok = 200, True

        def __init__(self, message):
            self.message = message

        def json(self):
            return {"choices": [{"message": self.message}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.001}}

    def post(url, json=None, headers=None, timeout=None, proxies=None):
        sent.append(_copy(json))
        step = script.pop(0)
        return Resp(step(json) if callable(step) else step)

    monkeypatch.setattr(ai.requests, "post", post)
    yield type("W", (), {"sent": sent, "script": script, "journal": journal})
    ai_privacy.reset_cache()


def _copy(x):
    return json.loads(json.dumps(x, ensure_ascii=False))


def _call(name, **args):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def _ask(user, text, **kw):
    return list(ai.ask(user, [{"role": "user", "content": text}], **kw))


def _alias(name):
    return "{{" + ai_privacy._alias_id(name) + "}}"


# ── ФИО и секреты ───────────────────────────────────────────

def test_names_never_reach_model_but_user_sees_them(world):
    world.script += [
        _call("query_data", dataset="cashiers", filters=[{"field": "full_name", "op": "contains", "value": _alias("Каримов")}]),
        lambda p: {"content": f"Больше всех у {_alias(PERSON)}"}]
    events = _ask(CASHIERS, "Сколько операций у Каримова? пароль: Qwerty123, карта 8600 1234 5678 9012, +998 90 123 45 67, a@sqb.uz")
    out = json.dumps(world.sent, ensure_ascii=False)
    for secret in ("Каримов", "Азиз", "Собирова", "TAB-991", "личное", "Qwerty123", "8600", "123 45 67", "a@sqb.uz"):
        assert secret not in out, secret
    result = json.loads(world.sent[1]["messages"][-1]["content"])
    assert result["matched"] == 1                                  # фильтр по псевдониму сработал
    assert result["rows"][0]["full_name"] == _alias(PERSON)
    assert events[-1]["text"] == f"Больше всех у {PERSON}"
    assert PERSON not in events[-1]["raw"]
    assert "Каримов" not in json.dumps(world.journal, ensure_ascii=False)


def test_surname_is_linked_to_the_only_employee(world):
    assert ai_privacy.Masker(True).text("как там Каримов?") == f"как там {_alias(PERSON)}?"
    # без права на кассиров полное ФИО по фамилии не раскрывается
    m = ai_privacy.Masker(False)
    assert m.restore(m.text("как там Каримов?")) == "как там Каримов?"
    r = ai_data.run_query(CASHIERS, {"dataset": "cashiers", "filters": [{"field": "full_name", "op": "eq", "value": "Каримов"}]})
    assert r["matched"] == 1


def test_unknown_full_name_is_hidden_too(world):
    m = ai_privacy.Masker(True)
    masked = m.text("Почему Рахимова Дилноза Шавкатовна не работает?")
    assert "Рахимова" not in masked and "Дилноза" not in masked
    assert m.restore(masked) == "Почему Рахимова Дилноза Шавкатовна не работает?"


def test_ordinary_question_is_not_damaged(world):
    text = "Банкомат 1163708: остаток 1 200 000 000 000 сум за 30 дней, 12.5%?"
    assert ai_privacy.Masker(False).text(text) == text


def test_alias_cannot_be_used_to_reveal_a_name(world):
    m = ai_privacy.Masker(see_people=False)
    assert m.restore(_alias(PERSON)) == "сотрудник"
    assert ai_privacy.Masker(see_people=True).restore(_alias(PERSON)) == PERSON


def test_nothing_is_sent_when_names_cannot_be_checked(world, monkeypatch):
    def broken():
        raise RuntimeError("db down")
    monkeypatch.setattr(ai_privacy, "_load_people", broken)
    ai_privacy.reset_cache()
    events = _ask(ADMIN, "привет")
    assert events[-1]["type"] == "error" and events[-1]["status"] == 503
    assert world.sent == []


# ── Права и белый список ────────────────────────────────────

def test_only_listed_fields_leave_the_server(world):
    world.script += [_call("query_data", dataset="atm_status"), {"content": "ок"}]
    _ask(ADMIN, "покажи")
    out = world.sent[1]["messages"][-1]["content"]
    assert "HW-SECRET" not in out and "777" not in out and "T1" in out


def test_user_without_access_gets_no_data(world):
    world.script += [_call("query_data", dataset="cashiers"), {"content": "нет доступа"}]
    _ask(ANALYST, "покажи кассиров")
    assert "### cashiers" not in world.sent[0]["messages"][0]["content"]
    assert "нет доступа" in json.loads(world.sent[1]["messages"][-1]["content"])["error"]
    with pytest.raises(ai_data.DataError):
        ai_data.export_xlsx(ANALYST, {"dataset": "cashiers"})
    with pytest.raises(ai_data.DataError):
        ai_data.atm_card(CASHIERS, tid="T1")


def test_every_dataset_path_is_a_real_permission():
    for key, d in ai_data.DATASETS.items():
        assert auth.resolve_page_keys(d.path), key
        assert not auth.user_can_access({"is_admin": False, "pages": ["ai_assistant"]}, d.path), key


def test_ai_needs_its_own_permission():
    assert not auth.user_can_access({"is_admin": False, "pages": ["atm_analytics"]}, "/api/ai/chat")
    assert auth.user_can_access(ANALYST, "/api/ai/chat")


# ── Запросы ─────────────────────────────────────────────────

def test_query_filters_groups_and_sorts(world):
    q = lambda **s: ai_data.run_query(ADMIN, {"dataset": "atm_status", **s})
    r = q(group_by="region", metrics=[{"fn": "count"}, {"fn": "sum", "field": "available"}])
    assert r["rows"][0] == {"region": "Тошкент шаҳри", "count": 2, "sum_available": 14_000_000}
    assert [x["tid"] for x in q(sort_by="available", fields=["tid"])["rows"]] == ["T2", "T1", "T3"]
    assert [x["tid"] for x in q(filters=[{"field": "available", "op": "gt", "value": "6000000"}])["rows"]] == ["T2"]
    r = q(filters=[{"field": "region", "op": "eq", "value": "Ташкент"}])
    assert r["matched"] == 0 and "Тошкент шаҳри" in r["values_available"]["region"]
    assert q(limit=1)["truncated_to"] == 1
    low = {"sort_by": "available", "filters": [{"field": "available", "op": "lte", "value": 9e6}]}
    assert [x["tid"] for x in q(**low)["rows"]] == ["T1", "T2"]            # порог сверху → сначала меньшие
    assert [x["tid"] for x in q(**low, desc=True)["rows"]] == ["T2", "T1"]
    for bad in ({"fields": ["hw_uid"]}, {"filters": [{"field": "hw_uid", "op": "eq", "value": 1}]}, {"table": "users"}):
        with pytest.raises(ai_data.DataError):
            q(**bad)


def test_export_has_real_names_and_no_formulas(world):
    from openpyxl import load_workbook
    content, _ = ai_data.export_xlsx(CASHIERS, {"dataset": "cashiers", "fields": ["full_name"]})
    assert load_workbook(io.BytesIO(content)).active["A2"].value == PERSON
    content, _ = ai_data.export_xlsx(ADMIN, {"dataset": "atm_status", "fields": ["address"]})
    assert load_workbook(io.BytesIO(content)).active["A3"].data_type == "s"


# ── Действия ────────────────────────────────────────────────

def test_actions_are_only_described_and_checked(world, monkeypatch):
    queue = {"items": [{"id": 7, "tid": "T1", "address": "Чиланзар"}]}
    monkeypatch.setattr(ai_data, "_load_queue", lambda p: queue)
    a = ai.build_action(ADMIN, {"action": "accept_plan", "rec_ids": [7]})
    assert a["confirm"] and a["ids"] == [7] and a["details"] == ["T1 · Чиланзар"]
    for user, args in ((ADMIN, {"action": "accept_plan", "rec_ids": [7, 8]}), (ANALYST, {"action": "accept_plan", "rec_ids": [7]}),
                       (ANALYST, {"action": "open_page", "page": "cashiers"}), (ADMIN, {"action": "open_atm", "tid": "../admin"}),
                       (ADMIN, {"action": "delete_all"})):
        with pytest.raises(ai_data.DataError):
            ai.build_action(user, args)
    world.script += [_call("propose_action", action="open_page", page="analytics", tab="forecast", search="T1"), {"content": "готово"}]
    assert _ask(ADMIN, "открой")[-1]["actions"] == [
        {"type": "open", "label": "Открыть «Аналитика»: T1", "path": "/dashboard/analytics.html", "tab": "forecast", "search": "T1"}]


# ── Запрос к провайдеру ─────────────────────────────────────

def test_only_zero_retention_provider(world):
    world.script += [{"content": "ок"}]
    _ask(ADMIN, "привет", page={"path": "/dashboard/atm-card.html", "tid": "T1"})
    p = world.sent[0]
    assert p["model"] == "z-ai/glm-5.3"
    assert p["provider"] == {"only": ["relace/fp4"], "allow_fallbacks": False, "data_collection": "deny", "zdr": True}
    assert "user" not in p and "root" not in json.dumps(p)
    assert "tid=T1" in p["messages"][-2]["content"]


def test_answer_written_together_with_a_button_is_not_lost(world):
    first = _call("propose_action", action="open_page", page="analytics")
    first["content"] = "**Главный вывод** и цифры"
    world.script += [first, {"content": "Кнопка ниже."}]
    e = _ask(ADMIN, "что важно?")[-1]
    assert e["text"] == "**Главный вывод** и цифры\n\nКнопка ниже." == e["raw"] and len(e["actions"]) == 1
    lookup = _call("query_data", dataset="atm_status")
    lookup["content"] = "Сейчас посмотрю"
    world.script += [lookup, {"content": "Итог"}]
    assert _ask(ADMIN, "а теперь?")[-1]["text"] == "Итог"


def test_endless_tool_calls_are_stopped(world):
    world.script += [_call("query_data", dataset="atm_status")] * ai.MAX_ROUNDS + [{"content": "итог"}]
    events = _ask(ADMIN, "считай")
    assert events[-1]["text"] == "итог" and world.sent[-1]["tool_choice"] == "none"


def test_without_key_nothing_is_sent(world, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert _ask(ADMIN, "привет")[-1]["status"] == 503
    assert world.sent == []


@pytest.mark.parametrize("code, body, expected", [
    (401, {"error": {"message": "User not found."}}, "ключ (401)"),
    (403, {"error": {"message": "Key limit exceeded"}}, "лимит ключа"),
    (403, None, "прокси или сеть банка")])
def test_refusals_are_told_apart(world, monkeypatch, code, body, expected):
    class Refused:
        status_code, ok = code, False

        def json(self):
            if body is None:
                raise ValueError("html")
            return body
    monkeypatch.setattr(ai, "_post", lambda payload, key: Refused())
    assert expected in _ask(ADMIN, "привет")[-1]["message"]


def test_rate_limit(world):
    world.script += [{"content": "ок"}] * ai.RATE_LIMIT
    for _ in range(ai.RATE_LIMIT):
        _ask(ADMIN, "привет")
    assert _ask(ADMIN, "привет")[-1]["status"] == 429


def _network(monkeypatch, proxy_error=None, direct_error=None):
    used = []

    def post(url, json=None, headers=None, timeout=None, proxies=None):
        used.append("proxy" if proxies else "direct")
        error = proxy_error if proxies else direct_error
        if error:
            raise error
        return "ok"
    monkeypatch.setattr(ai.requests, "post", post)
    return used


def test_bank_proxy_goes_first_and_direct_is_the_fallback(world, monkeypatch):
    used = _network(monkeypatch)
    assert ai._post({}, "k") == "ok" and used == ["proxy"]
    used = _network(monkeypatch, proxy_error=ai.requests.exceptions.ConnectTimeout("timed out"))
    assert ai._post({}, "k") == "ok" and used == ["proxy", "direct"]
    assert ai._post({}, "k") == "ok" and used == ["proxy", "direct", "direct"]      # рабочий путь запомнен


@pytest.mark.parametrize("error, expected", [
    (ai.requests.exceptions.ProxyError("Tunnel connection failed: 407 Proxy Authentication Required"), "логин и пароль (407)"),
    (ai.requests.exceptions.ProxyError("Tunnel connection failed: 403 Forbidden"), "запрещает openrouter.ai (403)"),
    (ai.requests.exceptions.SSLError("certificate verify failed"), "подменяет сертификат"),
    (ai.requests.exceptions.ConnectTimeout("timed out"), "прокси не отвечает"),
    (ai.requests.exceptions.ReadTimeout("read timed out"), "прокси не отвечает"),
    (ai.requests.exceptions.ProxyError("Connection refused"), "прокси недоступен")])
def test_network_failure_names_the_reason(world, monkeypatch, error, expected):
    _network(monkeypatch, proxy_error=error, direct_error=ai.requests.exceptions.ConnectTimeout("timed out"))
    message = _ask(ADMIN, "привет")[-1]["message"]
    assert expected in message and "нет выхода в интернет" in message and "test-key" not in message


def test_slow_answer_is_not_sent_twice(world, monkeypatch):
    used = _network(monkeypatch, proxy_error=ai.requests.exceptions.ReadTimeout("read timed out"))
    monkeypatch.setattr(ai, "TIMEOUT", (4, 0))
    assert "слишком долго" in _ask(ADMIN, "привет")[-1]["message"] and used == ["proxy"]


def test_journal_is_written_without_names(pg_db, monkeypatch):
    from api.core.db import connect
    ai._journal("hr", "/dashboard/index.html", "вопрос", [{"tool": "query_data", "args": {}}], {"tokens_in": 1, "tokens_out": 2, "cost": 0.1}, "ok", 1.23)
    with connect() as conn:
        row = conn.execute("SELECT * FROM ai_requests").fetchone()
    assert row["username"] == "hr" and row["steps"][0]["tool"] == "query_data" and row["seconds"] == 1.2


def test_real_loaders_work_on_empty_database(pg_db):
    """Поля и загрузчики соответствуют настоящему коду разделов (без внешних запросов)."""
    for key in ai_data.DATASETS:
        if key == "routes":            # строит маршруты через внешний сервис
            continue
        for table in ai_data.DATASETS[key].tables:
            res = ai_data.run_query(ADMIN, {"dataset": key, "table": table})
            assert res["matched"] == len(res["rows"]) or res.get("truncated_to"), key
