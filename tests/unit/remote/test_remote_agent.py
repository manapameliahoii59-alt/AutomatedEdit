"""桌面端 RemoteAgent 与数据规范化单元测试（无需真实浏览器或外网）。"""

from app.remote.changdu_query_pool import normalize_drama_item, normalize_episode_item
from app.remote.remote_agent import RemoteAgent, _http_to_ws_url


class _FakeQueryPool:
    def list_dramas(self, **kwargs):
        return {"items": [{"book_id": "1001", "series_name": "测试剧"}], "total": 1, "page": 0}

    def search_drama(self, keyword, **kwargs):
        return {"keyword": keyword, "items": [{"book_id": "2002", "series_name": keyword}], "total": 1}

    def get_episodes(self, book_id, **kwargs):
        return {"book_id": book_id, "total": 2, "episodes": [{"order": 1, "item_id": "ep1"}]}

    def check_auth(self):
        return {"logged_in": True, "message": "ok"}

    def shutdown(self):
        pass


class _FakeBridge:
    def __init__(self):
        self.started = []
        self.cancelled = []

    def get_desktop_status(self):
        return {"changdu_logged_in": True, "busy_download": False, "busy_clip": False}

    def start_clip_from_mobile(self, payload):
        self.started.append(payload)
        return {"ok": True, "book_id": payload["book_id"], "name": payload["book_name"]}

    def get_tasks_snapshot(self):
        return [{"task_id": "t1", "name": "测试剧", "stage": "downloading"}]

    def get_recent_logs(self):
        return ["开始下载"]

    def cancel_active_tasks(self, scope="all"):
        self.cancelled.append(scope)
        return {"ok": True, "cancelled": ["download"]}


def test_http_to_ws_url():
    assert _http_to_ws_url("https://api.example.com", "/ws/remote/desktop", {"token": "abc"}).startswith(
        "wss://api.example.com/ws/remote/desktop?token=abc"
    )
    assert _http_to_ws_url("http://127.0.0.1:8000/", "/ws/remote/desktop", {"a": "1"}).startswith(
        "ws://127.0.0.1:8000/ws/remote/desktop?a=1"
    )


def test_normalize_drama_and_episode():
    drama = normalize_drama_item(
        {
            "book_id": "77127",
            "series_name": "逆袭之王",
            "abstract": "精彩剧情",
            "category_text": "都市日常",
            "episode_amount": 40,
            "thumb_url": "https://cdn/cover.jpg",
            "aweme_version_book_data": {
                "copyright_owner": "星动",
                "publish_status": 2,
                "publish_aweme_user": {"nick_name": "快乐补给站"},
            },
        }
    )
    assert drama["book_id"] == "77127"
    assert drama["douyin_nick"] == "快乐补给站"
    assert drama["episode_amount"] == 40

    ep1 = normalize_episode_item({"item_id": "999", "order": 0, "chapter_name": "第1集", "need_pay": 0}, 0)
    ep2 = normalize_episode_item({"item_id": "1000", "order": 0, "chapter_name": "第2集", "need_pay": 0}, 1)
    ep3 = normalize_episode_item({"item_id": "1001", "order": 0, "chapter_name": "", "need_pay": 0}, 2)
    assert ep1["order"] == 1 and ep1["item_id"] == "999"
    assert ep2["order"] == 2 and ep2["chapter_name"] == "第2集"
    assert ep3["order"] == 3 and ep3["chapter_name"] == "第3集"


def test_remote_agent_dispatches_search_and_start_clip():
    sent = []
    bridge = _FakeBridge()
    agent = RemoteAgent(bridge=bridge, query_pool=_FakeQueryPool())
    agent.send_message = sent.append  # type: ignore[method-assign]

    agent._dispatch_command("cmd.search_drama", "req-1", "m-1", {"keyword": "逆袭"})
    assert sent[-1]["type"] == "resp.search_drama"
    assert sent[-1]["req_id"] == "req-1"
    assert sent[-1]["mobile_session_id"] == "m-1"
    assert sent[-1]["payload"]["items"][0]["series_name"] == "逆袭"

    agent._dispatch_command(
        "cmd.start_clip",
        "req-2",
        "m-1",
        {"book_id": "77127", "book_name": "逆袭之王", "from_ep": 1, "to_ep": 10},
    )
    assert bridge.started[0]["book_id"] == "77127"
    assert any(m["type"] == "resp.start_clip" and m["req_id"] == "req-2" for m in sent)

    agent._dispatch_command("cmd.cancel_task", "req-3", "m-1", {"scope": "all"})
    assert bridge.cancelled == ["all"]
    agent.stop()


def test_resolve_base_url_remote_flag(monkeypatch):
    from app.common.config import DEFAULT_API_BASE_URL
    from app.data.api.api import _resolve_base_url

    monkeypatch.delenv("AE_API_BASE_URL", raising=False)
    monkeypatch.setenv("AE_USE_REMOTE_API", "1")
    assert _resolve_base_url() == DEFAULT_API_BASE_URL

    monkeypatch.setenv("AE_API_BASE_URL", "https://custom.example.com/")
    assert _resolve_base_url() == "https://custom.example.com"


def test_desktop_bridge_cancels_clip_and_download_via_real_view(qapp):
    from types import SimpleNamespace
    from app.remote.desktop_bridge import DesktopRemoteBridge

    vd_cancelled = []
    ce_cancelled = []
    dlg_cancelled = []

    vd_vm = SimpleNamespace(_active_tasks=1, request_cancel=lambda: vd_cancelled.append(True))
    ce_vm = SimpleNamespace(
        _active_tasks=1,
        is_batch_running=lambda: True,
        request_cancel=lambda: ce_cancelled.append(True),
    )
    batch_dlg = SimpleNamespace(
        _is_finished=False,
        _on_cancel_clicked=lambda: dlg_cancelled.append(True),
    )
    win = SimpleNamespace(
        videoDownloadPage=SimpleNamespace(_real_view=SimpleNamespace(vm=vd_vm)),
        clipEditPage=SimpleNamespace(_real_view=SimpleNamespace(vm=ce_vm, _batch_dialog=batch_dlg)),
    )

    events = []
    bridge = DesktopRemoteBridge(win, on_event=events.append, parent=None)
    # 在当前主线程直接调用
    bridge.call_on_main = lambda fn, timeout=10.0: fn()  # type: ignore[method-assign]
    res = bridge.cancel_active_tasks("all")

    assert res["ok"] is True
    assert set(res["cancelled"]) == {"download", "clip"}
    assert vd_cancelled == [True]
    assert ce_cancelled == [True]
    assert dlg_cancelled == [True]
