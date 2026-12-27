"""客户与说过的话。"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import business, db
from ..schemas import (
    SaidCreate,
    ClientCreate,
    ClientUpdate,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn

    # ---------- 资产 CRUD & 系统配置 ----------
    @app.post("/api/said")
    def add_said(req: SaidCreate) -> dict[str, Any]:
        ts = db.now_iso()
        cur = conn.execute("INSERT INTO said(topic, text, source, muted, created_at) VALUES (?,?,?,0,?)",
                           (req.topic.strip() or "实战记录", req.text.strip(), req.source, ts))
        conn.commit()
        return {"id": cur.lastrowid, "topic": req.topic, "text": req.text.strip(), "from": req.source, "muted": False}

    @app.post("/api/said/{said_id}/toggle")
    def toggle_said(said_id: int) -> dict[str, Any]:
        r = conn.execute("SELECT muted FROM said WHERE id=?", (said_id,)).fetchone()
        if not r:
            raise HTTPException(404, "不存在")
        nxt = 0 if r["muted"] else 1
        conn.execute("UPDATE said SET muted=? WHERE id=?", (nxt, said_id))
        conn.commit()
        return {"id": said_id, "muted": bool(nxt)}

    @app.post("/api/clients")
    def add_client(req: ClientCreate) -> dict[str, Any]:
        if not req.name.strip():
            raise HTTPException(400, "客户姓名不能为空")
        if req.comment_id:
            dup = conn.execute(
                "SELECT client_id FROM client_origin WHERE platform=? AND comment_id=?", (req.platform, req.comment_id)
            ).fetchone()
            if dup:
                raise HTTPException(409, "这条评论已经记为客户")
        ts = db.now_iso()
        cur = conn.execute(
            "INSERT INTO clients(name, niche, stage, amount, source, next_step, note, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (req.name.strip(), req.niche, req.stage or "新线索", int(req.amount or 0), req.source, req.next_step or "待沟通", req.note, ts),
        )
        if req.platform and (req.work_id or req.comment_id):
            conn.execute(
                "INSERT INTO client_origin(client_id,platform,work_id,title,comment_id,updated_at) VALUES (?,?,?,?,?,?)",
                (cur.lastrowid, req.platform, req.work_id, req.work_title or "来源作品", req.comment_id or None, ts),
            )
        conn.commit()
        db.log_event(conn, "咨询", "CRM", "新增客户", req.name.strip()[:24])
        return {
            "id": cur.lastrowid,
            "name": req.name.strip(),
            "niche": req.niche,
            "stage": req.stage or "新线索",
            "amount": int(req.amount or 0),
            "source": req.source,
            "next": req.next_step or "待沟通",
            "note": req.note,
        }

    @app.patch("/api/clients/{client_id}")
    def update_client(client_id: int, req: ClientUpdate) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM clients WHERE id=?", (client_id,)).fetchone()
        if not row:
            raise HTTPException(404, "客户不存在")
        name = req.name.strip() if req.name is not None else row["name"]
        niche = req.niche if req.niche is not None else row["niche"]
        stage = req.stage if req.stage is not None else row["stage"]
        amount = int(req.amount) if req.amount is not None else int(row["amount"] or 0)
        source = req.source if req.source is not None else row["source"]
        next_step = req.next_step if req.next_step is not None else row["next_step"]
        note = req.note if req.note is not None else row["note"]
        conn.execute(
            "UPDATE clients SET name=?, niche=?, stage=?, amount=?, source=?, next_step=?, note=? WHERE id=?",
            (name, niche, stage, amount, source, next_step, note, client_id),
        )
        conn.commit()
        return {"id": client_id, "name": name, "niche": niche, "stage": stage, "amount": amount, "source": source, "next": next_step, "note": note}

    @app.delete("/api/clients/{client_id}")
    def delete_client(client_id: int) -> dict[str, Any]:
        business.require_deletable(conn,client_id)
        cur = conn.execute("DELETE FROM clients WHERE id=?", (client_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "客户不存在")
        return {"ok": True, "id": client_id}
