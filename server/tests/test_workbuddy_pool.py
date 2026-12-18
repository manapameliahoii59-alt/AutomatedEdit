"""WorkBuddy 凭据池 / 租约接口单元测试（服务端）。

覆盖实施报告 7.1 的 7 条验收点，并额外验证协议头与回退红线。
"""

import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.testclient import TestClient

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.database import Base
from app.deps import get_db
from app.models import User, WorkBuddyCredential
from app.routers import client as client_router
from app.services import workbuddy_pool as pool

ENCRYPTED_MESSAGE = pool.WB_ENCRYPTED_MESSAGE


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_env(monkeypatch, tmp_path):
    db_file = tmp_path / "workbuddy_pool_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(pool.settings, "secret_key", "unit-test-secret-key")
    pool.clear_token_cache()
    pool._REFRESH_LOCKS.clear()
    db = SessionLocal()
    user = User(
        username="audit@example.com",
        password_hash="hash",
        plain_password="pwd",
        role="user",
        is_active=True,
        enabled_tabs="video_download,content_audit",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    user_id = user.id
    db.close()
    yield {"engine": engine, "SessionLocal": SessionLocal, "user_id": user_id}
    pool.clear_token_cache()


@pytest.fixture()
def api_env(db_env, monkeypatch):
    app = FastAPI()
    SessionLocal = db_env["SessionLocal"]

    def override_get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    app.include_router(client_router.router)
    return app


def _make_request():
    from fastapi.security import HTTPAuthorizationCredentials

    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="dummy")


def _add_cred(
    db,
    *,
    account_id="cn:10001",
    domain="",
    uid="10001",
    nickname="测试号",
    access_token="access-token-1",
    refresh_token="refresh-token-1",
    expires_at=None,
    refresh_expires_at=None,
    priority=100,
    status="active",
    is_active=True,
    region=None,
):
    cred = WorkBuddyCredential(
        account_id=account_id,
        region=region or pool.region_of(domain),
        domain=domain,
        uid=uid,
        uin="",
        enterprise_id="",
        nickname=nickname,
        access_token_enc=pool.encrypt_token(access_token),
        refresh_token_enc=pool.encrypt_token(refresh_token),
        expires_at=expires_at or (pool.utcnow() + timedelta(hours=1)),
        refresh_expires_at=refresh_expires_at
        or (pool.utcnow() + timedelta(days=7)),
        priority=priority,
        is_active=is_active,
        status=status,
    )
    db.add(cred)
    db.commit()
    db.refresh(cred)
    return cred


# ---------------------------------------------------------------------------
# 1. 解析
# ---------------------------------------------------------------------------


def test_parse_51_nested_and_flat():
    nested = {
        "auth": {
            "accessToken": "at-nested",
            "refreshToken": "rt-nested",
            "expiresAt": 1790000000000,
            "refreshExpiresAt": 1800000000,
            "domain": "www.workbuddy.ai",
        },
        "account": {
            "uid": "u-1",
            "uin": "n-1",
            "enterpriseId": "ent-1",
            "nickname": "昵称A",
        },
    }
    parsed, errors = pool.parse_credentials_document(nested)
    assert not errors
    assert len(parsed) == 1
    item = parsed[0]
    assert item.account_id == "global:n-1"
    assert item.region == "global"
    assert item.access_token == "at-nested"
    assert item.refresh_token == "rt-nested"
    assert item.uid == "u-1"
    assert item.uin == "n-1"
    assert item.enterprise_id == "ent-1"
    assert item.nickname == "昵称A"
    # 毫秒时间戳归一化
    assert item.expires_at == pool.normalize_timestamp(1790000000000, force_ms=True)
    assert item.refresh_expires_at == pool.normalize_timestamp(1800000000)

    flat = {
        "accessToken": "at-flat",
        "refreshToken": "rt-flat",
        "expiresAt": 1790000000,
        "uid": "u-2",
        "domain": "workbuddy.cn",
    }
    parsed, errors = pool.parse_credentials_document(flat)
    assert not errors
    assert len(parsed) == 1
    assert parsed[0].region == "cn"
    assert parsed[0].account_id == "cn:u-2"


