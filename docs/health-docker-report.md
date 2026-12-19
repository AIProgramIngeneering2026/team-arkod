# Практика 7.3 и 7.5. Состояние сервиса и запуск после клонирования

Задача [#74](https://github.com/AIProgramIngeneering2026/team-arkod/issues/74).
Проверки выполнены 19 декабря 2026 года на Windows с Docker Engine 27.4.0,
Docker Compose v2.31.0-desktop.2, Python 3.14.11 в Linux-контейнере и PostgreSQL 17.12.
Ветка `feat/74-health-docker` создана от `origin/main` (`0ce681f`).
Проверялась реализация из коммита `5e59e21`.

## 7.5. Запуск из чистого клона

Из PowerShell создан отдельный клон локальной ветки. Параметр `--no-local`
обеспечивает обычное копирование средствами Git.

```powershell
git clone --no-local --branch feat/74-health-docker --single-branch G:/learn_kirill/arcod_apl C:/Temp/arkod-pr74-clean-5e59e21
Set-Location C:/Temp/arkod-pr74-clean-5e59e21
git status --short --branch
git rev-parse --short HEAD
Test-Path .env
Test-Path var
```

Результат:

```text
## feat/74-health-docker...origin/feat/74-health-docker
5e59e21
False
False
```

Для проверки из окружения процесса удалены переменные с локальными настройками.
Использован новый Compose-проект с отдельным томом БД.

```powershell
foreach ($setting in @('ARKOD_FOOTBALL_DATA_TOKEN','ARKOD_FOOTBALL_DATA_BASE_URL','ARKOD_JWT_SECRET','POSTGRES_PASSWORD','ARKOD_PORT','DATABASE_URL','PGPASSWORD','TEST_DATABASE_URL')) {
    Remove-Item -LiteralPath "Env:$setting" -ErrorAction SilentlyContinue
}
docker compose -p arkod-pr74-clean up --build -d --wait
docker compose -p arkod-pr74-clean ps
docker compose -p arkod-pr74-clean exec -T db psql -U arkod -d arkod -c 'SELECT version FROM schema_migrations ORDER BY version;'
```

Сборка образа с зависимостями из `uv.lock` завершилась успешно. Создан новый
том `arkod-pr74-clean_pgdata`. Оба контейнера получили статус `healthy`.
Миграции PostgreSQL вернули две строки со значениями `1` и `2`.
Проверка внутри контейнера подтвердила отсутствие токена внешнего источника.

```text
External token configured: False
```

## 7.3. Состояние сервиса при отказе PostgreSQL

Readiness проверяет текущее соединение с хранилищем Job, liveness проверяет
ответ HTTP-приложения. Успешные и неуспешные проверки не требуют JWT.

```powershell
$appId = docker compose -p arkod-pr74-clean ps -q app
docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' $appId
curl.exe -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8080/health/live
curl.exe -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8080/health/ready
docker compose -p arkod-pr74-clean stop db
docker compose -p arkod-pr74-clean ps -a
curl.exe -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8080/health/ready
curl.exe -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8080/health/live
docker compose -p arkod-pr74-clean start db
curl.exe -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8080/health/ready
curl.exe -sS -w ' HTTP %{http_code}\n' http://127.0.0.1:8080/health/live
$appId = docker compose -p arkod-pr74-clean ps -q app
docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' $appId
```

При запуске PostgreSQL запрос readiness повторялся до получения HTTP 200.
Фактические HTTP-ответы:

| Состояние PostgreSQL | Readiness | Liveness |
|---|---|---|
| До остановки | `200 {"status":"ready"}` | `200 {"status":"alive"}` |
| После `stop db`, контейнер БД `Exited (0)` | `503 {"status":"not_ready"}` | `200 {"status":"alive"}` |
| После `start db` | `200 {"status":"ready"}` | `200 {"status":"alive"}` |

Значения `docker inspect` совпали до и после отказа.

| Поле | До | После |
|---|---|---|
| ID контейнера (сокращённый) | `16ef87067fb6` | `16ef87067fb6` |
| `StartedAt` (UTC) | `2026-12-19T17:22:56.69015814Z` | `2026-12-19T17:22:56.69015814Z` |
| `RestartCount` | `0` | `0` |

Готовность восстановилась без перезапуска приложения.

## Проверка работы Job в контейнерах

Сгенерирован временный JWT для демонстрационного пользователя `demo` внутри
контейнера по команде из README. Сам токен в отчёт не включён.
`GET /api/v1/matches` вернул 11 искусственных матчей, включая матч `123`.
Выполнены запросы к API с этим токеном и различными ключами идемпотентности.

| Запрос | Фактический результат |
|---|---|
| `POST /api/v1/jobs`, `compare_teams`, `match_id: 123` | HTTP 202, создана Job `81581d8c-0700-4485-946f-14991e7d7523` |
| `GET /api/v1/jobs/{id}` | `done` |
| `GET /api/v1/jobs/{id}/result` | HTTP 200 |
| Повторный POST с тем же ключом и параметрами | Тот же UUID |
| GET состояния исходной Job после восстановления БД | Тот же UUID, `done` |
| Новый POST после восстановления БД, `predict_outcome`, `match_id: 123` | HTTP 202, Job `5c96009f-b424-4bee-b50f-f1accece26fc` |
| GET состояния и результата новой Job | `done`, HTTP 200 |

## Автоматические тесты и покрытие

Тесты выполнены в том же чистом клоне с реальным PostgreSQL, каждый
интеграционный тест PostgreSQL использует отдельную временную схему.

```powershell
docker compose -p arkod-pr74-clean run --rm app sh -c 'TEST_DATABASE_URL=$DATABASE_URL DATABASE_URL= uv run --locked coverage run -m pytest -q && uv run --locked coverage report --fail-under=80 && uv run --locked coverage report --fail-under=90 src/arkod/domain/job.py && uv run --locked coverage report --fail-under=90 src/arkod/application/dispatcher.py'
```

Фактический результат `262 passed, 1 warning in 23.42s`. Предупреждение
`StarletteDeprecationWarning` относится к использованию `httpx` в TestClient.

Дополнительно запущена команда из README:

```powershell
docker compose -p arkod-pr74-clean run --rm app sh -c 'TEST_DATABASE_URL="$DATABASE_URL" DATABASE_URL= python -m pytest -q'
```

Результат `262 passed, 1 warning in 21.88s`.

| Метрика | Результат | Порог CI |
|---|---:|---:|
| Общее покрытие | 92.16% | 80% |
| Job | 97.94% | 90% |
| Dispatcher | 94.10% | 90% |

Введены тесты доступности обеих проверок без авторизации, независимости
liveness от репозитория и неготовности при закрытом SQLite-соединении.
Тест с настоящим PostgreSQL проверяет readiness, затем имитирует ошибку
подключения psycopg и проверяет восстановление в том же lifespan приложения.
Физическая остановка PostgreSQL проверена вручную выше.

## Остановка

```powershell
docker compose -p arkod-pr74-clean down
docker compose -p arkod-pr74-clean ps -a
docker volume ls --filter name=arkod-pr74-clean_pgdata
```

Команда завершилась успешно. Список контейнеров проекта пуст, а том
`arkod-pr74-clean_pgdata` присутствует в списке томов.
