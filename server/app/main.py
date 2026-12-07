from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, load_settings
from .db import Database
from .routes_admin import router as admin_router
from .routes_report import router as report_router

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    db = Database(cfg.db_path)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        stop_event = asyncio.Event()

        async def prune_loop():
            while not stop_event.is_set():
                try:
                    db.prune_old_records(cfg.retention_days)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=86400)
                except asyncio.TimeoutError:
                    continue

        task = asyncio.create_task(prune_loop())
        try:
            yield
        finally:
            stop_event.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Ultra 拼车用量监控", version="2.0.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db

    app.include_router(report_router)
    app.include_router(admin_router)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/")
    def dashboard():
        index_file = STATIC_DIR / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file))
        return {"service": "ultra-usage-monitor", "status": "running"}

    return app


app = create_app()