def test_parse_vault_single_account():
    vault = {
        "version": 1,
        "accountId": "305be67ca2de63bb6162669c",
        "auth": {
            "accessToken": "at-vault",
            "refreshToken": "rt-vault",
            "expiresAt": 1890000000,
            "domain": "",
        },
        "account": {"uid": "vault-uid", "nickname": "Vault 号"},
    }
    parsed, errors = pool.parse_credentials_document(vault)
    assert not errors
    assert len(parsed) == 1
    item = parsed[0]
    assert item.account_id == "cn:vault-uid"
    assert item.access_token == "at-vault"
    assert item.refresh_token == "rt-vault"
    assert item.expires_at == pool.normalize_timestamp(1890000000)


def test_parse_export_array_and_wrappers():
    records = [
        {
            "access_token": "at-1",
            "refresh_token": "rt-1",
            "uid": "uid-1",
            "nickname": "导出1",
            "domain": "codebuddy.ai",
            "expiresAt": 1790000000000,
            "refreshExpiresAt": 1800000000000,
            "auth_raw": '{"uin": "uin-1"}',
        },
        {
            "access_token": "at-2",
            "refresh_token": "rt-2",
            "uid": "uid-2",
            "domain": "copilot.tencent.com",
            "expiresAt": 1790000000,
        },
    ]
    for document in (records, {"accounts": records}, {"data": records}, {"records": records}):
        parsed, errors = pool.parse_credentials_document(document)
        assert not errors, errors
        assert len(parsed) == 2
        first, second = parsed
        assert first.region == "global"
        assert first.account_id == "global:uin-1"
        assert first.access_token == "at-1"
        assert first.refresh_token == "rt-1"
        assert first.uid == "uid-1"
        assert second.region == "cn"
        assert second.account_id == "cn:uid-2"
        assert second.expires_at == pool.normalize_timestamp(1790000000)


def test_parse_rejects_encrypted_credentials():
    encrypted = [
        {
            "auth": {
                "accessToken": {"$wbEncrypted": 1, "envelope": "AAAA"},
                "refreshToken": {"$wbEncrypted": 1, "envelope": "BBBB"},
            },
            "account": {"uid": "enc"},
        }
    ]
    parsed, errors = pool.parse_credentials_document(encrypted)
    assert parsed == []
    assert errors
    assert ENCRYPTED_MESSAGE in errors[0]


def test_import_encrypted_not_stored(db_env):
    Session = db_env["SessionLocal"]
    db = Session()
    result = pool.import_credentials(
        db,
        {
            "accounts": [
                {
                    "accessToken": {"$wbEncrypted": 1, "envelope": "x"},
                    "refreshToken": {"$wbEncrypted": 1, "envelope": "y"},
                    "uid": "enc-1",
                }
            ]
        },
    )
    assert result["encrypted_detected"] is True
    assert result["added"] == 0
    assert db.query(WorkBuddyCredential).count() == 0
    db.close()


def test_import_dedupe_and_force(db_env):
    Session = db_env["SessionLocal"]
    db = Session()
    old = pool.utcnow() - timedelta(hours=1)
    new = pool.utcnow() + timedelta(hours=3)
    doc_old = {
        "auth": {"accessToken": "at-old", "refreshToken": "rt-old", "expiresAt": old.timestamp()},
        "account": {"uid": "same"},
    }
    r1 = pool.import_credentials(db, doc_old)
    assert r1["added"] == 1

    # 新文件到期时间更晚 → 覆盖
    doc_new = {
        "auth": {"accessToken": "at-new", "refreshToken": "rt-new", "expiresAt": new.timestamp()},
        "account": {"uid": "same"},
    }
    r2 = pool.import_credentials(db, doc_new)
    assert r2["updated"] == 1
    row = db.query(WorkBuddyCredential).one()
    assert pool.decrypt_token(row.access_token_enc) == "at-new"
    assert pool.decrypt_token(row.refresh_token_enc) == "rt-new"

    # 更早到期且未勾选强制 → 跳过
    r3 = pool.import_credentials(db, doc_old)
    assert r3["skipped"] == 1
    db.refresh(row)
    assert pool.decrypt_token(row.access_token_enc) == "at-new"

    # 勾选强制 → 覆盖
    r4 = pool.import_credentials(db, doc_old, force=True)
    assert r4["updated"] == 1
    db.refresh(row)
    assert pool.decrypt_token(row.access_token_enc) == "at-old"
    db.close()


