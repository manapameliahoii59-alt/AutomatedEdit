"""WorkBuddy 凭据池：导入解析、加密落库、单飞刷新、租约与异常状态机。

红线（见 violation_audit_implementation_report.md）：
- 违规检测强绑定 WorkBuddy 网关 + deepseek-v4.1-flash，全池不可用时直接不可用，
  绝不回落到官方 DeepSeek 或任何其他渠道。
- refresh_token 只在服务端使用（仅刷新接口携带 X-Refresh-Token），任何客户端
  接口都不得下发。
- Token 刷新按账号粒度加锁单飞，防止多台桌面端并发刷新导致旧 Token 失效。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import WorkBuddyCredential

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

WORKBUDDY_MODEL = "deepseek-v4.1-flash"
MODEL_SETTING_KEY = "workbuddy_model"

UUID_NAMESPACE = "dsh-connect-workbuddy/device/v1"
REFRESH_SKEW_SECONDS = 300  # access_token 临期 <5min 即刷新
REFRESH_TIMEOUT_SECONDS = 20
PROBE_TIMEOUT_SECONDS = 45

USER_AGENT_CLI = "CLI/2.63.2 CodeBuddy/2.63.2"

CN_CHAT_BASE = "https://copilot.tencent.com"
CN_ORIGIN = "https://www.codebuddy.cn"
GLOBAL_BASE_WORKBUDDY = "https://www.workbuddy.ai"
GLOBAL_BASE_CODEBUDDY = "https://www.codebuddy.ai"

STATUS_ACTIVE = "active"
STATUS_COOLDOWN = "cooldown"
STATUS_EXPIRED = "expired"
STATUS_DISABLED = "disabled"

COOLDOWN_SECONDS = {
    "credits_exhausted": 6 * 3600,
    "rate_limited": 5 * 60,
}

POOL_UNAVAILABLE_MESSAGE = (
    "WorkBuddy 检测服务当前不可用，请检查后台凭据或联系管理员"
)

WB_ENCRYPTED_MESSAGE = (
    "检测到 WorkBuddy 5.6+ 加密凭据，请使用 WorkBuddy 5.1 明文凭据"
    "或通过 dsh-connect-workbuddy 导出明文 JSON 后再上传"
)


class WorkBuddyPoolError(Exception):
    """WorkBuddy 凭据池通用错误。"""


class WorkBuddyPoolUnavailable(WorkBuddyPoolError):
    """无可用健康 WorkBuddy 账号（调用方必须直接中止，不得回退其他渠道）。"""


class WorkBuddyRefreshError(WorkBuddyPoolError):
    """调用 WorkBuddy 刷新接口失败。"""


# ---------------------------------------------------------------------------
# 时间 / 区域 / 网关
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    """返回 naive UTC（与数据库 DateTime 列保持一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def region_of(domain: str | None) -> str:
    text = (domain or "").strip().lower()
    if (
        text == "workbuddy.ai"
        or text.endswith(".workbuddy.ai")
        or text == "codebuddy.ai"
        or text.endswith(".codebuddy.ai")
    ):
        return "global"
    return "cn"


def gateway_for(domain: str | None) -> tuple[str, str]:
    """返回 (chat/refresh base, origin)。"""
    text = (domain or "").strip().lower()
    if text == "codebuddy.ai" or text.endswith(".codebuddy.ai"):
        return GLOBAL_BASE_CODEBUDDY, GLOBAL_BASE_CODEBUDDY
    if text == "workbuddy.ai" or text.endswith(".workbuddy.ai"):
        return GLOBAL_BASE_WORKBUDDY, GLOBAL_BASE_WORKBUDDY
    return CN_CHAT_BASE, CN_ORIGIN


