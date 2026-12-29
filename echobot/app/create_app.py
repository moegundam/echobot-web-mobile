from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import os
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import QueryParams

from ..config import load_env_file
from ..runtime.bootstrap import RuntimeOptions
from .auth import (
    TRUSTED_USER_STATE_KEY,
    AdminAccessConfig,
    DeploymentSecurityConfig,
    OperatorAccessConfig,
    TrustedUserConfig,
    is_cross_site_mutation,
    is_protected_path,
    resolve_trusted_user_id,
    validate_deployment_security,
)
from .private_view import CHANGED_HEADER, VIEW_HEADER, account_changed, private_html
from .routers import (
    attachments,
    chat,
    character_profiles,
    character_trial,
    character_versions,
    context_budget,
    channels,
    cron,
    deployment,
    health,
    heartbeat,
    memory_entries,
    mcp_servers,
    model_profiles,
    openwebui,
    roles,
    session_catalog,
    sessions,
    stage,
    tool_approvals,
    web,
)
from .console_template import assemble_console
from .locale_catalogs import locale_modules
from .runtime import ASRServiceBuilder, AppRuntime, RuntimeContextBuilder, TTSServiceBuilder
from .state import require_admin_user, require_operator_user
from .web_pages import WEB_PAGE_ROUTES


WEB_ASSETS_DIR = Path(__file__).with_name("web")


class WebStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        if path.startswith("console-parts/"):
            return Response(status_code=404)
        if path == "index.html" and scope["method"] in {"GET", "HEAD"}:
            return _raw_console(scope["app"].state.console_html)
        if scope["method"] in {"GET", "HEAD"} and (path == "shell-i18n.js" or path.startswith("i18n/")):
            key = path
            if path == "shell-i18n.js":
                profile = QueryParams(scope["query_string"]).get("scope", "")
                key = f"{path}?scope={profile}"
            module = scope["app"].state.locale_modules.get(key)
            if module is not None:
                return Response(module, media_type="text/javascript", headers={"Cache-Control": "no-cache"})
        response = await super().get_response(path, scope)
        if path.startswith("dist/assets/") and response.status_code in {200, 304}:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def create_app(
    *,
    runtime_options: RuntimeOptions | None = None,
    channel_config_path: str | Path = ".echobot/channels.json",
    context_builder: RuntimeContextBuilder | None = None,
    tts_service_builder: TTSServiceBuilder | None = None,
    asr_service_builder: ASRServiceBuilder | None = None,
) -> FastAPI:
    options = replace(
        runtime_options or RuntimeOptions(),
        allow_unconfigured_llm=True,
    )
    _load_runtime_env(options)
    runtime = AppRuntime(
        runtime_options=options,
        channel_config_path=channel_config_path,
        context_builder=context_builder,
        tts_service_builder=tts_service_builder,
        asr_service_builder=asr_service_builder,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await runtime.start()
        app.state.runtime = runtime
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title="EchoBot API",
        description="Runtime API for the EchoBot Web, Console, Stage, Messenger, and Admin interfaces.",
        lifespan=lifespan,
    )

    @app.exception_handler(RequestValidationError)
    async def redacted_validation_error(_request, exc: RequestValidationError):
        errors = []
        for error in exc.errors():
            redacted = dict(error)
            redacted.pop("input", None)
            errors.append(redacted)
        return JSONResponse(
            status_code=422,
            content={"detail": jsonable_encoder(errors)},
        )

    deployment_security_config = DeploymentSecurityConfig.from_env()
    trusted_user_config = TrustedUserConfig.from_env()
    admin_access_config = AdminAccessConfig.from_env()
    operator_access_config = OperatorAccessConfig.from_env()
    validate_deployment_security(
        deployment_security_config,
        trusted_user_config,
        admin_access_config,
        operator_access_config,
    )
    app.state.deployment_security_config = deployment_security_config
    app.state.trusted_user_config = trusted_user_config
    app.state.admin_access_config = admin_access_config
    app.state.operator_access_config = operator_access_config

    async def authenticated_response(request, call_next):
        if is_protected_path(request.url.path) and is_cross_site_mutation(
            request.method,
            request.headers,
        ):
            return JSONResponse(
                {"detail": "Cross-site mutation is not allowed"},
                status_code=403,
            )
        if trusted_user_config.enabled and is_protected_path(request.url.path):
            try:
                user_id = resolve_trusted_user_id(request.headers, trusted_user_config)
            except ValueError as error:
                return JSONResponse(
                    {"detail": str(error)},
                    status_code=401, headers={CHANGED_HEADER: "1"},
                )
            if not user_id and trusted_user_config.required:
                return JSONResponse(
                    {"detail": "Trusted user header is required"},
                    status_code=401, headers={CHANGED_HEADER: "1"},
                )
            if user_id:
                setattr(request.state, TRUSTED_USER_STATE_KEY, user_id)
        if request.url.path.startswith("/api/") and is_protected_path(request.url.path):
            owner = getattr(request.state, TRUSTED_USER_STATE_KEY, "")
            if account_changed(request.headers.get(VIEW_HEADER, ""), owner):
                return JSONResponse(
                    {"detail": "Account changed. Reload this page."},
                    status_code=409, headers={CHANGED_HEADER: "1"},
                )
        return await call_next(request)

    @app.middleware("http")
    async def trusted_user_middleware(request, call_next):
        response = await authenticated_response(request, call_next)
        path = request.url.path
        if trusted_user_config.enabled and is_protected_path(path):
            if not path.startswith("/web/assets/") or response.status_code >= 400:
                response.headers["Cache-Control"] = "private, no-store"
                response.headers["Referrer-Policy"] = "same-origin"
        elif path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "private, no-store")
        return response

    @app.get("/")
    async def root() -> dict[str, str]:
        return {
            "name": "EchoBot API",
            "docs": "/docs",
        }

    @app.get("/healthz", include_in_schema=False)
    async def readiness():
        try:
            return await runtime.readiness_snapshot()
        except Exception:
            return JSONResponse(
                {"status": "unavailable"},
                status_code=503,
            )

    app.state.console_html = assemble_console(WEB_ASSETS_DIR).encode("utf-8")
    app.state.locale_modules = locale_modules(WEB_ASSETS_DIR)
    _register_web_page_routes(app)

    @app.get("/echobot-sw.js", include_in_schema=False)
    async def offline_worker() -> FileResponse:
        return FileResponse(
            WEB_ASSETS_DIR / "echobot-sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(
            WEB_ASSETS_DIR / "favicon.svg",
            media_type="image/svg+xml",
        )

    app.mount(
        "/web/assets",
        WebStaticFiles(directory=WEB_ASSETS_DIR),
        name="web-assets",
    )

    app.include_router(health.router, prefix="/api")
    app.include_router(sessions.router, prefix="/api")
    app.include_router(attachments.router, prefix="/api")
    app.include_router(chat.router, prefix="/api")
    app.include_router(character_profiles.router, prefix="/api")
    app.include_router(character_versions.router, prefix="/api")
    app.include_router(character_trial.router, prefix="/api")
    app.include_router(context_budget.router, prefix="/api")
    app.include_router(cron.router, prefix="/api")
    app.include_router(heartbeat.router, prefix="/api")
    app.include_router(memory_entries.router, prefix="/api")
    app.include_router(mcp_servers.router, prefix="/api")
    app.include_router(roles.router, prefix="/api")
    app.include_router(model_profiles.router, prefix="/api")
    app.include_router(session_catalog.router, prefix="/api")
    app.include_router(channels.router, prefix="/api")
    app.include_router(deployment.router, prefix="/api")
    app.include_router(stage.router, prefix="/api")
    app.include_router(tool_approvals.router, prefix="/api")
    app.include_router(openwebui.router, prefix="/api")
    app.include_router(web.router, prefix="/api")
    return app


