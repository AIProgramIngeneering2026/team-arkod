"""HTTP-адаптер расписания football-data.org (API v4)."""

import json
import os
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from arkod.application.ports import SnapshotError
from arkod.infrastructure.match_cache import Schedule, read_schedule


DEFAULT_BASE_URL = "https://api.football-data.org/v4"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Не скрываем 3xx и не передаём X-Auth-Token другому адресу.
        return None


def _status_error(status: int) -> SnapshotError:
    if status == 429:
        return SnapshotError("SOURCE_RATE_LIMITED", "Превышен лимит запросов к источнику")
    if 400 <= status <= 599:
        return SnapshotError("SOURCE_UNAVAILABLE", f"Источник вернул HTTP {status}")
    return SnapshotError("SOURCE_BAD_DATA", f"Ожидался HTTP 200, получен {status}")


def _normalize_team(team: dict) -> dict:
    return {"id": team["id"], "name": team["name"], "short_name": team.get("shortName")}


def _normalize_schedule(body: bytes) -> Schedule:
    try:
        matches = json.loads(body)["matches"]
        if not isinstance(matches, list):
            raise TypeError("matches must be a list")
        items = []
        for match in matches:
            score = match.get("score")
            items.append({
                "id": match["id"],
                "utc_date": match["utcDate"],
                "status": match["status"],
                "home_team": _normalize_team(match["homeTeam"]),
                "away_team": _normalize_team(match["awayTeam"]),
                "matchday": match.get("matchday"),
                "score": score["fullTime"] if score is not None else None,
                "last_updated": match.get("lastUpdated"),
            })
        schedule = Schedule.model_validate({"last_updated": datetime.now(UTC), "items": items})
        for match in schedule.items:
            score = match.score
            if score is not None and any(goals is not None and goals < 0 for goals in (score.home, score.away)):
                raise ValueError("Match goals must be non-negative")
        return schedule
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        # ValidationError и JSONDecodeError наследуются от ValueError.
        raise SnapshotError("SOURCE_BAD_DATA", "Некорректный формат ответа источника") from exc


class FootballDataClient:
    """Одна попытка GET; адрес поставщика можно заменить локальным fake."""

    def __init__(
        self, base_url: str = DEFAULT_BASE_URL, token: str | None = None,
        timeout: float = 5.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = build_opener(_NoRedirect())

    def get_schedule(self) -> Schedule:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-Auth-Token"] = self.token

        request = Request(f"{self.base_url}/competitions/PL/matches", headers=headers)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read()

                if response.status != 200:
                    raise _status_error(response.status)

                if response.headers.get_content_type() != "application/json":
                    raise SnapshotError(
                        "SOURCE_BAD_DATA",
                        "Ожидался заголовок Content-Type со значением application/json",
                    )

                if response.headers.get("X-API-Version", "").strip() != "v4":
                    raise SnapshotError(
                        "SOURCE_BAD_DATA",
                        "Ожидался заголовок X-API-Version со значением v4",
                    )
        except HTTPError as exc:
            exc.close()
            raise _status_error(exc.code) from exc
        except (OSError, HTTPException) as exc:
            raise SnapshotError(
                "SOURCE_UNAVAILABLE", "Не удалось получить ответ источника"
            ) from exc

        return _normalize_schedule(body)


def load_schedule() -> Schedule:
    """При настроенном HTTP-источнике загрузить расписание; иначе читать кэш."""
    base_url = os.getenv("ARKOD_FOOTBALL_DATA_BASE_URL")
    token = os.getenv("ARKOD_FOOTBALL_DATA_TOKEN")
    if not base_url and not token:
        return read_schedule()

    try:
        return FootballDataClient(base_url or DEFAULT_BASE_URL, token).get_schedule()
    except SnapshotError as source_error:
        try:
            return read_schedule()
        except SnapshotError:
            # Не маскируем причину отказа внешней интеграции отсутствующим кэшем.
            raise source_error from None
