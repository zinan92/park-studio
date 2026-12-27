"""与 Park Studio OPS 的数据接口（v1）。

归属：作品与实收归 Park Studio，评论与线索归 OPS。OPS 单向调用本接口：
- GET /api/link/v1/works  读取作品清单，用来给线索选择来源作品；
- PUT /api/link/v1/leads  推送线索与评论概况，返回每条线索的实收与咨询次数。

两边用 OPS 生成的 uid 对应，重复推送不会产生重复客户。
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import sqlite3
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import config, db

_SIGNALS_KEY = "ops_signals"
_CLIENT_FIELDS = {
    "name": "name",
    "niche": "niche",
    "stage": "stage",
    "expectedAmount": "amount",
    "source": "source",
    "nextStep": "next_step",
    "note": "note",
}


class Lead(BaseModel):
    uid: str = Field(min_length=8, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    niche: str = Field(default="", max_length=100)
    stage: str = Field(default="新线索", max_length=40)
    expectedAmount: int = Field(default=0, ge=0, le=1_000_000_000)
    source: str = Field(default="", max_length=300)
    nextStep: str = Field(default="", max_length=300)
    note: str = Field(default="", max_length=2000)
    platform: str = Field(default="", max_length=20)
    workId: str = Field(default="", max_length=120)
    workTitle: str = Field(default="", max_length=300)
    commentId: str = Field(default="", max_length=120)
    studioClientId: int | None = None


class Signal(BaseModel):
    platform: str = Field(max_length=20)
    workId: str = Field(default="", max_length=120)
    workTitle: str = Field(default="", max_length=300)
    commentId: str = Field(max_length=120)
    authorName: str = Field(default="", max_length=100)
    text: str = Field(default="", max_length=1000)
    commentTs: int = 0


class Signals(BaseModel):
    scanned: int = 0
    highIntent: int = 0
    replied: int = 0
    tierSA: int = 0
    tierB: int = 0
    inquiryCandidates: int = 0
    materialRequests: int = 0
    candidates: list[Signal] = Field(default_factory=list, max_length=30)


class LeadsPush(BaseModel):
    leads: list[Lead] = Field(default_factory=list, max_length=5000)
    signals: Signals | None = None


def token() -> str:
    """读取连接令牌；首次调用时生成，仅本人可读。"""
    path = config.data_dir() / "link-token"
    if path.is_file():
        saved = path.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    value = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value + "\n")
    return value


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS ops_leads (
        uid TEXT PRIMARY KEY,
        client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ops_leads_client ON ops_leads(client_id);
    """)


