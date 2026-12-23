# Контракт рекомендации (практика 8)

## Вход RecommendationTool

Tool предоставляет `name`, `version` и `run(context)`. Контекст формируется из сохранённой Job, его поля имеют следующие типы.

| Поле | Тип | Условие |
|---|---|---|
| `operation` | строка `compare_teams` | всегда |
| `match_id` | целое число | всегда, из `job.params.match_id` |
| `status` | строка `done` или `failed` | всегда |
| `home_matches` | целое число | если в успешном результате есть `data.home.matches` |
| `away_matches` | целое число | если в успешном результате есть `data.away.matches` |
| `sample_size` | целое число | если в успешном результате есть `meta.used_match_ids`, передаётся длина списка |
| `error_code` | строка | если в неуспешной Job есть код ошибки |

Например, при нехватке истории вход выглядит так.

```json
{
  "operation": "compare_teams",
  "match_id": 123,
  "status": "failed",
  "error_code": "NOT_ENOUGH_DATA"
}
```

## Выход Tool

Tool возвращает объект, который вызывающая сторона проверяет по схеме `Recommendation`.

```json
{
  "action": "check_match_history",
  "reason": "Для сравнения не хватило сыгранных матчей. Проверьте полноту истории команд.",
  "evidence": [{"field": "error_code", "value": "NOT_ENOUGH_DATA"}],
  "confidence": 0.9
}
```

Допустимые действия образуют закрытый перечень.

| Действие | Смысл |
|---|---|
| `review_comparison` | Проверить выборку и результат сравнения |
| `check_match_history` | Проверить полноту исторических данных |
| `check_data_source` | Проверить состояние источника данных или причину ошибки |

`reason` должен содержать непробельный текст. `evidence` содержит хотя бы один факт из контекста. Каждый `field` должен присутствовать во входе, а `value` — совпадать с его значением и типом. Уверенность — конечное число от 0 до 1 включительно. Дополнительные поля в предложении и фактах запрещены, в частности `decision`, `status`, `job` и `operator_comment`. Прикладной код возвращает только проверенную модель рекомендации.

## HTTP API

Все запросы требуют действительный Bearer JWT владельца Job. Для чужих Job и предложений используется тот же ответ 404, что и для отсутствующих. Ответы содержат публичные UUID.

| Метод и путь | Результат |
|---|---|
| `POST /api/v1/jobs/{job_id}/analysis` | 200, создаёт предложение либо возвращает сохранённое для этой попытки |
| `GET /api/v1/jobs/{job_id}/analysis` | 200, читает предложение и решение, при отсутствии предложения возвращает `proposal: null` |
| `POST /api/v1/proposals/{proposal_id}/decision` | 200, записывает или возвращает существующее решение |

Обе операции по ID Job доступны для `compare_teams` в состояниях `done` и `failed`. Для POST анализа тело не требуется. GET не обращается к агенту. Для решения передаются выбор и обязательный комментарий с непробельным текстом. Дополнительные поля отклоняются, точность повтора проверяется по исходному тексту комментария.

```json
{
  "choice": "accept",
  "comment": "Проверю наличие сыгранных матчей в истории команд."
}
```

Все успешные ответы используют одну структуру. Здесь показано предложение после решения оператора.

```json
{
  "job_id": "93b11908-943a-441f-9ecc-29b6fcb98c5c",
  "proposal": {
    "id": "4e421912-eb50-472a-b2b1-42a679cfaeba",
    "status": "accepted",
    "created_at": "2026-12-24T10:00:00Z",
    "recommendation": {
      "action": "check_match_history",
      "reason": "Для сравнения не хватило сыгранных матчей. Проверьте полноту истории команд.",
      "evidence": [{"field": "error_code", "value": "NOT_ENOUGH_DATA"}],
      "confidence": 0.9
    },
    "decision": {
      "choice": "accept",
      "comment": "Проверю наличие сыгранных матчей в истории команд.",
      "decided_at": "2026-12-24T10:05:00Z"
    }
  }
}
```

До решения `status` равен `pending`, `decision` равен `null`. При выборе `reject` статус становится `rejected`. Время создания и решения устанавливает сервер в UTC. Для отсутствующего предложения GET возвращает `{"job_id": "93b11908-943a-441f-9ecc-29b6fcb98c5c", "proposal": null}`.

Ошибки используют существующий формат `error` с `code`, `message`, `details` и `request_id`.

| HTTP | Код | Причина |
|---|---|---|
| 400 | `BAD_REQUEST` | Некорректный JSON |
| 401 | `UNAUTHORIZED` | Недействительная аутентификация |
| 404 | `NOT_FOUND` | Job или предложение отсутствует либо принадлежит другому владельцу |
| 409 | `RESULT_NOT_READY` | Job ещё выполняется |
| 409 | `ANALYSIS_UNAVAILABLE` | Операция или конечное состояние вне выбранного сценария |
| 409 | `DECISION_CONFLICT` | Решение уже записано с другим выбором или комментарием |
| 413 | `PAYLOAD_TOO_LARGE` | Тело запроса больше 64 KiB |
| 422 | `VALIDATION_ERROR` | Некорректный UUID, выбор, комментарий или лишние поля |
| 502 | `INVALID_RECOMMENDATION` | Ответ Tool не прошёл проверку |
| 503 | `SERVICE_UNAVAILABLE` | Хранилище или компонент анализа недоступен |
| 504 | `ANALYSIS_TIMEOUT` | Истекло время выполнения Tool |

## Интерфейсы для интеграции

`RecommendationAnalyzer.analyze(job, *, correlation_id) -> Recommendation` получает снимок завершённой Job, формирует контекст по белому списку, вызывает `RecommendationTool.run(context)` и валидирует результат. При сбоях поднимает `InvalidRecommendation` или `AnalysisTimeout`.

`ProposalRepository` работает со снимками `Proposal` из `domain/analysis.py`. Модель содержит внутренний `job_id`, `attempt_id`, UUID `id`, `created_at`, `recommendation` и опциональное `decision`. Порты объявлены в `application/analysis.py`.

- `get_for_attempt(job_id, attempt_id) -> Proposal | None` возвращает сохранённое предложение конкретной попытки.
- `save_or_get(proposal) -> Proposal` атомарно вставляет предложение или возвращает победившую запись по паре Job и попытки.
- `get_by_id(proposal_id) -> Proposal | None` читает снимок для последующей проверки владельца Job в `AnalysisService`.
- `record_decision(proposal_id, decision) -> Proposal` атомарно сохраняет `OperatorDecision` (`choice`, `comment`, `decided_at`). При одинаковом выборе и комментарии возвращает исходную запись вместе с исходным временем. При изменении поднимает `DecisionConflict`. При отсутствии — `ProposalNotFound`. Ошибки БД преобразуются в `StorageError`.

При запуске приложения `app.state.analysis_service` получает `AnalysisService(job_repository, proposal_repository, analyzer)`. Для просмотра Job и результата используется существующий `Dispatcher`.
