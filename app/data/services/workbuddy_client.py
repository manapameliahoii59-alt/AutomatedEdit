"""纯 Python WorkBuddy 上游推理客户端（强绑定 WorkBuddy + deepseek-v4.1-flash）。

红线：
- 只向 WorkBuddy 网关发请求；全池不可用 / 上游异常时抛出
  WorkBuddyUnavailableError，**绝不**读取或回落到官方 DeepSeek、DashScope 或
  任何其他渠道（本模块不 import 也不引用任何其他大模型配置）。
- 仅内存持有服务端租借的短期 access_token；不写 config.json / 缓存文件 / 日志。
- Chat 请求绝不携带 X-Refresh-Token；刷新由服务端加锁单飞完成。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

import requests

from app.common.my_logger import my_logger as logger

WORKBUDDY_MODEL = "deepseek-v4.1-flash"
CLIENT_UA = "CLI/2.63.2 CodeBuddy/2.63.2"
DEVICE_ID_NAMESPACE = "dsh-connect-workbuddy/device/v1"
STABLE_KEY_SCHEME = "dsh-stable-conversation-id/v1"

CN_CHAT_BASE = "https://copilot.tencent.com"
CN_ORIGIN = "https://www.codebuddy.cn"
GLOBAL_BASE_WORKBUDDY = "https://www.workbuddy.ai"
GLOBAL_BASE_CODEBUDDY = "https://www.codebuddy.ai"

POOL_UNAVAILABLE_MESSAGE = (
    "WorkBuddy 检测服务当前不可用，请检查后台凭据或联系管理员"
)

LEASE_REFRESH_MARGIN_SECONDS = 120
HTTP_TIMEOUT_SECONDS = 180
RATE_LIMIT_BACKOFF_SECONDS = (2.0, 5.0, 10.0)
MAX_REROUTE_ATTEMPTS = 4


class WorkBuddyError(Exception):
    """WorkBuddy 推理客户端错误基类。"""


class WorkBuddyUnavailableError(WorkBuddyError):
    """WorkBuddy 服务不可用（全池无健康账号 / 通道异常）——必须中止检测，禁止回退。"""


class WorkBuddyRequestError(WorkBuddyError):
    """上游返回了已分类的业务错误（例如单帧 policy_reject）。"""

    def __init__(
        self,
        message: str,
        *,
        category: str = "",
        upstream_code: str = "",
        http_status: int | None = None,
        detail: str = "",
    ):
        super().__init__(message)
        self.category = category
        self.upstream_code = upstream_code
        self.http_status = http_status
        self.detail = detail or ""


# ---------------------------------------------------------------------------
# 区域 / 网关
# ---------------------------------------------------------------------------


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


def accept_language_for(region: str) -> str:
    return "en-US" if (region or "").strip().lower() == "global" else "zh-CN"


# ---------------------------------------------------------------------------
# 虚拟设备头（本机持久化随机盐 + uid 派生）
# ---------------------------------------------------------------------------


def _device_salt_path() -> str:
    override = (os.environ.get("AE_WORKBUDDY_DEVICE_SALT_FILE") or "").strip()
    if override:
        return override
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, ".automatededit", "workbuddy_device.json")


_SALT_LOCK = threading.Lock()


def load_or_create_device_salt(path: str | None = None) -> str:
    target = path or _device_salt_path()
    with _SALT_LOCK:
        try:
            if os.path.isfile(target):
                with open(target, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                salt = str(data.get("salt") or "")
                if len(salt) == 64 and all(c in "0123456789abcdef" for c in salt):
                    return salt
        except Exception:
            pass
        salt = secrets.token_hex(32)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "salt": salt}, fh)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 WorkBuddy 虚拟设备盐失败: {}", exc)
        return salt


def derive_device_id(uid: str, purpose: str, salt: str) -> str:
    if not uid or not salt:
        return ""
    source = f"{DEVICE_ID_NAMESPACE}\0{salt}\0{purpose}\0{uid}".encode("utf-8")
    return hashlib.sha256(source).hexdigest()[:36]


# ---------------------------------------------------------------------------
# 请求头 / 请求体
# ---------------------------------------------------------------------------


def build_chat_headers(
    *,
    access_token: str,
    region: str,
    domain: str,
    uid: str,
    enterprise_id: str,
    device_salt: str = "",
    conversation_id: str | None = None,
) -> dict[str, str]:
    """按报告 3.4 构造 Chat 请求头（绝不包含 X-Refresh-Token）。"""
    _base, origin = gateway_for(domain)
    request_id = str(uuid.uuid4())
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": CLIENT_UA,
        "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1",
        "Accept-Language": accept_language_for(region),
        "Origin": origin,
        "Referer": f"{origin}/",
        "X-Product": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Version": "5.8.3",
        "X-Agent-Purpose": "conversation",
        "X-Conversation-ID": conversation_id or str(uuid.uuid4()),
        "X-Conversation-Request-ID": request_id,
        "X-Root-Request-ID": request_id,
        "X-Conversation-Message-ID": str(uuid.uuid4()),
    }
    uid_text = (uid or "").strip()
    enterprise_text = (enterprise_id or "").strip()
    domain_text = (domain or "").strip()
    if uid_text:
        headers["X-User-Id"] = uid_text
    else:
        headers["X-No-User-Id"] = "1"
    if enterprise_text:
        headers["X-Enterprise-Id"] = enterprise_text
    else:
        headers["X-No-Enterprise-Id"] = "1"
    if domain_text:
        headers["X-Domain"] = domain_text
    else:
        headers["X-No-Department-Info"] = "1"
    if uid_text and device_salt:
        machine_id = derive_device_id(uid_text, "machine", device_salt)
        session_id = derive_device_id(uid_text, "session", device_salt)
        if machine_id:
            headers["X-Machine-ID"] = machine_id
        if session_id:
            headers["X-Session-ID"] = session_id
    return headers


def encode_image_data_url(jpeg_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


def build_chat_payload(
    *,
    model: str,
    image_data_urls: list[str],
    prompt_text: str,
    system_prompt: str,
) -> dict[str, Any]:
    """强制 stream=true + system 首消息 + 标准 image_url 多模态结构。"""
    model_name = (model or WORKBUDDY_MODEL).strip() or WORKBUDDY_MODEL
    # 强绑定：任何非 WorkBuddy deepseek-v4.1-flash 的模型名都直接拒绝
    if model_name != WORKBUDDY_MODEL:
        raise WorkBuddyError(
            f"违规检测仅允许使用 WorkBuddy 渠道模型 {WORKBUDDY_MODEL}，收到：{model_name}"
        )
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for url in image_data_urls:
        content.append({"type": "image_url", "image_url": {"url": url}})
    return {
        "model": model_name,
        "stream": True,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ],
    }


def stable_conversation_id(system_prompt: str, first_user_text: str, model: str) -> str:
    """按请求前缀派生 v4 形状的会话亲和键（仅内存、非密钥）。"""
    key = json.dumps(
        [STABLE_KEY_SCHEME, model, system_prompt, first_user_text],
        ensure_ascii=False,
        sort_keys=True,
    )
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    chars = list(digest)
    chars[12] = "4"
    chars[16] = "89ab"[int(chars[16], 16) % 4]
    return (
        "".join(chars[0:8])
        + "-"
        + "".join(chars[8:12])
        + "-"
        + "".join(chars[12:16])
        + "-"
        + "".join(chars[16:20])
        + "-"
        + "".join(chars[20:32])
    )


# ---------------------------------------------------------------------------
# 错误码提取与分类
# ---------------------------------------------------------------------------


def extract_error_code(payload: Any) -> tuple[str, str]:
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
    error = payload.get("error")
    if isinstance(error, dict):
        if not code:
            code = str(error.get("code") or "")
        if not message:
            message = str(error.get("message") or error.get("msg") or "")
        nested = error.get("data")
        if isinstance(nested, dict):
            if not code:
                code = str(nested.get("code") or "")
            if not message:
                message = str(
                    nested.get("msg")
                    or nested.get("message")
                    or nested.get("displayMsg")
                    or ""
                )
    data = payload.get("data")
    if isinstance(data, dict):
        if not code:
            code = str(data.get("code") or "")
        if not message:
            message = str(
                data.get("msg")
                or data.get("message")
                or data.get("displayMsg")
                or ""
            )
    return code, message


def _contains_any(text: str, needles: tuple[str, ...]) -> bool:
    lowered = (text or "").lower()
    return any(needle.lower() in lowered for needle in needles)


def classify_error(
    *,
    http_status: int | None = None,
    code: str = "",
    message: str = "",
    body_text: str = "",
) -> str:
    """按报告 3.5 错误矩阵分类。"""
    code_text = str(code or "").strip()
    combined = " ".join(part for part in (code_text, message or "", body_text or "") if part)
    lowered = combined.lower()
    if http_status == 401 or "offline user session not found" in lowered or code_text == "12153":
        return "auth_expired"
    if code_text == "14018" or _contains_any(
        combined, ("credits exhausted", "积分不足", "额度不足", "余额不足", "quota exceeded")
    ):
        return "credits_exhausted"
    if code_text == "11140":
        if _contains_any(
            combined, ("账号存在异常行为", "restricted due to unusual activity")
        ):
            return "account_restricted"
        return "policy_reject"
    if code_text == "14003" or http_status == 429:
        return "rate_limit"
    if code_text in ("11128", "11102"):
        return "upstream_incompatible"
    return "upstream_error"


# ---------------------------------------------------------------------------
# SSE 解析
# ---------------------------------------------------------------------------


class _StreamBusinessError(Exception):
    def __init__(self, code: str, message: str, payload: Any = None):
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.payload = payload


def parse_sse_lines(lines: Any) -> str:
    """聚合 SSE 流中的 choices[0].delta.content；忽略 reasoning_content。"""
    chunks: list[str] = []
    for raw in lines:
        if isinstance(raw, bytes):
            line = raw.decode("utf-8", errors="replace")
        else:
            line = str(raw)
        line = line.strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_text = line[5:].strip()
        elif line.startswith("{"):
            data_text = line
        else:
            continue
        if not data_text:
            continue
        if data_text == "[DONE]":
            break
        try:
            payload = json.loads(data_text)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        code, message = extract_error_code(payload)
        if code and code not in ("0", "200"):
            raise _StreamBusinessError(code, message, payload)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content")
            if isinstance(content, str) and content:
                chunks.append(content)
        message_obj = choice.get("message")
        if isinstance(message_obj, dict):
            content = message_obj.get("content")
            if isinstance(content, str) and content:
                chunks.append(content)
    return "".join(chunks)


# ---------------------------------------------------------------------------
# 租约（仅内存）
# ---------------------------------------------------------------------------


@dataclass
class Lease:
    credential_id: int
    access_token: str
    region: str
    domain: str
    uid: str
    enterprise_id: str
    expires_at_ts: float | None = None
    model: str = WORKBUDDY_MODEL


def parse_expires_at(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        from datetime import datetime, timezone

        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except Exception:
        return None


def lease_from_dict(data: dict[str, Any]) -> Lease:
    return Lease(
        credential_id=int(data.get("credential_id") or 0),
        access_token=str(data.get("access_token") or ""),
        region=str(data.get("region") or "cn"),
        domain=str(data.get("domain") or ""),
        uid=str(data.get("uid") or ""),
        enterprise_id=str(data.get("enterprise_id") or ""),
        expires_at_ts=parse_expires_at(data.get("expires_at")),
        model=str(data.get("model") or WORKBUDDY_MODEL),
    )


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class WorkBuddyClient:
    """WorkBuddy 推理客户端：内存租约 + SSE 聚合 + 错误分类 + 换号上报。"""

    def __init__(
        self,
        *,
        api_provider: Callable[[], Any] | None = None,
        session_factory: Callable[[], Any] | None = None,
        device_salt: str | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        max_reroute_attempts: int = MAX_REROUTE_ATTEMPTS,
    ):
        self._api_provider = api_provider
        self._session_factory = session_factory
        self._device_salt = device_salt
        self._sleep = sleep_fn or time.sleep
        self._max_reroute_attempts = max(1, int(max_reroute_attempts))
        self._lease: Lease | None = None
        self._lock = threading.RLock()
        self._session: requests.Session | None = None
        self.last_conversation_payload: dict[str, Any] | None = None
        self.last_headers: dict[str, str] = {}

    # -- 基础设施 -----------------------------------------------------------

    def _get_api(self):
        if self._api_provider is not None:
            return self._api_provider()
        from app.data.api.api import get_api

        return get_api()

    def _get_session(self) -> requests.Session:
        if self._session is None:
            self._session = (
                self._session_factory() if self._session_factory else requests.Session()
            )
        return self._session

    def _get_device_salt(self) -> str:
        if self._device_salt is None:
            self._device_salt = load_or_create_device_salt()
        return self._device_salt or ""

    def clear_lease(self) -> None:
        """清除内存租约（例如检测全部结束后）。"""
        with self._lock:
            self._lease = None

    # -- 租约 ---------------------------------------------------------------

    def _fetch_lease(self) -> Lease:
        api = self._get_api()
        if api is None:
            raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
        try:
            data = api.lease_workbuddy_credential()
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status_code", None)
            message = str(exc) or ""
            if status == 403 or "未开通" in message:
                raise WorkBuddyUnavailableError(
                    "未开通「违规检测」功能权限，请联系管理员开通"
                ) from exc
            if status == 503 or "WorkBuddy 检测服务当前不可用" in message:
                raise WorkBuddyUnavailableError(message or POOL_UNAVAILABLE_MESSAGE) from exc
            raise WorkBuddyUnavailableError(
                f"{POOL_UNAVAILABLE_MESSAGE}（租约获取失败：{message or exc}）"
            ) from exc
        if not isinstance(data, dict) or not data.get("access_token"):
            raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
        if "refresh_token" in data:
            # 服务端红线：不应下发 refresh_token；即使收到也绝不保存或使用
            logger.warning("检测到服务端租约响应包含 refresh_token，已忽略")
        lease = lease_from_dict(data)
        if lease.expires_at_ts is not None and lease.expires_at_ts <= time.time():
            raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
        return lease

    def _needs_refresh(self, lease: Lease | None) -> bool:
        if lease is None:
            return True
        if lease.expires_at_ts is None:
            return False
        return lease.expires_at_ts - time.time() < LEASE_REFRESH_MARGIN_SECONDS

    def ensure_lease(self) -> Lease:
        with self._lock:
            if not self._needs_refresh(self._lease):
                return self._lease  # type: ignore[return-value]
            lease = self._fetch_lease()
            self._lease = lease
            return lease

    def _report_issue(self, credential_id: int, reason: str, code: str, detail: str) -> Lease:
        api = self._get_api()
        if api is None:
            raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
        try:
            data = api.report_workbuddy_issue(credential_id, reason, code, detail)
        except Exception as exc:  # noqa: BLE001
            raise WorkBuddyUnavailableError(
                f"{POOL_UNAVAILABLE_MESSAGE}（{exc}）"
            ) from exc
        if not isinstance(data, dict) or not data.get("access_token"):
            raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
        lease = lease_from_dict(data)
        if lease.expires_at_ts is not None and lease.expires_at_ts <= time.time():
            raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
        with self._lock:
            self._lease = lease
        return lease

    # -- 推理 ---------------------------------------------------------------

    def chat_vision(
        self,
        *,
        image_data_urls: list[str],
        prompt_text: str,
        system_prompt: str,
        model: str | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> str:
        """发送多模态请求并返回聚合后的文本内容。

        错误矩阵：
        - auth_expired / credits_exhausted / account_restricted / upstream_incompatible
          → 上报服务端换号后重试；
        - rate_limit → 2s/5s/10s 退避重试，连续 3 次仍失败上报 rate_limited 并换号；
        - policy_reject → 抛出 WorkBuddyRequestError(category="policy_reject")，
          不封禁账号（由调用方标记该帧待人工复核后继续）；
        - 全池不可用 / 上游 5xx / 网络不通 → WorkBuddyUnavailableError（中止，不回退）。
        """
        model_name = (model or WORKBUDDY_MODEL).strip() or WORKBUDDY_MODEL
        if model_name != WORKBUDDY_MODEL:
            raise WorkBuddyError(
                f"违规检测仅允许使用 WorkBuddy 渠道模型 {WORKBUDDY_MODEL}"
            )

        payload = build_chat_payload(
            model=model_name,
            image_data_urls=image_data_urls,
            prompt_text=prompt_text,
            system_prompt=system_prompt,
        )
        self.last_conversation_payload = payload
        conversation_id = stable_conversation_id(system_prompt, prompt_text, model_name)

        reroute_count = 0
        rate_limit_retries = 0
        while True:
            if should_cancel is not None and should_cancel():
                raise WorkBuddyError("检测已取消")

            lease = self.ensure_lease()
            if (lease.model or WORKBUDDY_MODEL).strip() != WORKBUDDY_MODEL:
                raise WorkBuddyUnavailableError(
                    f"服务端配置了不支持的检测模型：{lease.model}"
                )

            base, _origin = gateway_for(lease.domain)
            url = f"{base}/v2/chat/completions"
            headers = build_chat_headers(
                access_token=lease.access_token,
                region=lease.region,
                domain=lease.domain,
                uid=lease.uid,
                enterprise_id=lease.enterprise_id,
                device_salt=self._get_device_salt(),
                conversation_id=conversation_id,
            )
            self.last_headers = headers

            try:
                return self._stream_once(url, headers, payload)
            except _StreamBusinessError as exc:
                code, message, http_status = exc.code, exc.message, 200
                body_text = ""
            except _HttpFailure as exc:
                code, message, http_status = exc.code, str(exc), exc.status
                body_text = exc.body_text
            except requests.RequestException as exc:
                raise WorkBuddyUnavailableError(
                    f"{POOL_UNAVAILABLE_MESSAGE}（WorkBuddy 上游网络异常：{exc}）"
                ) from exc
            except WorkBuddyError:
                raise

            category = classify_error(
                http_status=http_status,
                code=code,
                message=message,
                body_text=body_text,
            )
            detail = (message or body_text or "").strip()

            if category == "policy_reject":
                logger.warning(
                    "WorkBuddy 单帧内容被安全策略拦截（不封禁账号）：code={} detail={}",
                    code,
                    detail[:200],
                )
                raise WorkBuddyRequestError(
                    detail or "内容被上游安全策略拦截",
                    category="policy_reject",
                    upstream_code=str(code or ""),
                    http_status=http_status,
                )

            if category == "rate_limit":
                if rate_limit_retries < len(RATE_LIMIT_BACKOFF_SECONDS):
                    self._sleep(RATE_LIMIT_BACKOFF_SECONDS[rate_limit_retries])
                    rate_limit_retries += 1
                    continue
                rate_limit_retries = 0
                self._report_issue(lease.credential_id, "rate_limited", code, detail)
                reroute_count += 1
                if reroute_count > self._max_reroute_attempts:
                    raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
                continue

            if category in (
                "auth_expired",
                "credits_exhausted",
                "account_restricted",
                "upstream_incompatible",
            ):
                logger.warning(
                    "WorkBuddy 上游错误：category={} code={} status={} detail={}",
                    category,
                    code,
                    http_status,
                    detail[:200],
                )
                self._report_issue(lease.credential_id, category, code, detail)
                reroute_count += 1
                if reroute_count > self._max_reroute_attempts:
                    raise WorkBuddyUnavailableError(POOL_UNAVAILABLE_MESSAGE)
                continue

            # upstream_error / 5xx / 未分类：WorkBuddy 通道异常，直接不可用（绝不回退）
            logger.warning(
                "WorkBuddy 上游异常（不可用）：code={} status={} detail={}",
                code,
                http_status,
                detail[:200],
            )
            raise WorkBuddyUnavailableError(
                f"{POOL_UNAVAILABLE_MESSAGE}"
                + (f"（上游 HTTP {http_status}）" if http_status else "")
            )

    def _stream_once(
        self, url: str, headers: dict[str, str], payload: dict[str, Any]
    ) -> str:
        session = self._get_session()
        response = session.post(
            url,
            headers=headers,
            json=payload,
            stream=True,
            timeout=(10, HTTP_TIMEOUT_SECONDS),
        )
        try:
            status = response.status_code
            if status != 200:
                body_text = ""
                try:
                    body_text = response.text[:4000]
                except Exception:
                    pass
                code, message = "", ""
                try:
                    parsed = json.loads(body_text)
                    code, message = extract_error_code(parsed)
                except Exception:
                    parsed = None
                raise _HttpFailure(
                    message or f"WorkBuddy 上游返回 HTTP {status}",
                    status=status,
                    code=code,
                    body_text=body_text,
                )
            try:
                return parse_sse_lines(response.iter_lines(decode_unicode=False))
            except _StreamBusinessError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise WorkBuddyUnavailableError(
                    f"{POOL_UNAVAILABLE_MESSAGE}（WorkBuddy 流式响应读取失败：{exc}）"
                ) from exc
        finally:
            try:
                response.close()
            except Exception:
                pass


class _HttpFailure(Exception):
    def __init__(self, message: str, *, status: int, code: str, body_text: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body_text = body_text