# ---------------------------------------------------------------------------
# 2. 加密落库 + 不下发 refresh_token
# ---------------------------------------------------------------------------


def test_credentials_stored_encrypted_and_lease_hides_refresh(db_env, api_env):
    Session = db_env["SessionLocal"]
    db = Session()
    cred = _add_cred(db, access_token="plain-access", refresh_token="super-secret-refresh")
    db.close()

    db = Session()
    stored = db.get(WorkBuddyCredential, cred.id)
    assert stored.access_token_enc != "plain-access"
    assert stored.refresh_token_enc != "super-secret-refresh"
    assert "super-secret-refresh" not in stored.refresh_token_enc
    assert pool.decrypt_token(stored.access_token_enc) == "plain-access"
    assert pool.decrypt_token(stored.refresh_token_enc) == "super-secret-refresh"
    db.close()

    def override_user():
        s = Session()
        try:
            return s.get(User, db_env["user_id"])
        finally:
            s.close()

    from app.deps import get_current_user

    api_env.dependency_overrides[get_current_user] = override_user
    with TestClient(api_env, raise_server_exceptions=True) as client:
        resp = client.get("/api/client/workbuddy/lease")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["credential_id"] == cred.id
        assert data["access_token"] == "plain-access"
        assert data["model"] == "deepseek-v4.1-flash"
        assert "refresh_token" not in data
        assert "super-secret-refresh" not in resp.text
        assert "refresh_token_enc" not in resp.text
        assert "refreshToken" not in data


def test_refresh_headers_only_on_refresh_endpoint():
    cred = WorkBuddyCredential(
        id=1,
        account_id="cn:1",
        region="cn",
        domain="",
        uid="u1",
        enterprise_id="ent-9",
        access_token_enc="",
        refresh_token_enc="",
    )
    headers = pool.refresh_headers(cred, "rt-value")
    assert headers["X-Refresh-Token"] == "rt-value"
    assert headers["X-Auth-Refresh-Source"] == "workbuddy"
    assert headers["X-Enterprise-Id"] == "ent-9"
    assert headers["Origin"] == "https://www.codebuddy.cn"
    assert headers["Referer"] == "https://www.codebuddy.cn/"
    assert headers["User-Agent"] == "CLI/2.63.2 CodeBuddy/2.63.2"

    chat = pool.chat_headers(
        access_token="at",
        region="cn",
        domain="",
        uid="u1",
        enterprise_id="",
    )
    assert "X-Refresh-Token" not in chat
    assert chat["X-Product"] == "WorkBuddy"
    assert chat["X-IDE-Name"] == "WorkBuddy"
    assert chat["X-IDE-Type"] == "WorkBuddy"
    assert chat["X-Agent-Purpose"] == "conversation"
    assert chat["X-CodeBuddy-Request"] == "1"
    assert chat["Accept-Language"] == "zh-CN"
    assert "X-User-Id" in chat and "X-No-User-Id" not in chat
    assert chat["X-No-Enterprise-Id"] == "1"
    assert chat["X-Machine-ID"]
    assert chat["X-Session-ID"]

    global_chat = pool.chat_headers(
        access_token="at",
        region="global",
        domain="codebuddy.ai",
        uid="",
        enterprise_id="",
    )
    assert global_chat["Origin"] == "https://www.codebuddy.ai"
    assert global_chat["Accept-Language"] == "en-US"
    assert global_chat["X-No-User-Id"] == "1"


