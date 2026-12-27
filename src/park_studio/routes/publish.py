"""打包、填表与发布回执。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .. import ai, cdp, config, covers, cutter, db, platforms, preferences, projects, publisher, workflow
from ..schemas import (
    PlatformCopyPatchReq,
    PackEpisodeReq,
    PublishPlatformReq,
    MarkPublishReq,
    ImportProjectReq,
    LocalizePublishReq,
    CoverGenReq,
    GenerateTitlesReq,
    PickTitleReq,
    AutopilotVideoReq,
    PublishBatchReq,
    CommitCliPublishReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    queue = ctx.queue
    db_file = ctx.db_file
    _positioning_text = ctx.positioning_text
    _recent_logs = ctx.recent_logs
    _build_lifecycle = ctx.build_lifecycle

    @app.post("/api/publish/from-project")
    def api_publish_from_project(req: ImportProjectReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = publisher.import_from_project_dir(conn, req.folder, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            **res,
            "episodes": publisher.list_episodes(conn),
            "projects": projects.scan_projects(cfg, limit=25),
            "daemonLogs": _recent_logs(),
        }

    @app.get("/api/publish/episodes")
    def api_publish_episodes() -> dict[str, Any]:
        return {"episodes": publisher.list_episodes(conn)}

    @app.post("/api/publish/{episode_id}/pack")
    def api_publish_pack(episode_id: int, req: PackEpisodeReq) -> dict[str, Any]:
        try:
            res = publisher.pack_episode(
                conn,
                episode_id,
                video_path=req.video_path,
                cover_v_path=req.cover_v_path,
                cover_h_path=req.cover_h_path,
                schedule=req.schedule,
                publish_json=req.publish_json,
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/publish/{episode_id}/localize")
    def api_publish_localize(episode_id: int, req: LocalizePublishReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = publisher.localize_episode_copy(
                conn,
                episode_id,
                target_platforms=req.platforms if req else None,
                lang_overrides=req.lang_overrides if req else None,
                cfg=cfg,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/publish/{episode_id}/titles")
    def api_publish_titles(episode_id: int, req: GenerateTitlesReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        r = req or GenerateTitlesReq()
        try:
            res = publisher.generate_title_candidates(conn, episode_id, transcript=r.transcript, angle=r.angle, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "lifecycle": _build_lifecycle(cfg), "daemonLogs": _recent_logs()}

    @app.post("/api/publish/{episode_id}/pick-title")
    def api_publish_pick_title(episode_id: int, req: PickTitleReq) -> dict[str, Any]:
        try:
            res = publisher.pick_title_candidate(conn, episode_id, index=req.index, title=req.title, cover_text=req.cover_text)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "lifecycle": _build_lifecycle(config.load_config()), "daemonLogs": _recent_logs()}

    @app.post("/api/autopilot/from-video")
    def api_autopilot_from_video(req: AutopilotVideoReq) -> dict[str, Any]:
        """「上来就拍 · 一键全自动（Autopilot）」：选一条原片 → 转写 → 删口误挑 Hook → -16 LUFS 粗剪 → 6 动机标题 → 3 比例封面 → 多平台中英文案。"""
        vp = Path((req.video_path or "").strip()).expanduser()
        if not str(req.video_path or "").strip() or not vp.is_file():
            raise HTTPException(400, f"找不到本地原片文件：{req.video_path or '请先选择视频'}")
        cfg = config.load_config()
        ep_title = (req.title or "").strip() or vp.stem

        from .. import production
        pref = preferences.effective(conn)
        burn = req.burn_subs if req.burn_subs is not None else pref.get("burn_subs", True)

        def run_autopilot(log_fn) -> dict[str, Any]:
            log_fn(f"1/5 本机离线转写并分析口误：{vp.name}")
            plan_data = production.plan_for(vp, cfg, log_fn)
            drop = list(plan_data.get("drop") or [])
            hooks = []
            try:
                log_fn("2/5 从原话中选择开场")
                planned = cutter.ai_plan_shots(
                    plan_data, title=ep_title, density=workflow.MOTION_TO_DENSITY.get(pref.get("motion_level"), "低"),
                    cfg=cfg, positioning_text=_positioning_text(),
                )
                hooks = planned.get("hooks") or []
            except Exception as exc:
                log_fn(f"AI 挑选开场失败（{exc}），保留原有开场。")
            log_fn("3/5 渲染并校验成片")
            c2 = db.connect(db_file)
            try:
                landed = production.render(
                    c2, source=vp, plan=plan_data, title=ep_title, drop=drop, hooks=hooks,
                    pause_s=float(pref.get("pause_s", 0.8)), burn_subs=burn,
                    aspect=pref.get("aspect", "keep"), cfg=cfg, log=log_fn,
                )
                ep = landed["publishEpisode"]
                ep_id = ep["id"]
                pj = ep["publishJson"]
                candidates = pj.get("title_candidates") or []
                log_fn("4/5 生成标题供人挑选")
                if not candidates:
                    try:
                        titles = publisher.generate_title_candidates(c2, ep_id, transcript=pj.get("transcript", ""), cfg=cfg)
                        candidates = titles.get("candidates") or []
                    except Exception as exc:
                        log_fn(f"标题生成失败，保留原题，可在打包页重试：{exc}")
                log_fn("5/5 制作并核对所需封面、文案")
                cov, loc = production.package(
                    c2, ep_id, headline=pj.get("cover_headline") or ep["title"],
                    generate_covers=req.generate_covers, localize_copy=req.localize_copy, cfg=cfg,
                )
                ep = publisher.get_episode(c2, ep_id)
                db.log_event(c2, f"EP{ep['episode']}", "Autopilot", "成片待确认",
                             f"{landed['durationText']} · {len(candidates)} 个备选标题")
                return {
                    "ok": True, "episode": ep, "episodeId": ep_id, "videoPath": landed["videoPath"],
                    "folder": landed["folder"], "titlesCount": len(candidates), "hasCovers": bool(cov),
                    "localizedCount": loc.get("localized", 0),
                }
            finally:
                c2.close()

        job = queue.start("autopilot", f"一键全自动出片 · {ep_title[:20]}", run_autopilot, request=req)
        return {"ok": True, "job": job}

    @app.post("/api/publish/{episode_id}/generate-covers")
    def api_publish_generate_covers(episode_id: int, req: CoverGenReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        r = req or CoverGenReq()
        try:
            res = covers.generate_episode_covers(
                conn,
                episode_id,
                mode=r.mode or "local",
                headline=r.headline,
                subtitle=r.subtitle,
                style_hint=r.style_hint,
                frame_ratio=r.frame_ratio,
                cfg=cfg,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (RuntimeError, ai.AIError) as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.patch("/api/publish/{episode_id}/platform-copy")
    def api_publish_platform_copy(episode_id: int, req: PlatformCopyPatchReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = publisher.update_platform_copy(
                conn,
                episode_id,
                req.platform,
                title=req.title,
                description=req.description,
                tags=req.tags,
                save_default_tags=req.save_default_tags,
                cfg=cfg,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/publish/{episode_id}/fill")
    async def api_publish_fill(episode_id: int, req: PublishPlatformReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await publisher.fill_platform(conn, episode_id, req.platform, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            **res,
            "episodes": publisher.list_episodes(conn),
            "chromeStatus": cdp.chrome_status(cfg),
            "daemonLogs": _recent_logs(),
        }

    @app.post("/api/publish/{episode_id}/fill-batch")
    async def api_publish_fill_batch(episode_id: int, req: PublishBatchReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        r = req or PublishBatchReq()
        ps = platforms.get_platform_status_map(conn)
        targets = r.platforms if r.platforms else [p for p in platforms.PLAT_ORDER if not ps.get(p, {}).get("disabled")]
        try:
            res = await publisher.fill_platforms_batch(
                conn,
                episode_id,
                targets,
                cfg=cfg,
                resume=r.resume,
                await_cover=r.await_cover,
                max_concurrent=r.max_concurrent,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            **res,
            "episodes": publisher.list_episodes(conn),
            "chromeStatus": cdp.chrome_status(cfg),
            "daemonLogs": _recent_logs(),
        }

    @app.get("/api/publish/{episode_id}/checkpoints")
    def api_publish_checkpoints(episode_id: int) -> dict[str, Any]:
        ep = publisher.get_episode(conn, episode_id)
        if not ep:
            raise HTTPException(404, "期次不存在")
        return publisher.load_publish_checkpoints(int(ep["episode"]))

    @app.post("/api/publish/{episode_id}/checkpoints/clear")
    def api_publish_checkpoints_clear(episode_id: int, platform: str | None = None) -> dict[str, Any]:
        ep = publisher.get_episode(conn, episode_id)
        if not ep:
            raise HTTPException(404, "期次不存在")
        publisher.clear_publish_checkpoints(int(ep["episode"]), platform)
        return {"ok": True, "checkpoints": publisher.load_publish_checkpoints(int(ep["episode"]))}

    @app.post("/api/publish/{episode_id}/commit-cli")
    def api_publish_commit_cli(episode_id: int, req: CommitCliPublishReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = publisher.commit_cli_publish(
                conn,
                episode_id,
                req.platform,
                confirmed=req.confirmed,
                private_status=req.private_status,
                cfg=cfg,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/publish/{episode_id}/sync")
    async def api_publish_sync(episode_id: int, req: PublishPlatformReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await publisher.sync_platform_link(conn, episode_id, req.platform, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/publish/{episode_id}/mark")
    def api_publish_mark(episode_id: int, req: MarkPublishReq) -> dict[str, Any]:
        try:
            res = publisher.mark_platform(
                conn, episode_id, req.platform, state=req.state, url=req.url, detail=req.detail
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**res, "episodes": publisher.list_episodes(conn), "daemonLogs": _recent_logs()}

    @app.get("/api/publish/{episode_id}/screenshot/{pid}")
    def api_publish_screenshot(episode_id: int, pid: str):
        ep = publisher.get_episode(conn, episode_id)
        if not ep:
            raise HTTPException(404, "期次不存在")
        task = (ep.get("tasks") or {}).get(pid) or {}
        shot = Path(str(task.get("screenshot") or ""))
        if not shot.is_file():
            raise HTTPException(404, "暂无提交前截图")
        return FileResponse(shot, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    queue.handlers.update({
        "autopilot": lambda cid,p:api_autopilot_from_video(AutopilotVideoReq(**p)),
    })
