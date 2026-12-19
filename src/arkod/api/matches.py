import os
from datetime import UTC, date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ValidationError

from arkod.api.auth import get_owner_id
from arkod.api.correlation import request_correlation_id
from arkod.api.errors import error_response

from arkod.application.ports import SnapshotError
from arkod.infrastructure.football_data import load_schedule

router = APIRouter(prefix="/api/v1", tags=["Matches"])

MatchStatus = Literal[
    "SCHEDULED", "TIMED", "IN_PLAY", "PAUSED",
    "FINISHED", "POSTPONED", "SUSPENDED", "CANCELLED",
]


class Team(BaseModel):
    id: int
    name: str
    short_name: str | None = None


class Score(BaseModel):
    home: int | None = None
    away: int | None = None


class CachedMatch(BaseModel):
    id: int
    utc_date: AwareDatetime
    status: MatchStatus
    home_team: Team
    away_team: Team
    matchday: int | None = None
    score: Score | None = None
    last_updated: AwareDatetime | None = None


class Schedule(BaseModel):
    last_updated: AwareDatetime
    items: list[CachedMatch]


@router.get("/matches")
async def list_matches(
    owner_id: Annotated[str, Depends(get_owner_id)],
    request: Request,
    date_from: date | None = None,
    date_to: date | None = None,
    status: MatchStatus | None = None,
    team_id: Annotated[int | None, Query(ge=1)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    if date_from and date_to and date_from > date_to:
        message = "Дата начала должна быть не позже даты окончания."
        return JSONResponse(
            status_code=422,
            content=error_response(
                code="VALIDATION_ERROR",
                message=message,
                request_id=request_correlation_id(request.scope),
                details=[
                    {"field": "date_from", "message": message},
                    {"field": "date_to", "message": message},
                ],
            ),
        )

    
    try:
        schedule = await load_schedule()
    except SnapshotError:
        return JSONResponse(
            status_code=503,
            content=error_response(
                code="SERVICE_UNAVAILABLE",
                message="Расписание матчей временно недоступно.",
                request_id=request_correlation_id(request.scope),
                details=[{"field": "service", "message": "Не удалось получить расписание из источника или кэша."}],
            ),
        )

    matches = []
    for match in schedule.items:
        match_day = match.utc_date.astimezone(UTC).date()
        if date_from and match_day < date_from:
            continue
        if date_to and match_day > date_to:
            continue
        if status and match.status != status:
            continue
        if team_id is not None and team_id not in (match.home_team.id, match.away_team.id):
            continue
        matches.append(match)

    matches.sort(key=lambda match: (match.utc_date, match.id))
    start = (page - 1) * page_size
    items = []
    for match in matches[start:start + page_size]:
        item = match.model_dump(mode="json", exclude={"finished_at"})
        item["last_updated"] = (match.last_updated or schedule.last_updated).isoformat()
        items.append(item)

    return {"items": items, "page": page, "page_size": page_size, "total": len(matches)}
