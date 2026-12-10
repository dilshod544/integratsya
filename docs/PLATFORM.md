# Bank Intelligence Platform

Единая платформа мониторинга банкоматов, кассы филиалов и аналитики кассиров: один FastAPI, одна PostgreSQL, один дашборд.

| Модуль | Что даёт |
|---|---|
| **ATM Monitor** | Живые остатки BTech, карта, состояние сети, прогноз снятий (XGBoost), план инкассации, экономия, **доход со снятий** |
| **Касса / ВАШ** | Остатки филиалов, лимиты, операции ВАШ, курсы SQB |
| **Cashier Intelligence** | KPI кассиров, БЭК/ФРОНТ, статусы, отпуска, замещения |

---

## Быстрый старт

```bash
./run.sh
```

Откройте <http://localhost:8080>. Скрипт ставит зависимости, при необходимости поднимает PostgreSQL (Homebrew), освобождает порт и стартует сервер.

```bash
APP_PORT=8081 ./run.sh
DATABASE_URL=postgresql://user:pass@host:5432/db ./run.sh
```

База по умолчанию: `postgresql://localhost:5432/bank_intelligence` (создаётся сама).  
Windows: `start_new_pc.bat` / `start.bat`. Docker: `docker compose up`.

**Требования:** Python 3.13 · PostgreSQL 13+ · `requirements.txt`

---

## Интерфейс

| Страница | Назначение |
|---|---|
| `/dashboard/index.html` | Главный хаб |
| `/dashboard/map.html` | Карта ATM (поиск по TID, адресу, **серийному номеру**) |
| `/dashboard/analytics.html` | Аналитика сети: состояние, **доход**, прогноз, инкассации, ABC, эффективность, касса, ВАШ |
| `/dashboard/atm-card.html?id=` | Карточка банкомата: остаток, прогноз, **доход/расход**, оборот, кассеты |
| `/dashboard/atm-monitor.html` | Менеджер банкоматов (сборщик BTech) |
| `/dashboard/data-console.html` | Модуль данных: таблицы, полнота, догрузка |
| `/dashboard/incassation-plan.html` | План инкассаций (срочность 1–10, рейсы) |
| `/dashboard/savings.html` | Экономия: факт банка vs рекомендации + ИИ-помощник |
| `/dashboard/bxm-analytics.html` | Аналитика БХМ (кассиры по регионам), Excel |
| `/dashboard/cashiers.html` | Аналитика кассиров |
| `/dashboard/import.html` | Центр импорта реестров и отчётов |
| `/docs` | Swagger |

---

## Доход со снятий (новое)

Формула: **доход = выдача UZS × 1%** (процент задаётся в Экономике: `withdrawal_income_pct`, по умолчанию 1%).

**Источник:** `atm_monitor.btech_turnover_daily` — Σ(купюры × номинал) из отчётов BTech (`turnoverHistory`), не live-snapshot агента.

| Где | Что |
|---|---|
| Аналитика → вкладка **Доход** | KPI день / месяц / всего; фильтры **Все** · **Работают** · **Без оборота**; регионы; Excel |
| Карточка ATM | Блок «Доход и расход»: периоды Месяц / 3 месяца / Год / один день; расход — заготовка |

**Фильтры «Доход»:**

- **Все** — все ATM из монитора (с оборотом и без)
- **Работают** — как в «Состояние сети» (`working` + `busy`)
- **Без оборота** — нет истории выдач в BTech → доход = 0 (на локальной базе обычно ~38 шт.)

**Важно для точности:**

1. Внутри платформы 1% от BTech-выдачи считается детерминированно (внутренний аудит формулы ≈ 100%).
2. Если агент offline / нет sync — **старые дни сохраняются**, новые могут быть пустыми (недосчёт, не «ломание» формулы).
3. Сверка с банковским P&L может отличаться (~1–2%): банк часто считает по host/processing, мы — по счётчикам кассет BTech.
4. На Mac история короче и as_of может отставать; на bank-сервере после полного sync глубина и свежесть выше.

API:

| Метод | Путь |
|---|---|
| `GET` | `/api/analytics/atm-income` |
| `GET` | `/api/analytics/atm-income/{atm_id}?days=366` |
| `POST` | `/api/analytics/atm-income/export` |

Вкладка «Свыше 400 млн» **заменена** на «Доход» (избыток остатка покрывается «Состоянием сети» и «Аналитикой ATM»).

---

