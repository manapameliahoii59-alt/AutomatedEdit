"""桌面端远程操控代理：维护到 FastAPI 的 WebSocket 长连接并路由手机指令。"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import websockets

from app.common.aes import aes_decrypt
from app.common.config import cfg
from app.common.machine_info import _machine_id
from app.common.my_logger import my_logger as logger
from app.data.api.api import _resolve_base_url, get_api
from app.remote.changdu_query_pool import ChangduQueryPool
from app.remote.preview_streamer import PreviewStreamer


def _http_to_ws_url(base_url: str, path: str, query: dict[str, str]) -> str:
    parsed = urllib.parse.urlparse(base_url.rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    qs = urllib.parse.urlencode(query)
    return urllib.parse.urlunparse((scheme, parsed.netloc, path, "", qs, ""))


class RemoteAgent:
    """后台常驻 WebSocket 代理：连接服务端 RemoteHub，调度查询/剪辑/WebRTC 试看。"""

    def __init__(
        self,
        *,
        bridge=None,
        query_pool: ChangduQueryPool | None = None,
        on_connection_changed: Callable[[bool, int], None] | None = None,
    ) -> None:
        self._bridge = bridge
        self._query_pool = query_pool or ChangduQueryPool()
        self._preview_streamer = PreviewStreamer(self.send_message)
        self._on_connection_changed = on_connection_changed

        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="RemoteCmd")
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None
        self._connected = False
        self._mobile_count = 0
        self._mobile_connect_seq = 0
        self._listener_lock = threading.Lock()
        self._connection_listeners: list[Callable[[bool, int], None]] = []
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._machine_id = self._safe_machine_id()
        self._machine_name = socket.gethostname() or "我的电脑"

    @staticmethod
    def _safe_machine_id() -> str:
        try:
            return _machine_id() or socket.gethostname() or "desktop"
        except Exception:
            return socket.gethostname() or "desktop"

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def mobile_count(self) -> int:
        return self._mobile_count

    @property
    def mobile_connect_seq(self) -> int:
        return self._mobile_connect_seq

    def add_connection_listener(self, cb: Callable[[bool, int], None]) -> None:
        with self._listener_lock:
            if cb not in self._connection_listeners:
                self._connection_listeners.append(cb)

    def remove_connection_listener(self, cb: Callable[[bool, int], None]) -> None:
        with self._listener_lock:
            self._connection_listeners = [fn for fn in self._connection_listeners if fn is not cb]

    @property
    def machine_id(self) -> str:
        return self._machine_id

    @property
    def machine_name(self) -> str:
        return self._machine_name

    def set_bridge(self, bridge) -> None:
        self._bridge = bridge

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="RemoteAgent", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        loop = self._loop
        ws = self._ws
        if loop is not None and loop.is_running():
            if ws is not None:
                asyncio.run_coroutine_threadsafe(ws.close(), loop)
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._preview_streamer.shutdown()
        self._query_pool.shutdown()
        self._executor.shutdown(wait=False)

    def _notify_conn_state(self, connected: bool, mobile_count: int) -> None:
        self._connected = connected
        self._mobile_count = mobile_count
        if self._on_connection_changed is not None:
            try:
                self._on_connection_changed(connected, mobile_count)
            except Exception:
                pass
        with self._listener_lock:
            listeners = list(self._connection_listeners)
        for cb in listeners:
            try:
                cb(connected, mobile_count)
            except Exception:
                pass

    def send_message(self, data: dict[str, Any]) -> None:
        loop = self._loop
        ws = self._ws
        if loop is None or ws is None or not loop.is_running() or not self._connected:
            return
        try:
            raw = json.dumps(data, ensure_ascii=False)
            fut = asyncio.run_coroutine_threadsafe(ws.send(raw), loop)

            def _on_done(f):
                try:
                    exc = f.exception()
                except Exception:
                    return
                if exc is not None:
                    logger.warning("异步发送远程消息失败 ({}): {}", data.get("type"), exc)

            fut.add_done_callback(_on_done)
        except Exception as exc:
            logger.debug("发送远程消息失败: {}", exc)

    def push_desktop_status(self) -> None:
        status = (
            self._bridge.get_desktop_status()
            if self._bridge is not None
            else {"changdu_logged_in": False}
        )
        self.send_message({"type": "event.desktop_status", "payload": status})

    def create_pair_code(self) -> dict[str, Any]:
        return get_api().create_remote_pair_code(
            machine_id=self._machine_id,
            machine_name=self._machine_name,
        )

    def revoke_mobiles(self) -> dict[str, Any]:
        self._preview_streamer.stop_preview()
        return get_api().revoke_remote_mobiles()

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._connect_forever())
        except RuntimeError:
            pass
        finally:
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None

    async def _connect_forever(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            token = aes_decrypt((cfg.access_token.value or "").strip())
            if not token:
                await asyncio.sleep(3.0)
                continue

            ws_url = _http_to_ws_url(
                _resolve_base_url(),
                "/ws/remote/desktop",
                {
                    "token": token,
                    "machine_id": self._machine_id,
                    "machine_name": self._machine_name,
                },
            )
            try:
                async with websockets.connect(
                    ws_url,
                    ping_interval=25,
                    ping_timeout=15,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    backoff = 2.0
                    self._notify_conn_state(True, 0)
                    logger.info("桌面端远程操控通道已连接服务器")

                    # 上线后立即上报电脑状态与任务快照
                    self._executor.submit(self.push_desktop_status)
                    if self._bridge is not None:
                        self._executor.submit(self._push_initial_tasks)

                    async for raw in ws:
                        if self._stop_event.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        if isinstance(msg, dict):
                            self._handle_incoming(msg)
            except Exception as exc:
                if not self._stop_event.is_set():
                    logger.debug("远程操控 WebSocket 断开，将在 {:.0f}s 后重连: {}", backoff, exc)
            finally:
                self._ws = None
                self._notify_conn_state(False, 0)

            if self._stop_event.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 1.8)

    def _push_initial_tasks(self) -> None:
        if self._bridge is None:
            return
        if hasattr(self._bridge, "sync_live_tasks"):
            self._bridge.sync_live_tasks()
        self.send_message(
            {
                "type": "event.tasks_snapshot",
                "payload": {
                    "tasks": self._bridge.get_tasks_snapshot(),
                    "logs": self._bridge.get_recent_logs(),
                },
            }
        )

    def _handle_incoming(self, msg: dict[str, Any]) -> None:
        msg_type = str(msg.get("type") or "")
        req_id = msg.get("req_id")
        mobile_sid = str(msg.get("mobile_session_id") or "")
        payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}

        if msg_type == "pong":
            return

        if msg_type == "event.mobile_count":
            count = int(payload.get("count") or 0)
            if count > 0:
                self._mobile_connect_seq += 1
            self._notify_conn_state(self._connected, count)
            if count > 0:
                self._executor.submit(self.push_desktop_status)
                if self._bridge is not None:
                    self._executor.submit(self._push_initial_tasks)
            return

        if msg_type == "event.mobile_disconnected":
            self._preview_streamer.stop_preview(mobile_sid or None)
            return

        # 实时 WebRTC 信令（高频轻量）
        if msg_type == "rtc.answer":
            self._preview_streamer.handle_answer(mobile_sid, payload.get("sdp") or {})
            return
        if msg_type == "rtc.ice":
            self._preview_streamer.handle_ice(mobile_sid, payload.get("candidate") or {})
            return
        if msg_type == "rtc.control":
            self._preview_streamer.handle_control(mobile_sid, payload)
            return
        if msg_type == "rtc.diag":
            logger.warning("手机端试看诊断: {}", payload)
            return
        if msg_type == "rtc.preview_stop":
            self._preview_streamer.stop_preview(mobile_sid or None)
            if req_id:
                self._reply(req_id, mobile_sid, "resp.preview_stop", {"ok": True})
            return

        # 其余耗时指令放入线程池执行，绝不阻塞 WS 收发循环
        self._executor.submit(
            self._dispatch_command, msg_type, req_id, mobile_sid, payload
        )

    def _reply(
        self,
        req_id: str | None,
        mobile_sid: str,
        resp_type: str,
        payload: dict[str, Any],
    ) -> None:
        self.send_message(
            {
                "type": resp_type,
                "req_id": req_id,
                "mobile_session_id": mobile_sid,
                "payload": payload,
            }
        )

    def _reply_error(
        self,
        req_id: str | None,
        mobile_sid: str,
        message: str,
        code: str = "CMD_FAILED",
    ) -> None:
        self.send_message(
            {
                "type": "resp.error",
                "req_id": req_id,
                "mobile_session_id": mobile_sid,
                "payload": {"code": code, "message": message},
            }
        )

    def _dispatch_command(
        self,
        msg_type: str,
        req_id: str | None,
        mobile_sid: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            if msg_type == "cmd.status":
                status = (
                    self._bridge.get_desktop_status()
                    if self._bridge is not None
                    else {"changdu_logged_in": False}
                )
                self._reply(req_id, mobile_sid, "resp.status", status)
                return

            if msg_type == "cmd.check_changdu_auth":
                res = self._query_pool.check_auth()
                self._reply(req_id, mobile_sid, "resp.check_changdu_auth", res)
                self.push_desktop_status()
                return

            if msg_type == "cmd.list_dramas":
                res = self._query_pool.list_dramas(
                    page=int(payload.get("page", 0)),
                    page_size=int(payload.get("page_size", 15)),
                    sort_field=str(payload.get("sort_field", "8")),
                    sort_type=str(payload.get("sort_type", "1")),
                    refresh=bool(payload.get("refresh", False)),
                )
                self._reply(req_id, mobile_sid, "resp.list_dramas", res)
                return

            if msg_type == "cmd.search_drama":
                res = self._query_pool.search_drama(
                    str(payload.get("keyword") or ""),
                    page=int(payload.get("page", 0)),
                    page_size=int(payload.get("page_size", 15)),
                    refresh=bool(payload.get("refresh", False)),
                )
                self._reply(req_id, mobile_sid, "resp.search_drama", res)
                return

            if msg_type == "cmd.get_episodes":
                res = self._query_pool.get_episodes(
                    str(payload.get("book_id") or ""),
                    page_size=int(payload.get("page_size", 30)),
                )
                self._reply(req_id, mobile_sid, "resp.get_episodes", res)
                return

            if msg_type == "cmd.start_clip":
                if self._bridge is None:
                    raise RuntimeError("桌面端剪辑桥接未初始化")
                res = self._bridge.start_clip_from_mobile(payload)
                self._reply(req_id, mobile_sid, "resp.start_clip", res)
                self.push_desktop_status()
                return

            if msg_type == "cmd.get_tasks":
                if self._bridge is None:
                    self._reply(req_id, mobile_sid, "resp.get_tasks", {"tasks": [], "logs": []})
                    return
                if hasattr(self._bridge, "sync_live_tasks"):
                    self._bridge.sync_live_tasks()
                self._reply(
                    req_id,
                    mobile_sid,
                    "resp.get_tasks",
                    {
                        "tasks": self._bridge.get_tasks_snapshot(),
                        "logs": self._bridge.get_recent_logs(),
                    },
                )
                self.push_desktop_status()
                return

            if msg_type == "cmd.cancel_task":
                if self._bridge is None:
                    raise RuntimeError("桌面端剪辑桥接未初始化")
                res = self._bridge.cancel_active_tasks(str(payload.get("scope") or "all"))
                self._reply(req_id, mobile_sid, "resp.cancel_task", res)
                self.push_desktop_status()
                self._push_initial_tasks()
                return

            if msg_type == "cmd.close_batch_dialog":
                if self._bridge is None:
                    raise RuntimeError("桌面端剪辑桥接未初始化")
                res = self._bridge.close_batch_dialog()
                self._reply(req_id, mobile_sid, "resp.close_batch_dialog", res)
                return

            if msg_type == "rtc.preview_start":
                mode = str(payload.get("mode") or "webrtc")
                ice_servers = payload.get("ice_servers")
                if mode == "webrtc" and not ice_servers:
                    try:
                        ice_servers = get_api().get_remote_ice_servers()
                    except Exception:
                        ice_servers = [{"urls": ["stun:stun.miwifi.com:3478", "stun:stun.qq.com:3478"]}]
                res = self._preview_streamer.start_preview(
                    mobile_session_id=mobile_sid,
                    book_id=str(payload.get("book_id") or ""),
                    episode_order=int(payload.get("episode_order") or 1),
                    ice_servers=ice_servers,
                    quality=str(payload.get("quality") or "sd"),
                    mode=mode,
                    mime_type=str(payload.get("mime_type") or ""),
                )
                self._reply(req_id, mobile_sid, "resp.preview_start", res)
                return

            self._reply_error(req_id, mobile_sid, f"不支持的指令类型: {msg_type}", code="UNKNOWN_CMD")
        except Exception as exc:
            logger.warning("处理远程指令 {} 失败: {}", msg_type, exc)
            self._reply_error(req_id, mobile_sid, str(exc))
