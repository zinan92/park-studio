"""路由共享上下文。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException

from .. import jobs, studiopos
from ._rows import _row_cut


def build_context(conn: sqlite3.Connection, queue: jobs.Queue, db_file: Path | None = None) -> SimpleNamespace:
    """各路由模块共用的数据库连接、任务队列与小工具函数。"""

    # ---------- 双模式真实本地剪辑引擎（一键粗剪 + 高级动效模式 + 独立剪辑 Agent + 实时任务日志） ----------
    def _load_cut_meta(cut_id: int) -> dict[str, Any]:
        r = conn.execute("SELECT v FROM kv WHERE k=?", (f"cut_meta:{cut_id}",)).fetchone()
        if not r:
            return {"mode": "rough", "dropIdx": [], "pauseS": 0.8, "srtPath": "", "outputPath": "", "publishFolder": "", "videoInfo": None, "hasRealTranscript": False}
        try:
            d = json.loads(r["v"])
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_cut_meta(c: sqlite3.Connection, cut_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        r = c.execute("SELECT v FROM kv WHERE k=?", (f"cut_meta:{cut_id}",)).fetchone()
        cur = json.loads(r["v"]) if r else {}
        merged = {**cur, **patch}
        c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", (f"cut_meta:{cut_id}", json.dumps(merged, ensure_ascii=False)))
        c.commit()
        return merged

    def _load_cut_plan(cut_id: int) -> dict[str, Any] | None:
        r = conn.execute("SELECT v FROM kv WHERE k=?", (f"cut_plan:{cut_id}",)).fetchone()
        if not r:
            return None
        try:
            return json.loads(r["v"])
        except Exception:
            return None

    def _full_cut(cut_id: int) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cut_projects WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "剪辑工程不存在")
        base = _row_cut(row)
        meta = _load_cut_meta(cut_id)
        return {**base, **meta}

    # ---------- 本地 Coding Agent AI 动作（默认 Gemini CLI / Neon） ----------
    def _positioning_text() -> str:
        sp = studiopos.load_studio_positioning(conn)
        if sp and sp.get("positioning"):
            p = sp["positioning"]
            co = p.get("company") or {}
            qs = "；".join(f"{q.get('label', '')}：{q.get('title', '')}" for q in (p.get("questions") or [])[:3])
            diffs = "；".join(d.get("h", "") for d in (p.get("diff") or [])[:3])
            return f"创作者定位：{co.get('name', '')}（{co.get('core_title', '')}，{co.get('core_line', '')}）；{qs}；差异化：{diffs}"
        r = conn.execute("SELECT v FROM kv WHERE k='positioning'").fetchone()
        if not r:
            return ""
        pos = json.loads(r["v"])
        return f"创作者定位：{pos.get('who', '')}；差异化：{pos.get('diff', '')}；原则：{pos.get('rules', '')}"

    def _said_text() -> str:
        rows = conn.execute("SELECT topic, text FROM said WHERE muted=0 ORDER BY id DESC LIMIT 12").fetchall()
        return "\n".join(f"- [{r['topic']}] {r['text']}" for r in rows)

    # ---------- Step 2：统一专用 Chrome CDP + 7 平台真实体检、登录与粉丝采集 ----------
    def _recent_logs() -> list[dict[str, Any]]:
        return [
            {"ts": r["ts"], "ep": r["episode"], "plat": r["platform"], "action": r["action"], "result": r["result"]}
            for r in conn.execute("SELECT * FROM daemon_logs ORDER BY id DESC LIMIT 30").fetchall()
        ]

    return SimpleNamespace(
        conn=conn,
        queue=queue,
        db_file=db_file,
        load_cut_meta=_load_cut_meta,
        save_cut_meta=_save_cut_meta,
        load_cut_plan=_load_cut_plan,
        full_cut=_full_cut,
        positioning_text=_positioning_text,
        said_text=_said_text,
        recent_logs=_recent_logs,
    )
