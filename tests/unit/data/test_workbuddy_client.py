"""桌面端 WorkBuddy 推理客户端单元测试（实施报告 7.2 第 1 组）。"""

import json
import time

import pytest
import requests

from app.data.api.api import ApiError
from app.data.services.workbuddy_client import (
    POOL_UNAVAILABLE_MESSAGE,
    WORKBUDDY_MODEL,
    WorkBuddyClient,
    WorkBuddyRequestError,
    WorkBuddyUnavailableError,
    build_chat_headers,
    build_chat_payload,
    classify_error,
    derive_device_id,
    gateway_for,
    parse_sse_lines,
    region_of,
)

SALT = "a" * 64


class FakeResponse:
    def __init__(self, status_code=200, body_lines=None, json_body=None):
        self.status_code = status_code
        self._lines = body_lines or []
        self._json_body = json_body
        self.closed = False

    @property
    def text(self):
        if self._json_body is not None:
            return json.dumps(self._json_body)
        return "\n".join(
            line.decode("utf-8") if isinstance(line, bytes) else str(line)
            for line in self._lines
        )

    def iter_lines(self, decode_unicode=False):
        return iter(self._lines)

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.posts = []

    def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        if not self._responses:
            raise AssertionError("没有预设的 FakeResponse")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FakeApi:
    def __init__(self, lease=None, report_error=None, report_result=None):
        self.lease = lease
        self.report_error = report_error
        self.report_result = report_result
        self.lease_calls = 0
        self.report_calls = []

    def lease_workbuddy_credential(self):
        self.lease_calls += 1
        if isinstance(self.lease, Exception):
            raise self.lease
        return dict(self.lease or {})

    def report_workbuddy_issue(self, credential_id, reason, upstream_code="", detail=""):
        self.report_calls.append(
            {
                "credential_id": credential_id,
                "reason": reason,
                "upstream_code": upstream_code,
                "detail": detail,
            }
        )
        if isinstance(self.report_error, Exception):
            raise self.report_error
        return dict(self.report_result or {})


def _lease_dict(**overrides):
    base = {
        "credential_id": 7,
        "access_token": "at-leased",
        "region": "cn",
        "domain": "",
        "uid": "uid-1",
        "enterprise_id": "",
        "expires_at": time.time() + 3600,
        "model": WORKBUDDY_MODEL,
    }
    base.update(overrides)
    return base


def _sse(*chunks):
    lines = []
    for chunk in chunks:
        payload = {"choices": [{"delta": {"content": chunk}}]}
        lines.append(b"data: " + json.dumps(payload).encode("utf-8"))
    lines.append(b"data: [DONE]")
    return lines


def _client(lease=None, responses=None, report_result=None, report_error=None):
    api = FakeApi(lease=lease or _lease_dict(), report_result=report_result, report_error=report_error)
    session = FakeSession(responses or [])
    client = WorkBuddyClient(
        api_provider=lambda: api,
        session_factory=lambda: session,
        device_salt=SALT,
        sleep_fn=lambda _sec: None,
    )
    return client, api, session


# ---------------------------------------------------------------------------
# 1. 请求头 / 请求体
# ---------------------------------------------------------------------------


