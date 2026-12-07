"""常读平台风控节流守卫、错误码分类与多端会话协同的单元测试。"""

from __future__ import annotations

import json
import pytest

from app.data.services import changdu_browser
from app.data.services.batch_download_service import (
    BatchDownloadOptions,
    BatchLogger,
    _calculate_adaptive_poll_interval,
    phase1_create_tasks,
)
from app.data.services.changdu_rate_guard import (
    AUTH_EXPIRED,
    DAILY_LIMIT,
    DUPLICATE_TASK,
    OTHER,
    QUEUE_FULL,
    RATE_LIMIT,
    TRANSIENT,
    ChangduApiError,
    classify_changdu_error,
    rate_guard,
)
from app.data.services.series_list_client import SeriesListClient
from app.remote.changdu_query_pool import ChangduQueryPool


@pytest.fixture(autouse=True)
def _reset_guard():
    rate_guard.reset()
    yield
    rate_guard.reset()


def test_classify_changdu_errors():
    assert classify_changdu_error(message="ReachRateLimit 请求过快") == RATE_LIMIT
    assert classify_changdu_error(status=429, message="too many") == RATE_LIMIT
    assert classify_changdu_error(message="PlayletDownloadTaskQueueFull 排队已满") == QUEUE_FULL
    assert classify_changdu_error(message="ExceedDownloadTaskLimit 并行下载任务数量超限") == QUEUE_FULL
    assert classify_changdu_error(message="BatchDownloadTaskWithSameNameAlreadyExists") == DUPLICATE_TASK
    assert classify_changdu_error(message="今日下载已达上限，请明日再试") == DAILY_LIMIT
    assert classify_changdu_error(status=401, message="请先登录") == AUTH_EXPIRED
    assert classify_changdu_error(message="empty body") == AUTH_EXPIRED
    assert classify_changdu_error(message="系统繁忙，请稍后再试") == TRANSIENT
    assert classify_changdu_error(code=1, message="unknown foo") == OTHER


def test_browser_context_kwargs_chrome_version_aligns_without_headless_ua():
    kwargs = changdu_browser.browser_context_kwargs(chrome_version="158.0.8127.88")
    assert "Chrome/158.0.0.0" in kwargs["user_agent"]
    assert "HeadlessChrome" not in kwargs["user_agent"]
    assert 'v="158"' in kwargs["extra_http_headers"]["sec-ch-ua"]
    assert kwargs["accept_downloads"] is False


def test_save_device_cookies_merges_atomically(tmp_path, monkeypatch):
    cookie_file = tmp_path / "device_cookies.json"
    monkeypatch.setattr(changdu_browser, "DEVICE_COOKIES_FILE", cookie_file)

    changdu_browser.save_device_cookies([{"name": "s_v_web_id", "value": "v1", "domain": ".changdupingtai.com", "path": "/"}])
    changdu_browser.save_device_cookies([{"name": "fg_uid", "value": "u2", "domain": ".changdupingtai.com", "path": "/"}])

    saved = json.loads(cookie_file.read_text(encoding="utf-8"))
    by_name = {c["name"]: c["value"] for c in saved["cookies"]}
    assert by_name == {"s_v_web_id": "v1", "fg_uid": "u2"}


def test_parse_api_result_strips_rate_limit_and_trips_cooldown():
    client = SeriesListClient.__new__(SeriesListClient)
    with pytest.raises(ChangduApiError) as exc_info:
        client._parse_api_result(
            "/node/api/test",
            {
                "status": 200,
                "text": '{"code":1001,"message":"请求过快，请稍后重试"}',
                "json": {"code": 1001, "message": "请求过快，请稍后重试"},
                "parseError": None,
            },
        )
    assert exc_info.value.kind == RATE_LIMIT
    assert rate_guard.cooldown_remaining() > 0


def test_phase1_halts_immediately_on_rate_limit(monkeypatch):
    calls: list[str] = []

    def fake_find(name):
        return {"book_id": f"id-{name}", "series_name": name, "episode_amount": 10}

    def fake_create(book_id, name, from_ep, to_ep):
        calls.append(name)
        if name == "show1":
            return {"code": 1002, "message": "请求过快，请稍后重试"}
        return {"code": 0, "task_id": f"t-{name}"}

    client_obj = type(
        "C",
        (),
        {
            "find_drama_by_name": staticmethod(fake_find),
            "batch_download_in_range": staticmethod(fake_create),
        },
    )()
    ui_logs: list[str] = []
    logger = BatchLogger(ui_logs.append, lambda _m: None)
    monkeypatch.setattr("app.data.services.batch_download_service._save_pending", lambda _j: None)
    monkeypatch.setattr("app.data.services.batch_download_service._append_log", lambda _r: None)

    jobs = phase1_create_tasks(
        client_obj,
        [
            {"name": "show1", "from": 1, "to": 5, "mode": "name"},
            {"name": "show2", "from": 1, "to": 5, "mode": "name"},
        ],
        BatchDownloadOptions(delay_sec=0, skip_done=False),
        {"from": 1, "to": 10},
        set(),
        logger,
    )
    assert jobs == []
    assert calls == ["show1"]
    assert rate_guard.cooldown_remaining() > 0
    assert any("触发平台限流" in line for line in ui_logs)


