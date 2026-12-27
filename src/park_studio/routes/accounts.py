"""专用 Chrome、平台登录体检与采数。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException

from .. import cdp, config, db, metrics, platform_cli, platforms
from ..schemas import (
    CookiesPathReq,
    PlatformActionReq,
    PlatformToggleReq,
)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    _recent_logs = ctx.recent_logs

    @app.get("/api/cli-adapters")
    def api_cli_adapters() -> dict[str, Any]:
        cfg = config.load_config()
        return {
            "ok": True,
            "mode": str(cfg.get("platformTransportMode") or "cli_first"),
            "adapters": platform_cli.list_adapters_status(cfg),
            "transports": {pid: platform_cli.resolve_transport(pid, cfg) for pid in platforms.PLAT_ORDER},
        }

    @app.post("/api/cli-adapters/{pid}/login-begin")
    def api_cli_login_begin(pid: str) -> dict[str, Any]:
        import base64

        ad = platform_cli.get_adapter(pid)
        if not ad:
            raise HTTPException(404, f"平台 {pid} 尚未接入官方 CLI 适配器")
        try:
            res = ad.login_begin()
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        qr_path_raw = str(res.get("qrImagePath") or "").strip()
        if qr_path_raw:
            qp = Path(qr_path_raw).expanduser()
            if qp.is_file() and qp.stat().st_size <= 2 * 1024 * 1024:
                try:
                    b64 = base64.b64encode(qp.read_bytes()).decode("ascii")
                    res = {**res, "qrDataUrl": f"data:image/png;base64,{b64}"}
                except OSError:
                    pass
        db.log_event(conn, "认证", pid, "官方 CLI 发起扫码登录", qr_path_raw or ("已复用登录态" if res.get("alreadyLoggedIn") else ""))
        return res

    @app.post("/api/cli-adapters/{pid}/login-complete")
    def api_cli_login_complete(pid: str) -> dict[str, Any]:
        ad = platform_cli.get_adapter(pid)
        if not ad:
            raise HTTPException(404, f"平台 {pid} 尚未接入官方 CLI 适配器")
        try:
            res = ad.login_complete()
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        if res.get("loggedIn"):
            db.log_event(conn, "认证", pid, "官方 CLI 登录成功", res.get("openId") or "已授权")
        return {**res, "adapters": platform_cli.list_adapters_status(config.load_config())}

    @app.post("/api/chrome/cookies/export")
    async def api_chrome_cookies_export(req: CookiesPathReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        raw = (req.path if req and req.path else "").strip() or str(config.data_dir() / "cookies-export.json")
        try:
            res = await cdp.export_cookies(Path(raw), cfg=cfg)
        except Exception as exc:
            raise HTTPException(502, f"导出 Cookies 失败：{exc}") from exc
        db.log_event(conn, "系统", "Chrome", "导出 Cookies", f"{res['count']} 条 -> {res['path']}")
        return {**res, "daemonLogs": _recent_logs()}

    @app.post("/api/chrome/cookies/import")
    async def api_chrome_cookies_import(req: CookiesPathReq) -> dict[str, Any]:
        cfg = config.load_config()
        raw = (req.path or "").strip()
        if not raw:
            raise HTTPException(400, "请填写旧电脑导出的 Cookie JSON 文件路径")
        try:
            res = await cdp.import_cookies(Path(raw), cfg=cfg)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"导入 Cookies 失败：{exc}") from exc
        db.log_event(conn, "系统", "Chrome", "导入 Cookies", f"已注入 {res['imported']} 条")
        return {**res, "chromeStatus": cdp.chrome_status(cfg), "daemonLogs": _recent_logs()}

    @app.post("/api/chrome/launch")
    def chrome_launch(foreground: bool = True) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            st = cdp.ensure_chrome(cfg, foreground=foreground)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        db.log_event(conn, "系统", "Chrome", "启动专用浏览器", f"CDP :{st['port']} 在线")
        return {"ok": True, "chromeStatus": st, "daemonLogs": _recent_logs()}

    @app.post("/api/platforms/login")
    async def api_platforms_login(req: PlatformActionReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await platforms.open_login_pages(req.platforms if req else None, conn, cfg=cfg)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {**res, "chromeStatus": cdp.chrome_status(cfg), "daemonLogs": _recent_logs()}

    @app.post("/api/platforms/check")
    async def api_platforms_check(req: PlatformActionReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await platforms.check_platforms(req.platforms if req else None, conn, cfg=cfg)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            **res,
            "platformStatus": platforms.get_platform_status_map(conn),
            "chromeStatus": cdp.chrome_status(cfg),
            "daemonLogs": _recent_logs(),
        }

    @app.patch("/api/platforms/{pid}")
    def api_platform_toggle(pid: str, req: PlatformToggleReq) -> dict[str, Any]:
        if pid not in platforms.PLATFORM_SPECS:
            raise HTTPException(404, "未知平台")
        ts = db.now_iso()
        conn.execute(
            """INSERT INTO platform_status(platform, state, detail, disabled, checked_at, updated_at)
               VALUES (?,'warn','未体检',?,'未检查',?)
               ON CONFLICT(platform) DO UPDATE SET disabled=excluded.disabled, updated_at=excluded.updated_at""",
            (pid, int(req.disabled), ts),
        )
        conn.commit()
        name = platforms.PLATFORM_SPECS[pid]["name"]
        db.log_event(conn, "系统", name, "平台开关", "已停用" if req.disabled else "已启用")
        return {"ok": True, "platformStatus": platforms.get_platform_status_map(conn), "daemonLogs": _recent_logs()}

    @app.post("/api/collect/followers")
    async def api_collect_followers(req: PlatformActionReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await platforms.collect_followers(req.platforms if req else None, conn, cfg=cfg)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            **res,
            "followersLive": platforms.get_followers_map(conn, days=30),
            "analytics": metrics.build_analytics(conn),
            "chromeStatus": cdp.chrome_status(cfg),
            "daemonLogs": _recent_logs(),
        }

    @app.get("/api/metrics/overview")
    def api_metrics_overview() -> dict[str, Any]:
        return metrics.build_analytics(conn)

    @app.post("/api/collect/metrics")
    async def api_collect_metrics(req: PlatformActionReq | None = None) -> dict[str, Any]:
        cfg = config.load_config()
        try:
            res = await metrics.collect_all_works(conn, cfg=cfg, target_platforms=req.platforms if req else None)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            **res,
            "chromeStatus": cdp.chrome_status(cfg),
        }