def signals(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """OPS 最近一次推送的评论概况；从未连接过 OPS 时返回 None。"""
    row = conn.execute("SELECT v FROM kv WHERE k=?", (_SIGNALS_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def _match_client(conn: sqlite3.Connection, lead: Lead) -> int | None:
    """首次收到的线索先找已有客户：迁移带来的旧编号，或同一条评论。"""
    free = "NOT EXISTS (SELECT 1 FROM ops_leads l WHERE l.client_id=c.id)"
    if lead.studioClientId:
        row = conn.execute(
            f"SELECT c.id FROM clients c WHERE c.id=? AND c.name=? AND {free}", (lead.studioClientId, lead.name)
        ).fetchone()
        if row:
            return int(row[0])
    if lead.commentId:
        row = conn.execute(
            f"""SELECT c.id FROM client_origin o JOIN clients c ON c.id=o.client_id
                WHERE o.platform=? AND o.comment_id=? AND {free}""",
            (lead.platform, lead.commentId),
        ).fetchone()
        if row:
            return int(row[0])
    return None


def _set_origin(conn: sqlite3.Connection, client_id: int, lead: Lead, *, replace: bool) -> None:
    if not lead.platform or not (lead.workId or lead.commentId):
        return
    conn.execute(
        f"""INSERT INTO client_origin(client_id,platform,work_id,title,comment_id,updated_at) VALUES (?,?,?,?,?,?)
            ON CONFLICT(client_id) DO {'''UPDATE SET platform=excluded.platform, work_id=excluded.work_id, episode_id=NULL,
                title=excluded.title, comment_id=excluded.comment_id, updated_at=excluded.updated_at''' if replace else 'NOTHING'}""",
        (client_id, lead.platform, lead.workId, lead.workTitle or "来源作品", lead.commentId or None, db.now_iso()),
    )


def _apply_lead(conn: sqlite3.Connection, lead: Lead) -> int | None:
    new = lead.model_dump()
    row = conn.execute("SELECT client_id,payload FROM ops_leads WHERE uid=?", (lead.uid,)).fetchone()
    if row:
        client_id = row["client_id"]
        old = json.loads(row["payload"])
        # 只写 OPS 改过的字段，不覆盖使用者在 Park Studio 里的修改；在这里删除的客户不会复活。
        changed = {k: new[k] for k in _CLIENT_FIELDS if new[k] != old.get(k)}
        if client_id is not None and changed:
            sets = ",".join(f"{_CLIENT_FIELDS[k]}=?" for k in changed)
            conn.execute(f"UPDATE clients SET {sets} WHERE id=?", (*changed.values(), client_id))
        if client_id is not None and any(new[k] != old.get(k) for k in ("platform", "workId", "commentId")):
            _set_origin(conn, client_id, lead, replace=True)
    else:
        client_id = _match_client(conn, lead)
        if client_id is None:
            cur = conn.execute(
                "INSERT INTO clients(name,niche,stage,amount,source,next_step,note,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (lead.name, lead.niche, lead.stage, lead.expectedAmount, lead.source, lead.nextStep, lead.note, db.now_iso()),
            )
            client_id = int(cur.lastrowid)
        _set_origin(conn, client_id, lead, replace=False)
    conn.execute(
        """INSERT INTO ops_leads(uid,client_id,payload,updated_at) VALUES (?,?,?,?)
           ON CONFLICT(uid) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at""",
        (lead.uid, client_id, json.dumps(new, ensure_ascii=False), db.now_iso()),
    )
    return client_id


def _money(conn: sqlite3.Connection, client_id: int) -> tuple[int, int]:
    cents = conn.execute(
        "SELECT COALESCE(SUM(cents),0) FROM client_payments WHERE client_id=? AND voided_at IS NULL", (client_id,)
    ).fetchone()[0]
    talks = conn.execute("SELECT COUNT(*) FROM client_consultations WHERE client_id=?", (client_id,)).fetchone()[0]
    return int(cents), int(talks)


def register(app: FastAPI, conn: sqlite3.Connection) -> None:
    from . import business

    def check(authorization: str | None) -> None:
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), token().encode()):
            raise HTTPException(401, "连接令牌不正确，请在 Park Studio 运行 park-studio link 查看")

    @app.get("/api/link/v1/works")
    def link_works(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        works = [
            {"platform": w["platform"], "workId": str(w["workId"]), "title": w["title"], "day": w["day"] or ""}
            for w in business.sources(conn)
            if w["workId"]
        ]
        return {"ok": True, "works": works[:500]}

    @app.put("/api/link/v1/leads")
    def link_leads(req: LeadsPush, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        out = []
        with conn:
            for lead in req.leads:
                client_id = _apply_lead(conn, lead)
                cents, talks = _money(conn, client_id) if client_id is not None else (0, 0)
                out.append({
                    "uid": lead.uid,
                    "clientId": client_id,
                    "deleted": client_id is None,
                    "receivedCents": cents,
                    "consultations": talks,
                })
            if req.signals is not None:
                snapshot = {**req.signals.model_dump(), "asOf": time.strftime("%Y-%m-%d %H:%M:%S")}
                conn.execute(
                    "INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (_SIGNALS_KEY, json.dumps(snapshot, ensure_ascii=False))
                )
        return {"ok": True, "leads": out}
