"""OAuth sign-in for clients that cannot save a custom header."""
from __future__ import annotations

import html
import secrets
import time

from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_hub import person, texts

MCP_PATH = "/mcp"
SIGN_IN_PATH = "/sign-in"
# Сколько живут незавершенный вход (номер на странице) и выданный код, в секундах.
PENDING_SECONDS = 600
# Scope, который хаб показывает в описании сервера входа: по нему Claude запрашивает доступ с обновлением.
SCOPES_SUPPORTED = ["offline_access"]
NO_STORE = {"Cache-Control": "no-store"}


class AnyScopes(list[str]):
    """Набор scope, в котором есть любой scope: SDK сверяет scope обновления только оператором in (handlers/token.py)."""

    def __contains__(self, item: object) -> bool:
        return True


class AnyClient(OAuthClientInformationFull):
    """Разрешающий клиент без секрета: принимает присланный адрес возврата и присланный набор scope."""

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        """Любой присланный scope принимается как есть."""
        return requested_scope.split() if requested_scope else None

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        """Любой присланный адрес возврата; без адреса вход не начинается, потому что клиенты не хранятся."""
        if redirect_uri is None:
            raise InvalidRedirectUriError("redirect_uri is required")
        return redirect_uri


def any_client(client_id: str) -> AnyClient:
    """Разрешающий клиент для присланного client_id."""
    return AnyClient(client_id=client_id, token_endpoint_auth_method="none", grant_types=["authorization_code", "refresh_token"])


class Provider:
    """Провайдер по протоколу SDK OAuthAuthorizationServerProvider: незавершенные входы и коды в памяти, доступ в agents."""

    def __init__(self, public_url: str):
        self.public_url = public_url
        # Номер входа -> (срок, client_id, параметры /authorize); код -> AuthorizationCode.
        self._pending: dict[str, tuple[float, str, AuthorizationParams]] = {}
        self._codes: dict[str, AuthorizationCode] = {}

    def _sweep(self) -> None:
        """Убрать просроченные незавершенные входы и коды."""
        now = time.time()
        for key in [key for key, (expires, _, _) in self._pending.items() if expires < now]:
            del self._pending[key]
        for key in [key for key, code in self._codes.items() if code.expires_at < now]:
            del self._codes[key]

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """Любой client_id получает разрешающего клиента: хаб клиентов не хранит."""
        return any_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Регистрация клиента ничего не записывает: ни имени, ни адреса возврата."""

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Запомнить вход под случайным номером и отправить человека на страницу с кнопкой."""
        self._sweep()
        request = secrets.token_urlsafe(32)
        self._pending[request] = (time.time() + PENDING_SECONDS, client.client_id, params)
        return f"{self.public_url}{SIGN_IN_PATH}?request={request}"

    def pending(self, request: str) -> bool:
        """Есть ли незавершенный вход с этим номером и не истек ли он."""
        self._sweep()
        return request in self._pending

    def complete(self, request: str) -> str | None:
        """Нажатие «Sign in»: выдать код и вернуть адрес возврата клиента с code и state, или None, если вход устарел."""
        self._sweep()
        entry = self._pending.pop(request, None)
        if entry is None:
            return None
        _, client_id, params = entry
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + PENDING_SECONDS,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        """Код одноразовый: берется и сразу удаляется из памяти."""
        self._sweep()
        return self._codes.pop(authorization_code, None)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        """Обмен кода: новый участник через person.register(); доступ и refresh token равны идентификатору, срока нет."""
        self._codes.pop(authorization_code.code, None)
        identifier = person.register()
        return OAuthToken(access_token=identifier, refresh_token=identifier)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        """Refresh token узнается по тому же отпечатку, что и доступ; client_id берется у присланного клиента.

        model_construct сохраняет AnyScopes: pydantic не заменяет его обычным списком, и SDK не отказывает
        обновлению из-за scope, которого не было при входе.
        """
        if not person.bearer_known(refresh_token):
            return None
        return RefreshToken.model_construct(token=refresh_token, client_id=client.client_id, scopes=AnyScopes(), expires_at=None)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        """Обновление возвращает тот же идентификатор: потерянный ответ на обновление не оставляет клиента без доступа."""
        return OAuthToken(access_token=refresh_token.token, refresh_token=refresh_token.token)

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Доступ узнается по отпечатку в agents."""
        if not person.bearer_known(token):
            return None
        return AccessToken(token=token, client_id="agent-hub", scopes=[])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Token revocation is disabled in this provider."""