def test_gateway_routing():
    assert pool.gateway_for("www.workbuddy.ai")[0] == "https://www.workbuddy.ai"
    assert pool.gateway_for("workbuddy.ai")[0] == "https://www.workbuddy.ai"
    assert pool.gateway_for("codebuddy.ai")[0] == "https://www.codebuddy.ai"
    assert pool.gateway_for("")[0] == "https://copilot.tencent.com"
    assert pool.gateway_for("workbuddy.cn")[0] == "https://copilot.tencent.com"
    assert pool.gateway_for("copilot.tencent.com")[0] == "https://copilot.tencent.com"
    assert pool.region_of("") == "cn"
    assert pool.region_of("WWW.WORKBUDDY.AI") == "global"
    assert pool.region_of("codebuddy.cn") == "cn"


# ---------------------------------------------------------------------------
# 3. 单飞刷新
# ---------------------------------------------------------------------------


def test_single_flight_refresh_on_lease(db_env, monkeypatch):
    Session = db_env["SessionLocal"]
    db = Session()
    # 临期 token（<5min）触发刷新
    cred = _add_cred(
        db,
        access_token="expiring-access",
        refresh_token="rt",
        expires_at=pool.utcnow() + timedelta(seconds=60),
        refresh_expires_at=pool.utcnow() + timedelta(days=5),
    )
    cred_id = cred.id
    db.close()

    calls = []
    started = threading.Event()
    release = threading.Event()

    def fake_post_refresh(credential, refresh_token):
        calls.append(refresh_token)
        started.set()
        # 让第一个刷新请求停留，确保其他线程在锁上等待
        release.wait(timeout=1.0)
        return {
            "access_token": "fresh-access",
            "refresh_token": "fresh-refresh",
            "expires_in": 3600,
            "refresh_expires_in": 7200,
            "domain": "",
        }

    monkeypatch.setattr(pool, "post_refresh", fake_post_refresh)

    results = []
    errors = []

    def worker():
        session = Session()
        try:
            lease = pool.lease_credential(session)
            results.append(lease)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    assert started.wait(timeout=2.0)
    time.sleep(0.15)
    release.set()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors, errors
    assert len(results) == 6
    assert len(calls) == 1
    assert all(item["access_token"] == "fresh-access" for item in results)

    db = Session()
    stored = db.get(WorkBuddyCredential, cred_id)
    assert pool.decrypt_token(stored.access_token_enc) == "fresh-access"
    assert pool.decrypt_token(stored.refresh_token_enc) == "fresh-refresh"
    db.close()


def test_refresh_failure_marks_expired_and_switches(db_env, monkeypatch):
    Session = db_env["SessionLocal"]
    db = Session()
    bad = _add_cred(
        db,
        account_id="cn:bad",
        uid="bad",
        access_token="bad-access",
        refresh_token="bad-rt",
        expires_at=pool.utcnow() + timedelta(seconds=30),
        refresh_expires_at=pool.utcnow() + timedelta(days=5),
        priority=1,
    )
    good = _add_cred(
        db,
        account_id="cn:good",
        uid="good",
        access_token="good-access",
        refresh_token="good-rt",
        priority=2,
    )
    bad_id = bad.id
    good_id = good.id
    db.close()

    def fake_post_refresh(credential, refresh_token):
        raise pool.WorkBuddyRefreshError("refresh rejected")

    monkeypatch.setattr(pool, "post_refresh", fake_post_refresh)

    db = Session()
    lease = pool.lease_credential(db)
    assert lease["credential_id"] == good_id
    assert lease["access_token"] == "good-access"
    bad_row = db.get(WorkBuddyCredential, bad_id)
    assert bad_row.status == "expired"
    assert "refresh rejected" in bad_row.last_error
    db.close()


# ---------------------------------------------------------------------------
# 4. 异常上报状态机
# ---------------------------------------------------------------------------


def test_report_credits_exhausted_cooldown_and_switch(db_env):
    Session = db_env["SessionLocal"]
    db = Session()
    first = _add_cred(
        db, account_id="cn:1", uid="1", access_token="a1", refresh_token="r1", priority=1
    )
    second = _add_cred(
        db, account_id="cn:2", uid="2", access_token="a2", refresh_token="r2", priority=2
    )
    first_id, second_id = first.id, second.id
    db.close()

    db = Session()
    lease = pool.report_issue(
        db, credential_id=first_id, reason="credits_exhausted", upstream_code="14018"
    )
    assert lease["credential_id"] == second_id
    assert lease["access_token"] == "a2"
    first_row = db.get(WorkBuddyCredential, first_id)
    assert first_row.status == "cooldown"
    assert first_row.cooldown_until is not None
    assert first_row.cooldown_until > pool.utcnow() + timedelta(hours=5)
    db.close()


