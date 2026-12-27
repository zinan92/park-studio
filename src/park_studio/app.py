"""Park Studio FastAPI 应用组装：数据库、后台任务、访问防护与路由。业务路由在 routes/ 下。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, business, cloud_server, db, jobs, link, lite_client, preferences, proactive, receipts, routes, security, today
from .routes._context import build_context

STATIC_DIR = Path(__file__).resolve().parent / "static"
_NO_STORE = {"Cache-Control": "no-store"}


def create_app(db_file: Path | None = None, *, start_proactive: bool | None = None) -> FastAPI:
    conn = db.connect(db_file)
    db.init_db(conn)
    business.ensure_schema(conn)
    link.ensure_schema(conn)
    receipts.ensure_schema(conn)
    preferences.ensure_schema(conn)
    queue = jobs.Queue(db_file)
    run_bg = (db_file is None and os.environ.get("PARK_STUDIO_PROACTIVE", "1") != "0") if start_proactive is None else bool(start_proactive)
    watcher = proactive.ProactiveWatcher(conn) if run_bg else None

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        queue.recover()
        if watcher is not None:
            watcher.start()
            daily.start()
        try:
            yield
        finally:
            if watcher is not None:
                daily.stop()
                watcher.stop()

    app = FastAPI(title="Park Studio", version=__version__, lifespan=_lifespan)
    # 本地服务没有登录，只接受本机同源访问；手机接收页与 OPS 接口各自凭令牌访问。
    app.add_middleware(security.LocalOnlyMiddleware, trusted_env="PARK_STUDIO_TRUSTED_HOSTS", token_paths=("/handoff/", "/api/link/"))

    business.register(app, conn)
    link.register(app, conn)
    daily = today.register(app, conn, queue)
    cloud_store = cloud_server.CloudStore()
    app.include_router(cloud_server.build_cloud_router(cloud_store, local_owner=True))
    app.include_router(lite_client.build_lite_router(cloud_store))
    ctx = build_context(conn, queue, db_file)
    for module in routes.MODULES:
        module.register(app, ctx)

    for name in ("css", "js", "img"):
        app.mount(f"/{name}", StaticFiles(directory=str(STATIC_DIR / name)), name=name)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers=_NO_STORE)

    @app.get("/lite")
    @app.get("/lite/")
    def lite_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "lite.html", headers=_NO_STORE)

    return app