def _page(title: str, body: str, form: str = "", status_code: int = 200) -> HTMLResponse:
    """Короткая HTML-страница входа: заголовок, текст и, если есть, форма."""
    content = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;line-height:1.5}"
        "button{font-size:1.1rem;padding:.6rem 2rem;cursor:pointer}</style></head><body>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(body)}</p>{form}</body></html>"
    )
    return HTMLResponse(content, status_code=status_code, headers=NO_STORE)


def _stale() -> HTMLResponse:
    """Страница устаревшего или уже использованного входа."""
    return _page(texts.SIGN_IN_TITLE, texts.SIGN_IN_STALE, status_code=400)


def sign_in_routes(provider: Provider) -> list[Route]:
    """GET /sign-in показывает кнопку «Sign in»; POST /sign-in выдает код и перенаправляет на адрес возврата клиента."""
    action = SIGN_IN_PATH

    async def show(request: Request) -> Response:
        number = request.query_params.get("request", "")
        if not provider.pending(number):
            return _stale()
        form = (
            f'<form method="post" action="{html.escape(action)}">'
            f'<input type="hidden" name="request" value="{html.escape(number)}">'
            f"<button type=\"submit\">{html.escape(texts.SIGN_IN_BUTTON)}</button></form>"
        )
        return _page(texts.SIGN_IN_TITLE, texts.SIGN_IN_BODY, form)

    async def press(request: Request) -> Response:
        number = (await request.form()).get("request")
        target = provider.complete(number) if isinstance(number, str) else None
        if target is None:
            return _stale()
        return RedirectResponse(target, status_code=302, headers=NO_STORE)

    return [Route(SIGN_IN_PATH, show, methods=["GET"]), Route(SIGN_IN_PATH, press, methods=["POST"])]


def routes(public_url: str) -> list[Route]:
    """Маршруты входа: описания сервера входа и ресурса, /authorize, /token, /register из SDK и страница /sign-in.

    Регистрация клиента без valid_scopes принимает любой scope (handlers/register.py); описание сервера входа
    строится отдельно с valid_scopes=["offline_access"], чтобы в нем был offline_access. Адреса передаются строкой,
    чтобы издатель остался без завершающей косой.
    """
    provider = Provider(public_url)
    sdk_routes = create_auth_routes(
        provider=provider,
        issuer_url=AnyHttpUrl(public_url),
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    metadata = build_metadata(
        public_url,  # type: ignore[arg-type]
        None,
        ClientRegistrationOptions(enabled=True, valid_scopes=SCOPES_SUPPORTED),
        RevocationOptions(),
    )
    metadata_route = Route(
        "/.well-known/oauth-authorization-server",
        endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
        methods=["GET", "OPTIONS"],
    )
    result: list[Route] = [route if route.path != metadata_route.path else metadata_route for route in sdk_routes]
    result += create_protected_resource_routes(
        resource_url=f"{public_url}{MCP_PATH}",  # type: ignore[arg-type]
        authorization_servers=[public_url],  # type: ignore[list-item]
    )
    return result + sign_in_routes(provider)


class AccessCheck:
    """На /mcp приоритет заголовков как в person.presented_ref. По умолчанию проверяется только Bearer."""

    def __init__(self, app: ASGIApp, public_url: str):
        self.app = app
        self.resource_metadata = str(build_resource_metadata_url(f"{public_url}{MCP_PATH}"))  # type: ignore[arg-type]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].rstrip("/") == MCP_PATH:
            headers = Headers(scope=scope)
            identifier = headers.get(person.HEADER, "").strip()
            token = None if identifier else person.bearer(headers)
            if token is not None and not person.bearer_known(token):
                await self._refuse(scope, receive, send)
                return
        await self.app(scope, receive, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        """401 с адресом описания ресурса: по нему клиент находит вход и предлагает человеку войти заново."""
        description = "The hub did not issue this access; sign in again."
        response = JSONResponse(
            {"error": "invalid_token", "error_description": description},
            status_code=401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer error="invalid_token", error_description="{description}", '
                    f'resource_metadata="{self.resource_metadata}"'
                ),
            },
        )
        await response(scope, receive, send)
