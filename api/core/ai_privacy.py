"""Что нельзя отправлять в ИИ: ФИО, логины, телефоны, почта, карты и пароли.

ФИО и логины заменяются псевдонимом вида {{emp_1a2b3c4d5e}}. Настоящее имя остаётся на
сервере и подставляется в готовый ответ. Псевдоним постоянный (HMAC от имени на
SECRET_KEY), поэтому модель может сравнивать сотрудников и продолжать диалог.
Телефоны, почта, номера карт и пароли вырезаются без возможности восстановить.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import threading
import time
from typing import Any, Dict, Optional

from . import config

ALIAS_RE = re.compile(r"\{\{\s*(emp_[0-9a-f]{10})\s*\}\}")
_TTL_S = 600
_PEOPLE_COLUMNS = (
    ("cashier_reports", "full_name", True), ("cashier_reports", "replacing_full_name", True),
    ("cashier_reports", "replaced_by_full_name", True),
    ("users", "full_name", True), ("users", "username", False),
)
_SECRETS = (
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[почта скрыта]"),
    (re.compile(r"(?i)\b(парол\w*|password|passwd|token|токен|api[ _-]?key|секрет\w*)(\s*[:=]\s*|\s+)(?=\S*[\d!@#$%^&*_])\S+"), r"\1 [скрыто]"),
    (re.compile(r"\bsk-[\w-]{12,}"), "[ключ скрыт]"),
    (re.compile(r"(?<!\d)(?:\d{4}[ -]){3}\d{4}(?!\d)|(?<!\d)\d{14,24}(?!\d)"), "[номер скрыт]"),
    (re.compile(r"\+\d[\d\s()-]{7,}\d|(?<!\d)998\d{9}(?!\d)"), "[телефон скрыт]"),
)
# «Каримов Азиз Бахтиёрович», которого нет в базе
_PATRONYMIC = re.compile(
    r"\b[А-ЯЁЎҚҒҲA-Z][\w'ʻ’`-]+\s+[А-ЯЁЎҚҒҲA-Z][\w'ʻ’`-]+\s+[А-ЯЁЎҚҒҲA-Z]?[\w'ʻ’`-]*(?:вич|вна|ович|овна|vich|vna)\b"
    r"|\b[А-ЯЁЎҚҒҲA-Z][\w'ʻ’`-]+\s+[А-ЯЁЎҚҒҲA-Z][\w'ʻ’`-]+(?:\s+[\w'ʻ’`-]+)?\s+(?:ўғли|угли|қизи|кизи|o['ʻ’`]?g['ʻ’`]?li|qizi)\b")

_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": 0.0, "names": None, "re": None, "full": {}}


class PrivacyUnavailable(RuntimeError):
    """Список имён недоступен — отправлять текст нельзя."""


def _load_people() -> set:
    from .db import connect
    names: set = set()
    with connect() as conn:
        for table, col, split in _PEOPLE_COLUMNS:
            for r in conn.execute(f"SELECT DISTINCT {col} AS v FROM {table} WHERE {col} IS NOT NULL").fetchall():
                v = " ".join(str(r["v"]).split())
                if len(v) >= 4:
                    names.add(v)
                if split:
                    names.update(w for w in re.split(r"[\s.,]+", v) if len(w) >= 4)
    return names


def _alias_id(name: str) -> str:
    key = " ".join(name.split()).casefold()
    return "emp_" + hmac.new(str(config.SECRET_KEY).encode(), key.encode(), hashlib.sha256).hexdigest()[:10]


def _directory():
    with _lock:
        if _cache["names"] is None or time.time() - _cache["at"] > _TTL_S:
            try:
                people = _load_people()
            except Exception as e:  # noqa: BLE001 — без списка имён отправлять ничего нельзя
                raise PrivacyUnavailable("Не удалось загрузить список сотрудников") from e
            ordered = sorted(people, key=len, reverse=True)
            _cache["names"] = {_alias_id(n): n for n in ordered}
            # Фамилия, которая есть только у одного сотрудника → его полное ФИО: иначе у «Каримов»
            # в вопросе и «Каримов Азиз» в отчёте были бы разные псевдонимы.
            owners: Dict[str, set] = {}
            for n in ordered:
                words = n.split()
                if len(words) > 1:
                    for w in words:
                        owners.setdefault(w.casefold(), set()).add(n)
            _cache["full"] = {w: next(iter(o)) for w, o in owners.items() if len(o) == 1}
            # Окончание до 3 букв: «Каримову», «Каримовой»
            _cache["re"] = (re.compile(r"(?<!\w)(" + "|".join(
                r"\s+".join(map(re.escape, n.split())) for n in ordered) + r")\w{0,3}(?!\w)", re.I) if ordered else None)
            _cache["at"] = time.time()
        return _cache["names"], _cache["re"], _cache["full"]


def reset_cache() -> None:
    with _lock:
        _cache.update({"at": 0.0, "names": None, "re": None})


class Masker:
    """Один на запрос к ИИ. `see_people` — у пользователя есть право видеть кассиров."""

    def __init__(self, see_people: bool):
        self.see_people = see_people
        self.names, self._re, self._full = _directory()
        self.local: Dict[str, str] = {}

    def person(self, name: Any) -> Any:
        """Поле с ФИО: заменяется всегда, даже если имени нет в справочнике."""
        if name is None or not str(name).strip() or str(name).startswith("ВАКАНСИЯ"):
            return name
        value = " ".join(str(name).split())
        alias = _alias_id(value)
        self.local[alias] = value
        return "{{" + alias + "}}"

    def text(self, value: str) -> str:
        """Произвольный текст: вопрос пользователя или история диалога."""
        parts = ALIAS_RE.split(str(value))
        for i in range(0, len(parts), 2):
            parts[i] = self._plain(parts[i])
        return "".join("{{" + p + "}}" if i % 2 else p for i, p in enumerate(parts))

    def _plain(self, s: str) -> str:
        for rx, label in _SECRETS:
            s = rx.sub(label, s)
        s = _PATRONYMIC.sub(lambda m: self.person(m.group(0)), s)
        if self._re is None:
            return s
        parts = ALIAS_RE.split(s)
        for i in range(0, len(parts), 2):
            parts[i] = self._re.sub(lambda m: self.person(self._found(m.group(1))), parts[i])
        return "".join("{{" + p + "}}" if i % 2 else p for i, p in enumerate(parts))

    def _found(self, name: str) -> str:
        # Полное ФИО по фамилии — только тем, кому кассиры и так видны.
        return self._full.get(name.casefold(), name) if self.see_people else name

    def _lookup(self, alias: str) -> Optional[str]:
        # Чужой псевдоним раскрываем только тому, кто и так видит кассиров на сайте.
        return self.local.get(alias) or (self.names.get(alias) if self.see_people else None)

    def restore(self, value: Any) -> Any:
        """Псевдонимы → настоящие имена. Только для сервера и браузера, не для модели."""
        if isinstance(value, str):
            return ALIAS_RE.sub(lambda m: self._lookup(m.group(1)) or "сотрудник", value)
        if isinstance(value, list):
            return [self.restore(v) for v in value]
        if isinstance(value, dict):
            return {k: self.restore(v) for k, v in value.items()}
        return value
