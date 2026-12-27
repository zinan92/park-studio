"""素材库、知识库与本机媒体预览。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .. import config, db, materials, projects, vault
from ..schemas import (
    KbFoldersReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn

    @app.get("/api/media/stream")
    def api_media_stream(path: str) -> FileResponse:
        """安全流式读取本机视频/封面预览（严格限定在 projectRoot / ~/.park-studio/projects 或当前绑定的媒体文件内）。"""
        raw = (path or "").strip()
        if not raw:
            raise HTTPException(400, "path 不能为空")
        target = Path(raw).expanduser().resolve()
        if not target.is_file():
            raise HTTPException(404, "媒体文件不存在")
        cfg = config.load_config()
        allowed_roots = [
            projects.project_root(cfg).resolve(),
            config.projects_dir().resolve(),
        ]
        allowed_exact: set[Path] = set()
        for r in conn.execute("SELECT source_file FROM cut_projects WHERE source_file != ''").fetchall():
            try:
                allowed_exact.add(Path(r["source_file"]).expanduser().resolve())
            except Exception:
                pass
        for r in conn.execute("SELECT video_path, cover_v_path, cover_h_path FROM publish_episodes").fetchall():
            for col in ("video_path", "cover_v_path", "cover_h_path"):
                if r[col]:
                    try:
                        allowed_exact.add(Path(r[col]).expanduser().resolve())
                    except Exception:
                        pass
        ok_root = any(root in target.parents or target == root for root in allowed_roots)
        if not ok_root and target not in allowed_exact:
            raise HTTPException(403, "只允许预览当前工程目录或已绑定的视频与封面文件")
        return FileResponse(target)

    # ---------- 视觉素材库（四大类：图片 / 视频动效 / 做视频 / 视频案例 2,656+） ----------
    @app.get("/api/materials")
    def api_materials(kind: str = "image", cat: str = "", q: str = "", offset: int = 0, limit: int = 72) -> dict[str, Any]:
        cfg = config.load_config()
        return materials.get_materials(kind=kind, cat=cat, q=q, offset=offset, limit=limit, cfg=cfg)

    @app.get("/api/materials/asset")
    def api_material_asset(folder: str, file: str) -> FileResponse:
        cfg = config.load_config()
        target = materials.resolve_asset(folder, file, cfg=cfg)
        if target is None:
            raise HTTPException(404, "素材预览不存在")
        return FileResponse(target, headers={"Cache-Control": "public, max-age=86400"})

    # ---------- Obsidian 知识库文件夹总览与检索（替代零散「说过的话」） ----------
    @app.get("/api/kb/folders")
    def api_kb_folders() -> dict[str, Any]:
        cfg = config.load_config()
        return vault.list_kb_folders(cfg)

    @app.get("/api/kb/notes")
    def api_kb_notes(folder: str = "", q: str = "", limit: int = 50) -> dict[str, Any]:
        cfg = config.load_config()
        return vault.scan_kb_folder(folder, q=q, limit=limit, cfg=cfg)

    @app.put("/api/kb/folders")
    def api_kb_toggle_folders(req: KbFoldersReq) -> dict[str, Any]:
        cfg = config.save_config({"kbEnabledFolders": req.enabled})
        db.log_event(conn, "知识库", "Obsidian", "更新接入文件夹", f"已启用 {len(req.enabled)} 个文件夹")
        return {"ok": True, "kb": vault.list_kb_folders(cfg)}

    # ---------- Obsidian 只读 ----------
    @app.get("/api/vault/{bucket}")
    def get_vault_bucket(bucket: str, limit: int = 20) -> dict[str, Any]:
        cfg = config.load_config()
        return {"bucket": bucket, "status": vault.vault_status(cfg), "items": vault.scan_bucket(bucket, limit=limit, cfg=cfg)}

    @app.get("/api/vault-note")
    def get_vault_note(path: str) -> dict[str, Any]:
        note = vault.read_note(path)
        if note is None:
            raise HTTPException(404, "找不到这篇笔记")
        return note
