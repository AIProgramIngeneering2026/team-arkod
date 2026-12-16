from starlette.responses import JSONResponse

from arkod.api.correlation import request_correlation_id
from arkod.api.errors import error_response


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app
        self.limit = 65_536

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return

            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.limit:
                response = JSONResponse(
                    status_code=413,
                    content=error_response(
                        code="PAYLOAD_TOO_LARGE",
                        message="Тело запроса слишком большое.",
                        request_id=request_correlation_id(scope),
                        details=[{
                            "field": "request.body",
                            "message": "Максимальный размер — 65536 байт.",
                        }],
                    ),
                )
                return await response(scope, receive, send)

            body.extend(chunk)
            if not message.get("more_body", False):
                break

        # Передаём FastAPI уже проверенное тело.
        delivered = False

        async def receive_checked():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, receive_checked, send)
