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
    ep_locked = normalize_episode_item(
        {"item_id": "1002", "order": 0, "chapter_name": "第4集", "need_pay": 1, "can_get_player_info": False},
        3,
    )
    ep_null = normalize_episode_item(
        {"item_id": "1003", "order": 0, "chapter_name": "第5集", "can_get_player_info": None},
        4,
    )
    assert ep1["order"] == 1 and ep1["item_id"] == "999" and ep1["can_play"] is True
    assert ep2["order"] == 2 and ep2["chapter_name"] == "第2集"
    assert ep3["order"] == 3 and ep3["chapter_name"] == "第3集"
    assert ep_locked["can_play"] is False
    assert ep_null["can_play"] is True


def test_query_pool_filters_locked_episodes(monkeypatch):
    from app.remote.changdu_query_pool import ChangduQueryPool

    pool = ChangduQueryPool(idle_close_sec=60.0)
    fake_client = type(
        "FakeClient",
        (),
        {
            "fetch_episode_info": staticmethod(
                lambda _bid, _opts=None: {
                    "code": 0,
                    "data": {
                        "total": 3,
                        "data": [
                            {"item_id": "1", "chapter_name": "第1集", "can_get_player_info": True},
                            {"item_id": "2", "chapter_name": "第2集", "can_get_player_info": False},
                            {"item_id": "3", "chapter_name": "第3集", "can_get_player_info": True},
                        ],
                    },
                }
            )
        },
    )()
    monkeypatch.setattr(pool, "_ensure_client", lambda: fake_client)
    try:
        res = pool.get_episodes("b1")
        assert [ep["item_id"] for ep in res["episodes"]] == ["1", "3"]
        assert res["total"] == 3
    finally:
        pool.shutdown()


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


def test_remote_agent_mobile_connect_seq_and_listeners():
    agent = RemoteAgent(bridge=_FakeBridge(), query_pool=_FakeQueryPool())
    events = []
    agent.add_connection_listener(lambda conn, count: events.append((conn, count)))

    assert agent.mobile_connect_seq == 0
    agent._handle_incoming({"type": "event.mobile_count", "payload": {"count": 1}})
    assert agent.mobile_count == 1
    assert agent.mobile_connect_seq == 1
    assert events[-1] == (False, 1)

    agent._handle_incoming({"type": "event.mobile_count", "payload": {"count": 0}})
    assert agent.mobile_count == 0
    assert agent.mobile_connect_seq == 1

    agent._handle_incoming({"type": "event.mobile_count", "payload": {"count": 1}})
    assert agent.mobile_connect_seq == 2
    agent.stop()


def test_remote_pair_dialog_auto_closes_on_mobile_paired(qapp, qtbot, monkeypatch):
    from PySide6.QtWidgets import QDialog, QWidget
    from app.ui.components.remote_pair_dialog import RemotePairDialog

    monkeypatch.setattr(
        RemotePairDialog,
        "_fetch_pair_code",
        lambda self: None,
    )

    parent = QWidget()
    parent.resize(800, 600)
    qtbot.addWidget(parent)
    parent.show()
    agent = RemoteAgent(bridge=_FakeBridge(), query_pool=_FakeQueryPool())

    # 1. 初始未连接手机时打开弹窗，收到扫码连接事件后应自动关闭
    dlg = RemotePairDialog(agent, parent=parent)
    dlg.show()
    qtbot.wait(50)

    agent._handle_incoming({"type": "event.mobile_count", "payload": {"count": 1}})
    qtbot.waitUntil(lambda: dlg.result() == QDialog.DialogCode.Accepted, timeout=2000)
    assert not dlg.isVisible()

    # 2. 已有手机在线时打开弹窗，不应立即关闭；只有再次有新手机扫码连接时才自动关闭
    dlg2 = RemotePairDialog(agent, parent=parent)
    dlg2.show()
    qtbot.wait(50)
    assert dlg2.isVisible()
    assert dlg2.result() == 0

    agent._handle_incoming({"type": "event.mobile_count", "payload": {"count": 1}})
    qtbot.waitUntil(lambda: dlg2.result() == QDialog.DialogCode.Accepted, timeout=2000)
    assert not dlg2.isVisible()
    agent.stop()


