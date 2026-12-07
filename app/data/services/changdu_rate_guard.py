"""常读平台全局风控节流、错误码分类与多端会话协同守卫。

用于统一协调桌面端批量下载、手机端找剧查询（ChangduQueryPool）与手机端试看（PreviewStreamer），
避免多端同时拉起浏览器、遇限流/排队/登录失效后继续高频重试。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from app.data.services.changdu_paths import AUTH_FILE

RATE_LIMIT = "rate_limit"
QUEUE_FULL = "queue_full"
DUPLICATE_TASK = "duplicate_task"
DAILY_LIMIT = "daily_limit"
AUTH_EXPIRED = "auth_expired"
TRANSIENT = "transient"
OTHER = "other"

DEFAULT_RATE_LIMIT_COOLDOWN_SEC = 180.0
GLOBAL_MIN_INTERVAL_SEC = 0.6
QUERY_MIN_INTERVAL_SEC = 1.2


class ChangduApiError(RuntimeError):
    """带结构化分类的常读平台接口异常。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str = OTHER,
        code: int | str | None = None,
        status: int | None = None,
        api_path: str = "",
        cooldown_sec: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.api_message = message
        self.status = status
        self.api_path = api_path
        self.cooldown_sec = cooldown_sec

    @property
    def is_auth_error(self) -> bool:
        return self.kind == AUTH_EXPIRED

    @property
    def is_rate_limit(self) -> bool:
        return self.kind == RATE_LIMIT


def classify_changdu_error(
    *,
    code: int | str | None = None,
    message: str = "",
    status: int | None = None,
    text: str = "",
) -> str:
    """结合 HTTP 状态码、业务 code 与前端映射文案对常读异常分类。"""
    combined = " ".join(
        part for part in (str(code or ""), str(message or ""), str(text or "")) if part
    ).strip()
    lower = combined.lower()

    if status == 429 or any(
        tok in combined
        for tok in ("ReachRateLimit", "请求过快", "操作过于频繁", "请求过于频繁", "访问频繁")
    ):
        return RATE_LIMIT

    if any(
        tok in combined
        for tok in (
            "PlayletDownloadTaskQueueFull",
            "ExceedDownloadTaskLimit",
            "排队已满",
            "并行下载任务数量超限",
            "下载队列已满",
        )
    ):
        return QUEUE_FULL

    if any(
        tok in combined
        for tok in ("BatchDownloadTaskWithSameNameAlreadyExists", "相同任务执行中", "请勿反复下载")
    ):
        return DUPLICATE_TASK

    if any(
        tok in combined
        for tok in ("PlayletDownloadTaskShowApiMessage", "今日下载已达上限", "今日已达上限")
    ):
        return DAILY_LIMIT

    if status in (401, 403) or any(
        tok in lower
        for tok in (
            "csrfreject",
            "notjson",
            "empty body",
            "passport",
            "请先登录",
            "用户未登录",
            "未登录",
            "登录态已过期",
            "登录可能已过期",
            "登录已过期",
            "缺少会话 cookie",
            "没有权限",
            "用户不存在",
            "已被管理账户禁用",
            "无法登录",
        )
    ):
        return AUTH_EXPIRED

    if status in (500, 502, 503, 504) or any(
        tok in lower
        for tok in (
            "系统繁忙",
            "接口超时",
            "timeout",
            "busy",
            "正在上传",
            "暂未获取到",
            "无法获取到短剧信息",
        )
    ):
        return TRANSIENT

    return OTHER