def test_phase1_stops_creation_on_daily_limit_but_keeps_created_jobs(monkeypatch):
    def fake_find(name):
        return {"book_id": f"id-{name}", "series_name": name, "episode_amount": 10}

    def fake_create(book_id, name, from_ep, to_ep):
        if name == "show1":
            return {"code": 0, "task_id": "t-1"}
        if name == "show2":
            return {"code": 1, "message": "今日下载已达上限，请明日再试"}
        raise AssertionError("show3 不应继续请求")

    client_obj = type(
        "C",
        (),
        {
            "find_drama_by_name": staticmethod(fake_find),
            "batch_download_in_range": staticmethod(fake_create),
        },
    )()
    ui_logs: list[str] = []
    logger = BatchLogger(ui_logs.append, lambda _m: None)
    monkeypatch.setattr("app.data.services.batch_download_service._save_pending", lambda _j: None)
    monkeypatch.setattr("app.data.services.batch_download_service._append_log", lambda _r: None)

    jobs = phase1_create_tasks(
        client_obj,
        [
            {"name": "show1", "from": 1, "to": 5, "mode": "name"},
            {"name": "show2", "from": 1, "to": 5, "mode": "name"},
            {"name": "show3", "from": 1, "to": 5, "mode": "name"},
        ],
        BatchDownloadOptions(delay_sec=0, skip_done=False),
        {"from": 1, "to": 10},
        set(),
        logger,
    )
    assert [j["downloadId"] for j in jobs] == ["t-1"]
    assert any("今日下载已达平台上限" in line for line in ui_logs)


def test_phase1_skips_duplicate_task_without_retry(monkeypatch):
    calls: list[str] = []

    def fake_find(name):
        return {"book_id": f"id-{name}", "series_name": name, "episode_amount": 10}

    def fake_create(book_id, name, from_ep, to_ep):
        calls.append(name)
        return {"code": 1, "message": "相同任务执行中，请勿反复下载"}

    client_obj = type(
        "C",
        (),
        {
            "find_drama_by_name": staticmethod(fake_find),
            "batch_download_in_range": staticmethod(fake_create),
        },
    )()
    ui_logs: list[str] = []
    logger = BatchLogger(ui_logs.append, lambda _m: None)
    monkeypatch.setattr("app.data.services.batch_download_service._save_pending", lambda _j: None)
    monkeypatch.setattr("app.data.services.batch_download_service._append_log", lambda _r: None)

    jobs = phase1_create_tasks(
        client_obj,
        [{"name": "dup-show", "from": 1, "to": 5, "mode": "name"}],
        BatchDownloadOptions(delay_sec=0, skip_done=False),
        {"from": 1, "to": 10},
        set(),
        logger,
    )
    assert jobs == []
    assert calls == ["dup-show"]
    assert any("跳过重复提交" in line for line in ui_logs)


def test_adaptive_poll_honors_server_auto_refresh_when_queued():
    interval, _ = _calculate_adaptive_poll_interval(
        {"pending_count": 3, "auto_refresh_seconds": 120},
        0,
    )
    assert 110.0 <= interval <= 130.0


def test_rate_guard_blocks_preview_during_phase1():
    rate_guard.set_phase1_active(True)
    with pytest.raises(ChangduApiError, match="批量提交下载任务"):
        rate_guard.ensure_ready(for_preview=True)


def test_query_pool_respects_cooldown_without_restarting_browser(monkeypatch):
    monkeypatch.setattr("app.remote.changdu_query_pool.is_auth_file_present", lambda: True)
    rate_guard.trip_cooldown(120.0, "请求过快")
    pool = ChangduQueryPool(idle_close_sec=60.0)
    try:
        res = pool.check_auth()
        assert res["logged_in"] is True
        assert "限流冷却中" in res["message"]
        with pytest.raises(ChangduApiError, match="冷却"):
            pool.list_dramas(refresh=True)
    finally:
        pool.shutdown()