def test_report_account_restricted_disables_and_switches(db_env):
    Session = db_env["SessionLocal"]
    db = Session()
    first = _add_cred(
        db, account_id="cn:1", uid="1", access_token="a1", refresh_token="r1", priority=1
    )
    second = _add_cred(
        db, account_id="cn:2", uid="2", access_token="a2", refresh_token="r2", priority=2
    )
    first_id, second_id = first.id, second.id
    db.close()

    db = Session()
    lease = pool.report_issue(
        db,
        credential_id=first_id,
        reason="account_restricted",
        upstream_code="11140",
        detail="账号存在异常行为",
    )
    assert lease["credential_id"] == second_id
    first_row = db.get(WorkBuddyCredential, first_id)
    assert first_row.status == "disabled"
    assert first_row.cooldown_until is None
    # 已禁用账号不会再次被租借
    db.close()
    db = Session()
    with pytest.raises(pool.WorkBuddyPoolUnavailable):
        pool.report_issue(
            db, credential_id=second_id, reason="rate_limited", upstream_code="14003"
        )
    db.close()


def test_report_rate_limited_cooldown_5min(db_env):
    Session = db_env["SessionLocal"]
    db = Session()
    first = _add_cred(
        db, account_id="cn:1", uid="1", access_token="a1", refresh_token="r1", priority=1
    )
    second = _add_cred(
        db, account_id="cn:2", uid="2", access_token="a2", refresh_token="r2", priority=2
    )
    first_id, second_id = first.id, second.id
    db.close()
    db = Session()
    lease = pool.report_issue(
        db, credential_id=first_id, reason="rate_limited", upstream_code="14003"
    )
    assert lease["credential_id"] == second_id
    first_row = db.get(WorkBuddyCredential, first_id)
    assert first_row.status == "cooldown"
    delta = first_row.cooldown_until - pool.utcnow()
    assert timedelta(minutes=4) < delta <= timedelta(minutes=6)
    db.close()


def test_report_auth_expired_refreshes_same_account(db_env, monkeypatch):
    Session = db_env["SessionLocal"]
    db = Session()
    cred = _add_cred(
        db, account_id="cn:1", uid="1", access_token="old", refresh_token="rt"
    )
    cred_id = cred.id
    db.close()
    called = []

    def fake_post_refresh(credential, refresh_token):
        called.append(refresh_token)
        return {"access_token": "new-token", "expires_in": 3600}

    monkeypatch.setattr(pool, "post_refresh", fake_post_refresh)
    db = Session()
    lease = pool.report_issue(db, credential_id=cred_id, reason="auth_expired")
    assert lease["credential_id"] == cred_id
    assert lease["access_token"] == "new-token"
    assert called == ["rt"]
    row = db.get(WorkBuddyCredential, cred_id)
    assert row.status == "active"
    db.close()


# ---------------------------------------------------------------------------
# 5. 全池不可用 → 503
# ---------------------------------------------------------------------------


def test_pool_unavailable_returns_503(db_env, api_env):
    from app.deps import get_current_user

    Session = db_env["SessionLocal"]

    def override_user():
        s = Session()
        try:
            return s.get(User, db_env["user_id"])
        finally:
            s.close()

    api_env.dependency_overrides[get_current_user] = override_user
    with TestClient(api_env, raise_server_exceptions=True) as client:
        resp = client.get("/api/client/workbuddy/lease")
        assert resp.status_code == 503
        assert "WorkBuddy 检测服务当前不可用" in resp.json()["detail"]

        resp2 = client.post(
            "/api/client/workbuddy/report_issue",
            json={"credential_id": 999, "reason": "auth_expired", "upstream_code": "401"},
        )
        assert resp2.status_code == 503
        assert "WorkBuddy 检测服务当前不可用" in resp2.json()["detail"]


