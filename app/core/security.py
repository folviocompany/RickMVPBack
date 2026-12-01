"""Controles para o MVP local. Não substituem autenticação e autorização corporativas."""

import ipaddress
import logging
import uuid
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from app.core.config import get_settings


class LocalSecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        settings = get_settings()
        headers = Headers(scope=scope)
        request_id = str(uuid.uuid4())
        started = False

        async def secure_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                response = MutableHeaders(scope=message)
                response["X-Content-Type-Options"] = "nosniff"
                response["Referrer-Policy"] = "no-referrer"
                response["Cache-Control"] = "no-store"
                response["X-Request-ID"] = request_id
                response["X-Frame-Options"] = "DENY"
            await send(message)

        async def reject(code, detail):
            await JSONResponse({"detail": detail}, status_code=code)(scope, receive, secure_send)

        try:
            peer = ipaddress.ip_address(scope.get("client", ("", 0))[0])
            if not peer.is_loopback:
                return await reject(403, "Este MVP permite acesso somente pelo computador local")
        except (ValueError, TypeError):
            return await reject(403, "Origem de conexão não permitida")
        try:
            host = urlsplit("//" + headers.get("host", ""))
            hostname = host.hostname
            _ = host.port
            if host.username or host.password or host.path or host.query or host.fragment:
                return await reject(400, "Host não permitido")
        except ValueError:
            return await reject(400, "Host não permitido")
        # Test harnesses must use localhost as well; Host validation prevents DNS rebinding.
        if hostname not in {"localhost", "127.0.0.1", "::1"}:
            return await reject(400, "Host não permitido")
        origin = headers.get("origin")
        if origin is not None and origin not in settings.frontend_origins:
            return await reject(403, "Origem do navegador não permitida")
        limit = settings.max_request_mb * 1024 * 1024
        length = headers.get("content-length")
        if length is not None:
            try:
                if int(length) < 0 or int(length) > limit:
                    return await reject(413, "Requisição excede o limite de tamanho")
            except ValueError:
                return await reject(400, "Content-Length inválido")
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(413, "Requisição excede o limite de tamanho")
            return message

        try:
            await self.app(scope, bounded_receive, secure_send)
        except Exception as exc:
            if started:
                raise
            logging.getLogger(__name__).error(
                "request_failed id=%s type=%s", request_id, type(exc).__name__
            )
            await reject(500, "Falha interna. Informe o identificador da requisição ao suporte")