def normalize_timestamp(value: Any, *, force_ms: bool = False) -> datetime | None:
    """把秒/毫秒时间戳（或 ISO 字符串）归一化为 naive UTC datetime。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        if force_ms or number > 1e12:
            number = number / 1000.0
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.replace(".", "", 1).isdigit():
            try:
                return normalize_timestamp(float(text), force_ms=force_ms)
            except ValueError:
                return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    return None


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


@dataclass
class ParsedCredential:
    account_id: str
    region: str
    domain: str
    uid: str
    uin: str
    enterprise_id: str
    nickname: str
    access_token: str
    refresh_token: str
    expires_at: datetime | None
    refresh_expires_at: datetime | None


def _clean_str(value: Any) -> str:
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value).strip()


def _first_str(*sources: dict[str, Any], keys: tuple[str, ...]) -> str:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if value is None:
                continue
            text = _clean_str(value)
            if text:
                return text
    return ""


def _is_encrypted_field(value: Any) -> bool:
    if isinstance(value, dict):
        return "$wbEncrypted" in value
    return False


def _extract_entries(document: Any) -> list[dict[str, Any]]:
    if isinstance(document, list):
        return [item for item in document if isinstance(item, dict)]
    if isinstance(document, dict):
        for key in ("accounts", "data", "records"):
            nested = document.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
        return [document]
    return []


def _parse_auth_raw(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _parse_one(entry: dict[str, Any]) -> ParsedCredential:
    auth = entry.get("auth") if isinstance(entry.get("auth"), dict) else None
    account = entry.get("account") if isinstance(entry.get("account"), dict) else {}
    auth_raw = _parse_auth_raw(entry.get("auth_raw") if "auth_raw" in entry else entry.get("authRaw"))

    top = entry
    sources = [auth or {}, top, account, auth_raw]

    access_raw = None
    refresh_raw = None
    if auth is not None:
        access_raw = auth.get("accessToken", auth.get("access_token"))
        refresh_raw = auth.get("refreshToken", auth.get("refresh_token"))
    if access_raw is None:
        access_raw = top.get("accessToken", top.get("access_token"))
    if refresh_raw is None:
        refresh_raw = top.get("refreshToken", top.get("refresh_token"))

    if _is_encrypted_field(access_raw) or _is_encrypted_field(refresh_raw):
        raise ValueError(WB_ENCRYPTED_MESSAGE)

    access_token = _clean_str(access_raw)
    refresh_token = _clean_str(refresh_raw)
    if not access_token and not refresh_token:
        raise ValueError("凭据缺少 accessToken/refreshToken")

    domain = _first_str(*sources, keys=("domain",))
    uid = _first_str(account, top, auth_raw, keys=("uid", "userId", "user_id"))
    uin = _first_str(account, top, auth_raw, keys=("uin",))
    enterprise_id = _first_str(
        account, top, auth_raw, keys=("enterpriseId", "enterprise_id", "tenantId", "tenant_id")
    )
    nickname = _first_str(
        account, top, keys=("nickname", "displayName", "display_name", "name")
    )

    expires_value = None
    expires_force_ms = False
    for source in sources:
        for key in ("expiresAt", "expires_at", "expiresAtMs", "expires_at_ms"):
            if source.get(key) is not None:
                expires_value = source.get(key)
                expires_force_ms = key.endswith("Ms") or key.endswith("_ms")
                break
        if expires_value is not None:
            break
    refresh_expires_value = None
    refresh_expires_force_ms = False
    for source in sources:
        for key in (
            "refreshExpiresAt",
            "refresh_expires_at",
            "refreshExpiresAtMs",
            "refresh_expires_at_ms",
        ):
            if source.get(key) is not None:
                refresh_expires_value = source.get(key)
                refresh_expires_force_ms = key.endswith("Ms") or key.endswith("_ms")
                break
        if refresh_expires_value is not None:
            break

    region = region_of(domain)
    identity = uin or uid
    if not identity:
        seed = access_token or refresh_token
        identity = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    account_id = f"{region}:{identity}"

    return ParsedCredential(
        account_id=account_id,
        region=region,
        domain=domain,
        uid=uid,
        uin=uin,
        enterprise_id=enterprise_id,
        nickname=nickname,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=normalize_timestamp(expires_value, force_ms=expires_force_ms),
        refresh_expires_at=normalize_timestamp(
            refresh_expires_value, force_ms=refresh_expires_force_ms
        ),
    )


def parse_credentials_document(document: Any) -> tuple[list[ParsedCredential], list[str]]:
    """解析 WorkBuddy 5.1 明文 / vault / 批量导出 JSON；返回 (凭据列表, 错误提示列表)。"""
    entries = _extract_entries(document)
    if not entries:
        return [], ["未在文件中找到任何 WorkBuddy 账号凭据"]
    parsed: list[ParsedCredential] = []
    errors: list[str] = []
    for index, entry in enumerate(entries, start=1):
        try:
            parsed.append(_parse_one(entry))
        except ValueError as exc:
            message = str(exc)
            if message == WB_ENCRYPTED_MESSAGE:
                errors.append(message)
            else:
                errors.append(f"第 {index} 条凭据无效：{message}")
        except Exception as exc:  # noqa: BLE001 - 上传解析需对管理员给出明确提示
            errors.append(f"第 {index} 条凭据解析失败：{exc}")
    return parsed, errors


# ---------------------------------------------------------------------------
# 加密
# ---------------------------------------------------------------------------

_FERNET_CACHE: dict[str, Fernet] = {}
_FERNET_GUARD = threading.Lock()


def _derive_fernet_key() -> bytes:
    secret = (getattr(settings, "secret_key", "") or "").strip() or str(
        getattr(settings, "jwt_secret", "") or ""
    )
    if not secret:
        raise WorkBuddyPoolError("服务端未配置凭据加密密钥（secret_key/jwt_secret）")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"automated-edit/workbuddy-credentials",
        info=b"workbuddy-credential-v1",
    )
    return hkdf.derive(secret.encode("utf-8"))


def _fernet() -> Fernet:
    key_bytes = _derive_fernet_key()
    cache_key = hashlib.sha256(key_bytes).hexdigest()
    with _FERNET_GUARD:
        cached = _FERNET_CACHE.get(cache_key)
        if cached is None:
            cached = Fernet(_b64(key_bytes))
            _FERNET_CACHE[cache_key] = cached
        return cached


def _b64(raw: bytes) -> bytes:
    import base64

    return base64.urlsafe_b64encode(raw)


def encrypt_token(value: str) -> str:
    text = value or ""
    if not text:
        return ""
    return _fernet().encrypt(text.encode("utf-8")).decode("ascii")


def decrypt_token(value: str) -> str:
    text = value or ""
    if not text:
        return ""
    try:
        return _fernet().decrypt(text.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise WorkBuddyPoolError("WorkBuddy 凭据解密失败（密钥可能已更换）") from exc


# ---------------------------------------------------------------------------
# 导入 / 池状态
# ---------------------------------------------------------------------------

_TOKEN_CACHE: dict[str, tuple[datetime | None, str, str]] = {}
# account_id -> (expires_at, access_token, refresh_token)
_CACHE_GUARD = threading.Lock()

_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_REFRESH_LOCKS_GUARD = threading.Lock()


def _account_lock(account_id: str) -> threading.Lock:
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[account_id] = lock
        return lock


def _cache_set(account_id: str, expires_at: datetime | None, access: str, refresh: str) -> None:
    with _CACHE_GUARD:
        _TOKEN_CACHE[account_id] = (expires_at, access, refresh)


def _cache_get(account_id: str) -> tuple[datetime | None, str, str] | None:
    with _CACHE_GUARD:
        return _TOKEN_CACHE.get(account_id)


def clear_token_cache(account_id: str | None = None) -> None:
    with _CACHE_GUARD:
        if account_id is None:
            _TOKEN_CACHE.clear()
        else:
            _TOKEN_CACHE.pop(account_id, None)


def import_credentials(
    db: Session,
    document: Any,
    *,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """导入解析后的凭据文档；返回导入摘要。

    去重规则：account_id 重复时仅当新到期时间更晚或 force=True 时覆盖 Token。
    """
    parsed, errors = parse_credentials_document(document)
    encrypted = any(WB_ENCRYPTED_MESSAGE in message for message in errors)
    result: dict[str, Any] = {
        "total": len(parsed) + len(errors),
        "added": 0,
        "updated": 0,
        "skipped": 0,
        "errors": errors,
        "encrypted_detected": encrypted,
        "messages": list(errors),
    }
    for item in parsed:
        existing = db.scalar(
            select(WorkBuddyCredential).where(
                WorkBuddyCredential.account_id == item.account_id
            )
        )
        if existing is None:
            row = WorkBuddyCredential(
                account_id=item.account_id,
                region=item.region,
                domain=item.domain,
                uid=item.uid,
                uin=item.uin,
                enterprise_id=item.enterprise_id,
                nickname=item.nickname,
                access_token_enc=encrypt_token(item.access_token),
                refresh_token_enc=encrypt_token(item.refresh_token),
                expires_at=item.expires_at,
                refresh_expires_at=item.refresh_expires_at,
                priority=100,
                is_active=True,
                status=STATUS_ACTIVE,
            )
            db.add(row)
            result["added"] += 1
            continue

        newer_expiry = item.expires_at is not None and (
            existing.expires_at is None or item.expires_at > existing.expires_at
        )
        if not (force or newer_expiry):
            result["skipped"] += 1
            continue

        existing.region = item.region
        existing.domain = item.domain
        existing.uid = item.uid or existing.uid
        existing.uin = item.uin or existing.uin
        existing.enterprise_id = item.enterprise_id or existing.enterprise_id
        existing.nickname = item.nickname or existing.nickname
        if item.access_token:
            existing.access_token_enc = encrypt_token(item.access_token)
        if item.refresh_token:
            existing.refresh_token_enc = encrypt_token(item.refresh_token)
        existing.expires_at = item.expires_at or existing.expires_at
        existing.refresh_expires_at = (
            item.refresh_expires_at or existing.refresh_expires_at
        )
        if existing.is_active:
            existing.status = STATUS_ACTIVE
            existing.cooldown_until = None
            existing.last_error = ""
        clear_token_cache(existing.account_id)
        result["updated"] += 1

    db.commit()
    return result


def _usable_for_lease(cred: WorkBuddyCredential, now: datetime) -> bool:
    if not cred.is_active:
        return False
    if cred.status in (STATUS_DISABLED, STATUS_EXPIRED):
        return False
    if cred.refresh_expires_at is not None and cred.refresh_expires_at <= now:
        cred.status = STATUS_EXPIRED
        cred.last_error = "refresh_token 已过期"
        return False
    if cred.status == STATUS_COOLDOWN:
        if cred.cooldown_until is not None and cred.cooldown_until > now:
            return False
        cred.status = STATUS_ACTIVE
        cred.cooldown_until = None
        cred.last_error = ""
    return True


def _pool_rows(db: Session) -> list[WorkBuddyCredential]:
    return list(
        db.scalars(
            select(WorkBuddyCredential).order_by(
                WorkBuddyCredential.priority.asc(), WorkBuddyCredential.id.asc()
            )
        ).all()
    )


# ---------------------------------------------------------------------------
# 上游协议
# ---------------------------------------------------------------------------


def refresh_headers(credential: WorkBuddyCredential, refresh_token: str) -> dict[str, str]:
    """刷新接口请求头；X-Refresh-Token 只允许出现在此接口。"""
    _, origin = gateway_for(credential.domain)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin,
        "Referer": f"{origin}/",
        "User-Agent": USER_AGENT_CLI,
        "X-Refresh-Token": refresh_token,
        "X-Auth-Refresh-Source": "workbuddy",
    }
    if (credential.enterprise_id or "").strip():
        headers["X-Enterprise-Id"] = credential.enterprise_id.strip()
    return headers


def refresh_url(credential: WorkBuddyCredential) -> str:
    base, _origin = gateway_for(credential.domain)
    return f"{base}/v2/plugin/auth/token/refresh"


def post_refresh(credential: WorkBuddyCredential, refresh_token: str) -> dict[str, Any]:
    import httpx

    url = refresh_url(credential)
    headers = refresh_headers(credential, refresh_token)
    try:
        response = httpx.post(url, headers=headers, timeout=REFRESH_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - 网络异常统一转成刷新失败
        raise WorkBuddyRefreshError(f"WorkBuddy 刷新接口网络异常：{exc}") from exc
    try:
        payload = response.json()
    except Exception:
        payload = None
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("code") != 0:
        code = ""
        message = ""
        if isinstance(payload, dict):
            code = str(payload.get("code") or "")
            data = payload.get("data")
            if isinstance(data, dict):
                code = code or str(data.get("code") or "")
            message = str(
                payload.get("msg")
                or payload.get("message")
                or payload.get("displayMsg")
                or ""
            )
        raise WorkBuddyRefreshError(
            f"WorkBuddy 刷新失败（HTTP {response.status_code}，code={code or '-'}）：{message or '上游拒绝'}"
        )
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    access_token = _clean_str(data.get("accessToken") or data.get("access_token"))
    if not access_token:
        raise WorkBuddyRefreshError("WorkBuddy 刷新响应缺少 accessToken")
    outcome: dict[str, Any] = {"access_token": access_token}
    new_refresh = _clean_str(data.get("refreshToken") or data.get("refresh_token"))
    if new_refresh:
        outcome["refresh_token"] = new_refresh
    try:
        expires_in = int(data.get("expiresIn") or data.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    if expires_in > 0:
        outcome["expires_in"] = expires_in
    try:
        refresh_expires_in = int(
            data.get("refreshExpiresIn") or data.get("refresh_expires_in") or 0
        )
    except (TypeError, ValueError):
        refresh_expires_in = 0
    if refresh_expires_in > 0:
        outcome["refresh_expires_in"] = refresh_expires_in
    domain = _clean_str(data.get("domain"))
    if domain:
        outcome["domain"] = domain
    return outcome


def _apply_refresh_outcome(
    cred: WorkBuddyCredential, outcome: dict[str, Any], now: datetime
) -> None:
    cred.access_token_enc = encrypt_token(outcome["access_token"])
    if outcome.get("refresh_token"):
        cred.refresh_token_enc = encrypt_token(outcome["refresh_token"])
    expires_in = outcome.get("expires_in")
    if expires_in:
        cred.expires_at = now + timedelta(seconds=int(expires_in))
    refresh_expires_in = outcome.get("refresh_expires_in")
    if refresh_expires_in:
        cred.refresh_expires_at = now + timedelta(seconds=int(refresh_expires_in))
    if outcome.get("domain"):
        cred.domain = outcome["domain"]
        cred.region = region_of(outcome["domain"])
    cred.status = STATUS_ACTIVE
    cred.cooldown_until = None
    cred.last_error = ""
    refresh_token_plain = outcome.get("refresh_token") or ""
    if not refresh_token_plain:
        try:
            refresh_token_plain = decrypt_token(cred.refresh_token_enc)
        except WorkBuddyPoolError:
            refresh_token_plain = ""
    _cache_set(cred.account_id, cred.expires_at, outcome["access_token"], refresh_token_plain)


def _refresh_locked(
    db: Session,
    cred: WorkBuddyCredential,
    *,
    now: datetime,
    force: bool = False,
) -> WorkBuddyCredential:
    """在账号锁内刷新 access_token（单飞）。"""
    lock = _account_lock(cred.account_id)
    with lock:
        # 双检：等锁期间可能已被其他线程/请求刷新完成
        if not force:
            try:
                db.refresh(cred)
            except Exception:
                pass
            if (
                cred.access_token_enc
                and cred.expires_at is not None
                and cred.expires_at > now + timedelta(seconds=REFRESH_SKEW_SECONDS)
            ):
                return cred
            cached = _cache_get(cred.account_id)
            if cached is not None:
                cached_expires, cached_access, cached_refresh = cached
                if cached_expires is not None and cached_expires > now + timedelta(
                    seconds=REFRESH_SKEW_SECONDS
                ):
                    cred.access_token_enc = encrypt_token(cached_access)
                    cred.expires_at = cached_expires
                    if cached_refresh:
                        cred.refresh_token_enc = encrypt_token(cached_refresh)
                    cred.status = STATUS_ACTIVE
                    cred.cooldown_until = None
                    cred.last_error = ""
                    db.commit()
                    return cred
        else:
            try:
                db.refresh(cred)
            except Exception:
                pass

        refresh_token = decrypt_token(cred.refresh_token_enc)
        if not refresh_token:
            raise WorkBuddyRefreshError("WorkBuddy 凭据缺少 refresh_token，无法刷新")
        outcome = post_refresh(cred, refresh_token)
        _apply_refresh_outcome(cred, outcome, now)
        db.commit()
        return cred


# ---------------------------------------------------------------------------
# 设备虚拟头（服务端探针使用；桌面端另有等价实现）
# ---------------------------------------------------------------------------

_SALT_LOCK = threading.Lock()


def _device_salt_file():
    from pathlib import Path
    import os

    override = (os.environ.get("AE_WORKBUDDY_SALT_FILE") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / ".workbuddy-device.json"


def load_or_create_device_salt() -> str:
    import json as _json
    import secrets

    path = _device_salt_file()
    with _SALT_LOCK:
        try:
            if path.is_file():
                data = _json.loads(path.read_text(encoding="utf-8"))
                salt = str(data.get("salt") or "")
                if len(salt) == 64 and all(c in "0123456789abcdef" for c in salt):
                    return salt
        except Exception:
            pass
        salt = secrets.token_hex(32)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                _json.dumps({"version": 1, "salt": salt}), encoding="utf-8"
            )
        except Exception:
            logger.warning("写入 WorkBuddy 虚拟设备盐失败: %s", path)
        return salt


def derive_device_id(uid: str, purpose: str, salt: str) -> str:
    if not uid or not salt:
        return ""
    source = f"{UUID_NAMESPACE}\0{salt}\0{purpose}\0{uid}".encode("utf-8")
    return hashlib.sha256(source).hexdigest()[:36]


def chat_headers(
    *,
    access_token: str,
    region: str,
    domain: str,
    uid: str,
    enterprise_id: str,
) -> dict[str, str]:
    """按报告 3.4 构造 Chat 请求头（绝不包含 X-Refresh-Token）。"""
    base, origin = gateway_for(domain)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": USER_AGENT_CLI,
        "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1",
        "Accept-Language": "en-US" if region == "global" else "zh-CN",
        "Origin": origin,
        "Referer": f"{origin}/",
        "X-Product": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Version": "5.8.3",
        "X-Agent-Purpose": "conversation",
        "X-Conversation-ID": str(uuid.uuid4()),
        "X-Conversation-Request-ID": str(uuid.uuid4()),
        "X-Conversation-Message-ID": str(uuid.uuid4()),
    }
    headers["X-Root-Request-ID"] = headers["X-Conversation-Request-ID"]
    if uid:
        headers["X-User-Id"] = uid
    else:
        headers["X-No-User-Id"] = "1"
    if enterprise_id:
        headers["X-Enterprise-Id"] = enterprise_id
    else:
        headers["X-No-Enterprise-Id"] = "1"
    if domain:
        headers["X-Domain"] = domain
    else:
        headers["X-No-Department-Info"] = "1"
    if uid:
        try:
            salt = load_or_create_device_salt()
        except Exception:
            salt = ""
        machine_id = derive_device_id(uid, "machine", salt)
        session_id = derive_device_id(uid, "session", salt)
        if machine_id:
            headers["X-Machine-ID"] = machine_id
        if session_id:
            headers["X-Session-ID"] = session_id
    return headers


def _extract_error_code(payload: Any) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "", ""
    code = str(payload.get("code") or "")
    message = str(
        payload.get("msg")
        or payload.get("message")
        or payload.get("displayMsg")
        or payload.get("displayTips")
        or ""
    )
    if not code and isinstance(payload.get("error"), dict):
        error = payload["error"]
        code = str(error.get("code") or "")
        if not message:
            message = str(error.get("message") or error.get("msg") or "")
        data = error.get("data")
        if isinstance(data, dict):
            code = code or str(data.get("code") or "")
    if not code and isinstance(payload.get("data"), dict):
        data = payload["data"]
        code = str(data.get("code") or "")
        if not message:
            message = str(data.get("msg") or data.get("message") or "")
    return code, message


def probe_chat(
    credential: WorkBuddyCredential,
    access_token: str,
    *,
    timeout: float = PROBE_TIMEOUT_SECONDS,
) -> tuple[bool, str, int]:
    """最小 SSE 探针：固定 WorkBuddy + deepseek-v4.1-flash。"""
    import httpx

    base, _origin = gateway_for(credential.domain)
    url = f"{base}/v2/chat/completions"
    headers = chat_headers(
        access_token=access_token,
        region=credential.region,
        domain=credential.domain,
        uid=credential.uid,
        enterprise_id=credential.enterprise_id,
    )
    body = {
        "model": WORKBUDDY_MODEL,
        "stream": True,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "ping"},
        ],
    }
    started = time.monotonic()
    try:
        with httpx.stream(
            "POST", url, headers=headers, json=body, timeout=timeout
        ) as response:
            if response.status_code != 200:
                text = response.read().decode("utf-8", errors="replace")[:1000]
                try:
                    payload = json.loads(text)
                except Exception:
                    payload = None
                code, message = _extract_error_code(payload)
                elapsed = int((time.monotonic() - started) * 1000)
                return (
                    False,
                    f"HTTP {response.status_code}"
                    + (f" / code {code}" if code else "")
                    + (f"：{message[:200]}" if message else ""),
                    elapsed,
                )
            got_data = False
            for line in response.iter_lines():
                line = (line or "").strip()
                if not line.startswith("data:"):
                    if not got_data and line.startswith("{"):
                        # 某些网关会在 200 下返回 JSON 错误信封
                        try:
                            payload = json.loads(line)
                        except Exception:
                            continue
                        code, message = _extract_error_code(payload)
                        if code and code != "0":
                            elapsed = int((time.monotonic() - started) * 1000)
                            return False, f"业务错误 code {code}：{message[:200]}", elapsed
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                got_data = True
                if data == "[DONE]":
                    break
                try:
                    payload = json.loads(data)
                except Exception:
                    continue
                if isinstance(payload, dict):
                    code, message = _extract_error_code(payload)
                    if code and code != "0":
                        elapsed = int((time.monotonic() - started) * 1000)
                        return False, f"业务错误 code {code}：{message[:200]}", elapsed
                # 收到首个合法 SSE 数据块即代表通道可用
                break
            elapsed = int((time.monotonic() - started) * 1000)
            if got_data:
                return True, "通道连通，WorkBuddy + deepseek-v4.1-flash 可用", elapsed
            return False, "上游返回 200 但未收到 SSE 数据", elapsed
    except Exception as exc:  # noqa: BLE001
        elapsed = int((time.monotonic() - started) * 1000)
        return False, f"连通性测试失败：{exc}", elapsed


def test_connection(
    db: Session,
    cred: WorkBuddyCredential,
    *,
    now: datetime | None = None,
) -> tuple[bool, str, int]:
    now = now or utcnow()
    try:
        _refresh_locked(db, cred, now=now, force=False)
    except WorkBuddyRefreshError as exc:
        return False, str(exc), 0
    except WorkBuddyPoolError as exc:
        return False, str(exc), 0
    try:
        access_token = decrypt_token(cred.access_token_enc)
    except WorkBuddyPoolError as exc:
        return False, str(exc), 0
    if not access_token:
        return False, "凭据缺少 access_token", 0
    success, message, elapsed = probe_chat(cred, access_token)
    if success:
        cred.status = STATUS_ACTIVE
        cred.cooldown_until = None
        cred.last_error = ""
    else:
        cred.last_error = message[:1000]
    cred.last_used_at = now
    db.commit()
    return success, message, elapsed


# ---------------------------------------------------------------------------
# 租约 / 异常上报
# ---------------------------------------------------------------------------


def _lease_for_credential(cred: WorkBuddyCredential, now: datetime) -> dict[str, Any]:
    access_token = decrypt_token(cred.access_token_enc)
    if not access_token:
        raise WorkBuddyPoolError("WorkBuddy 凭据缺少 access_token")
    cred.last_used_at = now
    return {
        "credential_id": cred.id,
        "access_token": access_token,
        "region": cred.region,
        "domain": cred.domain,
        "uid": cred.uid,
        "enterprise_id": cred.enterprise_id,
        "expires_at": cred.expires_at,
        "model": WORKBUDDY_MODEL,
    }


def _select_and_lease(
    db: Session,
    now: datetime,
    *,
    exclude_ids: Iterable[int] = (),
) -> dict[str, Any]:
    excluded = set(exclude_ids)
    last_error = ""
    reasons: list[str] = []
    rows = _pool_rows(db)
    for cred in rows:
        if cred.id in excluded:
            continue
        if not _usable_for_lease(cred, now):
            continue
        try:
            if (
                not cred.access_token_enc
                or cred.expires_at is None
                or cred.expires_at <= now + timedelta(seconds=REFRESH_SKEW_SECONDS)
            ):
                _refresh_locked(db, cred, now=now)
            lease = _lease_for_credential(cred, now)
        except WorkBuddyRefreshError as exc:
            cred.status = STATUS_EXPIRED
            cred.last_error = str(exc)[:1000]
            db.commit()
            last_error = str(exc)
            reasons.append(f"账号 #{cred.id} 刷新失败")
            continue
        except WorkBuddyPoolError as exc:
            cred.status = STATUS_EXPIRED
            cred.last_error = str(exc)[:1000]
            db.commit()
            last_error = str(exc)
            reasons.append(f"账号 #{cred.id} 不可用")
            continue
        _cache_set(
            cred.account_id,
            cred.expires_at,
            lease["access_token"],
            "",
        )
        db.commit()
        return lease

    message = POOL_UNAVAILABLE_MESSAGE
    detail_parts = reasons[:3]
    if last_error:
        detail_parts.append(last_error[:200])
    raise WorkBuddyPoolUnavailable(
        message + ("（" + "；".join(detail_parts) + "）" if detail_parts else "")
    )


def lease_credential(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """租借一个可用账号的短期 access_token（绝不含 refresh_token）。"""
    now = now or utcnow()
    return _select_and_lease(db, now)


def report_issue(
    db: Session,
    *,
    credential_id: int,
    reason: str,
    upstream_code: str = "",
    detail: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """处理桌面端上报的上游异常，并返回下一个可用租约（或抛不可用）。"""
    now = now or utcnow()
    reason = (reason or "").strip().lower()
    code_text = (upstream_code or "").strip()
    detail_text = (detail or "").strip()
    summary = " ".join(part for part in (code_text, detail_text) if part)[:1000]

    cred = db.get(WorkBuddyCredential, int(credential_id))
    if cred is None:
        logger.warning("WorkBuddy 上报未知凭据 id=%s reason=%s", credential_id, reason)
        return _select_and_lease(db, now)

    logger.warning(
        "WorkBuddy 异常上报 credential_id=%s reason=%s code=%s detail=%s",
        credential_id,
        reason,
        code_text,
        detail_text[:300],
    )

    if reason == "auth_expired":
        try:
            _refresh_locked(db, cred, now=now, force=True)
        except WorkBuddyPoolError as exc:
            cred.status = STATUS_EXPIRED
            cred.last_error = str(exc)[:1000]
            db.commit()
            return _select_and_lease(db, now, exclude_ids={cred.id})
        cred.last_used_at = now
        db.commit()
        return _lease_for_credential(cred, now)

    if reason in ("credits_exhausted", "rate_limited"):
        seconds = COOLDOWN_SECONDS[reason]
        cred.status = STATUS_COOLDOWN
        cred.cooldown_until = now + timedelta(seconds=seconds)
        cred.last_error = summary or reason
        db.commit()
        return _select_and_lease(db, now, exclude_ids={cred.id})

    if reason == "account_restricted":
        cred.status = STATUS_DISABLED
        cred.cooldown_until = None
        cred.last_error = summary or reason
        db.commit()
        return _select_and_lease(db, now, exclude_ids={cred.id})

    if reason == "upstream_incompatible":
        cred.last_error = f"upstream_incompatible {summary}".strip()
        db.commit()
        return _select_and_lease(db, now, exclude_ids={cred.id})

    # policy_reject 或其他未分类原因：仅记录诊断信息，不封禁账号
    cred.last_error = (summary or reason).strip()
    db.commit()
    return _select_and_lease(db, now, exclude_ids={cred.id})


# ---------------------------------------------------------------------------
# 管理后台辅助
# ---------------------------------------------------------------------------


def get_model_name(db: Session | None = None) -> str:
    """只允许 WorkBuddy 渠道下的 deepseek-v4.1-flash。"""
    return WORKBUDDY_MODEL


def pool_stats(db: Session) -> dict[str, int]:
    now = utcnow()
    rows = _pool_rows(db)
    total = len(rows)
    available = 0
    cooldown = 0
    expired = 0
    inactive = 0
    for cred in rows:
        if not cred.is_active:
            inactive += 1
        elif cred.status == STATUS_COOLDOWN and (
            cred.cooldown_until is None or cred.cooldown_until > now
        ):
            cooldown += 1
        elif cred.status in (STATUS_EXPIRED, STATUS_DISABLED) or (
            cred.refresh_expires_at is not None and cred.refresh_expires_at <= now
        ):
            expired += 1
        else:
            available += 1
    return {
        "total": total,
        "available": available,
        "cooldown": cooldown,
        "expired": expired,
        "inactive": inactive,
    }


def mask_uid(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return "—"
    if len(text) <= 6:
        return text[:2] + "***"
    return f"{text[:4]}***{text[-4:]}"


def admin_set_active(db: Session, cred: WorkBuddyCredential, active: bool) -> None:
    cred.is_active = bool(active)
    if active:
        cred.status = STATUS_ACTIVE
        cred.cooldown_until = None
        cred.last_error = ""
    else:
        cred.status = STATUS_DISABLED
    clear_token_cache(cred.account_id)
    db.commit()


def admin_delete(db: Session, cred: WorkBuddyCredential) -> None:
    account_id = cred.account_id
    db.delete(cred)
    db.commit()
    clear_token_cache(account_id)


def admin_refresh(db: Session, cred: WorkBuddyCredential) -> None:
    _refresh_locked(db, cred, now=utcnow(), force=True)


def serialize_credential_for_admin(cred: WorkBuddyCredential) -> dict[str, Any]:
    now = utcnow()
    status = cred.status
    if status == STATUS_ACTIVE and cred.refresh_expires_at is not None and cred.refresh_expires_at <= now:
        status = STATUS_EXPIRED
    return {
        "id": cred.id,
        "account_id": cred.account_id,
        "region": cred.region,
        "domain": cred.domain or "—",
        "uid_masked": mask_uid(cred.uid or cred.uin),
        "nickname": cred.nickname or "—",
        "enterprise_id": cred.enterprise_id or "—",
        "expires_at": cred.expires_at,
        "refresh_expires_at": cred.refresh_expires_at,
        "priority": cred.priority,
        "is_active": bool(cred.is_active),
        "status": status,
        "cooldown_until": cred.cooldown_until,
        "last_error": cred.last_error or "",
        "last_used_at": cred.last_used_at,
        "has_refresh_token": bool(cred.refresh_token_enc),
        "created_at": cred.created_at,
        "updated_at": cred.updated_at,
    }