def test_pool_only_dead_accounts_returns_503(db_env, api_env):
    from app.deps import get_current_user

    Session = db_env["SessionLocal"]
    db = Session()
    _add_cred(
        db,
        account_id="cn:dead",
        uid="dead",
        access_token="a",
        refresh_token="r",
        status="disabled",
    )
    db.close()

    def override_user():
        s = Session()
        try:
            return s.get(User, db_env["user_id"])
        finally:
            s.close()

    api_env.dependency_overrides[get_current_user] = override_user
    with TestClient(api_env, raise_server_exceptions=True) as client:
        resp = client.get("/api/client/workbuddy/lease")
        assert resp.status_code == 503


def test_no_fallback_to_official_deepseek_keys(db_env, api_env, monkeypatch):
    """红线：全池不可用时不得读取或回落到官方 DeepSeek / DashScope 配置。"""
    from app.deps import get_current_user
    from app.services import plan_secrets

    Session = db_env["SessionLocal"]

    def forbidden(*args, **kwargs):
        raise AssertionError("不得读取其他渠道密钥")

    monkeypatch.setattr(plan_secrets, "resolve_plan_llm_config", forbidden)
    monkeypatch.setattr(plan_secrets, "ensure_user_secret", forbidden)

    def override_user():
        s = Session()
        try:
            return s.get(User, db_env["user_id"])
        finally:
            s.close()

    api_env.dependency_overrides[get_current_user] = override_user
    with TestClient(api_env, raise_server_exceptions=True) as client:
        resp = client.get("/api/client/workbuddy/lease")
        assert resp.status_code == 503


# ---------------------------------------------------------------------------
# 6. 权限校验
# ---------------------------------------------------------------------------


def test_lease_forbidden_without_content_audit_tab(db_env, api_env):
    from app.deps import get_current_user

    Session = db_env["SessionLocal"]
    db = Session()
    user = db.get(User, db_env["user_id"])
    user.enabled_tabs = "video_download,clip_edit"
    db.commit()
    db.close()

    def override_user():
        s = Session()
        try:
            return s.get(User, db_env["user_id"])
        finally:
            s.close()

    api_env.dependency_overrides[get_current_user] = override_user
    with TestClient(api_env, raise_server_exceptions=True) as client:
        resp = client.get("/api/client/workbuddy/lease")
        assert resp.status_code == 403
        resp2 = client.post(
            "/api/client/workbuddy/report_issue",
            json={"credential_id": 1, "reason": "auth_expired"},
        )
        assert resp2.status_code == 403


# ---------------------------------------------------------------------------
# 7. 管理后台页面与上传
# ---------------------------------------------------------------------------


@pytest.fixture()
def admin_client(db_env, monkeypatch):
    from app.admin_panel import setup_admin
    from app.config import settings

    monkeypatch.setattr("app.admin_panel.engine", db_env["engine"])
    app = FastAPI()
    setup_admin(app)
    with TestClient(app, raise_server_exceptions=True) as client:
        login = client.post(
            "/admin/login",
            data={
                "username": settings.admin_username,
                "password": settings.admin_password,
            },
            follow_redirects=False,
        )
        assert login.status_code == 302
        yield client


def test_admin_workbuddy_page_and_nav(admin_client):
    resp = admin_client.get("/admin/workbuddy")
    assert resp.status_code == 200
    assert "WorkBuddy 凭据池" in resp.text
    assert "deepseek-v4.1-flash" in resp.text
    assert "/admin/workbuddy/upload" in resp.text
    # 导航包含入口
    nav_resp = admin_client.get("/admin/users")
    assert "WorkBuddy 凭据" in nav_resp.text


