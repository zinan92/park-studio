"""我的定位。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .. import config, studiopos
from ..schemas import (
    StudioPosEditReq,
    StudioPosAppliedReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn

    @app.put("/api/positioning")
    def save_positioning(body: dict[str, Any]) -> dict[str, Any]:
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('positioning', ?)", (json.dumps(body, ensure_ascii=False),))
        conn.commit()
        return body

    @app.get("/api/studio-positioning")
    def get_studio_positioning() -> dict[str, Any]:
        cfg = config.load_config()
        return {"studio": studiopos.load_studio_positioning(conn, cfg)}

    @app.put("/api/studio-positioning")
    def put_studio_positioning(req: StudioPosEditReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            st = studiopos.update_studio_field(conn, req.path, req.value, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"studio": st}

    @app.post("/api/studio-positioning/reload")
    def reload_studio_positioning() -> dict[str, Any]:
        cfg = config.load_config()
        return {"studio": studiopos.load_studio_positioning(conn, cfg, force_reload=True)}

    @app.post("/api/studio-positioning/applied")
    def applied_studio_positioning(req: StudioPosAppliedReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            st = studiopos.mark_profile_applied(conn, req.key, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"studio": st}

    @app.get("/api/studio-positioning/file")
    def get_studio_persona_file(path: str) -> FileResponse:
        cfg = config.load_config()
        resolved = studiopos.resolve_persona_file(path, cfg=cfg)
        if resolved is None:
            raise HTTPException(404, "形象配图不存在")
        return FileResponse(resolved)