def test_batch_finished_event_and_remote_close_dialog(qapp, qtbot):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QDialog, QWidget
    from app.data.models.batch_execution_record import BatchExecutionSummary, DramaTimingRecord
    from app.remote.desktop_bridge import DesktopRemoteBridge
    from app.ui.components.batch_execution_dialog import BatchExecutionDialog

    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()

    batch_dlg = BatchExecutionDialog(parent, task_type="all")
    summary = BatchExecutionSummary(
        task_type="all",
        records=[
            DramaTimingRecord(
                project_id="p1",
                project_name="逆袭之王",
                episode_count=15,
                transcribe_time=5.0,
                plan_time=3.0,
                render_time=12.0,
                transcribe_status="done",
                plan_status="done",
                render_status="done",
            )
        ],
        total_elapsed=20.0,
    )
    batch_dlg.init_batch(summary)
    batch_dlg.show()
    qtbot.wait(20)

    win = SimpleNamespace(
        videoDownloadPage=SimpleNamespace(_real_view=None),
        clipEditPage=SimpleNamespace(_real_view=SimpleNamespace(_batch_dialog=batch_dlg)),
    )
    events = []
    bridge = DesktopRemoteBridge(win, on_event=events.append, parent=None)
    bridge.call_on_main = lambda fn, timeout=10.0: fn()  # type: ignore[method-assign]

    # 1. 任务未完成前调用关闭指令不应关闭弹窗
    res_running = bridge.close_batch_dialog()
    assert res_running == {"ok": True, "closed": False}
    assert batch_dlg.isVisible()

    # 2. 桌面端结算后应向手机端广播 event.batch_finished
    batch_dlg.finish_batch(summary)
    bridge._on_batch_finished(summary)
    finished_events = [e for e in events if e.get("type") == "event.batch_finished"]
    assert len(finished_events) == 1
    payload = finished_events[0]["payload"]
    assert payload["task_type"] == "all"
    assert payload["success_count"] == 1
    assert payload["records"][0]["project_name"] == "逆袭之王"

    # 3. 通过 RemoteAgent 分发手机端 cmd.close_batch_dialog，应同步关闭桌面弹窗并广播已关闭事件
    sent = []
    agent = RemoteAgent(bridge=bridge, query_pool=_FakeQueryPool())
    agent.send_message = sent.append  # type: ignore[method-assign]
    agent._dispatch_command("cmd.close_batch_dialog", "req-close", "m-1", {})
    assert sent[-1]["type"] == "resp.close_batch_dialog"
    assert sent[-1]["payload"] == {"ok": True, "closed": True}
    assert batch_dlg.result() == QDialog.DialogCode.Accepted
    assert any(e.get("type") == "event.batch_dialog_closed" for e in events)
    agent.stop()


def test_desktop_bridge_syncs_desktop_started_tasks_and_cancels(qapp):
    from types import SimpleNamespace
    from app.data.models.batch_execution_record import BatchExecutionSummary, DramaTimingRecord
    from app.remote.desktop_bridge import DesktopRemoteBridge

    cancelled = []

    class _DummySignal:
        def connect(self, _cb):
            pass

    rec = DramaTimingRecord(
        project_id="p2",
        project_name="桌面端正在剪辑剧",
        episode_count=10,
        transcribe_status="done",
        plan_status="done",
        render_status="in_progress",
    )
    summary = BatchExecutionSummary(task_type="all", records=[rec])
    dl_target = SimpleNamespace(
        name="桌面端正在下载剧",
        from_ep=1,
        to_ep=10,
        status="下载中 40%",
        extra={"book_id": "b99"},
    )
    vd_vm = SimpleNamespace(
        _active_tasks=1,
        get_targets=lambda: [dl_target],
        request_cancel=lambda: cancelled.append("download"),
        targetsChanged=_DummySignal(),
        targetProgressChanged=_DummySignal(),
        logAppended=_DummySignal(),
        errorOccurred=_DummySignal(),
    )
    ce_vm = SimpleNamespace(
        _active_tasks=1,
        is_batch_running=lambda: True,
        _current_batch_summary=summary,
        request_cancel=lambda: cancelled.append("clip"),
        stageProgressChanged=_DummySignal(),
        batchExecutionStarted=_DummySignal(),
        batchExecutionUpdated=_DummySignal(),
        batchExecutionTaskAppended=_DummySignal(),
        batchExecutionFinished=_DummySignal(),
    )
    win = SimpleNamespace(
        videoDownloadPage=SimpleNamespace(_real_view=SimpleNamespace(vm=vd_vm)),
        clipEditPage=SimpleNamespace(_real_view=SimpleNamespace(vm=ce_vm, _batch_dialog=None)),
    )

    events = []
    bridge = DesktopRemoteBridge(win, on_event=events.append, parent=None)
    bridge.call_on_main = lambda fn, timeout=10.0: fn()  # type: ignore[method-assign]

    # 手机端刚连上时同步桌面端已运行的任务
    bridge.sync_live_tasks()
    snap = bridge.get_tasks_snapshot()
    names = {t["name"]: t for t in snap}
    assert "桌面端正在下载剧" in names
    assert names["桌面端正在下载剧"]["stage"] == "downloading"
    assert "桌面端正在剪辑剧" in names
    assert names["桌面端正在剪辑剧"]["stage"] == "rendering"

    st = bridge.get_desktop_status()
    assert st["busy_download"] is True
    assert st["busy_clip"] is True
    assert st["active_task_count"] >= 2

    res = bridge.cancel_active_tasks("all")
    assert res["ok"] is True
    assert set(res["cancelled"]) == {"download", "clip"}
    assert set(cancelled) == {"download", "clip"}
