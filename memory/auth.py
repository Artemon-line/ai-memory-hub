from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Awaitable, Callable

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from memory.api.connect_security import CONNECT_CSRF_HEADER, csrf_matches, hash_secret
from memory.api.external_oidc import ExternalOIDCClaims, ExternalOIDCValidator
from memory.config import HubConfig
from memory.ingestion.base_agent import BaseIngestionAgent

PUBLIC_PATHS = {
    "/",
    "/connect",
    "/connect/import",
    "/auth/google",
    "/auth/google/callback",
    "/auth/logout",
    "/health",
    "/authorize",
    "/oauth/authorize",
    "/oauth/authorize/approve",
    "/oauth/authorize/deny",
    "/oauth/register",
    "/oauth/token",
    "/oauth/revoke",
    "/ready",
    "/register",
    "/token",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
}
READ_SCOPE = "memory:read"
WRITE_SCOPE = "memory:write"
AUTH_CONFIG_PATH = (
    "api.auth / api.oauth.scopes_supported / MCP client Authorization bearer token"
)
AUTH_RECONNECT_HINT = (
    "Grant the ai-memory-hub MCP auth token the missing scope by reconnecting "
    "through the MCP OAuth/Connect flow or updating the bearer-token scopes in the MCP "
    "client/server auth configuration."
)
MCP_CLIENT_APPROVAL_HINT = (
    "Client tool approval only approves the local MCP call; it does not add bearer-token "
    "or OAuth scopes."
)
AUTH_ERROR_CODE_HEADER = "X-Ai-Memory-Hub-Error-Code"
AUTH_REQUIRED_SCOPES_HEADER = "X-Ai-Memory-Hub-Required-Scopes"
AUTH_MISSING_SCOPES_HEADER = "X-Ai-Memory-Hub-Missing-Scopes"
_CURRENT_OWNER_ID: ContextVar[str | None] = ContextVar("amh_owner_id", default=None)
_CURRENT_AUTH_CONTEXT: ContextVar["AuthContext | None"] = ContextVar(
    "amh_auth_context", default=None
)


@dataclass(frozen=True)
class AuthContext:
    owner_id: str | None
    token_id: str | None = None
    scopes: frozenset[str] = frozenset()
    auth_mode: str = "none"


def install_auth_middleware(app, *, config: HubConfig, agent: BaseIngestionAgent) -> None:
    if config.api.auth == "none":
        return
    external_oidc = (
        ExternalOIDCValidator(config.api.oidc)
        if config.api.auth == "oidc_resource_server"
        else None
    )
    app.state.external_oidc_validator = external_oidc
    app.add_middleware(
        AuthMiddleware,
        config=config,
        agent=agent,
        external_oidc=external_oidc,
    )


def extract_bearer_token(request: Request) -> str | None:
    value = request.headers.get("authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def build_www_authenticate_challenge(
    request: Request,
    config: HubConfig,
    *,
    error: str | None = None,
    scopes: set[str] | None = None,
) -> str:
    challenge = 'Bearer realm="ai-memory-hub"'
    if error:
        challenge += f', error="{error}"'
    if scopes:
        scope_value = " ".join(sorted(scopes))
        challenge += f', scope="{scope_value}"'
    if config.api.auth in {"oauth_resource_server", "oidc_resource_server"}:
        challenge += f', resource_metadata="{_resource_metadata_url(config, request.url.path)}"'
    return challenge


def current_owner_id() -> str | None:
    return _CURRENT_OWNER_ID.get()


