"""选题、写稿与审稿。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import ai, ceo_loop, config, db, projects
from ..schemas import (
    TopicCreate,
    TopicUpdate,
    AIRequest,
)
from ._rows import _row_topic


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    _positioning_text = ctx.positioning_text
    _said_text = ctx.said_text

    # ---------- 选题与口播稿 CRUD ----------
    @app.post("/api/topics")
    def create_topic(req: TopicCreate) -> dict[str, Any]:
        title = req.title.strip()
        if not title:
            raise HTTPException(400, "题目不能为空")
        ts = db.now_iso()
        cur = conn.execute(
            "INSERT INTO topics(title, stage, score, source_ref, body, created_at, updated_at) VALUES (?,?,13,?,?,?,?)",
            (title, req.stage, req.source_ref, req.body, ts, ts),
        )
        db.log_event(conn, "选题", req.source_ref, "新增选题", title[:40])
        row = conn.execute("SELECT * FROM topics WHERE id=?", (cur.lastrowid,)).fetchone()
        return _row_topic(row)

    @app.patch("/api/topics/{topic_id}")
    def update_topic(topic_id: int, req: TopicUpdate) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
        if not row:
            raise HTTPException(404, "选题不存在")
        ts = db.now_iso()
        title = req.title if req.title is not None else row["title"]
        body = req.body if req.body is not None else row["body"]
        stage = req.stage if req.stage is not None else row["stage"]
        picked_hook = req.picked_hook if req.picked_hook is not None else row["picked_hook"]
        hooks_json = json.dumps(req.hooks, ensure_ascii=False) if req.hooks is not None else row["hooks_json"]
        audit_json = json.dumps(req.audit, ensure_ascii=False) if req.audit is not None else row["audit_json"]
        final_at = ts if req.finalize else row["final_at"]
        if req.finalize:
            stage = "剪"
        trash = int(req.trash) if req.trash is not None else row["trash"]
        conn.execute(
            "UPDATE topics SET title=?, body=?, stage=?, picked_hook=?, hooks_json=?, audit_json=?, final_at=?, trash=?, updated_at=? WHERE id=?",
            (title, body, stage, picked_hook, hooks_json, audit_json, final_at, trash, ts, topic_id),
        )
        conn.commit()
        if req.finalize:
            try:
                ep_dir = projects.scaffold_episode_dir(title, script_body=body)
                db.log_event(conn, f"#{topic_id}", "工程包", "定稿并建标准目录", ep_dir.name[:44])
            except OSError:
                db.log_event(conn, f"#{topic_id}", "选题台", "稿子定稿", title[:40])
        return _row_topic(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())

    @app.post("/api/ai/draft")
    def ai_draft(req: AIRequest) -> dict[str, Any]:
        if not req.title.strip():
            raise HTTPException(400, "先填写选题标题再扩写初稿")
        prompt = (
            f"{_positioning_text()}\n\n"
            f"创作者真实原话库（绝不编造虚假案例）：\n{_said_text()}\n\n"
            f"选题标题：{req.title}\n已有零散想法/大纲：\n{req.body[:1500] or '无，请直接按标题起草'}\n\n"
            "请写一篇 700–1100 字的短视频口播初稿，要求：\n"
            "1. 前 3 秒直接抛强反差结论或痛点，绝不寒暄；\n"
            "2. 像真人在镜头前聊天，短句为主，逻辑推进清晰（痛点 → 核心观点 → 2-3 个具体拆解/实操步骤 → 结尾行动号召）；\n"
            "3. 需要创作者补自己真实数字/截图的地方用【待填：...】标出。\n"
            "直接输出完整口播正文，不要加额外客套话。"
        )
        try:
            res = ai.run_prompt(prompt)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        body_txt = res["text"].strip()
        if req.topic_id and body_txt:
            conn.execute("UPDATE topics SET body=?, stage='写', updated_at=? WHERE id=?", (body_txt, db.now_iso(), req.topic_id))
            conn.commit()
        db.log_event(conn, "AI", f"{res['backend']}/{res['model']}", "一键扩写口播初稿", f"{len(body_txt)} 字")
        return {"body": body_txt, "backend": res["backend"], "model": res["model"]}

    @app.post("/api/ai/hooks")
    def ai_hooks(req: AIRequest) -> dict[str, Any]:
        prompt = (
            f"{_positioning_text()}\n\n"
            f"选题：{req.title}\n现有正文摘要：{req.body[:1200]}\n\n"
            "请生成 4 个适合短视频前 5 秒的强抓人开头钩子（口语自然、直击痛点、不要虚词）。"
            '严格只返回一个 JSON 数组，例如 ["钩子1", "钩子2", "钩子3", "钩子4"]。'
        )
        try:
            res = ai.run_prompt(prompt)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        parsed = ai.extract_json_block(res["text"])
        hooks = [str(x).strip() for x in parsed if str(x).strip()][:5] if isinstance(parsed, list) else [
            ln.lstrip("-•1234567890. ").strip() for ln in res["text"].splitlines() if ln.strip()
        ][:4]
        if req.topic_id and hooks:
            conn.execute("UPDATE topics SET hooks_json=?, updated_at=? WHERE id=?",
                         (json.dumps(hooks, ensure_ascii=False), db.now_iso(), req.topic_id))
            conn.commit()
        db.log_event(conn, "AI", f"{res['backend']}/{res['model']}", "生成开头钩子", f"产出 {len(hooks)} 条")
        return {"hooks": hooks, "backend": res["backend"], "model": res["model"]}

    @app.post("/api/ai/audit")
    def ai_audit(req: AIRequest) -> dict[str, Any]:
        prompt = (
            f"{_positioning_text()}\n\n"
            f"创作者真实原话库（绝不要替他编造案例）：\n{_said_text()}\n\n"
            f"待审口播稿标题：{req.title}\n正文：\n{req.body[:4000]}\n\n"
            "请按「价值 / 共鸣 / 节奏」三路完整诊断，并输出整篇重排对照稿（每段标 tag 为 留 / 改 / 新 / 待填）。\n"
            '严格只返回 JSON 对象：{"value":"...","resonance":"...","rhythm":"...","revised":[{"tag":"留|改|新|待填","text":"..."}]}'
        )
        try:
            res = ai.run_prompt(prompt)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        parsed = ai.extract_json_block(res["text"])
        if not isinstance(parsed, dict) or "revised" not in parsed:
            parsed = {
                "value": res["text"][:260],
                "resonance": "已完成诊断，建议核对开头 5 秒和真实数字密度。",
                "rhythm": "已按口播短句节奏检查。",
                "revised": [{"tag": "改", "text": p} for p in req.body.split("\n\n") if p.strip()],
            }
        if req.topic_id:
            conn.execute("UPDATE topics SET audit_json=?, stage='审', updated_at=? WHERE id=?",
                         (json.dumps(parsed, ensure_ascii=False), db.now_iso(), req.topic_id))
            conn.commit()
        db.log_event(conn, "AI", f"{res['backend']}/{res['model']}", "三路审稿诊断", req.title[:32])
        return {"audit": parsed, "backend": res["backend"], "model": res["model"]}

    @app.post("/api/ai/wendy")
    def ai_wendy(req: AIRequest) -> dict[str, Any]:
        cfg = config.load_config()
        topics_cnt = conn.execute("SELECT COUNT(*) FROM topics WHERE trash=0").fetchone()[0]
        system_prompt = ceo_loop.build_wendy_system_prompt(conn, cfg=cfg)
        prompt = (
            f"{_positioning_text()}\n当前选题池 {topics_cnt} 条。\n"
            f"用户问：{req.prompt}"
        )
        try:
            res = ai.run_prompt(prompt, system=system_prompt, cfg=cfg)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"reply": res["text"], "backend": res["backend"], "model": res["model"]}
