"""单条内容的全生命周期、流水线与回收站。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import config, db, platforms, publisher, workflow
from ..schemas import (
    LifecycleArchiveReq,
    LifecycleRestoreReq,
    LifecyclePurgeReq,
)
from ._rows import _row_topic


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    _load_cut_meta = ctx.load_cut_meta
    _save_cut_meta = ctx.save_cut_meta

    def _build_lifecycle(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """把每条内容（Item / Product）串成统一的工厂流水线（写稿 → 待开拍 → 剪辑 → 打包 → 发布 → 已发进复盘）。

        归档、创作者确认、平台核实分别展示。仅发布回执可以证明发布；相似标题不影响待办。
        """
        ps = platforms.get_platform_status_map(conn)
        active_plats = [p for p in platforms.PLAT_ORDER if not ps.get(p, {}).get("disabled")]
        items: list[dict[str, Any]] = []
        seen_titles: set[str] = set()

        def _norm(s: str) -> str:
            return " ".join(s.casefold().split())

        # 同名只用于减少本机相邻工位的重复展示，不能把另一篇相似标题的作品认作已发。
        attached_outputs: set[str] = set()
        for ep in publisher.list_episodes(conn)[:12]:
            t = str(ep.get("title") or ep.get("nick") or "").strip()
            if not t:
                continue
            pj = ep.get("publishJson") or {}
            pf = ep.get("preflight") or {}
            is_archived = bool(ep.get("archived") or pj.get("archived"))
            has_video = bool((pf.get("video") or {}).get("exists"))
            has_cover = bool(pf.get("cover_v") or pf.get("cover_h") or pj.get("cover_169_path"))
            has_localized = bool((pj.get("platforms") or {}))
            has_titles = bool(pj.get("title_candidates") or pj.get("picked_title_idx") is not None)
            tasks = ep.get("tasks") or {}
            pub_done = sum(x.get("receiptStatus") in ("confirmed", "verified") for x in tasks.values())
            pub_verified = sum(x.get("receiptStatus") == "verified" for x in tasks.values())
            pub_wait = sum((tasks.get(p) or {}).get("state") == "awaiting_user" for p in active_plats)
            unresolved = sum((tasks.get(p) or {}).get("state") in ("failed", "submitting", "uncertain", "scheduled")
                             for p in active_plats)
            pkg_ready = has_cover and (has_localized or has_titles)
            stage = pj.get("productionState")
            if not is_archived:
                seen_titles.add(_norm(t))
            if ep.get("videoPath"):
                attached_outputs.add(ep["videoPath"])

            if is_archived or (pub_done and not pub_wait and not unresolved):
                cur_stage = "review"
                if pub_done:
                    cur_label = "平台已核实" if pub_done == pub_verified else "已记录发布 · 待核实"
                    next_action = f"已记录 {pub_done} 个平台，已匹配 {pub_verified} 份平台作品回执。"
                else:
                    cur_label = "已归档"
                    next_action = "本期只做了归档，尚无发布回执。"
                next_label, next_hash = "去复盘 ›", "#review"
            elif stage in ("editing", "packaging", "failed"):
                cur_stage = "cut" if stage == "editing" else "package"
                cur_label = {"editing":"待完成剪辑", "packaging":"正在打包", "failed":"制作失败"}[stage]
                next_label, next_hash = ("去剪辑 ›", "#cut") if stage == "editing" else ("检查打包 ›", "#pub-pack")
                next_action = pj.get("productionError") or "请等待成片和发布包校验通过。"
            elif unresolved:
                cur_stage, cur_label = "publish", f"待核对 · {unresolved} 家"
                next_label, next_hash = "检查平台 ›", "#pub-confirm"
                next_action = "请核对失败、定时或提交未决的平台，已确认发布的平台不会重复分发。"
            else:
                if pub_wait > 0 or (has_video and pkg_ready):
                    cur_stage = "publish"
                    cur_label = f"待点发 · {pub_wait} 家" if pub_wait else "待一键填表发布"
                    next_label, next_hash = ("去确认点发 ›" if pub_wait else "去 Chrome 填表 ›"), "#pub-confirm"
                    next_action = f"还有 {pub_wait} 个平台已填好等你点发布；全部发完后点「已发完 · 移入复盘」即可闭环。" if pub_wait else "成片、标题和封面已就绪，去发布页一键启动专用 Chrome 填表即可发出。"
                elif has_video:
                    cur_stage, cur_label, next_label, next_hash = "package", "成片就绪 · 待选标题/封面", "挑标题 & 出封面 ›", "#pub-pack"
                    next_action = "成片已经就绪！先选定 1 个高点击标题、生成 3 比例封面并适配中英文案，就能一键发布。"
                else:
                    cur_stage, cur_label, next_label, next_hash = "cut", "待绑定成片", "去剪辑工作台 ›", "#cut/import"
                    next_action = "导入拍好的口播原片，离线转写删口误并渲染出片，即可自动进入打包发布。"

            items.append({
                "id": f"ep:{ep['id']}",
                "kind": "publish",
                "rawId": ep["id"],
                "episodeId": ep["id"],
                "episode": ep["episode"],
                "title": t,
                "archived": is_archived,
                "stages": {
                    "topic": True,
                    "script": True,
                    "shoot": has_video or pub_done > 0,
                    "cut": has_video or pub_done > 0,
                    "package": (pkg_ready and stage not in ("editing", "packaging", "failed")) or pub_done > 0,
                    "publish": pub_done > 0,
                    "review": pub_verified > 0,
                },
                "currentStage": cur_stage,
                "currentLabel": cur_label,
                "nextAction": next_action,
                "nextLabel": next_label,
                "nextHash": next_hash,
                "meta": f"EP{ep['episode']} · {pub_done} 已记录 · {pub_verified} 已核实",
            })

        # 2. 剪辑/待开拍工程（明确区分「稿已定·待开拍」与「剪辑中」，避免没拍就假装在剪辑）
        for r in conn.execute("SELECT * FROM cut_projects ORDER BY updated_at DESC LIMIT 3").fetchall():
            t = str(r["title"] or "").strip()
            if not t or _norm(t) in seen_titles:
                continue
            meta = _load_cut_meta(r["id"])
            if meta.get("outputPath") in attached_outputs:
                continue
            seen_titles.add(_norm(t))
            has_src = bool(str(r["source_file"] or "").strip())
            has_out = bool(meta.get("outputPath"))
            if has_out:
                cur_stage, cur_label, next_label, next_hash = "package", "成片就绪 · 待打包", "挑标题 & 出封面 ›", "#pub-pack"
                next_action = "剪辑渲染已完成！去选 6 动机标题、出 3 比例封面并适配各平台文案，即可发布。"
            elif has_src:
                cur_stage, cur_label, next_label, next_hash = "cut", "剪辑中", "继续剪辑 ›", "#cut"
                next_action = "原片已导入：完成离线转写 → 删掉口误并标出前置 Hook → 一键渲染出片。"
            else:
                cur_stage, cur_label, next_label, next_hash = "shoot", "稿已定 · 待开拍", "提词开拍 / 导原片 ›", "#cut/import"
                next_action = "口播稿已经定稿！先打开全屏提词器录完口播原片，再导入剪辑台一键粗剪。"
            items.append({
                "id": f"cut:{r['id']}",
                "kind": "cut",
                "rawId": r["id"],
                "cutId": r["id"],
                "title": t,
                "archived": False,
                "stages": {"topic": True, "script": True, "shoot": has_src or has_out, "cut": has_out, "package": False, "publish": False, "review": False},
                "currentStage": cur_stage,
                "currentLabel": cur_label,
                "nextAction": next_action,
                "nextLabel": next_label,
                "nextHash": next_hash,
                "meta": f"EP{r['episode']} · {'有原片' if has_src else '待拍'}",
            })

        # 3. 选题与写稿（跳过已归入复盘的旧题）
        for r in conn.execute("SELECT * FROM topics WHERE trash=0 ORDER BY updated_at DESC LIMIT 12").fetchall():
            t = str(r["title"] or "").strip()
            if not t or _norm(t) in seen_titles:
                continue
            seen_titles.add(_norm(t))
            has_body = len(str(r["body"] or "").strip()) >= 80
            is_final = bool(r["final_at"])
            if is_final:
                cur_stage, cur_label, next_label, next_hash = "shoot", "稿已定 · 待开拍", "提词开拍 / 导原片 ›", "#cut/import"
                next_action = "口播稿已经定稿！打开提词器录好原片，再导入剪辑工作台即可推进到出片。"
            elif has_body:
                cur_stage, cur_label, next_label, next_hash = "script", "草稿中 · 待审稿定稿", "去审稿并定稿 ›", "#audit"
                next_action = "初稿已写好：跑一遍「三路审稿诊断（价值 / 共鸣 / 节奏）」，改顺后点定稿即可开拍。"
            else:
                cur_stage, cur_label, next_label, next_hash = "topic", "选题灵感 · 待写稿", "AI 扩写初稿 ›", f"#write/{r['id']}"
                next_action = "刚立项的选题：点进去挑一个开头钩子，用「AI 一键扩写口播初稿」快速成文。"
            items.append({
                "id": f"topic:{r['id']}",
                "kind": "topic",
                "rawId": r["id"],
                "topicId": r["id"],
                "title": t,
                "archived": False,
                "stages": {"topic": True, "script": is_final, "shoot": False, "cut": False, "package": False, "publish": False, "review": False},
                "currentStage": cur_stage,
                "currentLabel": cur_label,
                "nextAction": next_action,
                "nextLabel": next_label,
                "nextHash": next_hash,
                "meta": r["source_ref"] or "选题池",
            })

        return items[:16]

    def _build_pipeline(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """统一的流水线与回收站视图：active（进行中）+ trash（回收站/已归档测试内容）。"""
        lc = _build_lifecycle(cfg)
        active = [x for x in lc if x.get("currentStage") != "review" and not x.get("archived")]
        trash_items: list[dict[str, Any]] = []
        for r in conn.execute("SELECT id, title, stage, source_ref, final_at, updated_at FROM topics WHERE trash=1 ORDER BY updated_at DESC").fetchall():
            trash_items.append({
                "key": f"topic:{r['id']}",
                "kind": "topic",
                "id": r["id"],
                "title": r["title"],
                "kindLabel": "选题 / 口播稿",
                "reason": "已移入回收站",
                "updatedAt": (r["updated_at"] or "")[:16].replace("T", " "),
            })
        for ep in publisher.list_episodes(conn):
            pj = ep.get("publishJson") or {}
            if ep.get("archived") or pj.get("archived"):
                act = pj.get("archived_action") or ""
                trash_items.append({
                    "key": f"publish:{ep['id']}",
                    "kind": "publish",
                    "id": ep["id"],
                    "episode": ep["episode"],
                    "title": ep.get("title") or ep.get("nick") or f"EP{ep['episode']}",
                    "kindLabel": f"发布单 · EP{ep['episode']}",
                    "reason": "已归档（测试/历史记录）" if act != "done" else "已发归档（真实数据保留在复盘）",
                    "updatedAt": str(pj.get("archived_at") or ep.get("updatedAt") or "")[:16].replace("T", " "),
                })
        return {
            "active": active,
            "trash": trash_items,
            "counts": {"active": len(active), "trash": len(trash_items)},
        }

    ctx.build_lifecycle = _build_lifecycle
    ctx.build_pipeline = _build_pipeline

    @app.get("/api/lifecycle")
    def api_lifecycle() -> dict[str, Any]:
        return {"items": _build_lifecycle(config.load_config())}

    @app.get("/api/pipeline")
    def api_pipeline() -> dict[str, Any]:
        return _build_pipeline(config.load_config())

    @app.post("/api/lifecycle/archive")
    def api_lifecycle_archive(req: LifecycleArchiveReq) -> dict[str, Any]:
        """将一条已发完或不想继续的 Item 归档/移入回收站（不留在 To Do 制造混乱）。"""
        ts = db.now_iso()
        if req.kind == "publish":
            row = conn.execute("SELECT id, title, publish_json FROM publish_episodes WHERE id=?", (req.id,)).fetchone()
            if not row:
                raise HTTPException(404, "发布期次不存在")
            pj = json.loads(row["publish_json"] or "{}")
            pj["archived"] = True
            pj["archived_at"] = ts
            pj["archived_action"] = req.action
            conn.execute("UPDATE publish_episodes SET publish_json=?, updated_at=? WHERE id=?", (json.dumps(pj, ensure_ascii=False), ts, req.id))
            new_state = "skipped"  # Archive never certifies a publication.
            conn.execute(
                "UPDATE publish_tasks SET state=?, updated_at=? WHERE episode_id=? AND state IN ('awaiting_user', 'planned')",
                (new_state, ts, req.id),
            )
            conn.commit()
            db.log_event(conn, f"EP{req.id}", "生命周期", "归档发布期次", f"{row['title'][:24]} → {new_state}")
        elif req.kind == "topic":
            conn.execute("UPDATE topics SET trash=1, updated_at=? WHERE id=?", (ts, req.id))
            conn.commit()
            db.log_event(conn, "选题", "生命周期", "移入回收站", f"topic:{req.id}")
        elif req.kind == "cut":
            crow = conn.execute("SELECT title FROM cut_projects WHERE id=?", (req.id,)).fetchone()
            ctitle = str(crow["title"] or "").strip() if crow else ""
            conn.execute(
                "UPDATE cut_projects SET title='', source_file='', duration='', hook_idx_json='[]', lines_json='[]', shots_json='[]', status='idle', updated_at=? WHERE id=?",
                (ts, req.id),
            )
            if ctitle:
                conn.execute("UPDATE topics SET trash=1, updated_at=? WHERE title=?", (ts, ctitle))
            conn.commit()
            _save_cut_meta(conn, req.id, {"srtPath": "", "videoInfo": None, "dropIdx": [], "hasRealTranscript": False, "outputPath": "", "publishFolder": ""})
            db.log_event(conn, "剪辑", "生命周期", "移入回收站并清空剪辑台", ctitle[:24] or f"cut:{req.id}")
        else:
            raise HTTPException(400, f"不支持的归档类型：{req.kind}")
        # 双向同步：若归档的正是当前 SOP 在制项，一并清空
        wf_cur = workflow.load_active_item(conn)
        if wf_cur and (
            (req.kind == "publish" and wf_cur.get("episodeId") == req.id)
            or (req.kind == "topic" and wf_cur.get("topicId") == req.id)
            or (req.kind == "cut" and wf_cur.get("cutId") == req.id)
        ):
            workflow.clear_active_item(conn)
        cfg = config.load_config()
        return {
            "ok": True,
            "lifecycle": _build_lifecycle(cfg),
            "pipeline": _build_pipeline(cfg),
            "topics": [_row_topic(r) for r in conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall()],
            "publishEpisodes": publisher.list_episodes(conn),
        }

    @app.post("/api/lifecycle/restore")
    def api_lifecycle_restore(req: LifecycleRestoreReq) -> dict[str, Any]:
        """从回收站 / 归档中恢复一条内容回生产流水线。"""
        ts = db.now_iso()
        if req.kind == "topic":
            conn.execute("UPDATE topics SET trash=0, updated_at=? WHERE id=?", (ts, req.id))
            conn.commit()
            db.log_event(conn, "选题", "回收站", "恢复到流水线", f"topic:{req.id}")
        elif req.kind == "publish":
            row = conn.execute("SELECT id, title, publish_json FROM publish_episodes WHERE id=?", (req.id,)).fetchone()
            if not row:
                raise HTTPException(404, "发布期次不存在")
            pj = json.loads(row["publish_json"] or "{}")
            pj["archived"] = False
            pj.pop("archived_at", None)
            pj.pop("archived_action", None)
            conn.execute("UPDATE publish_episodes SET publish_json=?, updated_at=? WHERE id=?", (json.dumps(pj, ensure_ascii=False), ts, req.id))
            conn.commit()
            db.log_event(conn, f"EP{req.id}", "回收站", "恢复发布期次", row["title"][:24])
        else:
            raise HTTPException(400, f"不支持恢复的类型：{req.kind}")
        cfg = config.load_config()
        return {
            "ok": True,
            "lifecycle": _build_lifecycle(cfg),
            "pipeline": _build_pipeline(cfg),
            "topics": [_row_topic(r) for r in conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall()],
            "publishEpisodes": publisher.list_episodes(conn),
        }

    @app.post("/api/lifecycle/purge")
    def api_lifecycle_purge(req: LifecyclePurgeReq) -> dict[str, Any]:
        """彻底永久删除回收站中的单条或全部内容（绝不影响复盘里的真实 platform_works / followers_daily）。"""
        removed = {"topics": 0, "publish": 0}
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('seed_v1_done', '1')")
        if req.all:
            cur_t = conn.execute("DELETE FROM topics WHERE trash=1")
            removed["topics"] = cur_t.rowcount or 0
            for ep in publisher.list_episodes(conn):
                pj = ep.get("publishJson") or {}
                if ep.get("archived") or pj.get("archived"):
                    conn.execute("DELETE FROM publish_tasks WHERE episode_id=?", (ep["id"],))
                    conn.execute("DELETE FROM publish_episodes WHERE id=?", (ep["id"],))
                    removed["publish"] += 1
            conn.commit()
            db.log_event(conn, "系统", "回收站", "清空回收站", f"永久删除 {removed['topics']} 条选题 + {removed['publish']} 条发布单")
        elif req.kind == "topic" and req.id:
            cur_t = conn.execute("DELETE FROM topics WHERE id=? AND trash=1", (req.id,))
            removed["topics"] = cur_t.rowcount or 0
            conn.commit()
            db.log_event(conn, "选题", "回收站", "永久删除", f"topic:{req.id}")
        elif req.kind == "publish" and req.id:
            conn.execute("DELETE FROM publish_tasks WHERE episode_id=?", (req.id,))
            cur_p = conn.execute("DELETE FROM publish_episodes WHERE id=?", (req.id,))
            removed["publish"] = cur_p.rowcount or 0
            conn.commit()
            db.log_event(conn, f"EP{req.id}", "回收站", "永久删除发布单", f"publish:{req.id}")
        else:
            raise HTTPException(400, "请指定 all=true 或具体的 kind 与 id")
        cfg = config.load_config()
        return {
            "ok": True,
            "removed": removed,
            "lifecycle": _build_lifecycle(cfg),
            "pipeline": _build_pipeline(cfg),
            "topics": [_row_topic(r) for r in conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall()],
            "publishEpisodes": publisher.list_episodes(conn),
        }

    ctx.archive_lifecycle = api_lifecycle_archive
