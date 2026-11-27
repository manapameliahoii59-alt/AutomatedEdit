"""手机端远程操控内存信令枢纽（单 Worker 进程内路由桌面端 ↔ 手机端 WebSocket）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from app.config import settings

logger = logging.getLogger(__name__)

PAIR_CODE_TTL_SEC = 300
MAX_PAIR_CODES_PER_USER = 5


@dataclass
class PairCodeEntry:
    code: str
    user_id: int
    username: str
    role: str
    machine_id: str
    machine_name: str
    expires_at: float


@dataclass
class DesktopConnection:
    user_id: int
    username: str
    machine_id: str
    machine_name: str
    ws: WebSocket
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    status: dict[str, Any] = field(default_factory=dict)
    tasks_snapshot: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MobileConnection:
    user_id: int
    username: str
    session_id: str
    machine_id: str
    ws: WebSocket
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)


class RemoteHub:
    """管理桌面端与手机端配对、在线状态、指令/事件/WebRTC 信令转发。"""

    def __init__(self) -> None:
        self._pair_codes: dict[str, PairCodeEntry] = {}
        self._desktops: dict[int, DesktopConnection] = {}
        self._mobiles: dict[int, dict[str, MobileConnection]] = {}
        self._mobile_epochs: dict[int, int] = {}
        self._lock = asyncio.Lock()

    def reset(self) -> None:
        """测试隔离用：清空内存状态。"""
        self._pair_codes.clear()
        self._desktops.clear()
        self._mobiles.clear()
        self._mobile_epochs.clear()

    def _prune_expired_codes(self) -> None:
        now = time.time()
        expired = [c for c, entry in self._pair_codes.items() if entry.expires_at <= now]
        for code in expired:
            self._pair_codes.pop(code, None)

    def get_mobile_epoch(self, user_id: int) -> int:
        return self._mobile_epochs.get(user_id, 1)

    async def create_pair_code(
        self,
        *,
        user_id: int,
        username: str,
        role: str,
        machine_id: str,
        machine_name: str,
    ) -> PairCodeEntry:
        async with self._lock:
            self._prune_expired_codes()
            # 清理同一用户过多的旧配对码
            user_codes = [
                (entry.expires_at, code)
                for code, entry in self._pair_codes.items()
                if entry.user_id == user_id
            ]
            if len(user_codes) >= MAX_PAIR_CODES_PER_USER:
                user_codes.sort()
                for _, old_code in user_codes[: len(user_codes) - MAX_PAIR_CODES_PER_USER + 1]:
                    self._pair_codes.pop(old_code, None)

            code = ""
            for _ in range(20):
                candidate = f"{secrets.randbelow(1_000_000):06d}"
                if candidate not in self._pair_codes:
                    code = candidate
                    break
            if not code:
                code = uuid.uuid4().hex[:6].upper()

            entry = PairCodeEntry(
                code=code,
                user_id=user_id,
                username=username,
                role=role,
                machine_id=machine_id or "default",
                machine_name=machine_name or "我的电脑",
                expires_at=time.time() + PAIR_CODE_TTL_SEC,
            )
            self._pair_codes[code] = entry
            return entry

    async def consume_pair_code(self, code: str) -> PairCodeEntry | None:
        normalized = (code or "").strip().upper()
        if not normalized:
            return None
        async with self._lock:
            self._prune_expired_codes()
            entry = self._pair_codes.pop(normalized, None)
            if entry is None or entry.expires_at <= time.time():
                return None
            return entry

    async def kick_other_mobiles(
        self,
        user_id: int,
        *,
        keep_session_id: str | None = None,
        reason: str = "您的账号已在另一台手机登录，当前会话已退出",
    ) -> int:
        """踢掉同一账号下的其他在线手机连接（保证同账号最多 1 台手机 + 1 台 PC）。"""
        async with self._lock:
            user_mobiles = self._mobiles.get(user_id) or {}
            to_kick: list[MobileConnection] = []
            for sid, conn in list(user_mobiles.items()):
                if keep_session_id is not None and sid == keep_session_id:
                    continue
                user_mobiles.pop(sid, None)
                to_kick.append(conn)
            if not user_mobiles and user_id in self._mobiles:
                self._mobiles.pop(user_id, None)

        for conn in to_kick:
            try:
                await conn.ws.send_json(
                    {"type": "event.revoked", "payload": {"reason": reason}}
                )
            except Exception:
                pass
            try:
                await conn.ws.close(code=4001, reason="mobile_replaced")
            except Exception:
                pass
        if to_kick:
            await self._notify_desktop_mobile_count(user_id)
        return len(to_kick)

    async def revoke_mobile_sessions(self, user_id: int) -> int:
        """吊销指定用户所有已配对手机会话，并断开当前在线手机连接。"""
        async with self._lock:
            self._mobile_epochs[user_id] = self._mobile_epochs.get(user_id, 1) + 1
            stale_codes = [c for c, e in self._pair_codes.items() if e.user_id == user_id]
            for c in stale_codes:
                self._pair_codes.pop(c, None)

        return await self.kick_other_mobiles(
            user_id,
            keep_session_id=None,
            reason="电脑端已解除手机绑定",
        )

    async def register_desktop(
        self,
        *,
        user_id: int,
        username: str,
        machine_id: str,
        machine_name: str,
        ws: WebSocket,
    ) -> DesktopConnection:
        old_conn: DesktopConnection | None = None
        async with self._lock:
            old_conn = self._desktops.get(user_id)
            conn = DesktopConnection(
                user_id=user_id,
                username=username,
                machine_id=machine_id or "default",
                machine_name=machine_name or "我的电脑",
                ws=ws,
            )
            self._desktops[user_id] = conn

        if old_conn is not None and old_conn.ws is not ws:
            try:
                await old_conn.ws.close(code=4002, reason="replaced_by_new_desktop")
            except Exception:
                pass

        await self.broadcast_desktop_presence(user_id)
        return conn

    async def unregister_desktop(self, user_id: int, ws: WebSocket) -> None:
        removed = False
        async with self._lock:
            current = self._desktops.get(user_id)
            if current is not None and current.ws is ws:
                self._desktops.pop(user_id, None)
                removed = True
        if removed:
            await self.broadcast_desktop_presence(user_id)

    async def register_mobile(
        self,
        *,
        user_id: int,
        username: str,
        session_id: str,
        machine_id: str,
        ws: WebSocket,
    ) -> MobileConnection:
        old_conns: list[MobileConnection] = []
        async with self._lock:
            user_mobiles = self._mobiles.setdefault(user_id, {})
            for sid, prev in list(user_mobiles.items()):
                if prev.ws is not ws:
                    old_conns.append(prev)
                    user_mobiles.pop(sid, None)
            conn = MobileConnection(
                user_id=user_id,
                username=username,
                session_id=session_id,
                machine_id=machine_id,
                ws=ws,
            )
            user_mobiles[session_id] = conn

        for old_conn in old_conns:
            try:
                await old_conn.ws.send_json(
                    {
                        "type": "event.revoked",
                        "payload": {"reason": "您的账号已在另一台手机登录，当前会话已退出"},
                    }
                )
            except Exception:
                pass
            try:
                await old_conn.ws.close(code=4003, reason="replaced_by_new_mobile")
            except Exception:
                pass

        # 刚连上立刻推送电脑在线状态与任务快照
        await self._send_safe(ws, self.build_presence_event(user_id))
        desktop = self._desktops.get(user_id)
        if desktop is not None and desktop.tasks_snapshot:
            await self._send_safe(
                ws,
                {
                    "type": "event.tasks_snapshot",
                    "payload": {"tasks": desktop.tasks_snapshot},
                },
            )
        # 通知桌面端当前在线手机数量变化
        await self._notify_desktop_mobile_count(user_id)
        return conn

    async def unregister_mobile(self, user_id: int, session_id: str, ws: WebSocket) -> None:
        notify_desktop = False
        async with self._lock:
            user_mobiles = self._mobiles.get(user_id)
            if user_mobiles:
                current = user_mobiles.get(session_id)
                if current is not None and current.ws is ws:
                    user_mobiles.pop(session_id, None)
                    notify_desktop = True
                if not user_mobiles:
                    self._mobiles.pop(user_id, None)

        if notify_desktop:
            # 通知桌面端：该手机断开连接（可顺带停止该手机发起的预览推流）
            desktop = self._desktops.get(user_id)
            if desktop is not None:
                await self._send_safe(
                    desktop.ws,
                    {
                        "type": "event.mobile_disconnected",
                        "mobile_session_id": session_id,
                        "payload": {"session_id": session_id},
                    },
                )
            await self._notify_desktop_mobile_count(user_id)

    async def _notify_desktop_mobile_count(self, user_id: int) -> None:
        desktop = self._desktops.get(user_id)
        if desktop is None:
            return
        count = len(self._mobiles.get(user_id) or {})
        await self._send_safe(
            desktop.ws,
            {"type": "event.mobile_count", "payload": {"count": count}},
        )

    def get_desktop_summary(self, user_id: int) -> dict[str, Any]:
        desktop = self._desktops.get(user_id)
        mobile_count = len(self._mobiles.get(user_id) or {})
        if desktop is None:
            return {
                "online": False,
                "machine_id": "",
                "machine_name": "",
                "mobile_count": mobile_count,
                "status": {},
            }
        return {
            "online": True,
            "machine_id": desktop.machine_id,
            "machine_name": desktop.machine_name,
            "mobile_count": mobile_count,
            "status": dict(desktop.status),
        }

    def build_presence_event(self, user_id: int) -> dict[str, Any]:
        return {
            "type": "event.desktop_status",
            "payload": self.get_desktop_summary(user_id),
        }

    async def broadcast_desktop_presence(self, user_id: int) -> None:
        event = self.build_presence_event(user_id)
        await self.broadcast_to_mobiles(user_id, event)

    async def broadcast_to_mobiles(self, user_id: int, message: dict[str, Any]) -> None:
        conns = list((self._mobiles.get(user_id) or {}).values())
        for conn in conns:
            await self._send_safe(conn.ws, message)

    async def handle_desktop_message(
        self,
        user_id: int,
        ws: WebSocket,
        message: dict[str, Any],
    ) -> None:
        msg_type = str(message.get("type") or "")
        desktop = self._desktops.get(user_id)
        if desktop is not None and desktop.ws is ws:
            desktop.last_seen = time.time()

        if msg_type == "ping":
            await self._send_safe(ws, {"type": "pong", "ts": time.time()})
            return

        if msg_type == "event.desktop_status":
            if desktop is not None and isinstance(message.get("payload"), dict):
                desktop.status = dict(message["payload"])
            await self.broadcast_desktop_presence(user_id)
            return

        if msg_type == "event.tasks_snapshot":
            payload = message.get("payload") or {}
            if desktop is not None and isinstance(payload.get("tasks"), list):
                desktop.tasks_snapshot = list(payload["tasks"])
            await self.broadcast_to_mobiles(user_id, message)
            return

        target_sid = message.get("mobile_session_id")
        if target_sid:
            user_mobiles = self._mobiles.get(user_id) or {}
            target = user_mobiles.get(str(target_sid))
            if target is not None:
                await self._send_safe(target.ws, message)
            return

        await self.broadcast_to_mobiles(user_id, message)

    async def handle_mobile_message(
        self,
        user_id: int,
        session_id: str,
        ws: WebSocket,
        message: dict[str, Any],
    ) -> None:
        msg_type = str(message.get("type") or "")
        user_mobiles = self._mobiles.get(user_id) or {}
        conn = user_mobiles.get(session_id)
        if conn is not None:
            conn.last_seen = time.time()

        if msg_type == "ping":
            await self._send_safe(ws, {"type": "pong", "ts": time.time()})
            return

        desktop = self._desktops.get(user_id)
        if desktop is None:
            req_id = message.get("req_id")
            if req_id or msg_type.startswith(("cmd.", "rtc.")):
                await self._send_safe(
                    ws,
                    {
                        "type": "resp.error",
                        "req_id": req_id,
                        "payload": {
                            "code": "DESKTOP_OFFLINE",
                            "message": "电脑端未在线，请确认电脑已开机并打开剪辑助手",
                        },
                    },
                )
            return

        forwarded = dict(message)
        forwarded["mobile_session_id"] = session_id
        ok = await self._send_safe(desktop.ws, forwarded)
        if not ok:
            await self._send_safe(
                ws,
                {
                    "type": "resp.error",
                    "req_id": message.get("req_id"),
                    "payload": {
                        "code": "DESKTOP_SEND_FAILED",
                        "message": "指令发送到电脑端失败，请稍后重试",
                    },
                },
            )

    @staticmethod
    async def _send_safe(ws: WebSocket, data: dict[str, Any]) -> bool:
        try:
            await ws.send_json(data)
            return True
        except Exception:
            return False


def build_ice_servers(user_id: int) -> list[dict[str, Any]]:
    """根据配置构建 WebRTC ICE 服务器列表（STUN 优先 + 可选 TURN 兜底）。"""
    servers: list[dict[str, Any]] = []
    stun_list = [u.strip() for u in (settings.remote_stun_urls or "").split(",") if u.strip()]
    if stun_list:
        servers.append({"urls": stun_list})

    turn_list = [u.strip() for u in (settings.remote_turn_urls or "").split(",") if u.strip()]
    if turn_list:
        if settings.remote_turn_secret:
            # coturn use-auth-secret 模式：签发 6 小时有效的临时凭证
            expiry = int(time.time()) + 6 * 3600
            username = f"{expiry}:u{user_id}"
            digest = hmac.new(
                settings.remote_turn_secret.encode("utf-8"),
                username.encode("utf-8"),
                hashlib.sha1,
            ).digest()
            credential = base64.b64encode(digest).decode("ascii")
            servers.append(
                {"urls": turn_list, "username": username, "credential": credential}
            )
        elif settings.remote_turn_username and settings.remote_turn_credential:
            servers.append(
                {
                    "urls": turn_list,
                    "username": settings.remote_turn_username,
                    "credential": settings.remote_turn_credential,
                }
            )
    return servers


remote_hub = RemoteHub()
