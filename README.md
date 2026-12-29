# Bank Intelligence Platform

Единая платформа мониторинга **банкоматов**, **кассы филиалов** и **аналитики кассиров**.

Один FastAPI · одна PostgreSQL · один дашборд.

| Модуль | Возможности |
| --- | --- |
| **ATM Monitor** | Живые остатки BTech, карта, состояние сети, прогноз (XGBoost), план инкассации, экономия, **доход со снятий** |
| **Касса / ВАШ** | Остатки филиалов, лимиты, операции ВАШ, курсы SQB |
| **Cashier Intelligence** | KPI кассиров, БЭК/ФРОНТ, статусы, отпуска, замещения |

---

## Содержание

- [Быстрый старт](#быстрый-старт)
- [Интерфейс](#интерфейс)
- [Доход со снятий](#доход-со-снятий)
- [atm_monitor](#atm_monitor-встроен)
- [API](#api-кратко)
- [Структура проекта](#структура-проекта)
- [Переменные окружения](#переменные-окружения)
- [Авторизация](#авторизация)
- [Тесты и CI](#тесты-и-ci)
- [Частые проблемы](#частые-проблемы)

---

## Быстрый старт

```bash
./run.sh
```

Откройте: **http://localhost:8080**

Скрипт установит зависимости, при необходимости запустит PostgreSQL (Homebrew), освободит порт и поднимет сервер.

```bash
# Другой порт
APP_PORT=8081 ./run.sh

# Другая база
DATABASE_URL=postgresql://user:pass@host:5432/db ./run.sh
```

| | |
| --- | --- |
| База по умолчанию | `postgresql://localhost:5432/bank_intelligence` (создаётся сама) |
| Windows | `start_new_pc.bat` / `start.bat` |
| Docker | `docker compose up` |
| Требования | Python **3.13**, PostgreSQL **13+**, пакеты из `requirements.txt` |

---

## Интерфейс

| Страница | Назначение |
| --- | --- |
| [`/dashboard/index.html`](dashboard/index.html) | Главный хаб |
| [`/dashboard/map.html`](dashboard/map.html) | Карта ATM (поиск по TID, адресу, **серийному номеру**) |
| [`/dashboard/analytics.html`](dashboard/analytics.html) | Аналитика: состояние, **доход**, прогноз, инкассации, ABC, эффективность, касса, ВАШ |
| [`/dashboard/atm-card.html`](dashboard/atm-card.html) | Карточка банкомата: остаток, прогноз, **доход/расход**, оборот |
| [`/dashboard/atm-monitor.html`](dashboard/atm-monitor.html) | Менеджер банкоматов (сборщик BTech) |
| [`/dashboard/data-console.html`](dashboard/data-console.html) | Модуль данных: таблицы, полнота, догрузка |
| [`/dashboard/incassation-plan.html`](dashboard/incassation-plan.html) | План инкассаций (срочность 1–10, рейсы) |
| [`/dashboard/savings.html`](dashboard/savings.html) | Экономия: факт банка vs рекомендации |
| [`/dashboard/bxm-analytics.html`](dashboard/bxm-analytics.html) | Аналитика БХМ (кассиры), Excel |
| [`/dashboard/cashiers.html`](dashboard/cashiers.html) | Аналитика кассиров |
| [`/dashboard/import.html`](dashboard/import.html) | Центр импорта |
| `/docs` | Swagger UI |

---

## Доход со снятий

### Формула

```text
доход = выдача UZS × 1%
```

Процент берётся из Экономики (`withdrawal_income_pct`). Если не задан — **1%**.

**Источник данных:** таблица `atm_monitor.btech_turnover_daily`  
`Σ (купюры × номинал)` из отчётов BTech (`turnoverHistory`), не из live-снимка агента.

### Где смотреть

| Место | Что есть |
| --- | --- |
| Аналитика → вкладка **Доход** | KPI день / месяц / всего; фильтры; регионы; Excel |
| Карточка ATM | «Доход и расход»: Месяц / 3 месяца / Год / один день |

### Фильтры вкладки «Доход»

| Фильтр | Смысл |
| --- | --- |
| **Все** | Все ATM монитора (с оборотом и без) |
| **Работают** | Как в «Состояние сети» (`working` + `busy`) |
| **Без оборота** | Нет истории выдач в BTech → доход = `0` |

> Вкладка «Свыше 400 млн» заменена на **Доход** (избыток остатка уже есть в «Состоянии сети» и «Аналитике ATM»).

### Точность

1. **Внутри платформы** — 1% от выдачи BTech считается точно (формула детерминирована).
2. **Агент offline** — старые дни сохраняются; новые могут быть пустыми (это недосчёт данных, не ошибка формулы).
3. **Банковский P&L** — может отличаться на ~1–2%: банк часто считает по host/processing, мы — по счётчикам кассет BTech.
4. **Mac vs bank-сервер** — на проде после полного sync история обычно глубже и свежее.

### API дохода

| Метод | Путь |
| --- | --- |
| `GET` | `/api/analytics/atm-income` |
| `GET` | `/api/analytics/atm-income/{atm_id}?days=366` |
| `POST` | `/api/analytics/atm-income/export` |

---

## atm_monitor (встроен)

Фоновый сборщик опрашивает **monitoring.btech.uz** (~раз в 15 мин) и пишет в схему `atm_monitor`.

Нужны в `.env`: `AUTH_USERNAME` / `AUTH_PASSWORD`  
(или вход через **Модуль данных**).

- Ручной опрос: `POST /api/atm-monitor/poll`
- Инкассации / оборот: авто + `python -m atm_monitor.encashments <id>`
- Методика экономии: [`docs/ekonomiya-inkassatsii.md`](docs/ekonomiya-inkassatsii.md)

### Прогноз снятий (XGBoost)

| | |
| --- | --- |
| Расписание | Ежедневно в `00:00` (`TIMEZONE`) |
| Горизонт | 7 дней (low-cash, рекомендуемая загрузка) |
| Вручную | `POST /api/analytics/forecast/run` |
| Отключить | `ATM_FORECAST=0` |

---

## API (кратко)

Полный список — **Swagger** → `/docs`.

| Область | Примеры |
| --- | --- |
| ATM реестр | `GET /api/atms`, импорт XLSX, алерты |
| Аналитика | `GET /api/analytics/atm-status`, `…/encashments`, `…/abc`, `…/atm-efficiency`, **`…/atm-income`** |
| Карточка | `GET /api/atm-monitor/card?id=` (поле `income` в ответе) |
| Инкассация | `/api/incassation/queue`, `/api/incassation/plan`, OSRM |
| Экономия | `/api/savings/summary`, `/api/settings/economics` |
| Касса / ВАШ | branch-ledger, vash/operations, sqb-rates |
| Кассиры | `/api/cashiers/import`, `/api/cashiers/analytics` |
| Auth | `/api/auth/login`, роли в `/admin` |

---

## Структура проекта

```text
api/main.py          # FastAPI
api/core/            # ATM, касса, кассиры, economics, savings, atm_income
atm_monitor/         # сборщик BTech, прогноз, encashments
dashboard/           # UI
docs/                # методики и требования
migrations/          # schema + sqlite → postgres
tests/               # pytest → bank_intelligence_test
```

---

## Переменные окружения

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://localhost:5432/bank_intelligence` | PostgreSQL |
| `APP_PORT` | `8080` | Порт приложения |
| `AUTH_USERNAME` / `AUTH_PASSWORD` | — | Логин BTech для сборщика |
| `POLL_INTERVAL_MINUTES` | `15` | Интервал опроса |
| `AUTH_DISABLED` | `1` | `0` — включить вход и роли |
| `SECRET_KEY` | временный | Cookie-сессии (в проде задайте свой) |
| `ATM_COLLECTOR` / `ATM_FORECAST` | `1` | Сборщик / прогноз |
| `LOW_CASH_PCT` / `WARNING_CASH_PCT` | `0.20` / `0.40` | Пороги наличных |
| `DEFAULT_CAPACITY` | `400000000` | Ёмкость ATM, UZS |
| `OPENROUTER_API_KEY` | — | ИИ-помощник на всех страницах; без ключа выключен |

Доля дохода со снятия: параметр **`withdrawal_income_pct`** в UI «Экономия» (если пусто → 1%).

---

## Авторизация

По умолчанию вход **выключен**.

- `AUTH_DISABLED=0` — логин, роли (`atm_map`, `atm_analytics`, `treasury`, `hr_cashiers`…), админка `/admin`
- Первый `admin` и пароль — в логе сервера и в `data/admin_credentials.txt` (файл в `.gitignore`)

---

## Тесты и CI

```bash
pytest
```

| | |
| --- | --- |
| Тестовая БД | `TEST_DATABASE_URL` (имя **обязано** оканчиваться на `_test`) |
| CI | `.github/workflows/ci.yml` на каждый push / PR |

---

## Частые проблемы

| Симптом | Решение |
| --- | --- |
| Порт занят | `./run.sh` сам освободит · или `APP_PORT=8081 ./run.sh` |
| PostgreSQL недоступен | `brew services start postgresql@16` · проверить `DATABASE_URL` |
| Нет живых данных ATM | Войти в BTech (Модуль данных) или задать `AUTH_*` |
| Доход пустой / старый `as_of` | Дождаться sync turnover; на проде база обычно полнее |
| Чистая база | `dropdb bank_intelligence` — пересоздастся при старте |

---

## ИИ-помощник

Чат на всех страницах (`GLM 5.3` через OpenRouter, провайдер Relace с нулевым хранением). Отвечает по данным сайта, готовит Excel и маршрутные листы, открывает страницы.

- **Данные уходят во внешнюю модель.** Только поля из белого списка `api/core/ai_data.py` и только нужный для вопроса срез.
- **Скрываются** ФИО, логины, телефоны, почта, номера карт и пароли (`api/core/ai_privacy.py`): в модель идут псевдонимы, имена подставляет сервер.
- **Права:** нужен доступ «ИИ-помощник» в админке (у администратора есть всегда). ИИ видит только разделы, открытые самому пользователю.
- **Запросы к базе** (`api/core/ai_sql.py`) — только у администратора и только чтение. Выполняются от роли PostgreSQL `bank_ai_reader`: сервер создаёт её при запуске и выдаёт `SELECT` на открытые колонки. Пароли, токены, ФИО, счета и сырые ответы закрыты. Если у пользователя базы нет права `CREATEROLE`, эта часть выключена (причина в логе); администратор базы может один раз выполнить `CREATE ROLE bank_ai_reader NOLOGIN; GRANT bank_ai_reader TO <пользователь>;`.
- **Изменения** (принять план, пересчитать) — только после кнопки «Подтвердить».
- **Журнал** вопросов: таблица `ai_requests`.

Нужен ключ: `OPENROUTER_API_KEY` в `.env`. Без него помощник выключен.
