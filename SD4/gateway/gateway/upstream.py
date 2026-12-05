"""Пересылка запроса в сервис. Любой сбой сервиса превращается в понятный ответ gateway."""

import httpx
from fastapi.responses import JSONResponse, Response


def error_response(status_code: int, error: str, service: str, message: str) -> JSONResponse:
    body = {"error": error, "service": service, "message": message}
    return JSONResponse(body, status_code=status_code)


class Upstream:
    def __init__(self, service: str, http: httpx.AsyncClient) -> None:
        self.service = service
        self._http = http

    async def forward(
        self, method: str, path: str, user_id: str, content: bytes | None = None
    ) -> Response:
        """Ответы сервиса (в том числе 4xx) отдаются как есть: gateway только маршрутизирует."""
        headers = {"X-User-Id": user_id}
        if content is not None:
            headers["Content-Type"] = "application/json"
        try:
            reply = await self._http.request(method, path, headers=headers, content=content)
        except httpx.TimeoutException:
            return error_response(
                504, "service_timeout", self.service, f"{self.service} не ответил вовремя"
            )
        except httpx.TransportError:
            return error_response(
                503,
                "service_unavailable",
                self.service,
                f"{self.service} недоступен, повторите запрос позже",
            )
        if reply.status_code >= 500:
            return error_response(
                502, "service_error", self.service, f"{self.service} ответил ошибкой"
            )
        return Response(
            reply.content,
            status_code=reply.status_code,
            media_type=reply.headers.get("content-type", "application/json"),
        )

    async def is_alive(self) -> bool:
        try:
            return (await self._http.get("/health", timeout=1)).is_success
        except httpx.HTTPError:
            return False
