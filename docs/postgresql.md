# PostgreSQL и миграция данных

## Практика 7.4. Хранение и миграция

Для хранения Job используется PostgreSQL 17.
Подключение реализовано через psycopg 3.

Класс `PostgresJobRepository` реализует контракт `JobRepository`
и поддерживает:

- создание и получение Job;
- поиск задачи по публичному UUID и владельцу;
- идемпотентность запросов;
- транзакционное изменение состояния;
- сохранение результатов и ошибок;
- сохранение correlation ID;
- восстановление фоновых задач;
- автоматическое применение миграций.

## Запуск PostgreSQL

Команды выполняются из корня проекта в PowerShell.

```powershell
docker run --name arkod-postgres `
  -e POSTGRES_USER=arkod `
  -e POSTGRES_PASSWORD=arkod_dev `
  -e POSTGRES_DB=arkod `
  -p 127.0.0.1:5432:5432 `
  -v arkod_pgdata:/var/lib/postgresql/data `
  -d postgres:17
```

Используются демонстрационные учётные данные для локальной разработки.

Проверка готовности:

```powershell
docker exec arkod-postgres pg_isready -U arkod -d arkod
```

Установка зависимостей:

```powershell
uv sync --locked
```

Настройка подключения:

```powershell
$env:DATABASE_URL="postgresql://arkod:arkod_dev@127.0.0.1:5432/arkod"
```

При наличии DATABASE_URL приложение использует PostgreSQL.
При отсутствии переменной сохраняется совместимость с SQLite.

## Миграции схемы

SQL-миграции расположены в `migrations/postgresql/`.

| Файл | Назначение |
|---|---|
| 0001_jobs_and_idempotency.sql | Создание таблиц Job и ключей идемпотентности |
| 0002_job_indexes.sql | Создание индексов |

Миграции автоматически применяются при создании PostgresJobRepository.
Применённые версии сохраняются в таблице schema_migrations.

Повторный запуск пропускает ранее применённые миграции.
Транзакционная advisory-блокировка защищает от одновременного
применения миграций несколькими процессами.

Применение миграций:

```powershell
uv run python -c "import os; from arkod.infrastructure.postgres_job_repository import PostgresJobRepository; repo = PostgresJobRepository(os.environ['DATABASE_URL']); print(repo.ping())"
```

Проверка таблиц и версий:

```powershell
docker exec arkod-postgres psql -U arkod -d arkod -c "\dt"
docker exec arkod-postgres psql -U arkod -d arkod -c "SELECT * FROM schema_migrations ORDER BY version;"
```

## Транзакции и идемпотентность

Изменение Job выполняется внутри транзакции PostgreSQL.
Для блокировки изменяемой записи используется SELECT FOR UPDATE.

Создание задачи защищено транзакционной advisory-блокировкой
по владельцу и ключу идемпотентности.

Повторный запрос с тем же ключом и параметрами возвращает
исходную Job. Изменение параметров вызывает IdempotencyConflict.

## Перенос данных из SQLite

Скрипт `scripts/migrate_sqlite_to_postgres.py` переносит
таблицы jobs и idempotency_keys.

Сохраняются идентификаторы, владельцы, параметры, результаты,
ошибки, временные метки, состояния и correlation ID.

Исходная SQLite открывается в режиме чтения.
Целевая схема должна содержать пустую таблицу jobs.
При обнаружении существующих задач перенос прекращается.

После переноса обновляется счётчик идентификаторов PostgreSQL.

Перед переносом следует остановить запись в исходную базу.

### Создание демонстрационной Job

```powershell
uv run python -c "from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository; r=SQLiteJobRepository('var/migration_demo.sqlite'); j=r.create_or_get(owner_id='migration-user', idempotency_key='migration-demo-key-0001', operation='compare_teams', params={'match_id':123}, correlation_id='migration-correlation-001'); print(j.job.public_id); r.close()"
```

Для демонстрации отменённой Job выполните следующий код Python
через `uv run python` в корне проекта.

