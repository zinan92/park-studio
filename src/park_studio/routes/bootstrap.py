"""启动数据：按页面需要分块返回。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query

from .. import ai, benchmarks, cdp, config, cutter, daemon, dailies, db, deps, materials, metrics, platform_cli, platforms, proactive, projects, publisher, studiopos, vault, workflow
from ._rows import _row_topic, _row_cut

_EMPTY_CUT_META = {
    "mode": "rough", "dropIdx": [], "pauseS": 0.8, "srtPath": "", "outputPath": "", "publishFolder": "", "hasRealTranscript": False,
}


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    conn = ctx.conn
    _build_lifecycle = ctx.build_lifecycle
    _build_pipeline = ctx.build_pipeline

    def core(cfg: dict[str, Any]) -> dict[str, Any]:
        cuts = [_row_cut(r) for r in conn.execute("SELECT * FROM cut_projects ORDER BY id DESC LIMIT 1").fetchall()]
        cut_project = None
        if cuts:
            meta = conn.execute("SELECT v FROM kv WHERE k=?", (f"cut_meta:{cuts[0]['id']}",)).fetchone()
            cut_project = {**cuts[0], **(json.loads(meta["v"]) if meta else _EMPTY_CUT_META)}
        pos_row = conn.execute("SELECT v FROM kv WHERE k='positioning'").fetchone()
        lm_row = conn.execute("SELECT v FROM kv WHERE k='last_metrics_at'").fetchone()
        followers = platforms.get_followers_map(conn, days=30)
        plat_status = platforms.get_platform_status_map(conn)
        checked = any((v.get("checkedAt") or "") not in ("", "未检查", "未启用") for v in plat_status.values())
        return {
            "config": config.public_config(cfg),
            "needsOnboarding": not cfg.get("onboardingDone") and not checked,
            "chromeStatus": cdp.chrome_status(cfg),
            "platformStatus": plat_status,
            "publishEpisodes": publisher.list_episodes(conn),
            "followersLive": followers,
            "hasLiveFollowers": bool(followers),
            "analytics": metrics.build_analytics(conn),
            "lastMetricsAt": lm_row["v"] if lm_row else "",
            "topics": [_row_topic(r) for r in conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall()],
            "cutProject": cut_project,
            "said": [
                {"id": r["id"], "topic": r["topic"], "text": r["text"], "from": r["source"], "muted": bool(r["muted"])}
                for r in conn.execute("SELECT * FROM said ORDER BY id DESC").fetchall()
            ],
            "clients": [
                {"id": r["id"], "name": r["name"], "niche": r["niche"], "stage": r["stage"],
                 "amount": r["amount"], "source": r["source"], "next": r["next_step"], "note": r["note"]}
                for r in conn.execute("SELECT * FROM clients ORDER BY id DESC").fetchall()
            ],
            "syncState": db.get_sync_state_map(conn),
            "daemonLogs": ctx.recent_logs(),
            "positioning": json.loads(pos_row["v"]) if pos_row else {},
            "lifecycle": _build_lifecycle(cfg),
            "pipeline": _build_pipeline(cfg),
            "workflowItem": workflow.load_active_item(conn),
            "workflows": workflow.list_workflows(),
            "inbox": proactive.list_inbox(conn, include_done=False),
            "proactive": proactive.get_proactive_status(conn, cfg),
        }

    def source(cfg: dict[str, Any]) -> dict[str, Any]:
        limits = {"newsletter": 15, "saved": 25, "writing": 25, "transcript": 20, "kline": 10}
        return {
            "newsletterIssue": vault.parse_newsletter_issue(None, cfg=cfg),
            "savedDaily": dailies.get_saved_daily(None, conn=conn, cfg=cfg),
            "devDaily": dailies.get_dev_daily(cfg=cfg, days=14),
            "vault": {name: vault.scan_bucket(name, limit=n, cfg=cfg) for name, n in limits.items()},
            "benchmarks": benchmarks.list_benchmarks(conn, cfg=cfg, limit=80),
        }

    def library(cfg: dict[str, Any]) -> dict[str, Any]:
        return {
            "kb": vault.list_kb_folders(cfg),
            "materials": materials.get_materials(kind="image", limit=24, cfg=cfg),
        }

    def env(cfg: dict[str, Any]) -> dict[str, Any]:
        return {
            "vaultStatus": vault.vault_status(cfg),
            "launchd": daemon.daemon_status(),
            "agents": ai.detect_agents(),
            "cutEnv": cutter.check_env(cfg),
            "deps": deps.check_all_deps(),
            "cliAdapters": platform_cli.list_adapters_status(cfg),
        }

    sections: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "core": core,
        "source": source,
        "library": library,
        "projects": lambda cfg: {"projects": projects.scan_projects(cfg, limit=25)},
        "env": env,
        "persona": lambda cfg: {"studioPositioning": studiopos.load_studio_positioning(conn, cfg)},
    }

    @app.get("/api/bootstrap")
    def bootstrap(sections_csv: str = Query("", alias="sections")) -> dict[str, Any]:
        """sections 为逗号分隔的分块名；不传则返回全部。"""
        names = [x for x in sections_csv.split(",") if x] or list(sections)
        unknown = [x for x in names if x not in sections]
        if unknown:
            raise HTTPException(400, f"未知的数据分块：{'、'.join(unknown)}")
        cfg = config.load_config()
        out: dict[str, Any] = {}
        for name in dict.fromkeys(names):
            out.update(sections[name](cfg))
        return out
