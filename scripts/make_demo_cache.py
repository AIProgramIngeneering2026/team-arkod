import json
from pathlib import Path

target = {
    "id": 123,
    "utc_date": "2099-12-05T15:00:00Z",
    "status": "TIMED",
    "home_team": {"id": 1, "name": "Home"},
    "away_team": {"id": 2, "name": "Away"},
}

games = [
    {
        **target,
        "id": i,
        "status": "FINISHED",
        "utc_date": f"2026-05-{i:02}T15:00:00Z",
        "finished_at": f"2026-05-{i:02}T17:00:00Z",
        "score": {"home": 2, "away": 1},
    }
    for i in range(1, 11)
]

cache = {"last_updated": "2026-11-29T08:00:00Z", "items": [target, *games]}

path = Path("var/demo-matches.json")
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(cache, indent=2), encoding="utf-8")
print(f"Создан {path} — матч 123 и 10 сыгранных матчей.")