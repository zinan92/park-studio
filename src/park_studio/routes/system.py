"""系统设置、依赖、提醒与 MCP。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from .. import __version__, ai, benchmarks, cdp, ceo_loop, config, daemon, db, deps, events, mcp_server, platforms, proactive, projects, vault
from ..schemas import (
    OpenFolderReq,
    SiteTestReq,
    FeishuTestReq,
    AITestReq,
    OnboardingCompleteReq,
    DepsInstallReq,
    McpInstallReq,
    InboxAckReq,
    ProactiveScanReq,
)


def _parse_ver_tuple(ver: str) -> tuple[int, ...]:
    nums = []
    for part in str(ver or "").lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    return tuple(nums or [0])


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    queue = ctx.queue
    _recent_logs = ctx.recent_logs

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        cfg = config.load_config()
        return {
            "ok": True,
            "version": __version__,
            "data_dir": str(config.data_dir()),
            "vault": vault.vault_status(cfg),
            "agents": ai.detect_agents(),
            "active_ai": {"backend": cfg.get("aiBackend"), "model": cfg.get("aiModel")},
        }

    @app.get("/api/app/check-update")
    def api_check_update() -> dict[str, Any]:
        import httpx

        url = "https://api.github.com/repos/zinan92/park-studio/releases/latest"
        try:
            resp = httpx.get(
                url,
                headers={"Accept": "application/vnd.github+json", "User-Agent": f"ParkStudio/{__version__}"},
                timeout=6.0,
            )
            if resp.status_code != 200:
                return {"ok": False, "current": __version__, "latest": __version__, "hasUpdate": False, "error": f"GitHub API HTTP {resp.status_code}"}
            data = resp.json()
            latest_tag = str(data.get("tag_name") or __version__).strip()
            latest_clean = latest_tag.lstrip("vV")
            has_update = _parse_ver_tuple(latest_clean) > _parse_ver_tuple(__version__)
            dmg_url = ""
            for asset in data.get("assets") or []:
                if str(asset.get("name") or "").endswith(".dmg"):
                    dmg_url = str(asset.get("browser_download_url") or "")
                    break
            return {
                "ok": True,
                "current": __version__,
                "latest": latest_clean,
                "tag": latest_tag,
                "hasUpdate": has_update,
                "releaseUrl": str(data.get("html_url") or "https://github.com/zinan92/park-studio/releases/latest"),
                "downloadUrl": dmg_url,
                "publishedAt": str(data.get("published_at") or "")[:10],
            }
        except Exception as exc:
            return {"ok": False, "current": __version__, "latest": __version__, "hasUpdate": False, "error": str(exc)}

    # ---------- Milestone 1: SSE Live Canvas 实时事件流 + 统一 SOP 状态机 + MCP 接入 ----------
    @app.get("/api/events")
    async def api_live_events():
        return StreamingResponse(
            events.BUS.subscribe(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/inbox")
    def api_inbox_list(include_done: bool = False) -> dict[str, Any]:
        cfg = config.load_config()
        return {
            "ok": True,
            "items": proactive.list_inbox(conn, include_done=include_done),
            "proactive": proactive.get_proactive_status(conn, cfg),
        }

    @app.post("/api/inbox/{item_id}/ack")
    def api_inbox_ack(item_id: int, req: InboxAckReq | None = None) -> dict[str, Any]:
        st = (req.status if req else "done") or "done"
        try:
            res = proactive.ack_inbox_item(conn, item_id, st)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {
            **res,
            "items": proactive.list_inbox(conn, include_done=False),
            "proactive": proactive.get_proactive_status(conn, config.load_config()),
        }

    @app.get("/api/proactive/status")
    def api_proactive_status() -> dict[str, Any]:
        cfg = config.load_config()
        return {"ok": True, **proactive.get_proactive_status(conn, cfg)}

    @app.get("/api/ceo")
    def api_ceo_overview() -> dict[str, Any]:
        return ceo_loop.get_ceo_overview(conn, cfg=config.load_config())

    @app.post("/api/ceo/logs")
    def api_ceo_log_append(req: dict[str, Any]) -> dict[str, Any]:
        try:
            row = ceo_loop.append_ceo_log(
                conn,
                title=str(req.get("title") or ""),
                summary_md=str(req.get("summaryMd") or req.get("summary") or ""),
                category=str(req.get("category") or "decision"),
                slot_time=str(req.get("slotTime") or ""),
                log_date=str(req.get("logDate") or ""),
            )
            return {"ok": True, "item": row, "ceo": ceo_loop.get_ceo_overview(conn, cfg=config.load_config())}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/proactive/scan")
    def api_proactive_scan(req: ProactiveScanReq | None = None) -> dict[str, Any]:
        r = req or ProactiveScanReq()
        cfg = config.load_config()
        folder_res = proactive.scan_watch_folder_once(conn, cfg, stable_sec=0.0, notify=r.notify) if r.scan_folder else None
        sig_res = proactive.scan_signals_once(conn, cfg, notify=r.notify) if r.scan_signals else None
        return {
            "ok": True,
            "folder": folder_res,
            "signals": sig_res,
            "items": proactive.list_inbox(conn, include_done=False),
            "proactive": proactive.get_proactive_status(conn, cfg),
        }

    @app.get("/api/mcp/config")
    def api_mcp_config() -> dict[str, Any]:
        return mcp_server.get_mcp_client_config()

    @app.post("/api/mcp/install")
    def api_mcp_install(req: McpInstallReq) -> dict[str, Any]:
        try:
            res = mcp_server.install_mcp_config(req.target)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        db.log_event(conn, "系统", "MCP", f"接入 {req.target}", res["path"])
        return res

    @app.get("/api/deps")
    def api_deps() -> dict[str, Any]:
        return deps.check_all_deps()

    @app.post("/api/deps/install")
    def api_deps_install(req: DepsInstallReq | None = None) -> dict[str, Any]:
        targets = req.targets if req else None

        def run_install(log_fn) -> dict[str, Any]:
            return deps.install_deps(targets, log=log_fn)

        job = queue.start("install_deps", "一键安装本地依赖", run_install, request=req)
        return {"ok": True, "job": job}

    @app.post("/api/onboarding/complete")
    def api_onboarding_complete(req: OnboardingCompleteReq) -> dict[str, Any]:
        enabled = [p for p in platforms.PLAT_ORDER if p in set(req.platforms or [])]
        enabled_set = set(enabled)
        for pid in platforms.PLAT_ORDER:
            conn.execute(
                "UPDATE platform_status SET disabled=? WHERE platform=?",
                (0 if pid in enabled_set else 1, pid),
            )
        conn.commit()
        patch: dict[str, Any] = {"onboardingDone": True}
        if req.aiBackend:
            patch["aiBackend"] = req.aiBackend
        if req.aiModel is not None:
            patch["aiModel"] = req.aiModel
        if req.cutAgentBackend:
            patch["cutAgentBackend"] = req.cutAgentBackend
        if req.cutAgentAllowExec is not None:
            patch["cutAgentAllowExec"] = bool(req.cutAgentAllowExec)
        cfg = config.save_config(patch)
        added_bm = 0
        for b in (req.benchmarks or []):
            if not isinstance(b, dict):
                continue
            b_url = str(b.get("url") or "").strip()
            if not b_url:
                continue
            benchmarks.add_benchmark_account(
                conn,
                str(b.get("name") or "").strip(),
                str(b.get("platform") or "douyin").strip(),
                b_url,
                kind=str(b.get("kind") or "benchmark"),
                followers=int(b.get("followers") or 0),
            )
            added_bm += 1
        names = "、".join(platforms.PLATFORM_SPECS[p]["name"] for p in enabled) or "暂不启用平台"
        db.log_event(conn, "引导", f"{len(enabled)}/{len(platforms.PLAT_ORDER)} 平台", "完成初始配置", f"{names[:45]}" + (f" · 导入 {added_bm} 个对标" if added_bm else ""))
        return {
            "ok": True,
            "enabled": enabled,
            "benchmarksAdded": added_bm,
            "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg),
            "needsOnboarding": False,
            "platformStatus": platforms.get_platform_status_map(conn),
            "config": config.public_config(cfg),
            "daemonLogs": _recent_logs(),
        }

    @app.post("/api/ai/test")
    def api_ai_test(req: AITestReq | None = None) -> dict[str, Any]:
        import time as _time
        cfg = config.load_config()
        if req is not None:
            for k in ("aiBackend", "aiModel", "apiBaseUrl", "apiKey", "apiModel", "geminiApiKey"):
                v = getattr(req, k, None)
                if v is not None:
                    cfg[k] = v
        t0 = _time.monotonic()
        try:
            res = ai.run_prompt("请只回复 OK", cfg=cfg, timeout=25)
        except ai.AIError as exc:
            raise HTTPException(502, str(exc)) from exc
        ms = int((_time.monotonic() - t0) * 1000)
        db.log_event(conn, "AI", f"{res['backend']}/{res['model']}", "连通性测试", f"成功 · {ms}ms")
        return {
            "ok": True,
            "backend": res["backend"],
            "model": res["model"],
            "reply": res["text"][:120],
            "latencyMs": ms,
        }

    @app.post("/api/site/test")
    def api_site_test(req: SiteTestReq | None = None) -> dict[str, Any]:
        import httpx

        cfg = config.load_config()
        base_url = (req.siteUrl if req and req.siteUrl else str(cfg.get("siteUrl") or "")).strip().rstrip("/")
        dash_api = (req.siteDashApi if req and req.siteDashApi else str(cfg.get("siteDashApi") or "/api/admin/dashboard")).strip()
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise HTTPException(400, "请先填写有效的个人网站地址（以 https:// 或 http:// 开头）")
        target = base_url + (dash_api if dash_api.startswith("/") else "/" + dash_api)
        try:
            resp = httpx.get(target, timeout=6.0, follow_redirects=True)
            data = None
            if "application/json" in (resp.headers.get("content-type") or "").lower():
                try:
                    data = resp.json()
                except Exception:
                    data = None
            ok = 200 <= resp.status_code < 400
            return {
                "ok": ok,
                "url": target,
                "statusCode": resp.status_code,
                "hasJson": isinstance(data, (dict, list)),
                "channels": data.get("channels", []) if isinstance(data, dict) and isinstance(data.get("channels"), list) else [],
                "error": "" if ok else f"站点返回 HTTP {resp.status_code}，请确认只读接口路径与权限配置",
            }
        except Exception as exc:
            raise HTTPException(502, f"无法连接个人网站（{target}）：{exc}") from exc

    @app.put("/api/settings")
    def put_settings(patch: dict[str, Any]) -> dict[str, Any]:
        merged = config.save_config(config.clean_client_patch(patch))
        db.log_event(conn, "系统", "配置", "保存本地配置", f"AI={merged.get('aiBackend')}/{merged.get('aiModel')}")
        return {
            "config": config.public_config(merged),
            "vaultStatus": vault.vault_status(merged),
            "chromeStatus": cdp.chrome_status(merged),
            "agents": ai.detect_agents(),
        }

    @app.get("/api/system/status")
    def system_status() -> dict[str, Any]:
        cfg = config.load_config()
        lm = conn.execute("SELECT v FROM kv WHERE k='last_metrics_at'").fetchone()
        return {
            "chromeStatus": cdp.chrome_status(cfg),
            "vaultStatus": vault.vault_status(cfg),
            "platformStatus": platforms.get_platform_status_map(conn),
            "daemonLogs": _recent_logs(),
            "lastMetricsAt": lm["v"] if lm else "",
        }

    @app.post("/api/feishu/test")
    def api_feishu_test(req: FeishuTestReq) -> dict[str, Any]:
        cfg = config.load_config()
        hook = req.webhook.strip() or str(cfg.get("feishuWebhook") or "").strip()
        try:
            res = platforms.send_feishu_test(hook)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        db.log_event(conn, "系统", "飞书", "测试发送", "连通成功")
        return {**res, "daemonLogs": _recent_logs()}

    # ---------- Step 3：100% MIT 自研 CDP 自动填表发布引擎 + 标准工程目录扫描 + 自动取链 + launchd ----------
    @app.get("/api/projects")
    def api_projects(limit: int = 30) -> dict[str, Any]:
        cfg = config.load_config()
        return projects.scan_projects(cfg, limit=limit)

    @app.post("/api/system/open-folder")
    def api_system_open_folder(req: OpenFolderReq) -> dict[str, Any]:
        import platform as _plat
        import subprocess as _sp

        p = Path(req.path).expanduser()
        target = p if p.is_dir() else (p.parent if p.parent.is_dir() else None)
        if not target:
            raise HTTPException(404, f"找不到目录：{req.path}")
        if _plat.system() == "Darwin":
            _sp.Popen(["open", str(target)])
        elif _plat.system() == "Linux":
            _sp.Popen(["xdg-open", str(target)])
        return {"ok": True, "opened": str(target)}

    @app.post("/api/daemon/install-launchd")
    def api_install_launchd(load: bool = False) -> dict[str, Any]:
        try:
            st = daemon.install_launchd(port=8792, load=load)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        db.log_event(conn, "系统", "launchd", "生成开机自启配置", st["plistPath"])
        return {"ok": True, "launchd": st, "daemonLogs": _recent_logs()}

    queue.handlers.update({
        "install_deps": lambda cid,p:api_deps_install(DepsInstallReq(**p)),
    })
