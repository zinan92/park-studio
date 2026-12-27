"""日报、收藏与对标爆款。"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .. import ai, benchmarks, config, dailies, vault
from ..schemas import (
    MoneyCardStateReq,
    BenchmarkAccountReq,
    BenchmarkResolveReq,
    BenchmarkTeardownReq,
    BenchmarkUrlReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    _positioning_text = ctx.positioning_text
    _recent_logs = ctx.recent_logs

    # ---------- AI 日报按期/按条解析（对齐 xuanti 工作台） ----------
    @app.get("/api/source/newsletter")
    def get_newsletter_issue(day: str | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        issue = vault.parse_newsletter_issue(day, cfg=cfg)
        if issue is None:
            return {"issue": None}
        return {"issue": issue}

    @app.get("/api/source/newsletter/item")
    def get_newsletter_item(id: str, day: str | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        item = vault.read_newsletter_item(day, id, cfg=cfg)
        if item is None:
            raise HTTPException(404, "找不到这一条日报快讯")
        return item

    # ---------- 搞钱日报（Pete 卡 + 收藏按天一期） & 开发日报（本地 Git 变更） ----------
    @app.get("/api/source/saved")
    def get_saved_daily_api(day: str | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        return dailies.get_saved_daily(day, conn=conn, cfg=cfg)

    @app.post("/api/source/moneycard-state")
    def set_moneycard_state_api(req: MoneyCardStateReq) -> dict[str, Any]:
        try:
            dailies.set_card_state(conn, req.id, req.state)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "id": req.id, "state": req.state}

    @app.get("/api/source/pete-image")
    def get_pete_image(path: str):
        cfg = config.load_config()
        pics_root = (dailies.pete_dir(cfg) / "图").resolve()
        if not pics_root.is_dir():
            raise HTTPException(404, "找不到配图目录")
        target = (pics_root / path).resolve()
        if pics_root not in target.parents or not target.is_file():
            raise HTTPException(404, "找不到配图")
        return FileResponse(target)

    # ---------- 对标爆款库（002_对标内容 + 追踪账号每日双通道抓取 + 本地 Agent 拆解） ----------
    @app.get("/api/benchmarks")
    def api_list_benchmarks(author: str = "", sort: str = "latest", limit: int = 120) -> dict[str, Any]:
        cfg = config.load_config()
        return benchmarks.list_benchmarks(conn, cfg=cfg, author=author, sort=sort, limit=limit)

    @app.get("/api/benchmarks/detail")
    def api_benchmark_detail(id: str) -> dict[str, Any]:
        cfg = config.load_config()
        item = benchmarks.get_benchmark_detail(conn, id, cfg=cfg)
        if item is None:
            raise HTTPException(404, "找不到该对标作品")
        return item

    @app.post("/api/benchmarks/accounts/resolve")
    async def api_resolve_benchmark_account(req: BenchmarkResolveReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            return await benchmarks.resolve_benchmark_input(req.input, cfg=cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post("/api/benchmarks/accounts")
    async def api_add_benchmark_account(req: BenchmarkAccountReq) -> dict[str, Any]:
        cfg = config.load_config()
        raw = (req.input or req.url or "").strip()
        if not raw:
            raise HTTPException(400, "请粘贴博主主页链接或单条视频链接")
        resolved: dict[str, Any] = {}
        try:
            resolved = await benchmarks.resolve_benchmark_input(raw, cfg=cfg)
        except ValueError as exc:
            if not raw.startswith(("http://", "https://")) or not req.name.strip():
                raise HTTPException(400, str(exc)) from exc
        final_url = str(resolved.get("url") or raw).strip()
        final_plat = str(req.platform or resolved.get("platform") or "douyin").strip()
        final_name = str(req.name or resolved.get("name") or "").strip()
        final_fans = int(req.followers or resolved.get("followers") or 0)
        acc = benchmarks.add_benchmark_account(conn, final_name, final_plat, final_url, kind=req.kind, followers=final_fans)
        return {
            "ok": True,
            "account": acc,
            "resolved": resolved,
            "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg),
        }

    @app.post("/api/benchmarks/sync-all")
    async def api_sync_all_benchmarks(force: bool = True, autoTeardown: bool = False) -> dict[str, Any]:
        cfg = config.load_config()
        res = await benchmarks.sync_due_benchmark_accounts(
            conn,
            cfg=cfg,
            min_interval_hours=0.0 if force else 20.0,
            force=force,
            allow_launch_chrome=True,
        )
        td_res = None
        if autoTeardown:
            td_res = benchmarks.auto_teardown_recent_benchmarks(conn, cfg=cfg, positioning_text=_positioning_text())
        return {**res, "autoTeardown": td_res, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg), "daemonLogs": _recent_logs()}

    @app.post("/api/benchmarks/auto-teardown")
    def api_auto_teardown_benchmarks(days: int = 7, limit: int = 5) -> dict[str, Any]:
        cfg = config.load_config()
        res = benchmarks.auto_teardown_recent_benchmarks(
            conn,
            cfg=cfg,
            positioning_text=_positioning_text(),
            lookback_days=max(1, min(30, int(days))),
            max_per_run=max(1, min(10, int(limit))),
        )
        return {**res, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg), "daemonLogs": _recent_logs()}

    @app.post("/api/benchmarks/import-local")
    def api_import_local_benchmarks() -> dict[str, Any]:
        cfg = config.load_config()
        res = benchmarks.import_local_content_studio_accounts(conn)
        return {**res, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg), "daemonLogs": _recent_logs()}

    @app.delete("/api/benchmarks/accounts/{acc_id}")
    def api_del_benchmark_account(acc_id: int) -> dict[str, Any]:
        benchmarks.delete_benchmark_account(conn, acc_id)
        cfg = config.load_config()
        return {"ok": True, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg)}

    @app.post("/api/benchmarks/accounts/{acc_id}/fetch")
    async def api_fetch_benchmark_account(acc_id: int) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await benchmarks.fetch_account_works_cdp(conn, acc_id, cfg=cfg)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**res, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg), "daemonLogs": _recent_logs()}

    @app.post("/api/benchmarks/teardown")
    def api_teardown_benchmark(req: BenchmarkTeardownReq) -> dict[str, Any]:
        if not req.title.strip():
            raise HTTPException(400, "标题不能为空")
        cfg = config.load_config()
        try:
            res = benchmarks.ai_teardown_benchmark(
                conn,
                title=req.title,
                author=req.author,
                url=req.url,
                transcript=req.transcript,
                positioning_text=_positioning_text(),
                mode=req.mode,
                modules=req.modules,
                custom_prompt=req.custom_prompt,
                cfg=cfg,
            )
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg)}

    @app.post("/api/benchmarks/from-url")
    def api_benchmark_from_url(req: BenchmarkUrlReq) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            fetched = benchmarks.fetch_url_transcript(req.url, cfg=cfg)
            res = benchmarks.ai_teardown_benchmark(
                conn,
                title=fetched["title"],
                author=fetched["author"],
                url=fetched["url"],
                transcript=fetched["transcript"],
                positioning_text=_positioning_text(),
                mode=req.mode,
                modules=req.modules,
                custom_prompt=req.custom_prompt,
                cfg=cfg,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (RuntimeError, ai.AIError) as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "fetched": fetched, "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg)}

    @app.get("/api/source/dev")
    def get_dev_daily_api(days: int = 14) -> dict[str, Any]:
        cfg = config.load_config()
        return dailies.get_dev_daily(cfg=cfg, days=days)