def test_admin_workbuddy_upload_and_encrypted_rejection(admin_client, db_env):
    import json

    payload = {
        "auth": {
            "accessToken": "at-upload",
            "refreshToken": "rt-upload",
            "expiresAt": 1890000000000,
            "domain": "",
        },
        "account": {"uid": "up-1", "nickname": "上传号"},
    }
    resp = admin_client.post(
        "/admin/workbuddy/upload",
        files={"file": ("wb.json", json.dumps(payload).encode(), "application/json")},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "msg=" in resp.headers["location"]

    Session = db_env["SessionLocal"]
    db = Session()
    row = db.query(WorkBuddyCredential).one()
    assert pool.decrypt_token(row.access_token_enc) == "at-upload"
    assert pool.decrypt_token(row.refresh_token_enc) == "rt-upload"
    db.close()

    # 5.6+ 加密格式被拒绝
    encrypted = {
        "accounts": [
            {
                "accessToken": {"$wbEncrypted": 1, "envelope": "zz"},
                "refreshToken": {"$wbEncrypted": 1, "envelope": "yy"},
                "uid": "enc",
            }
        ]
    }
    resp2 = admin_client.post(
        "/admin/workbuddy/upload",
        files={"file": ("wb56.json", json.dumps(encrypted).encode(), "application/json")},
        follow_redirects=False,
    )
    assert resp2.status_code == 302
    assert "error=" in resp2.headers["location"]
    from urllib.parse import unquote

    assert "5.6+" in unquote(resp2.headers["location"])
    db = Session()
    assert db.query(WorkBuddyCredential).count() == 1
    db.close()


def test_admin_user_edit_content_audit_tab(admin_client):
    resp = admin_client.get("/admin/user/edit/1")
    assert resp.status_code == 200
    assert 'id="tab_content_audit"' in resp.text
    # 夹具用户已开通 content_audit；另建一个未开通用户验证默认不勾选
    from app.models import User as _User

    engine = db_env_engine = None
    import app.admin_panel as ap
    from sqlalchemy.orm import sessionmaker as _sessionmaker

    Session = _sessionmaker(bind=ap.engine)
    s = Session()
    plain = _User(
        username="plain@example.com",
        password_hash="hash",
        plain_password="pwd",
        role="user",
        is_active=True,
        enabled_tabs="video_download,clip_edit",
    )
    s.add(plain)
    s.commit()
    plain_id = plain.id
    s.close()
    plain_resp = admin_client.get(f"/admin/user/edit/{plain_id}")
    assert plain_resp.status_code == 200
    assert 'name="tab_content_audit" value="y" checked' not in plain_resp.text

    save = admin_client.post(
        "/admin/user/edit/1",
        data={
            "username": "audit@example.com",
            "role": "user",
            "tabs_submitted": "1",
            "tab_content_audit": "y",
            "save": "Save",
        },
        follow_redirects=False,
    )
    assert save.status_code == 302
    resp2 = admin_client.get("/admin/user/edit/1")
    assert 'name="tab_content_audit" value="y" checked' in resp2.text


def test_admin_workbuddy_actions(admin_client, db_env):
    Session = db_env["SessionLocal"]
    db = Session()
    cred = _add_cred(db, access_token="at", refresh_token="rt")
    cred_id = cred.id
    db.close()

    # 测试连通性：打桩 probe
    import app.services.workbuddy_pool as wp

    orig = wp.probe_chat
    wp.probe_chat = lambda credential, access_token: (True, "ok", 12)
    try:
        resp = admin_client.post(
            f"/admin/workbuddy/{cred_id}/test", follow_redirects=False
        )
        assert resp.status_code == 302
        assert "msg=" in resp.headers["location"]
    finally:
        wp.probe_chat = orig

    # 禁用 / 启用
    admin_client.post(
        f"/admin/workbuddy/{cred_id}/toggle",
        data={"action": "disable"},
        follow_redirects=False,
    )
    db = Session()
    assert db.get(WorkBuddyCredential, cred_id).is_active is False
    db.close()
    admin_client.post(
        f"/admin/workbuddy/{cred_id}/toggle",
        data={"action": "enable"},
        follow_redirects=False,
    )
    db = Session()
    assert db.get(WorkBuddyCredential, cred_id).is_active is True
    db.close()

    # 删除
    admin_client.post(f"/admin/workbuddy/{cred_id}/delete", follow_redirects=False)
    db = Session()
    assert db.get(WorkBuddyCredential, cred_id) is None
    db.close()
