"""本地剪辑与任务。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import ai, config, cutter, db, preferences, projects, publisher, workflow
from ..schemas import (
    CutUpdate,
    CutImportMediaReq,
    CutTranscribeReq,
    CutRenderReq,
    TranslateSrtReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    queue = ctx.queue
    db_file = ctx.db_file
    _load_cut_meta = ctx.load_cut_meta
    _save_cut_meta = ctx.save_cut_meta
    _load_cut_plan = ctx.load_cut_plan
    _full_cut = ctx.full_cut
    _positioning_text = ctx.positioning_text

    @app.get("/api/cut/env")
    def api_cut_env() -> dict[str, Any]:
        return cutter.check_env(config.load_config())

    @app.get("/api/cut/{cut_id}")
    def api_get_cut(cut_id: int) -> dict[str, Any]:
        return _full_cut(cut_id)

    @app.patch("/api/cut/{cut_id}")
    def update_cut(cut_id: int, req: CutUpdate) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        if req.aspect is not None and req.aspect not in preferences.OPTIONS["aspect"]:
            raise HTTPException(400, "无效的画面比例")
        if req.pause_s is not None and not 0 <= req.pause_s <= 5:
            raise HTTPException(400, "停顿需在 0 到 5 秒之间")
        ts = db.now_iso()
        title = req.title if req.title is not None else row["title"]
        density = req.density if req.density is not None else row["density"]
        burn_subs = int(req.burn_subs) if req.burn_subs is not None else row["burn_subs"]
        hook_idx_json = json.dumps(req.hook_idx) if req.hook_idx is not None else row["hook_idx_json"]
        shots_json = json.dumps(req.shots, ensure_ascii=False) if req.shots is not None else row["shots_json"]
        status = req.status if req.status is not None else row["status"]
        if req.reset_media:
            conn.execute(
                """UPDATE cut_projects
                   SET title=?, source_file='', duration='', density=?, burn_subs=?,
                       hook_idx_json='[]', lines_json='[]', shots_json='[]', status='cutting', updated_at=?
                   WHERE id=?""",
                (title, density, burn_subs, ts, cut_id),
            )
            conn.commit()
            _save_cut_meta(conn, cut_id, {
                "srtPath": "",
                "videoInfo": None,
                "dropIdx": [],
                "hasRealTranscript": False,
                "outputPath": "",
                "publishFolder": "",
                **({"mode": req.mode} if req.mode is not None else {}),
            })
            return _full_cut(cut_id)
        conn.execute(
            "UPDATE cut_projects SET title=?, density=?, burn_subs=?, hook_idx_json=?, shots_json=?, status=?, updated_at=? WHERE id=?",
            (title, density, burn_subs, hook_idx_json, shots_json, status, ts, cut_id),
        )
        conn.commit()
        meta_patch: dict[str, Any] = {}
        if req.aspect is not None:
            meta_patch["aspect"]=req.aspect
        preferences.observe(conn,row["source_file"],{"aspect":req.aspect,"pause_s":req.pause_s,"burn_subs":req.burn_subs})
        if req.drop_idx is not None:
            meta_patch["dropIdx"] = req.drop_idx
        if req.pause_s is not None:
            meta_patch["pauseS"] = float(req.pause_s)
        if req.mode is not None:
            meta_patch["mode"] = req.mode
        if meta_patch:
            _save_cut_meta(conn, cut_id, meta_patch)
        return _full_cut(cut_id)

    @app.post("/api/cut/{cut_id}/import-media")
    def api_cut_import_media(cut_id: int, req: CutImportMediaReq) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        vp_str = req.video_path.strip()
        srt_str = req.srt_path.strip()
        if not vp_str and not srt_str:
            raise HTTPException(400, "请填写本地视频路径（.mp4/.mov）或字幕路径（.srt）")

        vinfo = None
        dur_txt = row["duration"]
        title = req.title.strip() or row["title"]
        if vp_str:
            vp = Path(vp_str).expanduser()
            try:
                vinfo = cutter.probe_video(vp)
            except cutter.CutError as exc:
                raise HTTPException(400, str(exc)) from exc
            dur_txt = vinfo["durationText"]
            if not req.title.strip():
                title = vp.stem
            # 若同目录下或 subtitles/ 下自动存在 .srt 且用户未指定，自动顺带载入
            if not srt_str:
                for cand in (vp.with_suffix(".srt"), vp.parent / "subtitles" / "source.srt"):
                    if cand.is_file():
                        srt_str = str(cand)
                        break

        prev_src = str(row["source_file"] or "")
        src_changed = bool(vp_str and vp_str != prev_src)
        meta_patch: dict[str, Any] = {
            "mode": req.mode or ("motion" if srt_str else "rough"),
            "srtPath": srt_str,
            "videoInfo": vinfo,
        }
        lines_json = "[]" if (src_changed and not srt_str) else row["lines_json"]
        if src_changed:
            pref=preferences.effective(conn)
            meta_patch.update(pauseS=pref.get("pause_s",0.8),aspect=pref.get("aspect","keep"))
            conn.execute("UPDATE cut_projects SET burn_subs=? WHERE id=?",(int(pref.get('burn_subs',True)),cut_id))
            meta_patch["dropIdx"] = []
            meta_patch["outputPath"] = ""
            meta_patch["publishFolder"] = ""
            meta_patch["hasRealTranscript"] = bool(srt_str)
            if not srt_str:
                conn.execute("DELETE FROM kv WHERE k=?", (f"cut_plan:{cut_id}",))

        if srt_str:
            try:
                plan_data = cutter.parse_srt(Path(srt_str).expanduser())
            except cutter.CutError as exc:
                raise HTTPException(400, str(exc)) from exc
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", (f"cut_plan:{cut_id}", json.dumps(plan_data, ensure_ascii=False)))
            lines_json = json.dumps(plan_data["lines"], ensure_ascii=False)
            meta_patch["dropIdx"] = plan_data["drop"]
            meta_patch["hasRealTranscript"] = True

        if src_changed or srt_str:
            conn.execute(
                "UPDATE cut_projects SET title=?, source_file=?, duration=?, lines_json=?, hook_idx_json='[]', shots_json='[]', worktable_path='', status='editing', updated_at=? WHERE id=?",
                (title, vp_str or row["source_file"], dur_txt, lines_json, db.now_iso(), cut_id),
            )
        else:
            conn.execute(
                "UPDATE cut_projects SET title=?, source_file=?, duration=?, lines_json=?, updated_at=? WHERE id=?",
                (title, vp_str or row["source_file"], dur_txt, lines_json, db.now_iso(), cut_id),
            )
        conn.commit()
        _save_cut_meta(conn, cut_id, meta_patch)
        db.log_event(conn, f"EP{row['episode']}", "剪辑台", "导入原片/SRT", Path(vp_str or srt_str).name[:44])
        return {"ok": True, "cutProject": _full_cut(cut_id)}

    @app.post("/api/cut/{cut_id}/transcribe")
    def api_cut_transcribe(cut_id: int, req: CutTranscribeReq | None = None) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        vp_str = (req.video_path.strip() if req and req.video_path else "") or str(row["source_file"] or "")
        vp = Path(vp_str).expanduser()
        if not vp_str or not vp.is_file():
            raise HTTPException(400, f"找不到本地原片文件：{vp_str or '请先导入原片路径'}")
        cfg = config.load_config()
        lang = req.lang if req else "zh"
        model = req.model if req else ""

        def run_job(log_fn) -> dict[str, Any]:
            vinfo = cutter.probe_video(vp)
            tr = cutter.transcribe_video(vp, cfg=cfg, lang=lang, model=model, log=log_fn)
            plan_data = cutter.build_plan_from_transcript(tr)
            # 保存 transcript.json & plan.json 到 ~/.park-studio/projects/EPxx/
            ep_dir = config.projects_dir() / f"EP{row['episode']}"
            ep_dir.mkdir(parents=True, exist_ok=True)
            (ep_dir / "transcript.json").write_text(json.dumps(tr, ensure_ascii=False), encoding="utf-8")
            (ep_dir / "plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")

            c2 = db.connect(db_file)
            try:
                c2.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", (f"cut_plan:{cut_id}", json.dumps(plan_data, ensure_ascii=False)))
                c2.execute(
                    "UPDATE cut_projects SET source_file=?, duration=?, lines_json=?, hook_idx_json='[]', shots_json='[]', worktable_path='', status='editing', updated_at=? WHERE id=?",
                    (str(vp), vinfo["durationText"], json.dumps(plan_data["lines"], ensure_ascii=False), db.now_iso(), cut_id),
                )
                c2.commit()
                _save_cut_meta(c2, cut_id, {
                    "dropIdx": plan_data["drop"],
                    "videoInfo": vinfo,
                    "hasRealTranscript": True,
                    "outputPath": "",
                    "publishFolder": "",
                })
                db.log_event(c2, f"EP{row['episode']}", tr.get("engine", "whisper"), "本地转写与口误分析", f"{len(plan_data['lines'])} 句 · 标出 {len(plan_data['drop'])} 处可剪")
            finally:
                c2.close()
            log_fn(f"分析完成：共 {len(plan_data['lines'])} 句，自动标出 {len(plan_data['drop'])} 处重来/语气词可剪")
            return {"linesCount": len(plan_data["lines"]), "dropCount": len(plan_data["drop"]), "engine": tr.get("engine")}

        job = queue.start("transcribe", f"本地转写 {vp.name}", run_job, cut_id=cut_id, source=row["source_file"], request=req)
        return {"ok": True, "job": job}

    @app.post("/api/cut/{cut_id}/ai-plan")
    def api_cut_ai_plan(cut_id: int) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        plan_data = _load_cut_plan(cut_id)
        if not plan_data:
            # 若还没有转写，尝试直接用当前 lines
            lines = json.loads(row["lines_json"] or "[]")
            if not lines:
                raise HTTPException(400, "请先导入原片并转写（或导入 .srt），再让剪辑 Agent 排镜头表")
            plan_data = {"lines": lines, "drop": _load_cut_meta(cut_id).get("dropIdx") or []}
        cfg = config.load_config()
        pos_txt = _positioning_text()

        def run_job(log_fn) -> dict[str, Any]:
            eff = cfg.get("cutAgentBackend") or "inherit"
            log_fn(f"正在调用独立剪辑 Agent（{eff}）分析逐字稿、挑 Hook 并排动效镜头表…")
            res = cutter.ai_plan_shots(plan_data, title=row["title"], density=row["density"], cfg=cfg, positioning_text=pos_txt)
            # 将镜头编号反写回对应逐字稿行
            lines = list(plan_data.get("lines") or [])
            for ln in lines:
                ln["shot"] = 0
            for sh in res["shots"]:
                for ln in lines:
                    if ln["i"] == sh.get("line_idx"):
                        ln["shot"] = sh["id"]
                        break
            c2 = db.connect(db_file)
            try:
                c2.execute(
                    "UPDATE cut_projects SET hook_idx_json=?, shots_json=?, lines_json=?, updated_at=? WHERE id=?",
                    (json.dumps(res["hooks"]), json.dumps(res["shots"], ensure_ascii=False), json.dumps(lines, ensure_ascii=False), db.now_iso(), cut_id),
                )
                c2.commit()
                db.log_event(c2, f"EP{row['episode']}", f"{res['backend']}/{res['model']}", "独立剪辑 Agent 排镜头", f"Hook {len(res['hooks'])} 句 · {len(res['shots'])} 镜")
            finally:
                c2.close()
            log_fn(f"规划完成 ✓ 挑出 {len(res['hooks'])} 句原话 Hook + {len(res['shots'])} 个动效镜头（{res['backend']}/{res['model']}）")
            return res

        job = queue.start("ai_plan", "独立剪辑 Agent 排镜头表", run_job, cut_id=cut_id, source=row["source_file"])
        return {"ok": True, "job": job}

    @app.post("/api/cut/{cut_id}/proofread")
    def api_cut_proofread(cut_id: int) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        plan_data = _load_cut_plan(cut_id)
        if not plan_data or not plan_data.get("lines"):
            raise HTTPException(400, "请先完成本机语音转写，再执行 AI 字幕错别字校对")
        cfg = config.load_config()

        def run_job(log_fn) -> dict[str, Any]:
            log_fn("正在调用 AI 扫描逐字稿同音错别字与专有名词（只改错字，绝不改写原话）…")
            res = cutter.proofread_transcript_typos(plan_data, title=row["title"], cfg=cfg)
            plan_data["lines"] = res["lines"]
            plan_data["sentences"] = res["sentences"]
            ep_dir = config.projects_dir() / f"EP{row['episode']}"
            ep_dir.mkdir(parents=True, exist_ok=True)
            (ep_dir / "plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
            c2 = db.connect(db_file)
            try:
                c2.execute(
                    "UPDATE cut_projects SET lines_json=?, updated_at=? WHERE id=?",
                    (json.dumps(res["lines"], ensure_ascii=False), db.now_iso(), cut_id),
                )
                c2.commit()
                db.log_event(c2, f"EP{row['episode']}", f"{res['backend']}/{res['model']}", "AI 字幕错别字校对", f"修正 {res['fixedCount']} 处错字")
            finally:
                c2.close()
            log_fn(f"字幕校对完成 ✓ 共修正 {res['fixedCount']} 处同音错字/专有名词（{res['backend']}/{res['model']}）")
            return {"fixedCount": res["fixedCount"], "backend": res["backend"], "model": res["model"]}

        job = queue.start("proofread", "AI 字幕错别字校对", run_job, cut_id=cut_id, source=row["source_file"])
        return {"ok": True, "job": job}

    @app.post("/api/cut/{cut_id}/render")
    def api_cut_render(cut_id: int, req: CutRenderReq | None = None) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        meta = _load_cut_meta(cut_id)
        mode = (req.mode if req and req.mode else None) or meta.get("mode") or "rough"
        vp = Path(str(row["source_file"] or "")).expanduser()
        if not str(row["source_file"] or "").strip() or not vp.is_file():
            raise HTTPException(400, f"找不到本地原片文件：{row['source_file'] or '请先导入原片'}")
        cfg = config.load_config()
        drop = req.drop_idx if (req and req.drop_idx is not None) else (meta.get("dropIdx") or [])
        hooks = req.hook_idx if (req and req.hook_idx is not None) else json.loads(row["hook_idx_json"] or "[]")
        from .. import production
        pause_s = float(req.pause_s if (req and req.pause_s is not None) else meta.get("pauseS", 0.8))
        burn_subs = bool(req.burn_subs if (req and req.burn_subs is not None) else row["burn_subs"])
        explicit = req.model_dump(exclude_unset=True) if req else {}
        aspect = explicit.get("aspect") or meta.get("aspect") or "keep"
        if aspect == "16:9":
            aspect = "16x9"

        if mode == "rough":
            plan_data = _load_cut_plan(cut_id)
            if not plan_data or not plan_data.get("sentences"):
                raise HTTPException(400, "尚未完成本机语音转写（请先点「1. 本地转写与口误分析」）")
            active = workflow.load_active_item(conn) or {}
            linked = active.get("cutId") == cut_id and active.get("videoPath") == str(vp)
            active_id = active.get("episodeId") if linked else None

            def run_rough(log_fn) -> dict[str, Any]:
                c2 = db.connect(db_file)
                try:
                    landed = production.render(
                        c2, source=vp, plan=plan_data, title=row["title"], drop=drop, hooks=hooks,
                        pause_s=pause_s, burn_subs=burn_subs, aspect=aspect, cfg=cfg, episode_id=active_id,
                        package_next=bool(active_id), log=log_fn,
                    )
                    cur = c2.execute(
                        "UPDATE cut_projects SET status='done', hook_idx_json=?, burn_subs=?, updated_at=? "
                        "WHERE id=? AND source_file=?",
                        (json.dumps(hooks), int(burn_subs), db.now_iso(), cut_id, row["source_file"]),
                    )
                    c2.commit()
                    if not cur.rowcount:
                        raise ValueError("渲染期间已切换原片。成片已保留，未覆盖新工程。")
                    _save_cut_meta(c2, cut_id, {
                        "outputPath": landed["videoPath"],
                        "publishFolder": landed["folder"],
                        "dropIdx": drop, "pauseS": pause_s, "aspect": aspect,
                    })
                    if active_id:
                        latest = workflow.load_active_item(c2) or {}
                        if latest.get("episodeId") == active_id:
                            latest.update({"outputPath": landed["videoPath"], "hookApproved": "",
                                           "step": "decide" if latest.get("step") == "decide" else "produce"})
                            workflow.save_active_item(c2, latest)
                    db.log_event(c2, f"EP{landed['publishEpisode']['episode']}", "一键粗剪", "渲染成片并落盘",
                                 f"{landed['durationText']} · {landed['sizeMb']}MB")
                    return landed
                finally:
                    c2.close()

            job = queue.start("render_rough", f"一键粗剪渲染 · {row['title'][:20]}", run_rough, cut_id=cut_id, source=row["source_file"], request=req)
            return {"ok": True, "job": job}

        # 高级动效模式：导出 worktable.json 到标准工程目录，若已授权则真执行剪辑 Agent 产出 MP4 + 自动落盘
        wt = export_worktable(cut_id)
        allow_exec = bool(cfg.get("cutAgentAllowExec"))

        def run_motion_agent(log_fn) -> dict[str, Any]:
            wt_path = wt["path"]
            ep_dir = projects.scaffold_episode_dir(row["title"] or f"EP{row['episode']}", cfg=cfg)
            upload_dir = ep_dir / "final" / "上传"
            upload_dir.mkdir(parents=True, exist_ok=True)
            analysis_wt = ep_dir / "analysis" / "worktable.json"
            analysis_wt.parent.mkdir(parents=True, exist_ok=True)
            analysis_wt.write_text(json.dumps(wt["payload"], ensure_ascii=False, indent=2), encoding="utf-8")

            log_fn(f"已导出标准镜头表：{analysis_wt}")
            cut_backend = str(cfg.get("cutAgentBackend") or "inherit")

            if allow_exec:
                log_fn(f"已获得本地执行授权，正在拉起剪辑 Agent（{cut_backend}）在工程目录中真正执行剪辑与动效渲染…")
                target_mp4 = upload_dir / "视频（全平台）.mp4"
                before = target_mp4.stat().st_mtime_ns if target_mp4.exists() else None
                if target_mp4.exists() and target_mp4.samefile(vp):
                    raise ValueError("动效输出会覆盖原片，请更换工程目录。")
                prompt = (
                    f"你是全能视频剪辑与动效 Agent。请直接在当前工作目录（{ep_dir}）中完成这期视频的实际剪辑与渲染：\n"
                    f"1. 原片路径：{vp}\n"
                    f"2. 标准镜头表与 Hook 方案：{analysis_wt}（请先读取该 JSON）\n"
                    f"3. 是否烧录字幕：{burn_subs}\n"
                    f"4. 请使用本机 ffmpeg / Python / Remotion 等工具真正执行剪辑、去停顿、按镜头表叠加大字动效/数据卡/转场、统一响度 -16 LUFS 并加上 -movflags +faststart；\n"
                    f"5. 最终成片必须直接输出为：{target_mp4}\n"
                    f"6. 顺手从成片中生成 3 张高转化封面 PNG 放到 `final/上传/`（竖封面/横封面/16比9封面，若时间紧可先保证成片落盘）。\n"
                    "完成后汇报输出文件路径、时长与执行摘要。"
                )
                res = ai.run_agent_execute(prompt, cwd=ep_dir, cfg=cfg, timeout=360)
                log_fn(f"剪辑 Agent 执行完毕（{res['backend']}/{res['model']}），正在扫描 final/上传/ 成片…")
                if not target_mp4.is_file() or target_mp4.stat().st_mtime_ns == before:
                    raise ValueError("剪辑 Agent 没有产出新视频，旧文件不会作为成片。")
                production.check_output(target_mp4, vp)
                out_payload: dict[str, Any] = {
                    "worktablePath": str(analysis_wt),
                    "agentReply": res["text"],
                    "backend": res["backend"],
                    "model": res["model"],
                    "executed": True,
                    "folder": str(ep_dir),
                }
                c2 = db.connect(db_file)
                try:
                    ep = publisher.import_from_project_dir(c2, str(ep_dir), cfg=cfg)["episode"]
                    saved = publisher.pack_episode(c2, ep["id"], video_path=str(target_mp4))
                    c2.execute("UPDATE cut_projects SET status='done', updated_at=? WHERE id=?", (db.now_iso(), cut_id))
                    c2.commit()
                    _save_cut_meta(c2, cut_id, {"outputPath": str(target_mp4), "publishFolder": str(ep_dir)})
                    out_payload["videoPath"] = str(target_mp4)
                    out_payload["publishEpisode"] = saved["episode"]
                    log_fn(f"已验证并导入成片：{target_mp4.name}")
                finally:
                    c2.close()
                return out_payload

            log_fn(f"未开启本地执行授权，正在以只读规划模式调用剪辑 Agent（{cut_backend}）…")
            prompt = (
                f"请读取 {wt_path} 中的 Hook 与镜头表（Spec Table），原片路径为 {vp}，"
                f"字幕烧录={burn_subs}。请输出剪辑执行计划与下一步命令（成片请输出到统一工程目录 final/上传/）。"
            )
            res = ai.run_cut_prompt(prompt, cfg=cfg, timeout=180)
            log_fn(f"剪辑规划完成（{res['backend']}/{res['model']}）。如需让 Agent 直接动手剪出成片，请在「系统 → 独立剪辑 Agent」开启本地执行授权。")
            return {"worktablePath": wt_path, "agentReply": res["text"], "backend": res["backend"], "model": res["model"], "executed": False}

        job = queue.start("render_motion", f"高级动效 Agent · {row['title'][:20]}", run_motion_agent, cut_id=cut_id, source=row["source_file"], request=req)
        return {"ok": True, "job": job}

    @app.get("/api/cut/jobs/{job_id}")
    def api_cut_job(job_id: str) -> dict[str, Any]:
        job = queue.get(job_id)
        if not job:
            raise HTTPException(404, "找不到该剪辑任务")
        return job

    @app.post("/api/cut/{cut_id}/export-worktable")
    def export_worktable(cut_id: int) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        cut = _full_cut(cut_id)
        ep_dir = config.projects_dir() / f"EP{cut['episode']}"
        ep_dir.mkdir(parents=True, exist_ok=True)
        out_path = ep_dir / "worktable.json"
        payload = {
            "schema": "park-studio/worktable/v1",
            "episode": cut["episode"],
            "title": cut["title"],
            "mode": cut.get("mode", "rough"),
            "source_file": cut["sourceFile"],
            "srt_path": cut.get("srtPath", ""),
            "burn_subtitles": cut["burnSubs"],
            "pause_s": cut.get("pauseS", 0.8),
            "density": cut["density"],
            "drop_idx": cut.get("dropIdx", []),
            "hook_lines": [l for l in cut["lines"] if l["i"] in cut["hookIdx"]],
            "shots": cut["shots"],
            "exported_at": db.now_iso(),
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        conn.execute("UPDATE cut_projects SET worktable_path=?, updated_at=? WHERE id=?", (str(out_path), db.now_iso(), cut_id))
        db.log_event(conn, f"EP{cut['episode']}", "剪辑台", "导出 worktable.json", str(out_path))
        return {"ok": True, "path": str(out_path), "payload": payload}

    @app.post("/api/cut/{cut_id}/translate-srt")
    def api_cut_translate_srt(cut_id: int, req: TranslateSrtReq | None = None) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        cfg = config.load_config()
        cut = _full_cut(cut_id)
        target_lang = (req.target_lang if req else "en") or "en"
        bilingual = bool(req.bilingual) if req else False
        ep_dir = config.projects_dir() / f"EP{cut['episode']}" / "subtitles"
        fname = f"{target_lang}{'_bilingual' if bilingual else ''}.srt"
        try:
            res = cutter.translate_srt(
                cut.get("lines") or [],
                ep_dir / fname,
                target_lang=target_lang,
                bilingual=bilingual,
                cfg=cfg,
            )
        except (cutter.CutError, ai.AIError) as exc:
            raise HTTPException(502, str(exc)) from exc
        _save_cut_meta(conn, cut_id, {"enSrtPath": res["path"]})
        db.log_event(conn, f"EP{cut['episode']}", f"{res['backend']}/{res['model']}", "生成英文/双语字幕", res["path"])
        return {**res, "cutProject": _full_cut(cut_id)}

    queue.handlers.update({
        "transcribe": lambda cid,p:api_cut_transcribe(cid,CutTranscribeReq(**p)),
        "ai_plan": lambda cid,p:api_cut_ai_plan(cid),
        "proofread": lambda cid,p:api_cut_proofread(cid),
        "render_rough": lambda cid,p:api_cut_render(cid,CutRenderReq(**p)),
        "render_motion": lambda cid,p:api_cut_render(cid,CutRenderReq(**p)),
    })
