"""Authenticated setup/admin API. No credential values in responses or errors."""
from __future__ import annotations

import hmac
import ipaddress
import os
import threading
import time
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, ConfigDict

from . import setup_store as settings, service_sync, google_services, brain_priority, core_restart

router = APIRouter(prefix="/api/setup", tags=["setup"])
_attempts: dict[str, list[float]] = {}
_bootstrap_lock = threading.Lock()


def _admin(request: Request):
    if not settings.valid_session(request.cookies.get("petit_admin", "")):
        raise HTTPException(401, "管理者ログインが必要です。")


def _same_origin(request: Request):
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "別のサイトからの操作を拒否しました。")
    if not origin and request.headers.get("x-petit-request") != "1":
        raise HTTPException(403, "操作元を確認できません。設定画面から操作してください。")


def _agent_token_record(request: Request):
    """The external agent token record for this request, or None.

    Mirrors the middleware's rule exactly (same scope mapping), for router
    dependencies that historically accepted only the admin session — e.g.
    coding_api, whose own ``_admin`` dependency rejected scoped token
    reads even after the middleware let them through (#597).
    """
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer petit_agent_"):
        return None
    from . import agent_tokens

    record = agent_tokens.authenticate(authorization.removeprefix("Bearer ").strip())
    if record is None:
        raise HTTPException(401, "エージェントトークンが無効か失効しています。")
    scope = agent_tokens.required_scope_for(request.method, request.url.path)
    if scope is None or not agent_tokens.has_scope(record["scopes"], scope):
        raise HTTPException(403, "このトークンでは許可されていない操作です。")
    return record


def _admin_or_agent_token(request: Request):
    """Admin session, or an external agent token covering this request."""
    if settings.valid_session(request.cookies.get("petit_admin", "")):
        return
    if _agent_token_record(request) is None:
        raise HTTPException(401, "管理者ログインが必要です。")


def _same_origin_or_agent_token(request: Request):
    """Same-origin check, waived for a scoped external agent token.

    Bearer tokens are not ambient credentials (browsers never attach them
    automatically), so the CSRF-oriented origin check does not apply; the
    token's scope is the boundary instead.
    """
    if request.headers.get("authorization", "").startswith("Bearer petit_agent_"):
        _agent_token_record(request)
        return
    _same_origin(request)


TOKEN_AUTH_PREFIXES = ("/api/agent-bridge/", "/api/coding-bridge/", "/api/channels/discord/", "/api/guild/")