def current_auth_context() -> AuthContext | None:
    return _CURRENT_AUTH_CONTEXT.get()


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        *,
        config: HubConfig,
        agent: BaseIngestionAgent,
        external_oidc: ExternalOIDCValidator | None = None,
    ):
        super().__init__(app)
        self._config = config
        self._agent = agent
        self._external_oidc = external_oidc
        self._external_identity_profiles: dict[
            str, tuple[str | None, str | None, str | None]
        ] = {}

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if _is_public_path(request.url.path):
            return await call_next(request)
        if _has_query_access_token(request):
            return _unauthorized(request, self._config, "invalid_request")
        required_scopes = required_scopes_for_request(request)
        token = extract_bearer_token(request)
        auth = (
            await self._authenticate(request, token)
            if token is not None
            else await self._authenticate_connect_session(request)
        )
        if auth is None:
            error = "invalid_token" if token is not None else "invalid_request"
            return _unauthorized(request, self._config, error)
        if not _has_required_scopes(auth.scopes, required_scopes):
            return _forbidden(
                request,
                self._config,
                required_scopes,
                granted_scopes=auth.scopes,
            )
        request.state.auth = auth
        owner_token = _CURRENT_OWNER_ID.set(auth.owner_id)
        auth_token = _CURRENT_AUTH_CONTEXT.set(auth)
        try:
            return await call_next(request)
        finally:
            _CURRENT_AUTH_CONTEXT.reset(auth_token)
            _CURRENT_OWNER_ID.reset(owner_token)

    async def _authenticate_connect_session(self, request: Request) -> AuthContext | None:
        if (
            self._config.api.auth != "oauth_resource_server"
            or request.method != "POST"
            or request.url.path != "/operator/memory/import"
        ):
            return None
        session_id = request.cookies.get(self._config.api.connect.session_cookie_name)
        if not session_id:
            return None
        session = await self._agent.web_session_for_hash(
            hash_secret(session_id, self._config, purpose="connect-session")
        )
        csrf_token = request.headers.get(CONNECT_CSRF_HEADER, "")
        if session is None or not csrf_matches(session, csrf_token, config=self._config):
            return None
        owner_id = session.get("user_id")
        if not isinstance(owner_id, str) or not owner_id:
            return None
        return AuthContext(
            owner_id=owner_id,
            scopes=frozenset({WRITE_SCOPE}),
            auth_mode="connect_session",
        )

    async def _authenticate(self, request: Request, token: str) -> AuthContext | None:
        if self._config.api.auth == "bearer_token":
            context = await self._agent.authenticate_bearer_token_context(token)
            if context is None:
                return None
            scopes = context.get("scopes", [])
            if not isinstance(scopes, list | tuple | set | frozenset):
                scopes = []
            return AuthContext(
                owner_id=str(context["owner_id"]),
                token_id=str(context["token_id"]) if context.get("token_id") is not None else None,
                scopes=frozenset(str(scope) for scope in scopes),
                auth_mode="bearer_token",
            )
        if self._external_oidc is not None:
            claims = await self._external_oidc.validate(token)
            if claims is None:
                return None
            await self._sync_external_oidc_identity(claims)
            return AuthContext(
                owner_id=claims.owner_id,
                token_id=claims.token_id,
                scopes=claims.scopes,
                auth_mode="oidc_resource_server",
            )
        claims = validate_oauth_access_token(token, self._config)
        if claims is None:
            return None
        stored_context = await self._agent.authenticate_bearer_token_context(token)
        if _is_hub_issued_claim(claims, self._config) and stored_context is None:
            return None
        if _is_hub_issued_claim(claims, self._config):
            if stored_context is None:
                return None
            stored_owner_id = stored_context.get("owner_id")
            if not isinstance(stored_owner_id, str) or stored_owner_id != claims.owner_id:
                return None
            scopes = _context_scopes(stored_context) & claims.scopes
            return AuthContext(
                owner_id=claims.owner_id,
                token_id=(
                    str(stored_context["token_id"])
                    if stored_context.get("token_id") is not None
                    else claims.token_id
                ),
                scopes=frozenset(scopes),
                auth_mode="oauth_resource_server",
            )
        return AuthContext(
            owner_id=claims.owner_id,
            token_id=claims.token_id,
            scopes=frozenset(claims.scopes),
            auth_mode="oauth_resource_server",
        )

    async def _sync_external_oidc_identity(self, claims: ExternalOIDCClaims) -> None:
        profile = (claims.username, claims.email, claims.display_name)
        if self._external_identity_profiles.get(claims.owner_id) == profile:
            return
        identity = await self._agent.find_or_create_oauth_identity(
            provider=claims.provider,
            provider_subject=claims.subject,
            user_id=claims.owner_id,
            username=claims.username,
            email=claims.email,
            display_name=claims.display_name,
        )
        if identity.get("user_id") != claims.owner_id:
            raise RuntimeError("external OIDC identity owner mismatch")
        self._external_identity_profiles[claims.owner_id] = profile