## atm_monitor (встроен)

Фоновый сборщик опрашивает monitoring.btech.uz (~раз в 15 мин) → схема `atm_monitor`. Нужны `AUTH_USERNAME` / `AUTH_PASSWORD` в `.env` (или вход через Модуль данных).

- Опрос вручную: `POST /api/atm-monitor/poll`
- Инкассации/оборот: автораз в несколько часов; `python -m atm_monitor.encashments <id>`
- Методика экономии: [`docs/ekonomiya-inkassatsii.md`](docs/ekonomiya-inkassatsii.md)

### Прогноз (XGBoost)

Ежедневно в `00:00` (`TIMEZONE`), горизонт 7 дней, low-cash / рекомендуемая загрузка.  
`POST /api/analytics/forecast/run` — переобучить сейчас.  
`ATM_FORECAST=0` — отключить автопереобучение.

---

## API (кратко)

Полный список — Swagger `/docs`.

| Область | Примеры |
|---|---|
| ATM реестр | `GET /api/atms`, импорт XLSX, алерты, baseline |
| Состояние / аналитика | `GET /api/analytics/atm-status`, `…/encashments`, `…/abc`, `…/atm-efficiency`, **`…/atm-income`** |
| Карточка | `GET /api/atm-monitor/card?id=` (в ответе есть `income`) |
| Инкассация | `/api/incassation/queue`, `/api/incassation/plan`, OSRM |
| Экономия | `/api/savings/summary`, `/api/settings/economics` |
| Касса / ВАШ | branch-ledger, vash/operations, sqb-rates |
| Кассиры | `/api/cashiers/import`, `/api/cashiers/analytics` |
| Auth | `/api/auth/login`, роли и страницы в `/admin` |

---

## Структура

```
api/main.py                 # FastAPI
api/core/                   # ATM, касса, кассиры, economics, savings, atm_income
atm_monitor/                # сборщик BTech, прогноз, encashments
dashboard/                  # UI
docs/                       # методики и требования
migrations/                 # schema + sqlite→postgres
tests/                      # pytest → bank_intelligence_test
```

---

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DATABASE_URL` | `postgresql://localhost:5432/bank_intelligence` | PostgreSQL |
| `APP_PORT` | `8080` | Порт |
| `AUTH_USERNAME` / `AUTH_PASSWORD` | — | BTech для сборщика |
| `POLL_INTERVAL_MINUTES` | `15` | Интервал опроса |
| `AUTH_DISABLED` | `1` | `0` — включить вход и роли |
| `SECRET_KEY` | временный | Cookie-сессии (задайте свой в проде) |
| `ATM_COLLECTOR` / `ATM_FORECAST` | `1` | Сборщик / прогноз |
| `LOW_CASH_PCT` / `WARNING_CASH_PCT` | `0.20` / `0.40` | Пороги наличных |
| `DEFAULT_CAPACITY` | `400000000` | Ёмкость ATM, UZS |
| `OPENROUTER_API_KEY` | — | ИИ на странице экономии |

Экономический параметр **доли дохода со снятия**: UI «Экономия» / `withdrawal_income_pct` (если не задан → 1%).

---

## Авторизация

По умолчанию вход **выключен**. `AUTH_DISABLED=0` — логин, роли (`atm_map`, `atm_analytics`, `treasury`, `hr_cashiers`…), админка `/admin`.  
Первый `admin` и пароль — в логе и `data/admin_credentials.txt` (не в git).

---

## Тесты и CI

```bash
pytest
```

База тестов: `TEST_DATABASE_URL` (имя должно оканчиваться на `_test`).  
CI: `.github/workflows/ci.yml` на push / PR.

---

## Частые проблемы

| Симптом | Решение |
|---|---|
| Порт занят | `./run.sh` сам освободит; или `APP_PORT=8081 ./run.sh` |
| PostgreSQL недоступен | `brew services start postgresql@16` / проверить `DATABASE_URL` |
| Нет живых данных ATM | Войти в BTech через Модуль данных или задать `AUTH_*` |
| Доход «пустой» / старый as_of | Дождаться sync turnover; на проде база обычно полнее, чем на Mac |
| Чистая база | `dropdb bank_intelligence` — пересоздастся при старте |

---

## ИИ-помощник (Экономия)

На `/dashboard/savings.html`: в модель уходят только обезличенные плейсхолдеры; числа подставляет браузер. Нужен `OPENROUTER_API_KEY`.
