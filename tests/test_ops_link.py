"""与 Park Studio OPS 的数据接口：线索对应、归因、实收回传，以及 Chrome 互斥锁。"""
import asyncio
import multiprocessing as mp

import pytest
from fastapi.testclient import TestClient

from park_studio import app as app_mod, business, ceo_loop, chrome_lock, db, link, today


@pytest.fixture
def studio(tmp_path):
    path = tmp_path / "studio.db"
    client = TestClient(app_mod.create_app(path, start_proactive=False))
    conn = db.connect(path)
    conn.execute("DELETE FROM clients")
    conn.commit()
    client.headers["Authorization"] = f"Bearer {link.token()}"
    return client, conn


def _lead(**kw):
    return {"uid": "ops-000001", "name": "张总", "stage": "新线索", "platform": "xhs", "workId": "n1",
            "workTitle": "工作流", "commentId": "c1", "expectedAmount": 1000, **kw}


def _push(client, *leads, **kw):
    r = client.put("/api/link/v1/leads", json={"leads": list(leads), **kw})
    assert r.status_code == 200, r.text
    return r.json()["leads"]


def test_token_required_even_from_lan(studio, monkeypatch):
    client, _ = studio
    assert client.get("/api/link/v1/works", headers={"Authorization": "Bearer nope"}).status_code == 401
    monkeypatch.delenv("PARK_STUDIO_TRUSTED_HOSTS", raising=False)
    lan = TestClient(client.app, base_url="http://192.168.1.5:8792", client=("192.168.1.9", 1))
    assert lan.get("/api/link/v1/works", headers={"Authorization": f"Bearer {link.token()}"}).status_code == 200


def test_push_is_idempotent_and_keeps_attribution(studio):
    client, conn = studio
    first = _push(client, _lead())[0]
    assert _push(client, _lead())[0]["clientId"] == first["clientId"]
    rows = client.get("/api/business").json()["clients"]
    assert len(rows) == 1
    assert (rows[0]["platform"], rows[0]["workId"], rows[0]["commentId"]) == ("xhs", "n1", "c1")


def test_received_money_comes_from_receipts_only(studio):
    client, _ = studio
    cid = _push(client, _lead(stage="已成交陪跑", expectedAmount=20000))[0]
    assert cid["receivedCents"] == 0
    assert client.get("/api/business").json()["summary"]["receivedCents"] == 0
    client.post("/api/business/payments", json={"clientId": cid["clientId"], "cents": 19900, "reference": "R1"})
    assert _push(client, _lead(stage="已成交陪跑", expectedAmount=20000))[0]["receivedCents"] == 19900


def test_studio_edits_survive_and_deleted_clients_stay_deleted(studio):
    client, conn = studio
    cid = _push(client, _lead())[0]["clientId"]
    client.patch(f"/api/clients/{cid}", json={"note": "我补充的背景"})
    _push(client, _lead(stage="已加微信"))
    row = conn.execute("SELECT stage,note FROM clients WHERE id=?", (cid,)).fetchone()
    assert tuple(row) == ("已加微信", "我补充的背景")
    assert client.delete(f"/api/clients/{cid}").status_code == 200
    assert _push(client, _lead(stage="又变了"))[0]["deleted"] is True
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 0


def test_existing_clients_are_matched_not_duplicated(studio):
    client, conn = studio
    old = client.post("/api/clients", json={"name": "老客"}).json()["id"]
    by_comment = client.post(
        "/api/clients", json={"name": "评论客", "platform": "xhs", "work_id": "n1", "comment_id": "c9"}
    ).json()["id"]
    got = _push(
        client,
        _lead(uid="ops-000001", name="老客", studioClientId=old, commentId="", workId=""),
        _lead(uid="ops-000002", name="评论客", commentId="c9"),
        _lead(uid="ops-000003", name="同号不同人", studioClientId=old, commentId="", workId=""),
    )
    assert [x["clientId"] for x in got[:2]] == [old, by_comment]
    assert got[2]["clientId"] not in (old, by_comment)


def test_signals_replace_the_frozen_comment_table(studio):
    client, conn = studio
    cand = {"platform": "xhs", "workId": "n1", "workTitle": "工作流", "commentId": "c1", "authorName": "张总", "text": "怎么收费"}
    _push(client, signals={"scanned": 700, "highIntent": 300, "replied": 5, "tierSA": 9, "tierB": 2,
                           "inquiryCandidates": 41, "materialRequests": 7, "candidates": [cand]})
    rep = client.get("/api/business").json()
    assert rep["summary"]["inquiryCandidates"] == 41 and rep["summary"]["signalsAsOf"]
    assert rep["candidates"][0]["text"] == "怎么收费"
    assert today.evidence(conn)["questions"][0]["text"] == "怎么收费"
    assert ceo_loop.compute_chain_of_evals(conn)["stages"][1]["value"] == 700
    # 记为客户后不再重复提示
    body = {"name": "张总", "platform": "xhs", "work_id": "n1", "work_title": "工作流", "comment_id": "c1"}
    assert client.post("/api/clients", json=body).status_code == 200
    assert client.post("/api/clients", json=body).status_code == 409
    assert business.report(conn)["candidates"] == []


def _hold(profile, ready, done):
    assert chrome_lock.try_acquire(profile)
    ready.set()
    done.wait(20)


def test_chrome_lock_blocks_other_process_but_not_itself(tmp_path):
    profile = tmp_path / "chrome-profile"
    ctx = mp.get_context("spawn")
    ready, done = ctx.Event(), ctx.Event()
    p = ctx.Process(target=_hold, args=(profile, ready, done))
    p.start()
    try:
        assert ready.wait(20)

        async def attempt():
            async with chrome_lock.hold(profile, other="OPS", wait_s=0.1):
                pass

        with pytest.raises(chrome_lock.ChromeBusyError, match="OPS 正在使用"):
            asyncio.run(attempt())
    finally:
        done.set()
        p.join()
    assert chrome_lock.try_acquire(profile) and chrome_lock.try_acquire(profile)
    chrome_lock.release(profile)
    chrome_lock.release(profile)


def test_bootstrap_sections(studio):
    client, _ = studio
    core = client.get("/api/bootstrap?sections=core").json()
    assert "topics" in core and "materials" not in core and "deps" not in core
    assert set(client.get("/api/bootstrap?sections=library").json()) == {"kb", "materials"}
    assert {"topics", "materials", "deps", "projects"} <= set(client.get("/api/bootstrap").json())
    assert client.get("/api/bootstrap?sections=nope").status_code == 400