def install(app):
    from fastapi.exceptions import RequestValidationError
    from fastapi.exception_handlers import request_validation_exception_handler

    @app.exception_handler(RequestValidationError)
    async def redact_credential_errors(request, exc):
        if request.url.path.startswith("/api/setup/"):
            return JSONResponse({"detail": "入力形式または文字数を確認してください。"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        path = request.url.path
        try:
            initialized = settings.initialized()
            if path in {"/", "/static/universe.html", "/static/legacy.html", "/static/desktop/index.html"} and request.method == "GET":
                if not initialized or not settings.load()["completed"]:
                    from urllib.parse import urlencode
                    return RedirectResponse("/static/setup.html?" + urlencode({"next": path if path != "/" else "/static/universe.html", "resume": "1"}))
            chat_public = path == "/api/chat"
            setup_public = path in {"/api/setup/session", "/api/setup/login", "/api/setup/bootstrap", "/api/health", "/api/setup/google/callback"}
            is_public_api = setup_public or (chat_public and initialized and settings.load().get("completed"))
            # Machine endpoints authenticate every request with their own Bearer token
            # (agent_bridge / discord_api). Browsers never send those automatically,
            # so neither the admin cookie nor the same-origin check applies.
            token_auth = path.startswith(TOKEN_AUTH_PREFIXES)
            # External agent tokens (#584, #590, #597): a `petit_agent_`
            # Bearer token may use only the paths its scopes cover — scoped
            # reads, the Tool-call endpoints, and the few scoped REST writes
            # (agent_tokens.required_scope_for is the single mapping).
            # Management of the tokens themselves stays admin-only, and any
            # other method or path fails closed. Admin cookie auth below is
            # unchanged for everyone else.
            agent_record = None
            agent_scope = None
            authorization = request.headers.get("authorization", "")
            if (
                path.startswith("/api/")
                and not is_public_api
                and not token_auth
                and authorization.startswith("Bearer petit_agent_")
            ):
                from . import agent_tokens

                agent_record = agent_tokens.authenticate(authorization.removeprefix("Bearer ").strip())
                if agent_record is None:
                    raise HTTPException(401, "エージェントトークンが無効か失効しています。")
                agent_scope = agent_tokens.required_scope_for(request.method, path)
                if agent_scope is None or not agent_tokens.has_scope(agent_record["scopes"], agent_scope):
                    agent_tokens.record_audit(
                        agent_record["agent_name"], request.method, path, 403, agent_scope,
                        agent_tokens.audit_detail_for(request.method, path),
                    )
                    raise HTTPException(403, "このトークンでは許可されていない操作です。")
            if path.startswith("/api/") and not is_public_api and not token_auth and agent_record is None:
                _admin(request)
            if path.startswith("/api/") and not token_auth and agent_record is None and request.method not in {"GET", "HEAD", "OPTIONS"} and (initialized or path.startswith("/api/setup/")):
                _same_origin(request)
            response = await call_next(request)
            if agent_record is not None:
                from . import agent_tokens

                # A handler may leave a more specific audit detail on
                # the request (e.g. why a core restart was refused);
                # it replaces the path-derived default, never widens it.
                agent_tokens.record_audit(
                    agent_record["agent_name"], request.method, path, response.status_code, agent_scope,
                    getattr(request.state, "agent_audit_detail", None)
                    or agent_tokens.audit_detail_for(request.method, path),
                )
                agent_tokens.touch(agent_record["id"])
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        if path == "/api/setup/google/callback":
            request.scope["query_string"] = b""
        if path.startswith("/api/setup"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response


class Password(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    bootstrap_token: str = Field(default="", max_length=256)


class CoreRestartRequest(BaseModel):
    instance: str = Field(pattern="^[0-9a-f]{32}$")


def _session_response(request, password):
    token = settings.authenticate(password)
    if not token:
        raise HTTPException(401, "パスワードを確認してください。")
    result = JSONResponse({"authenticated": True})
    result.set_cookie("petit_admin", token, httponly=True, secure=request.url.scheme == "https", samesite="lax", max_age=settings.SESSION_TTL_SECONDS, path="/")
    return result


@router.get("/session")
def session(request: Request):
    return {"initialized": settings.initialized(), "completed": settings.load()["completed"],
            "authenticated": settings.valid_session(request.cookies.get("petit_admin", ""))}


@router.get("/core")
def core_status():
    return {
        "managed": core_restart.managed,
        "instance": core_restart.instance,
        "mode": "development" if core_restart.development_mode else "normal",
        "restarting": core_restart.requested.is_set(),
    }


@router.post("/core/restart", status_code=202)
def restart_core(payload: CoreRestartRequest):
    if not core_restart.managed:
        raise HTTPException(409, "再起動対応のランチャーでPETIT Coreを起動してください。")
    if payload.instance != core_restart.instance:
        raise HTTPException(409, "Coreの起動状態が変わりました。画面を更新してください。")
    core_restart.requested.set()
    return core_status()


@router.post("/bootstrap")
def bootstrap(payload: Password, request: Request):
    with _bootstrap_lock:
        if settings.initialized():
            raise HTTPException(409, "セットアップ済みです。ログインしてください。")
        expected = os.getenv("PETIT_BOOTSTRAP_TOKEN", "")
        host = request.client.host if request.client else ""
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        # A cloud administrator must provision a one-time host secret. Never let the first LAN visitor claim Core.
        if expected:
            if not hmac.compare_digest(expected, payload.bootstrap_token):
                raise HTTPException(403, "初期設定トークンを確認してください。")
        elif not loopback or request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise HTTPException(403, "初期設定はサーバーのlocalhostから行うか、PETIT_BOOTSTRAP_TOKENを設定してください。")
        try:
            settings.set_password(payload.password)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return _session_response(request, payload.password)


@router.post("/login")
def login(payload: Password, request: Request):
    key = request.client.host if request.client else "unknown"
    with _bootstrap_lock:
        now = time.time()
        _attempts[key] = [x for x in _attempts.get(key, []) if now-x < 300]
        if len(_attempts[key]) >= 10:
            raise HTTPException(429, "ログインの試行が多すぎます。5分後に再試行してください。")
        _attempts[key].append(now)
    return _session_response(request, payload.password)


@router.post("/logout", dependencies=[Depends(_admin)])
def logout(request: Request):
    settings.logout(request.cookies.get("petit_admin", ""))
    result = JSONResponse({"authenticated": False})
    result.delete_cookie("petit_admin", path="/")
    return result


@router.get("/config", dependencies=[Depends(_admin)])
def get_config():
    from . import codex_brain
    from .antigravity_cli import status
    from . import claude_code_brain
    from . import delegations
    data = settings.load()
    return {"settings": settings.public(), "brain": brain_priority.public_status(), "sync": service_sync.status(),
            "delegation": {"available": delegations.candidates(data)},
            "antigravity_cli": status(data), "codex_cli": codex_brain.status(), "claude_code": claude_code_brain.status(data)}


@router.get("/antigravity-acp", dependencies=[Depends(_admin)])
def antigravity_acp_status():
    from . import antigravity_acp
    data = settings.load()
    return {**antigravity_acp.status(data.get("antigravity_acp_install_path") or None),
            "install_root": data.get("antigravity_acp_install_path") or str(antigravity_acp.DEFAULT_ROOT),
            "auth_last_success_utc": data.get("antigravity_acp_auth_last_success_utc"),
            "last_error": data.get("antigravity_acp_last_error")}


class AntigravityACPInstall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination: str | None = Field(default=None, max_length=1000)


@router.post("/antigravity-acp/install", dependencies=[Depends(_admin)])
def install_antigravity_acp(payload: AntigravityACPInstall | None = None):
    from pathlib import Path
    from . import antigravity_acp
    from scripts.install_antigravity_acp import install
    destination = payload.destination if payload else None
    try:
        root = Path(destination).expanduser() if destination else None
        result = install(root)
        settings.update({"antigravity_acp_install_path": str(root.resolve()) if root else "",
                         "antigravity_acp_last_error": None})
        return {**result, **antigravity_acp.status(root)}
    except Exception as exc:
        settings.update({"antigravity_acp_last_error": "ACP Agent installation failed (" + type(exc).__name__ + ")."})
        return JSONResponse({"installed": False, "error": "ACP Agent installation failed.",
                             "error_type": type(exc).__name__}, status_code=400)


@router.post("/antigravity-acp/handshake", dependencies=[Depends(_admin)])
async def antigravity_acp_handshake():
    from . import antigravity_acp
    try:
        result = await antigravity_acp.inspect_agent()
        settings.update({"antigravity_acp_last_error": None})
        return result
    except Exception as exc:
        settings.update({"antigravity_acp_last_error": "ACP initialization failed (" + type(exc).__name__ + ")."})
        return JSONResponse({"ok": False, "error": "ACP initialization failed.",
                             "error_type": type(exc).__name__}, status_code=400)


@router.post("/antigravity-acp/authenticate", dependencies=[Depends(_admin)])
async def antigravity_acp_authenticate():
    from . import antigravity_acp
    try:
        result = await antigravity_acp.authenticate_personal()
    except Exception as exc:
        settings.update({"antigravity_acp_last_error": "Google OAuth via the official ACP agent failed (" + type(exc).__name__ + ")."})
        return JSONResponse({"ok": False, "error": "Google OAuth via the official ACP agent did not complete.",
                             "error_type": type(exc).__name__}, status_code=400)
    if result.get("ok"):
        settings.update({"antigravity_acp_auth_last_success_utc": datetime.now(timezone.utc).isoformat(),
                         "antigravity_acp_last_error": None})
    return {**result, "auth_last_success_utc": settings.load().get("antigravity_acp_auth_last_success_utc")}


@router.get("/antigravity-cli", dependencies=[Depends(_admin)])
def antigravity_cli_status():
    # File existence only. No login, prompt, process, credential inspection or network.
    from .antigravity_cli import status
    return status(settings.load())


@router.get("/claude-code", dependencies=[Depends(_admin)])
def claude_code_status():
    from . import claude_code_brain
    return {**claude_code_brain.status(settings.load()), **{
        key: value for key, value in claude_code_brain.auth_status().items()
        if key in {"authentication", "login_running", "restricted_supported"}
    }}


@router.post("/claude-code/auth/{action}", dependencies=[Depends(_admin), Depends(_same_origin)])
def claude_code_auth(action: Literal["login", "logout"]):
    import subprocess
    from . import claude_code_brain, development_models
    try:
        result = claude_code_brain.auth_login() if action == "login" else claude_code_brain.auth_logout()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise HTTPException(400, "Claude Code CLIの認証操作を開始できません。サーバーPCのCLIを確認してください。") from None
    development_models.invalidate()
    return result


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    priority: list[Literal["codex", "antigravity", "deepseek", "antigravity_cli", "claude_code"]] | None = None
    paid_allowed: list[Literal["antigravity", "deepseek"]] | None = None
    brain_enabled: bool | None = None
    brain_transport: Literal["mixed", "cli_only"] | None = None
    calendar: Literal["local", "google_calendar", "timetree"] | None = None
    google_calendar_id: str | None = Field(default=None, max_length=300)
    google_redirect_uri: str | None = Field(default=None, max_length=1000)
    antigravity_auth: Literal["local", "gemini"] | None = None
    antigravity_model: str | None = Field(default=None, max_length=200)
    antigravity_url: str | None = Field(default=None, max_length=500)
    deepseek_model: str | None = Field(default=None, max_length=200)
    codex_web_search: Literal["disabled", "cached", "live"] | None = None
    codex_model: str | None = Field(default=None, max_length=200)
    antigravity_cli_model: str | None = Field(default=None, max_length=200)
    claude_code_model: str | None = Field(default=None, max_length=200, pattern=r"^[A-Za-z0-9._:\[\]-]*$")
    claude_code_agent_mode: bool | None = None
    claude_code_agent_bash: bool | None = None
    codex_agent_mode: bool | None = None
    front_brain_deepseek: bool | None = None
    delegate_priority: list[Literal["claude_code", "codex"]] | None = None
    delegate_claude_model: Literal["sonnet", "haiku"] | None = None
    sync_notifications: bool | None = None


@router.put("/config", dependencies=[Depends(_admin)])
def put_config(payload: SettingsUpdate):
    values = payload.model_dump(exclude_none=True)
    if "priority" in values and (not values["priority"] or len(set(values["priority"])) != len(values["priority"])):
        raise HTTPException(400, "AI優先順位には利用するAIを重複なく指定してください。")
    if values.get("google_redirect_uri"):
        uri = urlsplit(values["google_redirect_uri"])
        if (uri.scheme != "https" and not (uri.scheme == "http" and uri.hostname in {"localhost", "127.0.0.1", "::1"})) or uri.username or uri.query or uri.fragment or uri.path != "/api/setup/google/callback":
            raise HTTPException(400, "Redirect URIはHTTPS（localhostのみHTTP可）の/api/setup/google/callbackを指定してください。")
    data = settings.load()
    if values.get("calendar", "local") != "local" and values["calendar"] not in data["connected"]:
        raise HTTPException(400, "接続済みのカレンダーを選択してください。")
    if "google_calendar_id" in values and "google_calendar" in data["connected"]:
        if values["google_calendar_id"] not in {x["id"] for x in google_services.calendars()} and values["google_calendar_id"] != "primary":
            raise HTTPException(400, "アクセス可能なカレンダーを選択してください。")
    if "priority" in values and "antigravity" in values["priority"]:
        from .provider_runtime import RETIRED_SDK_MESSAGE
        raise HTTPException(409, RETIRED_SDK_MESSAGE)
    if values.get("brain_enabled", data["brain_enabled"]) and ("brain_enabled" in values or "brain_transport" in values):
        candidate = {**data, **values}
        if not any(brain_priority.permitted(x, candidate) and brain_priority.target(x, candidate)["configured"] for x in candidate["priority"]):
            raise HTTPException(400, "AIを接続し、必要な費用許可を設定してください。")
    if "delegate_priority" in values and (not values["delegate_priority"] or len(set(values["delegate_priority"])) != len(values["delegate_priority"])):
        raise HTTPException(400, "任せる先を重複なく指定してください。")
    if values.get("front_brain_deepseek"):
        candidate = {**data, **values}
        if not candidate["brain_enabled"] or candidate["brain_transport"] == "cli_only":
            raise HTTPException(400, "接続方式を「CLI・SDK・APIを使う」にし、「この優先順位を会話で使う」をONにしてください。")
        if not brain_priority.permitted("deepseek", candidate) or not brain_priority.target("deepseek", candidate)["configured"]:
            raise HTTPException(400, "先にDeepSeekを接続し、文脈送信とAPI料金を許可してください。")
    settings.update(values)
    if "sync_notifications" in values:
        from . import notifications
        notifications.update_preferences({"sync_failure": values["sync_notifications"]})
    return get_config()


@router.post("/codex/diagnose", dependencies=[Depends(_admin)])
def codex_diagnose():
    """Explicit local CLI/auth check; does not start inference or log in."""
    from . import codex_brain
    return codex_brain.diagnose()


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: dict[str, str | None]


SECRET_FIELDS = {"deepseek_key", "antigravity_key", "notion_key", "google_client_id", "google_client_secret",
                 "timetree_email", "timetree_password", "timetree_calendar"}


@router.put("/credentials", dependencies=[Depends(_admin)])
def credentials(payload: Credentials):
    if not payload.values or set(payload.values) - SECRET_FIELDS or any(v is not None and len(v) > 4096 for v in payload.values.values()):
        raise HTTPException(400, "変更可能な認証情報を指定してください。")
    # Empty means deliberate deletion/disable, not fallback to legacy .env.
    values = {k: v or "" for k, v in payload.values.items()}
    if {"google_client_id", "google_client_secret"} & set(values):
        data = settings.load()
        settings.update({"connected": [x for x in data["connected"] if x not in google_services.SCOPES],
                         **({"calendar": "local"} if data["calendar"] == "google_calendar" else {})},
                        {**values, "google_tokens": None, "oauth_pending": None})
    else:
        settings.update({}, values)
    return {"settings": settings.public()}


@router.post("/google/{service}/authorize", dependencies=[Depends(_admin)])
def google_authorize(service: str, request: Request):
    try:
        return google_services.authorize(service, request.cookies.get("petit_admin", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/google/callback")
def google_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    try:
        if error or not code or len(code) > 4096 or len(state) > 256:
            raise ValueError("authorization_declined")
        google_services.callback(state, code, request.cookies.get("petit_admin", ""))
        text = "Googleの接続を保存しました。設定画面へ戻って接続テストを実行してください。"
    except Exception:
        text = "Google認証を完了できませんでした。設定画面から再接続してください。"
    return HTMLResponse('<!doctype html><html lang="ja"><meta charset="utf-8"><title>Google接続</title><p>' + text + '</p><a href="/static/setup.html">設定へ戻る</a></html>', headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/google/calendars", dependencies=[Depends(_admin)])
def calendars():
    return {"items": google_services.calendars()}


@router.get("/notion/search", dependencies=[Depends(_admin)])
def notion_search(query: str = "", cursor: str = ""):
    from . import notion_client
    data = notion_client._post("/search", {"query": query[:200], "page_size": 50, **({"start_cursor": cursor} if cursor else {})})
    result = []
    for item in data.get("results", []):
        title = item.get("title") or next((v.get("title") for v in item.get("properties", {}).values() if v.get("type") == "title"), [])
        result.append({"id": item["id"], "type": item["object"], "title": "".join(x.get("plain_text", x.get("text", {}).get("content", "")) for x in title),
                       "url": item.get("url", "")})
    return {"items": result, "next_cursor": data.get("next_cursor")}


class NotionSelection(BaseModel):
    tasks_db: str = Field(default="", max_length=100)
    projects_db: str = Field(default="", max_length=100)
    pages: list[str] = Field(default_factory=list, max_length=50)


@router.put("/notion/selection", dependencies=[Depends(_admin)])
def notion_selection(payload: NotionSelection):
    import re
    from . import notion_client
    for ident in [payload.tasks_db, payload.projects_db, *payload.pages]:
        if ident and not re.fullmatch(r"[a-fA-F0-9-]{32,36}", ident):
            raise HTTPException(400, "Notion IDを確認してください。")
    for ident in (payload.tasks_db, payload.projects_db):
        if ident:
            notion_client._get("/databases/" + ident)
    for ident in payload.pages:
        notion_client._get("/pages/" + ident)
    settings.update({"notion_tasks_db": payload.tasks_db, "notion_projects_db": payload.projects_db, "notion_pages": payload.pages})
    return {"settings": settings.public()}


@router.post("/services/{service}/connect", dependencies=[Depends(_admin)])
def connect(service: str):
    if service == "antigravity_cli":
        if not brain_priority.target(service)["configured"]:
            raise HTTPException(400, "公式agy CLIをサーバーへ導入してください。")
        data = settings.load()
        settings.update({"antigravity_cli_enabled": True,
                         "connected": sorted(set(data["connected"]) | {service}),
                         "priority": [service] + [x for x in data["priority"] if x != service]})
        return {"connected": True, "tested": False, "authentication": "unknown", "officially_supported": False}
    if service == "claude_code":
        if not brain_priority.target(service)["configured"]:
            raise HTTPException(400, "公式Claude Code CLIをサーバーへ導入し、公式CLIでログインしてください。")
        data = settings.load()
        # Unlike the explicit "move to top" Antigravity button, keep the Concept §4 order.
        settings.update({"claude_code_enabled": True, "connected": sorted(set(data["connected"]) | {service}),
                         "priority": brain_priority.insert_by_policy(data["priority"], service)})
        return {"connected": True, "tested": False, "authentication": "unknown", "officially_supported": None}
    if service == "antigravity":
        from .provider_runtime import RETIRED_SDK_MESSAGE
        raise HTTPException(409, RETIRED_SDK_MESSAGE)
    data = settings.load()
    if service == "codex":
        from . import codex_brain, lmstudio_client
        try:
            return codex_brain.login()
        except PermissionError:
            raise HTTPException(400, "Codex設定フォルダにアクセスできません。Core実行ユーザーとフォルダ権限を確認してください。") from None
        except (OSError, lmstudio_client.LMStudioError) as exc:
            raise HTTPException(400, str(exc) or "Codex認証を開始できませんでした。CLIの導入・互換性を確認してください。") from None
    if service == "notion":
        from . import notion_client
        notion_client._get("/users/me")
    elif service == "timetree":
        from .calendar_sources import timetree
        if not timetree.configured():
            raise HTTPException(400, "TimeTreeのメール・パスワード・カレンダーコードを設定してください。")
    elif service in {"deepseek", "antigravity"}:
        if not brain_priority.target(service)["configured"]:
            raise HTTPException(400, "APIキー・モデル・SDK依存を設定してください。")
    else:
        raise HTTPException(400, "利用できないサービスです。")
    settings.update({"connected": sorted(set(data["connected"]) | {service})})
    return {"connected": True, "tested": service == "notion"}


@router.post("/services/codex/confirm", dependencies=[Depends(_admin)])
def codex_confirm():
    from . import codex_brain, lmstudio_client
    try:
        result = codex_brain.account()
    except PermissionError:
        raise HTTPException(400, "Codex設定フォルダにアクセスできません。Core実行ユーザーとフォルダ権限を確認してください。") from None
    except (OSError, lmstudio_client.LMStudioError) as exc:
        raise HTTPException(400, str(exc) or "Codex認証状態を確認できませんでした。CLIの導入・互換性を確認してください。") from None
    if result["authenticated"]:
        settings.update({"connected": sorted(set(settings.load()["connected"]) | {"codex"})})
    return result


@router.post("/services/{service}/disconnect", dependencies=[Depends(_admin)])
def disconnect(service: str):
    data = settings.load()
    remote_confirmed = True
    try:
        if service in google_services.SCOPES:
            google_services.disconnect(service)
        elif service == "codex" and os.getenv("PETIT_CODEX_HOME"):
            from . import codex_brain
            codex_brain.logout()
        elif service == "codex":
            remote_confirmed = False  # Standard CLI credentials are shared with the user's local CLI.
    except Exception:
        remote_confirmed = False
    credentials = {"deepseek": {"deepseek_key": ""}, "antigravity": {"antigravity_key": ""},
                   "notion": {"notion_key": ""}, "timetree": {"timetree_email": "", "timetree_password": "", "timetree_calendar": ""}}
    settings.update({"connected": [x for x in settings.load()["connected"] if x != service],
                     **({"antigravity_cli_enabled": False} if service == "antigravity_cli" else {}),
                     **({"claude_code_enabled": False} if service == "claude_code" else {}),
                     **({"calendar": "local"} if data["calendar"] == service else {})}, credentials.get(service))
    return {"disconnected": True, "remote_revocation_confirmed": remote_confirmed}


@router.post("/services/{service}/test", dependencies=[Depends(_admin)])
def test_connection(service: str):
    if service == "antigravity":
        from .provider_runtime import RETIRED_SDK_MESSAGE
        raise HTTPException(409, RETIRED_SDK_MESSAGE)
    try:
        if service in {"google_calendar", "gmail", "google_drive"}:
            if service == "google_calendar":
                google_services.calendars()
            elif service == "gmail":
                google_services.get("gmail", "profile")
            else:
                google_services.get("google_drive", "about", {"fields": "user(displayName)"})
            return {"ok": True, "read_only": True}
        if service == "notion":
            from . import notion_client
            notion_client._get("/users/me")
            return {"ok": True}
        if service == "timetree":
            from .calendar_sources import timetree
            from .calendar_sync import parse_ics
            events = parse_ics(timetree.fetch_ics())
            return {"ok": True, "read_only": True, "count": len(events)}
        if service in {"codex", "antigravity", "deepseek", "antigravity_cli", "claude_code"}:
            from . import brain, conversation_store as store, request_context
            data = settings.load()
            if not brain_priority.permitted(service, data):
                raise ValueError("接続と必要なAPI費用許可を設定してください。")
            request_id, thread_id = "setup-test-" + uuid4().hex, "setup-test-" + uuid4().hex
            store.create_thread(thread_id, title="AI接続テスト")
            store.accept(thread_id, request_id, {"message": "接続テストです。Toolを呼ばず、接続しました、とだけ返答してください。"})
            store.claim(request_id)
            token = brain_priority._active.set({**brain_priority.target(service), "_connection_test": True})
            try:
                with request_context.bind(request_id=request_id, session_id=thread_id, is_admin=True):
                    result = brain._run(request_id)
                return {"ok": result["status"] == "completed", "status": result["status"], "provider": service}
            except Exception as exc:
                failure = _test_failure(exc)
                store.finish(request_id, {"reply": "", "error": failure["error"], "reason": failure["reason"]}, status="failed")
                raise
            finally:
                brain_priority._active.reset(token)
        raise ValueError("unknown_service")
    except Exception as exc:
        # Provider response bodies and secret URLs never cross this boundary.
        return JSONResponse(_test_failure(exc), status_code=400)


@router.post("/services/{service}/models", dependencies=[Depends(_admin)])
def models(service: str):
    from . import cli_models
    try:return cli_models.list_models(service)
    except Exception as exc:
        return JSONResponse({"error": "モデル一覧を取得できません。公式CLIの導入・認証・接続を確認してください。",
                             "error_type": type(exc).__name__}, status_code=400)


def _test_failure(exc):
    """Only fixed diagnostic codes/messages cross the API, never provider text."""
    messages = {
        "authentication_required": "公式CLIへのログインが必要です。サーバーPCのCLIで認証してください。",
        "authentication_expired": "CLIの認証を確認できません。公式の認証をやり直してください。",
        "usage_limit": "CLIが利用枠の上限を報告しました。公式CLIで利用状況を確認してください。",
        "timeout": "CLIの応答が90秒の制限を超えました。公式CLIの応答速度・モデル・混雑を確認してください。",
        "invalid_cli_response": "CLIは応答しましたが、PETIT用の返答JSON（content・tool_calls）を検証できませんでした。",
        "invalid_cli_protocol": "CLIが返したイベント形式をPETITで検証できませんでした。",
        "direct_tool_detected": "CLIの直接Toolを検出したため、接続テストを停止しました。",
        "cli_start_failed": "CLIを起動できません。実行ユーザー・配置・実行権限を確認してください。",
        "not_configured": "CLIが見つかりません。サーバー上の導入状態を確認してください。",
        "permission_denied": "CLIの実行または保存場所へのアクセスが拒否されました。サーバーの実行ユーザーと権限を確認してください。",
        "output_limit": "CLIの出力が上限を超えました。",
        "provider_changed": "テスト中にAI設定が変更されました。設定を保存してから再試行してください。",
        "cli_error": "公式CLIがエラーを返しました。公式CLI本体で認証・モデル・利用枠を確認してください。",
        "workspace_error": "Agent Workspaceの指示ファイル（AGENTS.md等）が変更またはリンクされています。内容を確認してください。",
    }
    from .agent_workspace import WorkspaceError
    reason = getattr(exc, "reason", None)
    if isinstance(exc, WorkspaceError):reason = "workspace_error"
    elif isinstance(exc, PermissionError):reason = "permission_denied"
    if reason not in messages:reason = "unknown"
    return {"ok": False, "reason": reason, "error": messages.get(reason,
        "接続テストに失敗しました。認証・権限・モデル・依存を確認してください。"), "error_type": type(exc).__name__}


@router.post("/sync/{service}", dependencies=[Depends(_admin)])
def retry(service: str):
    if service == "notion":
        from . import notion_task_sync
        result = notion_task_sync.sync_now(mode="full")
        service_sync.observe_notion()
        return {"ok": result["ok"], "synced_count": result.get("synced_count", 0)}
    return service_sync.sync(service, manual=True)


@router.post("/complete", dependencies=[Depends(_admin)])
def complete():
    settings.update({"completed": True})
    return {"completed": True}