@dataclass(frozen=True)
class AccessTokenClaims:
    owner_id: str
    token_id: str | None
    scopes: frozenset[str]
    issuer: str | None


def required_scopes_for_request(request: Request) -> set[str]:
    path = request.url.path
    if path == "/mcp" or path.startswith("/mcp/"):
        return {READ_SCOPE}
    if path in {
        "/memory/save",
        "/operator/memory/import",
        "/operator/memory/facts/supersede",
        "/operator/memory/pending/approve",
        "/operator/memory/pending/reject",
    }:
        return {WRITE_SCOPE}
    if path.startswith("/memory/") or path.startswith("/operator/memory/"):
        return {READ_SCOPE}
    return set()


def validate_oauth_access_token(token: str, config: HubConfig) -> AccessTokenClaims | None:
    claims = _decode_hs256_jwt(token, _oauth_jwt_secret(config))
    if claims is None:
        return None
    if not _validate_time_claims(claims):
        return None
    if config.api.oauth.issuer and claims.get("iss") != config.api.oauth.issuer:
        return None
    if not _claim_matches_resource(claims, _oauth_resource(config)):
        return None
    owner_id = claims.get("sub")
    if not isinstance(owner_id, str) or not owner_id.strip():
        return None
    return AccessTokenClaims(
        owner_id=owner_id.strip(),
        token_id=str(claims["jti"]) if claims.get("jti") is not None else None,
        scopes=frozenset(_scopes_from_claims(claims)),
        issuer=str(claims["iss"]) if claims.get("iss") is not None else None,
    )


def protected_resource_metadata(config: HubConfig, *, resource_path: str = "/mcp") -> dict[str, object]:
    authorization_servers = list(config.api.oauth.authorization_servers)
    scopes_supported = list(config.api.oauth.scopes_supported)
    if config.api.auth == "oidc_resource_server":
        authorization_servers = [config.api.oidc.issuer]
        scopes_supported = list(config.api.oidc.scopes_supported)
    return {
        "resource": _oauth_resource(config, resource_path=resource_path),
        "authorization_servers": authorization_servers,
        "scopes_supported": scopes_supported,
        "bearer_methods_supported": ["header"],
        "resource_documentation": f"{config.api.public_base_url.rstrip('/')}/docs",
    }


def authorization_server_metadata(config: HubConfig) -> dict[str, object]:
    if config.api.auth == "oidc_resource_server":
        return {
            "issuer": config.api.oidc.issuer,
            "scopes_supported": list(config.api.oidc.scopes_supported),
            "service_documentation": f"{config.api.public_base_url.rstrip('/')}/docs",
        }
    base = config.api.public_base_url.rstrip("/") or f"http://{config.api.host}:{config.api.port}"
    resource = _oauth_resource(config, resource_path="/mcp")
    metadata: dict[str, object] = {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "scopes_supported": list(config.api.oauth.scopes_supported),
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "revocation_endpoint": f"{base}/oauth/revoke",
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "protected_resources": [resource],
        "service_documentation": f"{base}/docs",
    }
    return metadata


