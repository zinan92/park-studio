"""复盘与周报。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import ai, db, metrics
from ..schemas import (
    EpisodeMergeReq,
    EpisodeSplitReq,
    ReviewNextTopicsReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    _positioning_text = ctx.positioning_text
    _recent_logs = ctx.recent_logs

    @app.post("/api/review/next-topics")
    def api_review_next_topics(req: ReviewNextTopicsReq) -> dict[str, Any]:
        if not req.title.strip():
            raise HTTPException(400, "作品标题不能为空")
        prompt = (
            f"{_positioning_text()}\n\n"
            f"这条已发作品跑出了好成绩：\n"
            f"- 标题：{req.title}\n- 平台：{req.platform}\n- 实测播放：{req.views}\n- 平时倍数：{req.multiple}×\n\n"
            "请复盘它为什么打中观众，并立刻反推出 3 个最值得连拍的下一期续集/衍生选题（换角度深挖或打反面痛点，绝不重复旧内容）。\n"
            '严格只返回一个 JSON 数组（3 项），每项格式：{"title":"吸引点击的短视频标题","angle":"切入角度与为什么接得住上期流量(<=50字)","hook":"前5秒可直接开口念的开头句(<=80字)"}'
        )
        try:
            res = ai.run_prompt(prompt)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        parsed = ai.extract_json_block(res["text"])
        items: list[dict[str, str]] = []
        if isinstance(parsed, list):
            for x in parsed[:3]:
                if isinstance(x, dict) and str(x.get("title") or "").strip():
                    items.append({
                        "title": str(x.get("title") or "").strip(),
                        "angle": str(x.get("angle") or "").strip(),
                        "hook": str(x.get("hook") or "").strip(),
                    })
        if not items:
            raise HTTPException(502, "AI 未能返回结构化续集选题，请重试")
        db.log_event(conn, "复盘", f"{res['backend']}/{res['model']}", "爆款反推续集选题", f"产出 {len(items)} 个")
        return {"ok": True, "topics": items, "backend": res["backend"], "model": res["model"]}

    @app.post("/api/review/weekly-ai")
    def api_review_weekly_ai() -> dict[str, Any]:
        an = metrics.build_analytics(conn)
        wb = an.get("weeklyBrief") or {}
        dy = an.get("douyin") or {}
        if not an.get("hasLiveWorks"):
            raise HTTPException(400, "尚未采集真实作品数据，请先点击「立即采流量」后再做 AI 周报解读")
        snapshot = {
            "headline": wb.get("headline", ""),
            "kpis": wb.get("kpis", []),
            "douyin_retention": {
                "median2sStayPct": dy.get("median2sStayPct"),
                "median2sBouncePct": dy.get("median2sBouncePct"),
                "median5sPct": dy.get("median5sPct"),
                "medianCompletionPct": dy.get("medianCompletionPct"),
                "medianAvgViewS": dy.get("medianAvgViewS"),
                "medianCoverCtrPct": dy.get("medianCoverCtrPct"),
                "totalFansGained": dy.get("totalFansGained"),
            },
            "platformHealth": (wb.get("platformHealth") or [])[:6],
            "winners": wb.get("winners") or [],
            "watchouts": wb.get("watchouts") or [],
        }
        prompt = (
            f"{_positioning_text()}\n\n"
            f"下面是创作者当前全平台真实采集到的运营复盘数据（JSON）：\n{json.dumps(snapshot, ensure_ascii=False)}\n\n"
            "请以「资深内容增长操盘手」的口吻，给出直击要害的周度经营诊断（绝不空话套话，必须引用具体数字与作品名）：\n"
            '严格只返回一个 JSON 对象：{"summary":"2句话总评发生了什么(<=110字)","working":"什么打法正在奏效(<=100字)","leak":"当前最大的流量/留存漏水点在哪(<=100字)","nextMoves":["下周最该执行的第1件事","第2件事","第3件事"]}'
        )
        try:
            res = ai.run_prompt(prompt)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        parsed = ai.extract_json_block(res["text"])
        if not isinstance(parsed, dict) or not parsed.get("summary"):
            parsed = {
                "summary": str(res["text"]).strip()[:300],
                "working": "",
                "leak": "",
                "nextMoves": [],
            }
        memo = {
            "generatedAt": metrics.datetime.now(metrics.CN).strftime("%Y-%m-%d %H:%M"),
            "backend": res["backend"],
            "model": res["model"],
            "summary": str(parsed.get("summary") or "").strip(),
            "working": str(parsed.get("working") or "").strip(),
            "leak": str(parsed.get("leak") or "").strip(),
            "nextMoves": [str(x).strip() for x in (parsed.get("nextMoves") or []) if str(x).strip()][:4],
        }
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('weekly_ai_memo', ?)", (json.dumps(memo, ensure_ascii=False),))
        conn.commit()
        db.log_event(conn, "复盘", f"{res['backend']}/{res['model']}", "AI 深度周报解读", memo["summary"][:40])
        return {"ok": True, "memo": memo}

    @app.post("/api/review/episodes/merge")
    def api_review_episodes_merge(req: EpisodeMergeReq) -> dict[str, Any]:
        try:
            res = metrics.merge_episode_works(conn, req.work_keys)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**res, "analytics": metrics.build_analytics(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/review/episodes/split")
    def api_review_episodes_split(req: EpisodeSplitReq) -> dict[str, Any]:
        try:
            res = metrics.split_episode_work(conn, req.work_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**res, "analytics": metrics.build_analytics(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/review/episodes/reset-overrides")
    def api_review_episodes_reset() -> dict[str, Any]:
        res = metrics.reset_episode_merges(conn)
        return {**res, "analytics": metrics.build_analytics(conn), "daemonLogs": _recent_logs()}
