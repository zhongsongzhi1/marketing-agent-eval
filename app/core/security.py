"""可选 API Key 鉴权：配置 API_KEY 后业务接口要求 X-API-Key。"""

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import settings

PUBLIC_PREFIXES = ("/health", "/docs", "/redoc", "/openapi.json")


def _is_public(path: str) -> bool:
    return path == "/" or path.startswith(PUBLIC_PREFIXES)


class ApiKeyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        api_key = settings.API_KEY
        if (
            api_key
            and request.method != "OPTIONS"
            and not _is_public(request.url.path)
            and request.headers.get("x-api-key") != api_key
        ):
            return JSONResponse(
                {"detail": "invalid or missing api key"}, status_code=401
            )
        return await call_next(request)
