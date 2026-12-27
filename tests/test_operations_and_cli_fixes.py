"""测试：真实抖音 CLI 作品结构解析与 CLI+CDP 无损融合（运营评论模块已拆至独立仓库 zinan92/park-studio-ops）。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from park_studio import cdp, config, db, metrics, platform_cli


def test_real_douyin_aweme_list_schema_and_non_clobber_views(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PARK_STUDIO_DATA", str(tmp_path / "data"))
    config.save_config({"obsidianPath": str(tmp_path / "empty"), "platformTransportMode": "cli_first"})
    conn = db.connect(tmp_path / "data" / "studio.db")
    db.init_db(conn)

    # 1. 先存入一条已有 CDP 播放量与 2s/5s 留存的抖音作品
    metrics.upsert_works(conn, [{
        "platform": "douyin",
        "work_id": "7698554777763990822",
        "title": "如果AI有你的手脚，他会比你赚更多吗",
        "published_at": "2026-11-20",
        "published_ts": 1792459468,
        "views": 48500,
        "likes": 310,
        "comments": 20,
        "favorites": 180,
        "shares": 45,
        "raw": {"ret_2s": 69.2, "ret_5s": 46.8, "fans_gain": 142},
    }])

    ad = platform_cli.get_adapter("douyin")
    assert ad is not None
    monkeypatch.setattr(ad, "status", lambda use_cache=True: {"platform": "douyin", "installed": True, "loggedIn": True, "ready": True, "openId": "o1", "hint": "就绪"})

    # 2. 模拟真实 douyin-open-cli video list 的 AwemeList 嵌套响应（无 play_count）
    real_payload = {
        "ok": True,
        "data": {
            "err_no": 0,
            "data": {
                "AwemeList": [{
                    "ItemInfo": {
                        "BaseInfo": {
                            "Id": 7698554777763990822,
                            "CreateTime": 1792459468,
                            "ItemTitle": "如果AI有你的手脚，他会比你赚更多吗",
                        },
                        "ShareInfo": {"Url": "https://www.iesdouyin.com/share/video/7698554777763990822/"},
                        "StatisticsInfo": {
                            "DiggCountI64": 520,
                            "CommentCountI64": 53,
                            "ShareCountI64": 88,
                            "CollectCount": 290,
                        },
                    }
                }]
            },
        },
    }
    monkeypatch.setattr(ad, "run_cmd", lambda args, timeout_s=30.0: (0, real_payload, ""))
    monkeypatch.setattr(cdp, "chrome_status", lambda cfg=None: {"online": False, "port": 9333})
    monkeypatch.setattr(cdp, "ensure_chrome", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Chrome 离线时不应强拉")))

    works = ad.collect_works(count=5)
    assert works and len(works) == 1
    assert works[0]["work_id"] == "7698554777763990822"
    assert works[0]["likes"] == 520
    assert works[0]["comments"] == 53
    assert works[0]["views"] == 0

    res = asyncio.run(metrics.collect_all_works(conn, cfg={"platformTransportMode": "cli_first"}, target_platforms=["douyin"]))
    assert res["platforms"]["douyin"]["transport"] == "official_cli"
    row = conn.execute("SELECT views, likes, comments, raw_json FROM platform_works WHERE platform='douyin' AND work_id='7698554777763990822'").fetchone()
    assert row["views"] == 48500
    assert row["likes"] == 520
    assert row["comments"] == 53
    raw = json.loads(row["raw_json"])
    assert raw["ret_2s"] == 69.2
    assert raw["ret_5s"] == 46.8
