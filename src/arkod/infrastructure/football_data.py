"""HTTP-адаптер расписания football-data.org (API v4)."""

import asyncio
import json
import os
from datetime import UTC, datetime

import httpx

from arkod.application.ports import SnapshotError
from arkod.infrastructure.match_cache import Schedule, read_schedule


DEFAULT_BASE_URL = "https://api.football-data.org/v4"
RETRYABLE_STATUSES = {502, 503, 504}
RETRY_DELAY = 0.1


def _status_error(status: int) -> SnapshotError:
    if status == 429:
        return SnapshotError("SOURCE_RATE_LIMITED", "Превышен лимит запросов к источнику")
    if 400 <= status <= 599:
        return SnapshotError("SOURCE_UNAVAILABLE", f"Источник вернул HTTP {status}")
    return SnapshotError("SOURCE_BAD_DATA", f"Ожидался HTTP 200, получен {status}")


def _is_retryable(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in RETRYABLE_STATUSES
    return isinstance(error, (TimeoutError, httpx.NetworkError, httpx.RemoteProtocolError))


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
    """Загрузка расписания с ограниченным временем ожидания и числом попыток."""

    def __init__(
        self, base_url: str = DEFAULT_BASE_URL, token: str | None = None,
        timeout: float = 3.0, total_timeout: float = 5.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.total_timeout = total_timeout

    async def get_schedule(self) -> Schedule:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-Auth-Token"] = self.token

        try:
            async with asyncio.timeout(self.total_timeout):
                # Редирект мог бы скрыть нарушение контракта или передать токен другому хосту.
                async with httpx.AsyncClient(
                    headers=headers, timeout=None, follow_redirects=False,
                ) as client:
                    try:
                        body = await self._read_response(client)
                    except (TimeoutError, httpx.RequestError, httpx.HTTPStatusError) as exc:
                        if not _is_retryable(exc):
                            raise
                        await asyncio.sleep(RETRY_DELAY)
                        body = await self._read_response(client)
        except httpx.HTTPStatusError as exc:
            raise _status_error(exc.response.status_code) from exc
        except TimeoutError as exc:
            raise SnapshotError("SOURCE_UNAVAILABLE", "Истекло время ожидания ответа источника") from exc
        except httpx.DecodingError as exc:
            raise SnapshotError("SOURCE_BAD_DATA", "Некорректное кодирование ответа источника") from exc
        except httpx.RequestError as exc:
            raise SnapshotError(
                "SOURCE_UNAVAILABLE", "Не удалось получить ответ источника"
            ) from exc

        return _normalize_schedule(body)

    async def _read_response(self, client: httpx.AsyncClient) -> bytes:
        async with (
            asyncio.timeout(self.timeout),
            client.stream("GET", f"{self.base_url}/competitions/PL/matches") as response,
        ):
            response.raise_for_status()
            body = await response.aread()

            if response.status_code != 200:
                raise _status_error(response.status_code)
            content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if content_type != "application/json":
                raise SnapshotError(
                    "SOURCE_BAD_DATA",
                    "Ожидался заголовок Content-Type со значением application/json",
                )
            if response.headers.get("X-API-Version", "").strip() != "v4":
                raise SnapshotError(
                    "SOURCE_BAD_DATA",
                    "Ожидался заголовок X-API-Version со значением v4",
                )
            return body


async def load_schedule() -> Schedule:
    """При настроенном HTTP-источнике загрузить расписание; иначе читать кэш."""
    base_url = os.getenv("ARKOD_FOOTBALL_DATA_BASE_URL")
    token = os.getenv("ARKOD_FOOTBALL_DATA_TOKEN")
    if not base_url and not token:
        return await asyncio.to_thread(read_schedule)

    try:
        return await FootballDataClient(base_url or DEFAULT_BASE_URL, token).get_schedule()
    except SnapshotError as source_error:
        try:
            return await asyncio.to_thread(read_schedule)
        except SnapshotError:
            # Не маскируем причину отказа внешней интеграции отсутствующим кэшем.
            raise source_error from None
