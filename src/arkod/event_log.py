"""Structured events emitted by the API and worker."""

import json
import logging
from datetime import UTC, datetime


_logger = logging.getLogger("arkod.events")
_logger.setLevel(logging.INFO)
_logger.addHandler(logging.StreamHandler())
_logger.propagate = False


def log_event(event: str, *, level: int = logging.INFO, **fields: object) -> None:
    _logger.log(level, json.dumps({
        "time": datetime.now(UTC).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
        **fields,
    }))
