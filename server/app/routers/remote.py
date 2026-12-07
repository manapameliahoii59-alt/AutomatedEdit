"""手机端远程操控路由：配对鉴权、ICE 服务器下发、桌面端/手机端 WebSocket 通道。"""

from __future__ import annotations

import ipaddress
import logging
import socket
import urllib.parse
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.security import HTTPAuthorizationCredentials
from jose import JWTError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import (
    create_mobile_remote_token,
    decode_access_token,
    decode_mobile_remote_token,
    verify_password,
)
from app.config import settings
from app.database import SessionLocal, get_db
from app.deps import bearer_scheme, get_current_user
from app.models import User
from app.routers.auth import _get_or_create_user
from app.services.iocpx_auth import IocpxAuthError, verify_iocpx_credentials
from app.services.remote_hub import PAIR_CODE_TTL_SEC, build_ice_servers, remote_hub
from app.services.user_access import assert_user_allowed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["remote"])


class PairCodeRequest(BaseModel):
    machine_id: str = Field(default="", max_length=64)
    machine_name: str = Field(default="我的电脑", max_length=128)


class PairCodeResponse(BaseModel):
    code: str
    expires_in: int
    pair_url: str
    mobile_url: str


class PairExchangeRequest(BaseModel):
    code: str = Field(..., min_length=4, max_length=16)


class MobileLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=128)


class PairExchangeResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    session_id: str
    user_id: int
    username: str
    machine_id: str
    machine_name: str


_TUN_OR_BENCH_NET = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NET_192 = ipaddress.ip_network("192.168.0.0/16")
_NET_10 = ipaddress.ip_network("10.0.0.0/8")
_NET_172 = ipaddress.ip_network("172.16.0.0/12")


def _score_lan_ipv4(ip_str: str) -> tuple[int, int] | None:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ipaddress.AddressValueError:
        return None
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return None
    # 排除代理 TUN / Clash Mihomo 虚拟网段（198.18.0.0/15）
    if addr in _TUN_OR_BENCH_NET:
        return None
    non_gateway_host = 1 if addr.packed[-1] != 1 else 0
    if addr in _NET_192:
        return (4, non_gateway_host)
    if addr in _NET_10:
        return (3, non_gateway_host)
    if addr in _NET_172:
        return (2, non_gateway_host)
    if addr in _CGNAT_NET:
        return (0, non_gateway_host)
    return (1, non_gateway_host)


def _detect_lan_ipv4() -> str:
    candidates: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in candidates:
                candidates.append(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("223.5.5.5", 80))
            udp_ip = sock.getsockname()[0]
            if udp_ip not in candidates:
                candidates.insert(0, udp_ip)
    except OSError:
        pass

    scored: list[tuple[tuple[int, int], str]] = []
    for ip in candidates:
        score = _score_lan_ipv4(ip)
        if score is not None:
            scored.append((score, ip))
    if not scored:
        return ""
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def _resolve_public_origin(request: Request) -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    origin = str(request.base_url).rstrip("/")
    parsed = urllib.parse.urlparse(origin)
    if parsed.hostname in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        lan_ip = _detect_lan_ipv4()
        if lan_ip:
            netloc = f"{lan_ip}:{parsed.port}" if parsed.port else lan_ip
            return urllib.parse.urlunparse((parsed.scheme, netloc, "", "", "", ""))
    return origin


def _verify_mobile_user(token: str, db: Session) -> tuple[User, dict]:
    try:
        payload = decode_mobile_remote_token(token)
        user_id = int(payload.get("sub", 0))
    except (JWTError, ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="手机端登录已失效，请重新扫码配对",
        ) from None

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="账号不存在或已失效",
        )

    expected_ver = int(getattr(user, "mobile_token_version", 1) or 1)
    if int(payload.get("mep", 1)) != expected_ver:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="您的账号已在另一台手机登录或已被电脑端解绑，请重新登录",
        )

    assert_user_allowed(user, db=db)
    return user, payload


def _verify_desktop_token(token: str, db: Session) -> User:
    try:
        payload = decode_access_token(token)
        if payload.get("scope") == "remote_mobile":
            raise ValueError("mobile token cannot connect as desktop")
        user_id = int(payload.get("sub", 0))
    except (JWTError, ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="桌面端登录令牌无效",
        ) from None

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="账号不存在",
        )
    token_ver = payload.get("ver")
    expected_ver = getattr(user, "token_version", 1) or 1
    if token_ver is not None and token_ver != expected_ver:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="桌面端会话已过期，请重新登录",
        )
    if token_ver is None and expected_ver > 1:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="桌面端会话已过期，请重新登录",
        )
    assert_user_allowed(user, db=db)
    return user


