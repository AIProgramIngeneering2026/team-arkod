import os
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ValidationError

from arkod.application.ports import SnapshotError
from arkod.domain.tool import Match, MatchParams, MatchSnapshot, PlayedMatch, ToolContext
from arkod.domain.tool import Team as DomainTeam

type MatchStatus = Literal[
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
    finished_at: AwareDatetime | None = None


class Schedule(BaseModel):
    last_updated: AwareDatetime
    items: list[CachedMatch]

def read_schedule() -> Schedule:
    path = Path(os.getenv("ARKOD_MATCH_CACHE", "var/matches.json"))
    try:
        return Schedule.model_validate_json(path.read_bytes())
    except OSError as exc:
        raise SnapshotError("SOURCE_UNAVAILABLE", "Кэш расписания недоступен") from exc
    except ValidationError as exc:
        raise SnapshotError("SOURCE_BAD_DATA", "Некорректный формат расписания") from exc


class CachedMatchData:
    def get_snapshot(
        self, operation: str, params: MatchParams, context: ToolContext
    ) -> MatchSnapshot:
        schedule = read_schedule()
        target = next((m for m in schedule.items if m.id == params.match_id), None)
        if target is None:
            raise SnapshotError("MATCH_NOT_FOUND", "Матч отсутствует в расписании")

        statuses = {
            "SCHEDULED": "scheduled", "TIMED": "scheduled",
            "IN_PLAY": "in_play", "PAUSED": "in_play", "SUSPENDED": "in_play",
            "FINISHED": "finished", "CANCELLED": "cancelled", "POSTPONED": "cancelled",
        }
        match = Match(
            id=target.id,
            league="PL",
            home=DomainTeam(target.home_team.id, target.home_team.name),
            away=DomainTeam(target.away_team.id, target.away_team.name),
            kickoff=target.utc_date,
            status=statuses[target.status],
        )

        history = []
        for item in schedule.items:
            if item.status != "FINISHED" or item.finished_at is None:
                continue
            if item.score is None or item.score.home is None or item.score.away is None:
                continue
            history.append(PlayedMatch(
                id=item.id,
                league="PL",
                finished_at=item.finished_at,
                home_id=item.home_team.id,
                away_id=item.away_team.id,
                home_goals=item.score.home,
                away_goals=item.score.away,
            ))

        return MatchSnapshot(match, tuple(history), "local-cache", schedule.last_updated)