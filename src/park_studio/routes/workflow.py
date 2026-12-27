"""拍摄到发布的状态机，以及 Editroom 衔接。"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import config, db, editroom, events, platforms, preferences, publisher, workflow
from ..schemas import (
    LifecycleArchiveReq,
    WorkflowStartReq,
    WorkflowIngestReq,
    WorkflowDecideReq,
    WorkflowProduceReq,
    WorkflowEditroomSyncReq,
    WorkflowPreparePublishReq,
    WorkflowClearReq,
    McpInstallReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    api_lifecycle_archive = ctx.archive_lifecycle

    @app.get("/api/workflow/status")
    def api_workflow_status() -> dict[str, Any]:
        return workflow.get_studio_status(conn, config.load_config())

    @app.get("/api/workflow/templates")
    def api_workflow_templates() -> dict[str, Any]:
        return {"workflows": workflow.list_workflows()}

    @app.post("/api/workflow/start")
    def api_workflow_start(req: WorkflowStartReq) -> dict[str, Any]:
        try:
            return workflow.start_item(conn, title=req.title, workflow=req.workflow, script=req.script)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/workflow/ingest-video")
    def api_workflow_ingest(req: WorkflowIngestReq) -> dict[str, Any]:
        try:
            return workflow.ingest_video(
                conn,
                video_path=req.video_path,
                title=req.title,
                workflow=req.workflow,
                skip_transcribe=req.skip_transcribe,
                cfg=config.load_config(),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/workflow/decide")
    def api_workflow_decide(req: WorkflowDecideReq) -> dict[str, Any]:
        if req.motion_level and req.motion_level not in preferences.OPTIONS["motion_level"]:
            raise HTTPException(400, "无效的动效档位")
        try:
            result = workflow.apply_decisions(
                conn,
                title=req.title,
                title_index=req.title_index,
                hook_approved=req.hook_approved,
                motion_level=req.motion_level,
                cover_input=req.cover_input,
                edit_engine=req.edit_engine,
                cfg=config.load_config(),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        if req.motion_level:
            preferences.observe(conn,result.get("item",{}).get("videoPath"),{"motion_level":req.motion_level})
        return result

    @app.post("/api/workflow/produce")
    def api_workflow_produce(req: WorkflowProduceReq | None = None) -> dict[str, Any]:
        r = req or WorkflowProduceReq()
        try:
            return workflow.produce_package(
                conn,
                burn_subs=r.burn_subs,
                generate_covers=r.generate_covers,
                localize_copy=r.localize_copy,
                edit_engine=r.edit_engine,
                output_video_path=r.output_video_path,
                cfg=config.load_config(),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/workflow/sync-editroom-export")
    def api_workflow_sync_editroom(req: WorkflowEditroomSyncReq) -> dict[str, Any]:
        try:
            return workflow.sync_editroom_export(
                conn,
                output_path=req.output_path,
                generate_covers=req.generate_covers,
                localize_copy=req.localize_copy,
                cfg=config.load_config(),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/workflow/prepare-publish")
    async def api_workflow_prepare_publish(req: WorkflowPreparePublishReq | None = None) -> dict[str, Any]:
        item = workflow.load_active_item(conn)
        if not item or not item.get("episodeId"):
            raise HTTPException(400, "当前没有已打包的在制内容，请先调用 /api/workflow/produce")
        if item.get("step") not in ("approve_publish","published","review"):
            raise HTTPException(409, "制作未完成，不能进入发布")
        ep_id = int(item["episodeId"])
        cfg = config.load_config()
        ps = platforms.get_platform_status_map(conn)
        r = req or WorkflowPreparePublishReq()
        targets = (r.platforms if r.platforms else [p for p in platforms.PLAT_ORDER if not ps.get(p, {}).get("disabled")])
        batch = await publisher.fill_platforms_batch(
            conn,
            ep_id,
            targets,
            cfg=cfg,
            resume=r.resume,
            await_cover=r.await_cover,
            max_concurrent=r.max_concurrent,
        )
        events.BUS.publish("publish_ready", {
            "itemId": item["id"],
            "episodeId": ep_id,
            "route": "#pub-confirm",
            "autoFocus": True,
            "toast": f"Agent 已并行完成 {batch['summary']['ready']}/{len(targets)} 个平台填表（复用 {batch['summary']['reused']} 家），请在面板核对并逐一 Approve 发布",
        })
        return {
            "ok": batch["ok"],
            "episodeId": ep_id,
            "results": batch["results"],
            "summary": batch["summary"],
            "checkpoints": batch.get("checkpoints"),
            "status": workflow.get_studio_status(conn, cfg),
        }

    @app.get("/api/editroom/status")
    def api_editroom_status() -> dict[str, Any]:
        cfg = config.load_config()
        return editroom.get_editroom_mcp_config(cfg)

    @app.post("/api/editroom/install-mcp")
    def api_editroom_install_mcp(req: McpInstallReq) -> dict[str, Any]:
        try:
            res = editroom.install_editroom_mcp_config(req.target, config.load_config())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        db.log_event(conn, "系统", "Editroom MCP", f"接入 {req.target}", res["path"])
        return res

    @app.post("/api/workflow/clear")
    def api_workflow_clear(req: WorkflowClearReq | None = None) -> dict[str, Any]:
        act = (req.action if req else "done") or "done"
        item = workflow.load_active_item(conn)
        if item:
            if item.get("episodeId"):
                try:
                    api_lifecycle_archive(LifecycleArchiveReq(kind="publish", id=int(item["episodeId"]), action=act))
                except Exception:
                    pass
            if item.get("topicId"):
                try:
                    api_lifecycle_archive(LifecycleArchiveReq(kind="topic", id=int(item["topicId"]), action=act))
                except Exception:
                    pass
            if item.get("cutId"):
                try:
                    api_lifecycle_archive(LifecycleArchiveReq(kind="cut", id=int(item["cutId"]), action=act))
                except Exception:
                    pass
            workflow.clear_active_item(conn)
        events.BUS.publish("stage_changed", {
            "route": "#dashboard",
            "toast": "当前在制项已归档，流水线已回到 Clean Slate ✓",
        })
        return {"ok": True, "status": workflow.get_studio_status(conn, config.load_config())}