def _is_public_path(path: str) -> bool:
    return (
        path in PUBLIC_PATHS
        or path.startswith("/connect/static/")
        or path.startswith("/.well-known/oauth-authorization-server/")
        or path.startswith("/auth/")
        or path.startswith("/.well-known/oauth-protected-resource/")
    )


def _unauthorized(request: Request, config: HubConfig, error: str) -> JSONResponse:
    required_scopes = required_scopes_for_request(request)
    return JSONResponse(
        _auth_error_body(
            request,
            config,
            detail="Unauthorized",
            error_code=error,
            required_scopes=required_scopes,
        ),
        status_code=401,
        headers={
            "WWW-Authenticate": build_www_authenticate_challenge(
                request,
                config,
                error=error,
                scopes=_challenge_scopes_for_request(request, config, required_scopes),
            ),
            **_auth_error_headers(error, required_scopes),
        },
    )


def _forbidden(
    request: Request,
    config: HubConfig,
    required_scopes: set[str],
    *,
    granted_scopes: frozenset[str] = frozenset(),
) -> JSONResponse:
    return JSONResponse(
        _auth_error_body(
            request,
            config,
            detail="Forbidden",
            error_code="insufficient_scope",
            required_scopes=required_scopes,
            granted_scopes=granted_scopes,
        ),
        status_code=403,
        headers={
            "WWW-Authenticate": build_www_authenticate_challenge(
                request, config, error="insufficient_scope", scopes=required_scopes
            ),
            **_auth_error_headers(
                "insufficient_scope",
                required_scopes,
                granted_scopes=granted_scopes,
            ),
        },
    )


def _auth_error_body(
    request: Request,
    config: HubConfig,
    *,
    detail: str,
    error_code: str,
    required_scopes: set[str],
    granted_scopes: frozenset[str] = frozenset(),
) -> dict[str, object]:
    body: dict[str, object] = {
        "detail": detail,
        "error_code": error_code,
        "error_message": _auth_error_message(
            request,
            error_code=error_code,
            required_scopes=required_scopes,
            granted_scopes=granted_scopes,
        ),
        "auth_mode": config.api.auth,
        "required_scopes": sorted(required_scopes),
        "auth_config_path": AUTH_CONFIG_PATH,
        "auth_config_hint": AUTH_RECONNECT_HINT,
    }
    if granted_scopes:
        body["granted_scopes"] = sorted(granted_scopes)
        body["missing_scopes"] = sorted(required_scopes - set(granted_scopes))
    if config.api.auth in {"oauth_resource_server", "oidc_resource_server"}:
        body["resource_metadata"] = _resource_metadata_url(config, request.url.path)
    return body


def _auth_error_headers(
    error_code: str,
    required_scopes: set[str],
    *,
    granted_scopes: frozenset[str] = frozenset(),
) -> dict[str, str]:
    headers = {
        AUTH_ERROR_CODE_HEADER: error_code,
        AUTH_REQUIRED_SCOPES_HEADER: " ".join(sorted(required_scopes)),
    }
    missing_scopes = sorted(required_scopes - set(granted_scopes))
    if missing_scopes:
        headers[AUTH_MISSING_SCOPES_HEADER] = " ".join(missing_scopes)
    return headers


def _auth_error_message(
    request: Request,
    *,
    error_code: str,
    required_scopes: set[str],
    granted_scopes: frozenset[str],
) -> str:
    surface = "MCP" if _is_mcp_path(request.url.path) else "HTTP API"
    required = ", ".join(sorted(required_scopes)) or "no additional scopes"
    if error_code == "insufficient_scope":
        missing = ", ".join(sorted(required_scopes - set(granted_scopes))) or required
        return (
            f"{surface} request is authenticated but missing required scope(s): {missing}. "
            f"{MCP_CLIENT_APPROVAL_HINT} {AUTH_RECONNECT_HINT}"
        )
    if error_code == "invalid_token":
        return (
            f"{surface} request used an invalid, expired, or unrecognized bearer token. "
            f"Reconnect through the MCP OAuth/Connect flow or configure a valid bearer token "
            f"with required scope(s): {required}."
        )
    return (
        f"{surface} request requires an Authorization: Bearer token with required scope(s): "
        f"{required}. Do not pass access tokens in query parameters. {AUTH_RECONNECT_HINT}"
    )