class ChangduRateGuard:
    """桌面端与手机端共享的常读请求节流与风控熔断中心。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str = ""
        self._auth_invalid: bool = False
        self._auth_invalid_reason: str = ""
        self._auth_version: int = 0
        self._auth_file_sig: tuple[int, int] | None = None
        self._next_allowed_at: dict[str, float] = {}
        self._login_active: bool = False
        self._phase1_active: bool = False
        self._download_active: bool = False
        self._preview_stoppers: list[Callable[[], None]] = []

    def reset(self) -> None:
        """重置内部状态（主要用于单元测试）。"""
        with self._lock:
            self._cooldown_until = 0.0
            self._cooldown_reason = ""
            self._auth_invalid = False
            self._auth_invalid_reason = ""
            self._auth_version = 0
            self._auth_file_sig = None
            self._next_allowed_at.clear()
            self._login_active = False
            self._phase1_active = False
            self._download_active = False
            self._preview_stoppers.clear()

    @staticmethod
    def _read_auth_sig(auth_file: Path) -> tuple[int, int] | None:
        try:
            st = auth_file.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def sync_auth_file(self, auth_file: Path | None = None) -> int:
        """同步 auth.json 变更；若已重新登录则自动解除登录失效锁并提升版本号。"""
        target = auth_file or AUTH_FILE
        sig = self._read_auth_sig(target)
        with self._lock:
            if sig != self._auth_file_sig:
                self._auth_file_sig = sig
                self._auth_version += 1
                if sig is not None:
                    self._auth_invalid = False
                    self._auth_invalid_reason = ""
            return self._auth_version

    @property
    def auth_version(self) -> int:
        with self._lock:
            return self._auth_version

    def mark_auth_invalid(self, reason: str = "常读登录态已失效") -> None:
        with self._lock:
            self._auth_invalid = True
            self._auth_invalid_reason = reason
            self._auth_version += 1

    def mark_auth_valid(self, auth_file: Path | None = None) -> None:
        sig = self._read_auth_sig(auth_file or AUTH_FILE)
        with self._lock:
            self._auth_invalid = False
            self._auth_invalid_reason = ""
            self._cooldown_until = 0.0
            self._cooldown_reason = ""
            self._auth_file_sig = sig
            self._auth_version += 1

    def trip_cooldown(
        self,
        seconds: float = DEFAULT_RATE_LIMIT_COOLDOWN_SEC,
        reason: str = "平台提示请求过快",
    ) -> float:
        dur = max(10.0, float(seconds))
        until = time.monotonic() + dur
        with self._lock:
            if until > self._cooldown_until:
                self._cooldown_until = until
                self._cooldown_reason = reason
            return max(0.0, self._cooldown_until - time.monotonic())

    def cooldown_remaining(self) -> float:
        with self._lock:
            rem = self._cooldown_until - time.monotonic()
            if rem <= 0:
                self._cooldown_until = 0.0
                self._cooldown_reason = ""
                return 0.0
            return rem

    def set_login_active(self, active: bool) -> None:
        with self._lock:
            self._login_active = bool(active)

    def set_phase1_active(self, active: bool) -> None:
        with self._lock:
            self._phase1_active = bool(active)

    def set_download_active(self, active: bool) -> None:
        with self._lock:
            self._download_active = bool(active)

    def is_download_active(self) -> bool:
        with self._lock:
            return self._download_active

    def is_phase1_active(self) -> bool:
        with self._lock:
            return self._phase1_active

    def register_preview_stopper(self, cb: Callable[[], None]) -> None:
        with self._lock:
            if cb not in self._preview_stoppers:
                self._preview_stoppers.append(cb)

    def unregister_preview_stopper(self, cb: Callable[[], None]) -> None:
        with self._lock:
            self._preview_stoppers = [fn for fn in self._preview_stoppers if fn is not cb]

    def stop_active_previews(self) -> None:
        with self._lock:
            stoppers = list(self._preview_stoppers)
        for cb in stoppers:
            try:
                cb()
            except Exception:
                pass

    def ensure_ready(
        self,
        *,
        for_preview: bool = False,
        auth_file: Path | None = None,
    ) -> None:
        self.sync_auth_file(auth_file)
        with self._lock:
            if self._login_active:
                raise ChangduApiError(
                    "电脑端正在进行常读登录，请完成登录后再操作",
                    kind=AUTH_EXPIRED,
                )
            if self._auth_invalid:
                reason = self._auth_invalid_reason or "常读登录态已失效"
                raise ChangduApiError(
                    f"{reason}，请先在电脑「视频下载」页重新登录",
                    kind=AUTH_EXPIRED,
                )
            rem = self._cooldown_until - time.monotonic()
            if rem > 0:
                reason = self._cooldown_reason or "请求过快"
                raise ChangduApiError(
                    f"常读平台{reason}，已进入保护冷却（约 {int(rem) + 1} 秒后恢复）",
                    kind=RATE_LIMIT,
                    cooldown_sec=rem,
                )
            if for_preview and self._phase1_active:
                raise ChangduApiError(
                    "电脑正在批量提交下载任务，为避免触发平台风控，请稍候再试看",
                    kind=TRANSIENT,
                )

    def acquire_slot(
        self,
        bucket: str = "query",
        min_interval_sec: float = QUERY_MIN_INTERVAL_SEC,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        """跨线程预约并等待最小请求间隔，防止桌面端与手机端请求瞬时叠加。"""
        self.ensure_ready()
        with self._lock:
            now = time.monotonic()
            global_at = max(now, self._next_allowed_at.get("global", 0.0))
            bucket_at = max(now, self._next_allowed_at.get(bucket, 0.0))
            scheduled = max(global_at, bucket_at)
            self._next_allowed_at["global"] = scheduled + GLOBAL_MIN_INTERVAL_SEC
            self._next_allowed_at[bucket] = scheduled + max(0.0, float(min_interval_sec))
            wait_sec = max(0.0, scheduled - now)

        if wait_sec > 0:
            deadline = time.monotonic() + wait_sec
            while True:
                if cancel_check and cancel_check():
                    raise RuntimeError("任务已取消")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                time.sleep(min(0.25, rem))


rate_guard = ChangduRateGuard()
