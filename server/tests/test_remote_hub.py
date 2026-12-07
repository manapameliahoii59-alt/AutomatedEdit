import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.auth import create_access_token, hash_password
from app.database import Base, get_db
from app.models import User
from app.routers import auth as auth_router
from app.routers import remote as remote_router
from app.services.remote_hub import remote_hub


@pytest.fixture()
def remote_client(monkeypatch):
    remote_hub.reset()
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)

    with TestingSession() as db:
        user = User(
            id=1,
            username="editor_demo",
            password_hash=hash_password("secret123"),
            plain_password="secret123",
            role="user",
            is_active=True,
            token_version=1,
            mobile_token_version=1,
        )
        db.add(user)
        db.commit()

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    test_app = FastAPI()
    test_app.include_router(auth_router.router)
    test_app.include_router(remote_router.router)
    test_app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(remote_router, "SessionLocal", TestingSession)

    desktop_token = create_access_token(1, "editor_demo", "user", token_version=1)
    with TestClient(test_app) as client:
        yield client, desktop_token, TestingSession

    test_app.dependency_overrides.clear()
    remote_hub.reset()


def test_pair_exchange_does_not_kick_desktop_and_supports_ws_relay(remote_client):
    client, desktop_token, TestingSession = remote_client
    headers = {"Authorization": f"Bearer {desktop_token}", "X-Client-Version": "9.9.9"}

    # 1. 桌面端申请配对码
    r = client.post(
        "/api/remote/pair-code",
        json={"machine_id": "pc-001", "machine_name": "测试剪辑机"},
        headers=headers,
    )
    assert r.status_code == 200
    pair_data = r.json()
    assert len(pair_data["code"]) == 6
    assert f"code={pair_data['code']}" in pair_data["pair_url"]

    # 2. 手机端凭配对码换取独立 mobile token
    r2 = client.post("/api/remote/pair-exchange", json={"code": pair_data["code"]})
    assert r2.status_code == 200
    mobile_data = r2.json()
    mobile_token = mobile_data["access_token"]
    assert mobile_data["username"] == "editor_demo"
    assert mobile_data["machine_id"] == "pc-001"

    # 配对码一次性消费，再次使用应失败
    r2_dup = client.post("/api/remote/pair-exchange", json={"code": pair_data["code"]})
    assert r2_dup.status_code == 400

    # 3. 验证桌面端 token_version 未被改变，桌面端不会被踢下线
    with TestingSession() as db:
        u = db.get(User, 1)
        assert u.token_version == 1
    me_desktop = client.get("/api/auth/me", headers=headers)
    assert me_desktop.status_code == 200

    # 4. 手机端与桌面端均可获取 ICE 服务器列表
    ice_m = client.get("/api/remote/ice-servers", headers={"Authorization": f"Bearer {mobile_token}"})
    ice_d = client.get("/api/remote/ice-servers", headers=headers)
    assert ice_m.status_code == 200 and len(ice_m.json()["iceServers"]) >= 1
    assert ice_d.status_code == 200 and len(ice_d.json()["iceServers"]) >= 1

    # 5. 桌面端与手机端建立 WebSocket 双向转发
    with client.websocket_connect(
        f"/ws/remote/desktop?token={desktop_token}&machine_id=pc-001&machine_name=测试剪辑机"
    ) as ws_desktop:
        with client.websocket_connect(f"/ws/remote/mobile?token={mobile_token}") as ws_mobile:
            presence = ws_mobile.receive_json()
            assert presence["type"] == "event.desktop_status"
            assert presence["payload"]["online"] is True
            assert presence["payload"]["machine_name"] == "测试剪辑机"

            mc = ws_desktop.receive_json()
            assert mc["type"] == "event.mobile_count"
            assert mc["payload"]["count"] == 1

            ws_mobile.send_json({"type": "cmd.search_drama", "req_id": "r1", "payload": {"keyword": "逆袭"}})
            got_cmd = ws_desktop.receive_json()
            assert got_cmd["type"] == "cmd.search_drama"
            assert got_cmd["req_id"] == "r1"
            sid = got_cmd["mobile_session_id"]
            assert sid

            ws_desktop.send_json({
                "type": "resp.search_drama",
                "req_id": "r1",
                "mobile_session_id": sid,
                "payload": {"items": [{"book_id": "123", "series_name": "逆袭之王"}]},
            })
            got_resp = ws_mobile.receive_json()
            assert got_resp["type"] == "resp.search_drama"
            assert got_resp["payload"]["items"][0]["book_id"] == "123"