def _is_mcp_path(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def _has_query_access_token(request: Request) -> bool:
    params = request.query_params
    return "access_token" in params or "token" in params


def _challenge_scopes_for_request(
    request: Request, config: HubConfig, required_scopes: set[str]
) -> set[str]:
    if config.api.auth in {"oauth_resource_server", "oidc_resource_server"} and _is_mcp_path(
        request.url.path
    ):
        configured_scopes = (
            config.api.oidc.scopes_supported
            if config.api.auth == "oidc_resource_server"
            else config.api.oauth.scopes_supported
        )
        supported_scopes = {
            str(scope).strip()
            for scope in configured_scopes
            if str(scope).strip()
        }
        if supported_scopes:
            return supported_scopes
    return required_scopes


def _has_required_scopes(actual: frozenset[str], required: set[str]) -> bool:
    return not required or required.issubset(actual)


def _context_scopes(context: dict[str, object]) -> frozenset[str]:
    scopes = context.get("scopes", [])
    if not isinstance(scopes, list | tuple | set | frozenset):
        return frozenset()
    return frozenset(str(scope) for scope in scopes if str(scope).strip())


def _resource_metadata_url(config: HubConfig, path: str) -> str:
    base = config.api.public_base_url.rstrip("/")
    suffix = "/mcp" if path == "/mcp" or path.startswith("/mcp/") else ""
    return f"{base}/.well-known/oauth-protected-resource{suffix}"


def _oauth_resource(config: HubConfig, *, resource_path: str = "/mcp") -> str:
    if config.api.oauth.resource:
        return config.api.oauth.resource
    return f"{config.api.public_base_url.rstrip('/')}{resource_path}"


def _oauth_jwt_secret(config: HubConfig) -> str:
    if config.api.oauth.jwt_secret:
        return config.api.oauth.jwt_secret
    return os.environ.get(config.api.oauth.jwt_secret_env, "")


def _is_hub_issued_claim(claims: AccessTokenClaims, config: HubConfig) -> bool:
    issuer = config.api.public_base_url.rstrip("/")
    return bool(issuer) and claims.issuer == issuer


def _decode_hs256_jwt(token: str, secret: str) -> dict[str, object] | None:
    if not secret:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    actual = _base64url_decode(parts[2])
    if actual is None or not hmac.compare_digest(expected, actual):
        return None
    header_raw = _base64url_decode(parts[0])
    payload_raw = _base64url_decode(parts[1])
    if header_raw is None or payload_raw is None:
        return None
    try:
        header = json.loads(header_raw)
        payload = json.loads(payload_raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        return None
    return payload if isinstance(payload, dict) else None


def _base64url_decode(value: str) -> bytes | None:
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None


def _validate_time_claims(claims: dict[str, object]) -> bool:
    now = int(time.time())
    exp = claims.get("exp")
    if not isinstance(exp, int) or exp <= now:
        return False
    nbf = claims.get("nbf")
    if isinstance(nbf, int) and nbf > now:
        return False
    return True


def _claim_matches_resource(claims: dict[str, object], resource: str) -> bool:
    for key in ("aud", "resource"):
        value = claims.get(key)
        if isinstance(value, str) and value == resource:
            return True
        if isinstance(value, list) and resource in {str(item) for item in value}:
            return True
    return False


def _scopes_from_claims(claims: dict[str, object]) -> set[str]:
    scope = claims.get("scope")
    if isinstance(scope, str):
        return {item for item in scope.split() if item}
    scopes = claims.get("scopes")
    if isinstance(scopes, list):
        return {str(item) for item in scopes if str(item).strip()}
    return set()