def test_chat_headers_and_payload_for_workbuddy():
    headers = build_chat_headers(
        access_token="at",
        region="cn",
        domain="",
        uid="uid-1",
        enterprise_id="",
        device_salt=SALT,
    )
    assert headers["Authorization"] == "Bearer at"
    assert headers["User-Agent"] == "CLI/2.63.2 CodeBuddy/2.63.2"
    assert headers["X-Product"] == "WorkBuddy"
    assert headers["X-IDE-Name"] == "WorkBuddy"
    assert headers["X-IDE-Type"] == "WorkBuddy"
    assert headers["X-IDE-Version"] == "5.8.3"
    assert headers["X-Agent-Purpose"] == "conversation"
    assert headers["X-CodeBuddy-Request"] == "1"
    assert headers["Accept-Language"] == "zh-CN"
    assert headers["Origin"] == "https://www.codebuddy.cn"
    assert headers["Referer"] == "https://www.codebuddy.cn/"
    assert headers["X-User-Id"] == "uid-1"
    assert "X-No-User-Id" not in headers
    assert headers["X-No-Enterprise-Id"] == "1"
    assert headers["X-No-Department-Info"] == "1"
    for key in (
        "X-Conversation-ID",
        "X-Conversation-Request-ID",
        "X-Conversation-Message-ID",
        "X-Root-Request-ID",
    ):
        assert headers.get(key)
    assert headers["X-Root-Request-ID"] == headers["X-Conversation-Request-ID"]
    assert "X-Refresh-Token" not in headers
    assert headers["X-Machine-ID"] == derive_device_id("uid-1", "machine", SALT)
    assert headers["X-Session-ID"] == derive_device_id("uid-1", "session", SALT)

    # global 区域：Origin/Referer/接受语言跟随域
    global_headers = build_chat_headers(
        access_token="at",
        region="global",
        domain="codebuddy.ai",
        uid="",
        enterprise_id="ent-1",
        device_salt=SALT,
    )
    assert global_headers["Origin"] == "https://www.codebuddy.ai"
    assert global_headers["Referer"] == "https://www.codebuddy.ai/"
    assert global_headers["Accept-Language"] == "en-US"
    assert global_headers["X-No-User-Id"] == "1"
    assert global_headers["X-Enterprise-Id"] == "ent-1"
    assert "X-Refresh-Token" not in global_headers
    # uid 为空时不派生设备头
    assert "X-Machine-ID" not in global_headers

    payload = build_chat_payload(
        model=WORKBUDDY_MODEL,
        image_data_urls=["data:image/jpeg;base64,AAAA"],
        prompt_text="检测图片",
        system_prompt="你是违规画面检测器",
    )
    assert payload["model"] == "deepseek-v4.1-flash"
    assert payload["stream"] is True
    assert payload["temperature"] == 0.1
    assert payload["messages"][0] == {"role": "system", "content": "你是违规画面检测器"}
    content = payload["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "检测图片"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    with pytest.raises(Exception):
        build_chat_payload(
            model="deepseek-chat",
            image_data_urls=[],
            prompt_text="x",
            system_prompt="y",
        )


def test_chat_request_goes_to_workbuddy_only_with_required_fields():
    client, api, session = _client(responses=[FakeResponse(200, _sse("OK"))])
    result = client.chat_vision(
        image_data_urls=["data:image/jpeg;base64,AAAA"],
        prompt_text="检测",
        system_prompt="系统提示",
    )
    assert result == "OK"
    assert len(session.posts) == 1
    post = session.posts[0]
    assert post["url"] == "https://copilot.tencent.com/v2/chat/completions"
    assert "X-Refresh-Token" not in post["headers"]
    body = post["json"]
    assert body["stream"] is True
    assert body["model"] == "deepseek-v4.1-flash"
    assert body["messages"][0]["role"] == "system"
    assert "deepseek.com" not in post["url"]
    assert api.lease_calls == 1
    assert api.report_calls == []


# ---------------------------------------------------------------------------
# 2. SSE 解析与错误码分类
# ---------------------------------------------------------------------------


def test_parse_sse_aggregates_content_and_ignores_reasoning():
    lines = [
        b": keep-alive",
        b"data: " + json.dumps({"choices": [{"delta": {"reasoning_content": "thinking"}}]}).encode(),
        b"data: " + json.dumps({"choices": [{"delta": {"content": "{\"has_violation\":"}}]}).encode(),
        b"data: " + json.dumps({"choices": [{"delta": {"content": "false}"}}]}).encode(),
        b"data: [DONE]",
        b"data: " + json.dumps({"choices": [{"delta": {"content": "AFTER-DONE"}}]}).encode(),
    ]
    text = parse_sse_lines(lines)
    assert text == '{"has_violation":false}'
    # 无 transport 的 SSE 行/合法 JSON 直接返回
    assert parse_sse_lines(["{\"choices\":[{\"delta\":{\"content\":\"x\"}}]}", "data: [DONE]"]) == "x"


def test_classify_error_matrix():
    assert classify_error(http_status=401) == "auth_expired"
    assert classify_error(code="12153") == "auth_expired"
    assert classify_error(message="Offline user session not found") == "auth_expired"
    assert classify_error(code="14018") == "credits_exhausted"
    assert classify_error(message="积分不足") == "credits_exhausted"
    assert classify_error(message="credits exhausted") == "credits_exhausted"
    assert classify_error(code="14003") == "rate_limit"
    assert classify_error(http_status=429) == "rate_limit"
    assert classify_error(code="11140", message="账号存在异常行为") == "account_restricted"
    assert (
        classify_error(code="11140", message="restricted due to unusual activity")
        == "account_restricted"
    )
    assert classify_error(code="11140", message="blocked by security policy") == "policy_reject"
    assert classify_error(code="11128") == "upstream_incompatible"
    assert classify_error(code="11102") == "upstream_incompatible"
    assert classify_error(http_status=500) == "upstream_error"


def test_credits_exhausted_reports_and_reroutes():
    client, api, session = _client(
        responses=[
            FakeResponse(200, [b"data: " + json.dumps({"code": 14018, "msg": "积分不足"}).encode()]),
            FakeResponse(200, _sse("OK-2")),
        ],
        report_result=_lease_dict(credential_id=8, access_token="at-new"),
    )
    result = client.chat_vision(
        image_data_urls=["data:image/jpeg;base64,AAAA"],
        prompt_text="p",
        system_prompt="s",
    )
    assert result == "OK-2"
    assert api.report_calls[0]["reason"] == "credits_exhausted"
    assert api.report_calls[0]["upstream_code"] == "14018"
    assert len(session.posts) == 2
    assert session.posts[1]["headers"]["Authorization"] == "Bearer at-new"


def test_account_restricted_reports_and_reroutes():
    client, api, session = _client(
        responses=[
            FakeResponse(
                200,
                [b"data: " + json.dumps({"code": 11140, "displayMsg": "账号存在异常行为"}).encode()],
            ),
            FakeResponse(200, _sse("OK-2")),
        ],
        report_result=_lease_dict(credential_id=9, access_token="at-9"),
    )
    result = client.chat_vision(
        image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
    )
    assert result == "OK-2"
    assert api.report_calls[0]["reason"] == "account_restricted"


def test_policy_reject_does_not_report_or_ban():
    client, api, session = _client(
        responses=[
            FakeResponse(
                200,
                [b"data: " + json.dumps({"code": 11140, "displayMsg": "blocked by policy"}).encode()],
            )
        ]
    )
    with pytest.raises(WorkBuddyRequestError) as exc:
        client.chat_vision(
            image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
        )
    assert exc.value.category == "policy_reject"
    assert api.report_calls == []


def test_rate_limit_backoff_then_reroute():
    sleeps = []
    api = FakeApi(
        lease=_lease_dict(), report_result=_lease_dict(credential_id=10, access_token="at-10")
    )
    session = FakeSession(
        [
            FakeResponse(429, json_body={"code": 14003, "msg": "busy"}),
            FakeResponse(429, json_body={"code": 14003, "msg": "busy"}),
            FakeResponse(429, json_body={"code": 14003, "msg": "busy"}),
            FakeResponse(429, json_body={"code": 14003, "msg": "busy"}),
            FakeResponse(200, _sse("OK")),
        ]
    )
    client = WorkBuddyClient(
        api_provider=lambda: api,
        session_factory=lambda: session,
        device_salt=SALT,
        sleep_fn=sleeps.append,
    )
    result = client.chat_vision(
        image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
    )
    assert result == "OK"
    assert sleeps == [2.0, 5.0, 10.0]
    assert api.report_calls[0]["reason"] == "rate_limited"
    assert len(session.posts) == 5
    # 换号后使用新租约
    assert session.posts[4]["headers"]["Authorization"] == "Bearer at-10"


def test_auth_expired_401_reports_and_reroutes():
    client, api, session = _client(
        responses=[
            FakeResponse(401, json_body={"msg": "Offline user session not found"}),
            FakeResponse(200, _sse("OK-REROUTED")),
        ],
        report_result=_lease_dict(credential_id=11, access_token="at-11"),
    )
    result = client.chat_vision(
        image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
    )
    assert result == "OK-REROUTED"
    assert api.report_calls[0]["reason"] == "auth_expired"
    assert len(session.posts) == 2


def test_upstream_incompatible_11128_reports_and_reroutes():
    client, api, session = _client(
        responses=[
            FakeResponse(400, json_body={"code": 11128, "msg": "channel rejected"}),
            FakeResponse(200, _sse("OK")),
        ],
        report_result=_lease_dict(credential_id=12, access_token="at-12"),
    )
    result = client.chat_vision(
        image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
    )
    assert result == "OK"
    assert api.report_calls[0]["reason"] == "upstream_incompatible"
    assert api.report_calls[0]["upstream_code"] == "11128"


# ---------------------------------------------------------------------------
# 3. 熔断红线
# ---------------------------------------------------------------------------


def test_server_503_raises_unavailable_and_never_calls_other_providers(monkeypatch):
    api = FakeApi(lease=ApiError(POOL_UNAVAILABLE_MESSAGE, status_code=503))
    session = FakeSession([])
    client = WorkBuddyClient(
        api_provider=lambda: api,
        session_factory=lambda: session,
        device_salt=SALT,
        sleep_fn=lambda _sec: None,
    )

    forbidden = []

    def _forbidden(*args, **kwargs):
        forbidden.append((args, kwargs))
        raise AssertionError("不得回退到任何其他大模型渠道")

    # 监控所有可能被回退调用的入口
    from app.data.services import workbuddy_client as wb_module

    monkeypatch.setattr(wb_module.requests, "post", _forbidden)
    monkeypatch.setattr(wb_module.requests, "get", _forbidden)

    with pytest.raises(WorkBuddyUnavailableError) as exc:
        client.chat_vision(
            image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
        )
    assert "WorkBuddy" in str(exc.value)
    assert session.posts == []
    assert forbidden == []


def test_upstream_5xx_raises_unavailable_without_fallback():
    client, api, session = _client(
        responses=[FakeResponse(502, json_body={"msg": "bad gateway"})]
    )
    with pytest.raises(WorkBuddyUnavailableError) as exc:
        client.chat_vision(
            image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
        )
    assert POOL_UNAVAILABLE_MESSAGE in str(exc.value)
    # 5xx 不是可换号/可重试错误：不调用 report_issue，也不重试
    assert api.report_calls == []
    assert len(session.posts) == 1


def test_network_error_raises_unavailable():
    client, api, session = _client(
        responses=[requests.ConnectionError("connection refused")]
    )
    with pytest.raises(WorkBuddyUnavailableError) as exc:
        client.chat_vision(
            image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
        )
    assert POOL_UNAVAILABLE_MESSAGE in str(exc.value)
    assert api.report_calls == []


def test_exhausted_reroutes_raise_unavailable():
    # 每次换号后仍报 credits_exhausted，超过换号上限则熔断
    api = FakeApi(
        lease=_lease_dict(),
        report_result=_lease_dict(credential_id=99, access_token="at-99"),
    )
    responses = [
        FakeResponse(200, [b"data: " + json.dumps({"code": 14018}).encode()])
        for _ in range(10)
    ]
    session = FakeSession(responses)
    client = WorkBuddyClient(
        api_provider=lambda: api,
        session_factory=lambda: session,
        device_salt=SALT,
        sleep_fn=lambda _sec: None,
        max_reroute_attempts=2,
    )
    with pytest.raises(WorkBuddyUnavailableError):
        client.chat_vision(
            image_data_urls=["data:image/jpeg;base64,AAAA"], prompt_text="p", system_prompt="s"
        )


# ---------------------------------------------------------------------------
# 4. 租约缓存与网关路由
# ---------------------------------------------------------------------------


def test_lease_cached_until_expiring():
    client, api, session = _client(responses=[FakeResponse(200, _sse("A")), FakeResponse(200, _sse("B"))])
    client.chat_vision(image_data_urls=[], prompt_text="p", system_prompt="s")
    client.chat_vision(image_data_urls=[], prompt_text="p", system_prompt="s")
    # 租约有效期内不重复请求服务端
    assert api.lease_calls == 1


def test_expiring_lease_renewed_before_120s():
    expiring = _lease_dict(expires_at=time.time() + 60)
    client, api, session = _client(
        lease=expiring,
        responses=[FakeResponse(200, _sse("A")), FakeResponse(200, _sse("B"))],
    )
    client.chat_vision(image_data_urls=[], prompt_text="p", system_prompt="s")
    client.chat_vision(image_data_urls=[], prompt_text="p", system_prompt="s")
    assert api.lease_calls == 2


def test_gateway_routing():
    assert gateway_for("") == ("https://copilot.tencent.com", "https://www.codebuddy.cn")
    assert gateway_for("workbuddy.cn") == (
        "https://copilot.tencent.com",
        "https://www.codebuddy.cn",
    )
    assert gateway_for("workbuddy.ai") == (
        "https://www.workbuddy.ai",
        "https://www.workbuddy.ai",
    )
    assert gateway_for("codebuddy.ai") == (
        "https://www.codebuddy.ai",
        "https://www.codebuddy.ai",
    )
    assert region_of("WWW.WorkBuddy.AI") == "global"
    assert region_of("") == "cn"
    assert region_of("codebuddy.cn") == "cn"
