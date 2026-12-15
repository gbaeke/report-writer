"""Sign-in with Entra ID, on when ENTRA_CLIENT_ID is set (scripts/entra-setup.sh creates the app registration).

The backend signs users in, not the browser (the "backend for frontend" pattern): no tokens ever reach JavaScript.

- Authorization code flow with PKCE, state and nonce (MSAL), as a confidential client, single tenant. Scopes are
  only openid/profile: the app calls no API on the user's behalf, so it keeps no access or refresh tokens.
- The ID token's claims (validated by MSAL: issuer, audience, nonce, expiry; plus our tenant check) become the
  session: `oid` + `tid` identify the user (never the email or UPN, which can change or be reused), `roles` carries the
  app role. The session is an encrypted (Fernet), httponly, SameSite=Lax cookie with an absolute lifetime
  (SESSION_HOURS); `__Host-` prefixed and Secure on https. When it ends, the browser goes through Entra again, which
  is silent while the user's Entra session lasts, and picks up role changes.
- CSRF: SameSite=Lax, no state-changing GET under /api, and an Origin check on every POST/PUT/PATCH/DELETE.
- Sign-out clears the cookie and ends the Entra session too (the v2 logout endpoint).

Signed out: /api answers 401 in the error envelope (the SPA sends the browser to /auth/login), pages redirect.
"""

import base64
import hashlib
import json
from html import escape
from typing import Annotated, Any, Protocol
from urllib.parse import quote, urlsplit

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings

SESSION_COOKIE = "rw_session"
FLOW_COOKIE = "rw_auth_flow"
FLOW_MAX_AGE_S = 600  # time to complete a sign-in at Entra
PUBLIC_PATHS = ("/auth/", "/api/health")  # the sign-in itself, and the health probe
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class User(BaseModel):
    id: str  # Entra object id (oid): stable, never reused
    tenant_id: str
    name: str
    username: str  # preferred_username, for display only
    is_admin: bool


DEMO_USER = User(id="demo", tenant_id="", name="Demo user", username="", is_admin=True)  # sign-in off: sees all


class AuthError(Exception):
    pass


class Entra(Protocol):
    """What the app needs from Entra ID (tests pass a fake)."""

    def start(self, redirect_uri: str) -> tuple[str, dict[str, Any]]: ...  # authorization URL, the flow to keep
    def finish(self, flow: dict[str, Any], params: dict[str, str]) -> dict[str, Any]: ...  # ID token claims
    def logout_url(self, return_to: str) -> str: ...