```python
from arkod.infrastructure.sqlite_job_repository import SQLiteJobRepository

repo = SQLiteJobRepository("var/migration_demo.sqlite")

for job_id in repo.pending_ids():
    with repo.transaction(job_id) as record:
        record.job.cancel()

repo.close()
```

### Подготовка отдельной схемы

```powershell
docker exec arkod-postgres psql -U arkod -d arkod -c "CREATE SCHEMA migration_demo;"
$originalDatabaseUrl = $env:DATABASE_URL
$env:DATABASE_URL="postgresql://arkod:arkod_dev@127.0.0.1:5432/arkod?options=-csearch_path%3Dmigration_demo"
```

### Выполнение переноса

```powershell
uv run python scripts/migrate_sqlite_to_postgres.py var/migration_demo.sqlite
```

Полученный результат:

```text
Migrated jobs: 1
Migrated idempotency keys: 1
MIGRATION COMPLETED
```

### Проверка данных

```powershell
docker exec arkod-postgres psql -U arkod -d arkod -c "SELECT id, public_id, owner_id, operation, status, correlation_id FROM migration_demo.jobs;"
docker exec arkod-postgres psql -U arkod -d arkod -c "SELECT * FROM migration_demo.idempotency_keys;"
```

Результат проверки 16 декабря 2026 года:

| Поле | Значение |
|---|---|
| ID | 1 |
| Public ID | 11c9382c-cbd5-4a2a-a840-561289327f58 |
| Owner | migration-user |
| Operation | compare_teams |
| Match ID | 123 |
| Status | cancelled |
| Correlation ID | migration-correlation-001 |

### Проверка через приложение

Через FastAPI TestClient с JWT-авторизацией выполнен запрос:

```http
GET /api/v1/jobs/11c9382c-cbd5-4a2a-a840-561289327f58
```

Получен HTTP 200.

```json
{
  "id": "11c9382c-cbd5-4a2a-a840-561289327f58",
  "operation": "compare_teams",
  "match_id": 123,
  "status": "cancelled",
  "created_at": "2026-12-16T12:50:54.657501+00:00",
  "updated_at": "2026-12-16T12:50:54.659513+00:00",
  "started_at": null,
  "finished_at": "2026-12-16T12:50:54.659513+00:00"
}
```

Публичный идентификатор, состояние, операция и параметры сохранены.

Возврат к основной схеме:

```powershell
$env:DATABASE_URL = $originalDatabaseUrl
```

## Интеграционные тесты

Создание тестовой базы выполняется один раз:

```powershell
docker exec arkod-postgres psql -U arkod -d arkod -c "CREATE DATABASE arkod_test;"
```

Настройка тестового подключения:

```powershell
$env:TEST_DATABASE_URL="postgresql://arkod:arkod_dev@127.0.0.1:5432/arkod_test"
```

Каждый тест PostgreSQL использует отдельную временную схему,
которая удаляется после завершения проверки.

Запуск тестов репозитория:

```powershell
uv run python -m pytest tests/test_postgres_job_repository.py -v
```

Автоматическое воспроизведение переноса из SQLite
и проверки результата через HTTP API:

```powershell
uv run python -m pytest tests/test_postgres_job_repository.py::test_sqlite_to_postgres_migration -v
```

Полная проверка проекта:

```powershell
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
uv run --locked coverage run -m pytest -q
uv run --locked coverage report
```

Без TEST_DATABASE_URL интеграционные тесты PostgreSQL пропускаются.
В GitHub Actions для них настроен сервис PostgreSQL 17.

## Результаты локальной проверки

Окружение: Windows, Python 3.14.5, PostgreSQL 17.12.

| Проверка | Результат |
|---|---|
| Тесты PostgreSQL | 15 passed |
| Все тесты проекта | 256 passed |
| Общее покрытие | 91.99% |
| PostgresJobRepository | 88.24% |
| Job | 97.94% |
| Dispatcher | 94.16% |

Проверены повторное применение миграций, транзакции,
идемпотентность, конкурентное создание задач, сохранение
состояния и доступность перенесённой Job через API.

## Остановка и повторный запуск

```powershell
docker stop arkod-postgres
docker start arkod-postgres
```

Данные сохраняются в Docker volume arkod_pgdata.
