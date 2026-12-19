import logging
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse

from arkod.api.errors import error_response
from arkod.event_log import log_event


HTTP_METHODS = {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}


def request_correlation_id(scope) -> str:
    state = scope.setdefault("state", {})
    if "correlation_id" not in state:
        state["correlation_id"] = str(uuid4())
    return state["correlation_id"]


class CorrelationMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        correlation_id = request_correlation_id(scope)
        state = scope["state"]
        status = None

        async def send_with_correlation(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Correlation-ID"] = correlation_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_correlation)
        except Exception:
            if status is not None:
                raise
            response = JSONResponse(
                status_code=500,
                content=error_response(
                    code="INTERNAL_ERROR",
                    message="Внутренняя ошибка сервера.",
                    request_id=correlation_id,
                    details=[{
                        "field": "request",
                        "message": "Передайте request_id службе поддержки.",
                    }],
                ),
            )
            await response(scope, receive, send_with_correlation)
        finally:
            route = scope.get("route")
            method = scope["method"]
            level = logging.ERROR if status is not None and status >= 500 else logging.INFO
            log_event(
                "http_request",
                level=level,
                correlation_id=correlation_id,
                job_id=state.get("job_id"),
                method=method if method in HTTP_METHODS else None,
                route=getattr(route, "path", None),
                status_code=status,
            )