class MsalEntra:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.authority = f"https://login.microsoftonline.com/{settings.entra_tenant_id}"
        self.http_cache: dict[Any, Any] = {}  # Entra's metadata, shared by every sign-in

    def _credential(self) -> Any:
        """The client secret, or on Azure a token of the managed identity, which the app registration trusts through a
        federated credential: then no secret exists. MSAL calls the assertion for each token request."""
        if not self.settings.entra_managed_identity:
            return self.settings.entra_client_secret.get_secret_value()
        from azure.identity import DefaultAzureCredential

        credential = DefaultAzureCredential()
        return {"client_assertion": lambda: credential.get_token("api://AzureADTokenExchange/.default").token}

    def _app(self) -> Any:
        """A fresh client per sign-in: its token cache then never accumulates anyone's tokens."""
        import msal

        return msal.ConfidentialClientApplication(
            self.settings.entra_client_id,
            authority=self.authority,
            client_credential=self._credential(),
            exclude_scopes=["offline_access"],  # no refresh token: the app calls no API for the user
            http_cache=self.http_cache,
        )

    def start(self, redirect_uri: str) -> tuple[str, dict[str, Any]]:
        flow = self._app().initiate_auth_code_flow(scopes=[], redirect_uri=redirect_uri)  # PKCE, state, nonce
        return flow.pop("auth_uri"), flow

    def finish(self, flow: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        try:
            result = self._app().acquire_token_by_auth_code_flow(flow, params)
        except ValueError as exc:
            # MSAL raises on invalid state and nonce. Keep the actual values out of the response.
            raise AuthError("Invalid sign-in response. Please sign in again.") from exc
        if "error" in result:
            raise AuthError(str(result.get("error_description") or result["error"]))
        return result["id_token_claims"]

    def logout_url(self, return_to: str) -> str:
        return f"{self.authority}/oauth2/v2.0/logout?post_logout_redirect_uri={quote(return_to, safe='')}"


# --------------------------------------------------------------------------- the encrypted cookies
def _fernet(settings: Settings) -> Fernet:
    """Any SESSION_SECRET string works: it is hashed into the Fernet key."""
    digest = hashlib.sha256(settings.session_secret.get_secret_value().encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(settings: Settings, data: dict[str, Any]) -> str:
    return _fernet(settings).encrypt(json.dumps(data).encode()).decode()


def unseal(settings: Settings, token: str, max_age_s: int) -> dict[str, Any] | None:
    """The data, or None when the cookie is forged, from another secret, or older than max_age_s."""
    try:
        return json.loads(_fernet(settings).decrypt(token.encode(), ttl=max_age_s))
    except InvalidToken, ValueError:
        return None


def session_for(settings: Settings, claims: dict[str, Any]) -> str:
    """The session cookie's value for these ID token claims."""
    return seal(
        settings,
        {
            "oid": claims["oid"],
            "tid": claims["tid"],
            "name": claims.get("name", ""),
            "username": claims.get("preferred_username", ""),
            "roles": claims.get("roles", []),
        },
    )


def user_from_session(settings: Settings, cookie: str) -> User | None:
    data = unseal(settings, cookie, settings.session_hours * 3600)
    if not data or data.get("tid") != settings.entra_tenant_id:
        return None
    return User(
        id=data["oid"],
        tenant_id=data["tid"],
        name=data["name"] or data["username"],
        username=data["username"],
        is_admin=settings.admin_role in data.get("roles", []),
    )


def _base_url(request: Request) -> str:
    settings: Settings = request.app.state.settings
    return (settings.public_url or str(request.base_url)).rstrip("/")


def _secure(request: Request) -> bool:
    return _base_url(request).startswith("https://")


def session_cookie_name(request: Request) -> str:
    # __Host-: the browser only accepts it with Secure, Path=/ and no Domain, so no sibling site can plant one
    return f"__Host-{SESSION_COOKIE}" if _secure(request) else SESSION_COOKIE


def _flow_cookie_name(request: Request) -> str:
    return f"__Secure-{FLOW_COOKIE}" if _secure(request) else FLOW_COOKIE


def _cookie_args(request: Request, max_age: int, path: str = "/") -> dict[str, Any]:
    return {"max_age": max_age, "path": path, "httponly": True, "secure": _secure(request), "samesite": "lax"}


def _safe_next(path: str | None) -> str:
    """Only paths on this site, so the sign-in can't bounce anyone elsewhere."""
    if not path or not path.startswith("/") or path.startswith(("//", "/\\")):
        return "/"
    return path


def _origin_ok(request: Request) -> bool:
    """A cross-site form or script can't make the browser send a state-changing request with our cookie."""
    origin = request.headers.get("origin")
    if origin is None:
        return True  # same-origin requests from older browsers, and non-browser clients (they have no cookie)
    allowed = {f"{request.url.scheme}://{request.headers.get('host', '')}"}
    settings: Settings = request.app.state.settings
    if settings.public_url:
        parts = urlsplit(settings.public_url)
        allowed.add(f"{parts.scheme}://{parts.netloc}")
    return origin in allowed


class AuthMiddleware:
    """Plain ASGI (streaming passes untouched). Puts the signed-in user in request.state.user."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        path = request.url.path
        if path.startswith(PUBLIC_PATHS):
            return await self.app(scope, receive, send)
        if request.method in UNSAFE_METHODS and not _origin_ok(request):
            res: Response = JSONResponse({"error": {"code": "forbidden", "message": "Cross-site request."}}, 403)
            return await res(scope, receive, send)

        settings: Settings = request.app.state.settings
        cookie = request.cookies.get(session_cookie_name(request))
        user = user_from_session(settings, cookie) if cookie else None
        if user:
            scope.setdefault("state", {})["user"] = user
            return await self.app(scope, receive, send)

        if path.startswith("/api/"):
            res = JSONResponse({"error": {"code": "unauthenticated", "message": "Sign in first."}}, 401)
        else:
            target = path + (f"?{request.url.query}" if request.url.query else "")
            res = RedirectResponse(f"/auth/login?next={quote(target)}", 303)
        return await res(scope, receive, send)


def _page(title: str, message: str, status: int = 200) -> HTMLResponse:
    body = (
        f"<!doctype html><meta charset=utf-8><title>{escape(title)}</title>"
        "<body style='font-family:system-ui;max-width:32rem;margin:4rem auto;line-height:1.5'>"
        f"<h1 style='font-size:1.25rem'>{escape(title)}</h1><p>{escape(message)}</p>"
        "<p><a href='/auth/login'>Sign in</a></p>"
    )
    return HTMLResponse(body, status, headers={"Cache-Control": "no-store"})


def build_router() -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/auth/login")
    def login(request: Request, next: str = "/") -> Response:
        url, flow = request.app.state.entra.start(f"{_base_url(request)}/auth/callback")
        res = RedirectResponse(url, 303)
        sealed = seal(request.app.state.settings, {"flow": flow, "next": _safe_next(next)})
        res.set_cookie(_flow_cookie_name(request), sealed, **_cookie_args(request, FLOW_MAX_AGE_S, "/auth"))
        return res

    @router.get("/auth/callback")
    def callback(request: Request) -> Response:
        settings: Settings = request.app.state.settings
        saved = unseal(settings, request.cookies.get(_flow_cookie_name(request), ""), FLOW_MAX_AGE_S)
        if not saved:
            return RedirectResponse("/auth/login", 303)  # an old, replayed or foreign link: start over
        params = dict(request.query_params)
        if "error" in params:  # cancelled, or Entra refused (e.g. a user from another tenant)
            return _page("Sign-in did not complete", params.get("error_description") or params["error"], 400)
        try:
            claims = request.app.state.entra.finish(saved["flow"], params)
        except AuthError as e:
            return _page("Sign-in did not complete", str(e), 400)
        if claims.get("tid") != settings.entra_tenant_id or not claims.get("oid"):
            return _page("Sign-in did not complete", "This account is not from the expected tenant.", 403)
        res = RedirectResponse(_safe_next(saved.get("next")), 303)
        res.delete_cookie(_flow_cookie_name(request), path="/auth")
        res.set_cookie(
            session_cookie_name(request),
            session_for(settings, claims),
            **_cookie_args(request, settings.session_hours * 3600),
        )
        return res

    @router.get("/auth/logout")
    def logout(request: Request) -> Response:
        res = RedirectResponse(request.app.state.entra.logout_url(f"{_base_url(request)}/auth/signed-out"), 303)
        res.delete_cookie(session_cookie_name(request), path="/", secure=_secure(request), httponly=True)
        return res

    @router.get("/auth/signed-out")
    def signed_out() -> Response:
        return _page("Signed out", "You are signed out of Report Writer and Entra ID.")

    return router


# --------------------------------------------------------------------------- who is asking
def get_user(request: Request) -> User:
    """The signed-in user; with sign-in off, the demo user (who sees everything, as before sign-in existed)."""
    return getattr(request.state, "user", None) or DEMO_USER


UserDep = Annotated[User, Depends(get_user)]


class MeOut(BaseModel):
    auth_enabled: bool
    user: User


me_router = APIRouter()


@me_router.get("/me")
def me(request: Request, user: UserDep) -> MeOut:
    return MeOut(auth_enabled=request.app.state.settings.auth_enabled, user=user)
