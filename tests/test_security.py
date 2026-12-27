"""访问防护、密钥与云端计费权限。"""
import pytest
from fastapi.testclient import TestClient

from park_studio import app as app_mod, cloud_server, config, lite_client


@pytest.fixture
def local(tmp_path, monkeypatch):
    """像真实使用那样：浏览器从本机访问 127.0.0.1。"""
    monkeypatch.delenv("PARK_STUDIO_TRUSTED_HOSTS", raising=False)
    app = app_mod.create_app(tmp_path / "studio.db", start_proactive=False)
    return lambda host="127.0.0.1:8792", client="127.0.0.1": TestClient(
        app, base_url=f"http://{host}", client=(client, 50000)
    )


def test_same_origin_page_works(local):
    c = local()
    assert c.get("/api/health").status_code == 200
    assert c.put("/api/settings", json={"owner": "A"}, headers={"Origin": "http://127.0.0.1:8792"}).status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "http://127.0.0.1:9999", "null"])
def test_other_sites_cannot_read_or_write(local, origin):
    c = local()
    assert c.get("/api/bootstrap", headers={"Origin": origin}).status_code == 403
    r = c.put("/api/settings", json={"cutAgentCmd": "x"}, headers={"Origin": origin})
    assert r.status_code == 403
    assert "access-control-allow-origin" not in r.headers
    assert config.load_config()["cutAgentCmd"] == ""


def test_dns_rebinding_and_lan_devices_are_refused(local):
    assert local(host="evil.example").get("/api/bootstrap").status_code == 403
    assert local(host="192.168.1.5:8792", client="192.168.1.9").get("/api/bootstrap").status_code == 403
    # 局域网设备伪造 Host 也不行
    assert local(client="192.168.1.9").get("/api/bootstrap").status_code == 403
    # 手机接收页凭一次性令牌访问：放行到路由，由路由判断令牌
    assert local(host="192.168.1.5:8792", client="192.168.1.9").get("/handoff/wrong").status_code == 404


def test_secrets_are_write_only(local):
    c = local()
    r = c.put("/api/settings", json={"apiKey": "sk-secret", "feishuWebhook": "https://hook.example/1"})
    assert "sk-secret" not in r.text and r.json()["config"]["secretsSet"]["apiKey"] is True
    boot = c.get("/api/bootstrap").text
    assert "sk-secret" not in boot and "hook.example" not in boot
    c.put("/api/settings", json={"apiKey": "", "owner": "B"})
    assert config.load_config()["apiKey"] == "sk-secret"
    c.put("/api/settings", json={"apiKey": None})
    assert config.load_config()["apiKey"] == ""


def test_cloud_billing_needs_admin(tmp_path, monkeypatch):
    monkeypatch.delenv("PARK_CLOUD_ADMIN_TOKEN", raising=False)
    c = TestClient(cloud_server.create_cloud_app(tmp_path / "cloud.db"))
    auth = {"Authorization": "Bearer " + c.post("/cloud/api/auth/quick-trial", json={}).json()["token"]}
    body = {"plan": "lifetime", "addCredits": 99999}
    assert c.post("/cloud/api/billing/upgrade", json=body, headers=auth).status_code == 403
    monkeypatch.setenv("PARK_CLOUD_ADMIN_TOKEN", "right")
    for tok in ("", "wrong"):
        h = {**auth, "X-Admin-Token": tok}
        assert c.post("/cloud/api/billing/upgrade", json=body, headers=h).status_code == 403
        assert c.post("/cloud/api/partners", json={"code": "PARK", "name": "x"}, headers=h).status_code == 403
        assert c.get("/cloud/api/partners/PARK/stats", headers=h).status_code == 403
    assert c.get("/cloud/api/me", headers=auth).json()["user"]["plan"] == "free"


def test_hosted_lite_hides_other_visitors_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("PARK_STUDIO_PUBLIC_HOSTED", "1")
    c = TestClient(cloud_server.create_cloud_app(tmp_path / "cloud.db", with_lite=True))
    mine = c.post("/api/lite/projects", json={"title": "我的"}).json()["project"]["id"]
    c.post("/api/lite/projects", json={"title": "别人的"})
    assert c.get("/api/lite/projects").json()["projects"] == []
    assert c.get("/api/lite/status").json()["projects"] == []
    got = c.get("/api/lite/projects", headers={"X-Lite-Projects": mine}).json()["projects"]
    assert [p["title"] for p in got] == ["我的"]
    assert len(lite_client.list_projects()) == 2