def test_revoke_mobiles_invalidates_mobile_token(remote_client):
    client, desktop_token, _ = remote_client
    headers = {"Authorization": f"Bearer {desktop_token}", "X-Client-Version": "9.9.9"}

    code = client.post("/api/remote/pair-code", json={}, headers=headers).json()["code"]
    mobile_token = client.post("/api/remote/pair-exchange", json={"code": code}).json()["access_token"]

    ok = client.get("/api/remote/me", headers={"Authorization": f"Bearer {mobile_token}"})
    assert ok.status_code == 200

    rev = client.post("/api/remote/revoke-mobiles", headers=headers)
    assert rev.status_code == 200

    denied = client.get("/api/remote/me", headers={"Authorization": f"Bearer {mobile_token}"})
    assert denied.status_code == 401


def test_mobile_password_login_allows_one_pc_and_one_mobile_and_kicks_old_mobile(remote_client):
    client, desktop_token, TestingSession = remote_client
    pc_headers = {"Authorization": f"Bearer {desktop_token}", "X-Client-Version": "9.9.9"}

    # 1. 第一台手机直接用账号密码登录，无需电脑扫码
    m1_resp = client.post(
        "/api/remote/mobile-login",
        json={"username": "editor_demo", "password": "secret123"},
    )
    assert m1_resp.status_code == 200
    m1_token = m1_resp.json()["access_token"]

    # PC 端 token_version 不受影响，依然正常在线（1 PC + 1 Mobile）
    assert client.get("/api/auth/me", headers=pc_headers).status_code == 200
    assert client.get("/api/remote/me", headers={"Authorization": f"Bearer {m1_token}"}).status_code == 200

    # 2. 第二台手机登录同一账号 -> 踢掉第一台手机，但 PC 端依然不受影响
    m2_resp = client.post(
        "/api/remote/mobile-login",
        json={"username": "editor_demo", "password": "secret123"},
    )
    assert m2_resp.status_code == 200
    m2_token = m2_resp.json()["access_token"]

    # 第一台手机立即失效（401），第二台手机有效（200），PC 端依然有效（200）
    assert client.get("/api/remote/me", headers={"Authorization": f"Bearer {m1_token}"}).status_code == 401
    assert client.get("/api/remote/me", headers={"Authorization": f"Bearer {m2_token}"}).status_code == 200
    assert client.get("/api/auth/me", headers=pc_headers).status_code == 200

    with TestingSession() as db:
        u = db.get(User, 1)
        assert u.token_version == 1
        assert u.mobile_token_version == 3


def test_resolve_public_origin_replaces_loopback_with_lan_ip(monkeypatch):
    from types import SimpleNamespace
    from app.routers import remote as remote_router

    monkeypatch.setattr(remote_router.settings, "public_base_url", "")
    monkeypatch.setattr(remote_router, "_detect_lan_ipv4", lambda: "192.168.31.32")

    req_local = SimpleNamespace(base_url="http://127.0.0.1:8000/")
    assert remote_router._resolve_public_origin(req_local) == "http://192.168.31.32:8000"

    req_domain = SimpleNamespace(base_url="https://api.example.com/")
    assert remote_router._resolve_public_origin(req_domain) == "https://api.example.com"


def test_score_lan_ipv4_prefers_real_lan_over_virtual_and_tun():
    from app.routers.remote import _score_lan_ipv4

    assert _score_lan_ipv4("127.0.0.1") is None
    assert _score_lan_ipv4("198.18.0.1") is None
    assert _score_lan_ipv4("192.168.31.32") > _score_lan_ipv4("172.26.224.1")
    assert _score_lan_ipv4("192.168.31.32") > _score_lan_ipv4("192.168.56.1")