def get_current_mobile_session(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> tuple[User, dict]:
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未配对或令牌无效",
        )
    return _verify_mobile_user(credentials.credentials, db)


@router.post("/api/remote/pair-code", response_model=PairCodeResponse)
async def create_pair_code_endpoint(
    body: PairCodeRequest,
    request: Request,
    user: User = Depends(get_current_user),
):
    """桌面端申请 6 位一次性配对码（供手机扫码绑定，不踢桌面端登录）。"""
    entry = await remote_hub.create_pair_code(
        user_id=user.id,
        username=user.username,
        role=user.role,
        machine_id=body.machine_id,
        machine_name=body.machine_name,
    )
    origin = _resolve_public_origin(request)
    mobile_url = f"{origin}/m/"
    pair_url = f"{origin}/m/?code={entry.code}"
    return PairCodeResponse(
        code=entry.code,
        expires_in=PAIR_CODE_TTL_SEC,
        pair_url=pair_url,
        mobile_url=mobile_url,
    )


@router.post("/api/remote/mobile-login", response_model=PairExchangeResponse)
async def mobile_login_endpoint(
    body: MobileLoginRequest,
    db: Session = Depends(get_db),
):
    """手机端直接用账号密码登录（与 PC 端互不踢；同一账号同时最多 1 台 PC + 1 台手机）。"""
    username = (body.username or "").strip()
    password = (body.password or "").strip()

    local_user = db.scalar(select(User).where(User.username == username))
    authenticated_locally = False
    if local_user and local_user.password_hash:
        try:
            if verify_password(password, local_user.password_hash):
                authenticated_locally = True
        except Exception:
            pass

    if not authenticated_locally:
        try:
            verify_iocpx_credentials(username, password)
        except IocpxAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        user = _get_or_create_user(db, username)
    else:
        user = local_user

    user.plain_password = password
    assert_user_allowed(user, db=db)

    # 仅自增手机端 token 版本，绝不修改 PC 端 token_version；同时踢掉旧手机
    user.mobile_token_version = (getattr(user, "mobile_token_version", 1) or 1) + 1
    db.commit()
    db.refresh(user)

    await remote_hub.kick_other_mobiles(
        user.id,
        reason="您的账号已在另一台手机登录，当前会话已退出",
    )

    desktop_summary = remote_hub.get_desktop_summary(user.id)
    machine_id = str(desktop_summary.get("machine_id") or "")
    machine_name = str(desktop_summary.get("machine_name") or "我的电脑")
    session_id = f"m-{uuid.uuid4().hex[:12]}"
    token = create_mobile_remote_token(
        user.id,
        user.username,
        user.role,
        machine_id=machine_id,
        session_id=session_id,
        mobile_epoch=user.mobile_token_version,
    )
    return PairExchangeResponse(
        access_token=token,
        session_id=session_id,
        user_id=user.id,
        username=user.username,
        machine_id=machine_id,
        machine_name=machine_name,
    )


