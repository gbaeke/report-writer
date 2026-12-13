import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import sessionmaker

from .. import auth
from ..auth import AuthMiddleware, Entra, MsalEntra
from ..config import Settings, get_settings
from ..db import make_engine, run_migrations
from ..durable import Runner
from ..middleware import RequestContext
from ..runs import follow_runs
from . import definitions, runs
from .errors import ApiError, install_handlers

ROOT = Path(__file__).resolve().parents[3]  # the repository (or /app in the image): alembic.ini, frontend/dist


def create_app(
    settings: Settings | None = None,
    runner: Runner | None = None,
    entra: Entra | None = None,
) -> FastAPI:
    """The API and the SPA. `runner` drives runs on Durable Task and `entra` signs users in; tests pass fakes, so they
    need no scheduler and no tenant."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        run_migrations(settings)
        engine = make_engine(settings)
        app.state.session_factory = sessionmaker(engine, expire_on_commit=False)
        close = None
        stop = asyncio.Event()
        monitor = None
        if runner is None:
            app.state.runner, close = _durable_runner(settings, app.state.session_factory)
        else:
            app.state.runner = runner
        try:
            if runner is None:
                monitor = asyncio.create_task(
                    follow_runs(app.state.session_factory, app.state.runner, runs.limits(settings), stop)
                )
            yield
        finally:
            if monitor:
                stop.set()
                await monitor
            if close:
                close()
            engine.dispose()

    app = FastAPI(
        title="Report Writer",
        openapi_url="/api/openapi.json",
        docs_url="/api/docs",
        lifespan=lifespan,
        # operation ids are the handlers' names: the generated client gets listNotes(), not listNotesApiNotesGet()
        generate_unique_id_function=lambda route: route.name,
    )
    app.state.settings = settings
    install_handlers(app)
    if settings.auth_enabled:
        app.state.entra = entra or MsalEntra(settings)
        app.add_middleware(AuthMiddleware)
        app.include_router(auth.build_router())
    app.add_middleware(RequestContext)  # added last, so it runs first: every response gets its id and headers

    api = APIRouter(prefix="/api")

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    api.include_router(auth.me_router)
    api.include_router(definitions.router)
    api.include_router(runs.router)
    app.include_router(api)
    _serve_frontend(app, ROOT / "frontend" / "dist")
    return app


def _durable_runner(settings: Settings, session_factory: sessionmaker) -> tuple[Runner, Callable[[], None]]:
    """The client side of the durable agent: the same graph and checkpointer as the workers, no worker loop."""
    from durabletask.azuremanaged.client import DurableTaskSchedulerClient

    from ..agent import build_agent, make_model
    from ..durable import DurableRunner, checkpoint_pool, dts_options, make_checkpointer, make_store, register
    from ..files import RunFiles
    from ..progress import Progress

    pool = checkpoint_pool(settings)
    checkpointer, store = make_checkpointer(pool), make_store(pool)
    agent = build_agent(make_model(settings), Progress(session_factory, "api"), files=RunFiles(store))
    registration = register(agent, checkpointer, attempts=settings.max_step_attempts)
    sdk = DurableTaskSchedulerClient(**dts_options(settings))

    def close() -> None:
        sdk.close()
        pool.close()

    return DurableRunner(registration, sdk, checkpointer, store), close


def _serve_frontend(app: FastAPI, dist: Path) -> None:
    """The built SPA: real files as they are, every other path gets index.html (the router takes it from there)."""
    if not dist.is_dir():
        return  # not built (tests, or `npm run dev` serves it)
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise ApiError("not_found", f"No API endpoint /{path}", 404)  # never the SPA for a mistyped API call
        file = (dist / path).resolve()
        if path and file.is_file() and file.is_relative_to(dist.resolve()):
            return FileResponse(file)
        return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})