def _load_runtime_env(options: RuntimeOptions) -> None:
    env_file_path = Path(options.env_file).expanduser()
    if not env_file_path.is_absolute():
        workspace = (options.workspace or Path(".")).resolve()
        env_file_path = workspace / env_file_path
    load_env_file(env_file_path)


def _register_web_page_routes(app: FastAPI) -> None:
    for route in WEB_PAGE_ROUTES:
        dependencies = []
        if _web_page_requires_admin(route.path):
            dependencies.append(Depends(require_admin_user))
        elif _web_page_requires_operator(route.path):
            dependencies.append(Depends(require_operator_user))
        app.add_api_route(
            route.path,
            _web_page_handler(route.asset_name, app.state.console_html),
            methods=["GET"],
            include_in_schema=False,
            name=route.route_name,
            dependencies=dependencies,
        )


def _web_page_requires_admin(path: str) -> bool:
    return path == "/admin" or path.startswith("/admin/")


def _web_page_requires_operator(path: str) -> bool:
    return path in {"/web", "/console"}


def _raw_console(content: bytes) -> HTMLResponse:
    return HTMLResponse(content, headers={"Cache-Control": "private, no-cache"})


def _web_page_handler(asset_name: str, console_html: bytes):
    page = WEB_ASSETS_DIR / asset_name
    compiled = WEB_ASSETS_DIR / "dist" / asset_name
    if os.getenv("ECHOBOT_WEB_BUNDLE", "1") != "0" and compiled.is_file():
        page = compiled
    raw_console = page == WEB_ASSETS_DIR / "index.html"

    async def handler(request: Request) -> Response:
        owner = getattr(request.state, TRUSTED_USER_STATE_KEY, "")
        if owner:
            content = console_html if raw_console else await asyncio.to_thread(page.read_bytes)
            return HTMLResponse(private_html(content, owner))
        if raw_console:
            return _raw_console(console_html)
        return FileResponse(page, headers={"Cache-Control": "private, no-cache"})

    return handler