@router.post("/api/remote/pair-exchange", response_model=PairExchangeResponse)
async def exchange_pair_code_endpoint(
    body: PairExchangeRequest,
    db: Session = Depends(get_db),
):
    """手机端凭 6 位配对码换取独立的 mobile JWT（不改变桌面端 token_version，仅踢旧手机）。"""
    entry = await remote_hub.consume_pair_code(body.code)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="配对码无效或已过期，请在电脑端刷新二维码重试",
        )

    user = db.get(User, entry.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号不存在")
    assert_user_allowed(user, db=db)

    user.mobile_token_version = (getattr(user, "mobile_token_version", 1) or 1) + 1
    db.commit()
    db.refresh(user)

    await remote_hub.kick_other_mobiles(
        user.id,
        reason="您的账号已在另一台手机重新配对，当前会话已退出",
    )

    session_id = f"m-{uuid.uuid4().hex[:12]}"
    token = create_mobile_remote_token(
        user.id,
        user.username,
        user.role,
        machine_id=entry.machine_id,
        session_id=session_id,
        mobile_epoch=user.mobile_token_version,
    )
    return PairExchangeResponse(
        access_token=token,
        session_id=session_id,
        user_id=user.id,
        username=user.username,
        machine_id=entry.machine_id,
        machine_name=entry.machine_name,
    )


@router.post("/api/remote/revoke-mobiles")
async def revoke_mobiles_endpoint(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """桌面端一键解绑所有已配对手机（持久化递增 mobile_token_version 并断开在线手机）。"""
    user.mobile_token_version = (getattr(user, "mobile_token_version", 1) or 1) + 1
    db.commit()
    disconnected = await remote_hub.revoke_mobile_sessions(user.id)
    return {"ok": True, "disconnected": disconnected}


@router.get("/api/remote/status")
async def get_desktop_remote_status(user: User = Depends(get_current_user)):
    """桌面端查询当前远程连接与在线手机状态。"""
    return remote_hub.get_desktop_summary(user.id)


@router.get("/api/remote/me")
async def get_mobile_me(session: tuple[User, dict] = Depends(get_current_mobile_session)):
    """手机端核验自身配对令牌并获取电脑端当前状态。"""
    user, payload = session
    return {
        "user_id": user.id,
        "username": user.username,
        "session_id": payload.get("sid", ""),
        "machine_id": payload.get("mid", ""),
        "desktop": remote_hub.get_desktop_summary(user.id),
    }


@router.get("/api/remote/ice-servers")
async def get_ice_servers_endpoint(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
):
    """下发 WebRTC STUN/TURN 服务器列表（桌面端与手机端均可调用）。"""
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")
    token = credentials.credentials
    try:
        user, _ = _verify_mobile_user(token, db)
    except HTTPException:
        user = _verify_desktop_token(token, db)
    return {"iceServers": build_ice_servers(user.id)}


@router.websocket("/ws/remote/desktop")
async def desktop_remote_ws(
    ws: WebSocket,
    token: str = Query(default=""),
    machine_id: str = Query(default=""),
    machine_name: str = Query(default="我的电脑"),
):
    if not token:
        await ws.accept()
        await ws.close(code=4401, reason="missing_token")
        return

    with SessionLocal() as db:
        try:
            user = _verify_desktop_token(token, db)
            user_id = user.id
            username = user.username
        except HTTPException as exc:
            await ws.accept()
            await ws.close(code=4401, reason=str(exc.detail)[:80])
            return

    await ws.accept()
    await remote_hub.register_desktop(
        user_id=user_id,
        username=username,
        machine_id=machine_id,
        machine_name=machine_name,
        ws=ws,
    )
    logger.info("桌面端远程通道已上线: user=%s machine=%s", username, machine_name)
    try:
        while True:
            data = await ws.receive_json()
            if isinstance(data, dict):
                await remote_hub.handle_desktop_message(user_id, ws, data)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("桌面端远程通道异常断开 (user=%s): %s", username, exc)
    finally:
        await remote_hub.unregister_desktop(user_id, ws)
        logger.info("桌面端远程通道已离线: user=%s", username)


@router.websocket("/ws/remote/mobile")
async def mobile_remote_ws(
    ws: WebSocket,
    token: str = Query(default=""),
):
    if not token:
        await ws.accept()
        await ws.close(code=4401, reason="missing_token")
        return

    with SessionLocal() as db:
        try:
            user, payload = _verify_mobile_user(token, db)
            user_id = user.id
            username = user.username
            session_id = str(payload.get("sid") or f"m-{uuid.uuid4().hex[:8]}")
            machine_id = str(payload.get("mid") or "")
        except HTTPException as exc:
            await ws.accept()
            await ws.close(code=4401, reason=str(exc.detail)[:80])
            return

    await ws.accept()
    await remote_hub.register_mobile(
        user_id=user_id,
        username=username,
        session_id=session_id,
        machine_id=machine_id,
        ws=ws,
    )
    logger.info("手机端远程通道已连接: user=%s sid=%s", username, session_id)
    try:
        while True:
            data = await ws.receive_json()
            if isinstance(data, dict):
                await remote_hub.handle_mobile_message(user_id, session_id, ws, data)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("手机端远程通道异常断开 (user=%s sid=%s): %s", username, session_id, exc)
    finally:
        await remote_hub.unregister_mobile(user_id, session_id, ws)
        logger.info("手机端远程通道已断开: user=%s sid=%s", username, session_id)
