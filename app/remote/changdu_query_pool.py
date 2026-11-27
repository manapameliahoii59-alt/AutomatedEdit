"""常读平台常驻查询会话池（与批量下载线程完全隔离，带 TTL 缓存与空闲自动回收）。"""

from __future__ import annotations

import queue
import re
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable

from app.common.my_logger import my_logger as logger
from app.data.services.changdu_login_service import is_auth_file_present
from app.data.services.series_list_client import SeriesListClient

IDLE_CLOSE_SEC = 600.0  # 10 分钟无查询自动关闭无头浏览器释放内存
CACHE_TTL_SEC = 120.0   # 列表/搜索/剧集短期缓存 2 分钟


def normalize_drama_item(raw: dict[str, Any]) -> dict[str, Any]:
    """将常读剧目原始 JSON 整理为适合手机卡片流展示的轻量化字段。"""
    aweme = raw.get("aweme_version_book_data") or {}
    pub_user = aweme.get("publish_aweme_user") or {}
    return {
        "book_id": str(raw.get("book_id") or ""),
        "series_name": str(raw.get("series_name") or raw.get("book_name") or ""),
        "abstract": str(raw.get("abstract") or "").strip(),
        "category_text": str(raw.get("category_text") or raw.get("category") or "").strip(),
        "episode_amount": int(raw.get("episode_amount") or 0),
        "free_episode_count": int(raw.get("free_episode_count") or 0),
        "gender": int(raw.get("gender") or 0),
        "thumb_url": str(raw.get("thumb_url") or ""),
        "platform_introduce_time": str(raw.get("platform_introduce_time") or ""),
        "on_shelf_time": str(raw.get("on_shelf_time") or ""),
        "final_delivery_status": int(raw.get("final_delivery_status") or 0),
        "permission_status": int(raw.get("permission_status") or 0),
        "publish_status": int(aweme.get("publish_status") or 0),
        "publish_time": str(aweme.get("publish_time") or aweme.get("estimate_publish_time") or ""),
        "copyright_owner": str(aweme.get("copyright_owner") or ""),
        "douyin_nick": str(pub_user.get("nick_name") or ""),
    }


def normalize_episode_item(raw: dict[str, Any], index: int) -> dict[str, Any]:
    chapter_name = str(raw.get("chapter_name") or "").strip()
    # 常读接口每条记录的 order 字段实测恒为 0，不能依赖 order；
    # 优先从 chapter_name（如 "第2集"）提取集数，否则按数组顺序 index + 1。
    ep_num: int | None = None
    if chapter_name:
        m = re.search(r"(\d+)", chapter_name)
        if m:
            try:
                parsed = int(m.group(1))
                if parsed > 0:
                    ep_num = parsed
            except ValueError:
                pass
    if ep_num is None:
        order_val = raw.get("order")
        try:
            if order_val is not None and int(order_val) > 0:
                ep_num = int(order_val)
        except (TypeError, ValueError):
            pass
    if ep_num is None:
        ep_num = index + 1
    if not chapter_name:
        chapter_name = f"第{ep_num}集"
    return {
        "item_id": str(raw.get("item_id") or ""),
        "order": ep_num,
        "chapter_name": chapter_name,
        "need_pay": bool(raw.get("need_pay")),
        "can_play": bool(raw.get("can_get_player_info", True)),
    }


class ChangduQueryPool:
    """独立线程运行常驻 headless SeriesListClient，专供手机端高速搜剧/看列表/查剧集。"""

    def __init__(self, *, idle_close_sec: float = IDLE_CLOSE_SEC) -> None:
        self._idle_close_sec = idle_close_sec
        self._queue: queue.Queue = queue.Queue()
        self._client: SeriesListClient | None = None
        self._last_used: float = 0.0
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(
            target=self._loop, name="ChangduQueryPool", daemon=True
        )
        self._thread.start()

    def _get_cache(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is None:
                return None
            expires_at, value = hit
            if expires_at <= now:
                self._cache.pop(key, None)
                return None
            return value

    def _set_cache(self, key: str, value: Any, ttl: float = CACHE_TTL_SEC) -> None:
        with self._cache_lock:
            # 限制最大缓存条目，防止内存增长
            if len(self._cache) > 120:
                now = time.monotonic()
                expired = [k for k, (exp, _) in self._cache.items() if exp <= now]
                for k in expired:
                    self._cache.pop(k, None)
                if len(self._cache) > 120:
                    self._cache.clear()
            self._cache[key] = (time.monotonic() + ttl, value)

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def _ensure_client(self) -> SeriesListClient:
        if not is_auth_file_present():
            self._close_client()
            raise RuntimeError("电脑端尚未登录常读平台，请先在电脑「视频下载」页完成登录")
        if self._client is not None:
            return self._client
        client = SeriesListClient(headless=True)
        client.init()
        self._client = client
        self._last_used = time.monotonic()
        return client

    def _close_client(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _loop(self) -> None:
        while not self._closed:
            try:
                item = self._queue.get(timeout=30.0)
            except queue.Empty:
                if (
                    self._client is not None
                    and time.monotonic() - self._last_used >= self._idle_close_sec
                ):
                    logger.info("常读查询会话空闲超时，自动回收释放内存")
                    self._close_client()
                continue

            if item is None:
                break

            func, future = item
            try:
                result = func()
            except Exception as exc:
                # 浏览器异常/断开时重置实例，下次自动重建
                msg = str(exc)
                if any(
                    k in msg.lower()
                    for k in ("target closed", "browser", "empty body", "session", "登录", "过期")
                ):
                    self._close_client()
                future.set_exception(exc)
            else:
                self._last_used = time.monotonic()
                future.set_result(result)
            finally:
                self._queue.task_done()

        self._close_client()

    def _submit(self, func: Callable[[], Any], timeout: float = 90.0) -> Any:
        if self._closed:
            raise RuntimeError("查询服务已关闭")
        future: Future[Any] = Future()
        self._queue.put((func, future))
        return future.result(timeout=timeout)

    def check_auth(self) -> dict[str, Any]:
        if not is_auth_file_present():
            return {"logged_in": False, "message": "未登录常读平台"}

        def _do():
            client = self._ensure_client()
            res = client.check_auth()
            ok = bool(res.get("ok"))
            return {
                "logged_in": ok,
                "message": "登录态有效" if ok else str(res.get("message") or "登录已过期"),
                "total": res.get("total"),
            }

        try:
            return self._submit(_do, timeout=60.0)
        except Exception as exc:
            return {"logged_in": False, "message": str(exc)}

    def list_dramas(
        self,
        *,
        page: int = 0,
        page_size: int = 15,
        sort_field: str = "8",
        sort_type: str = "1",
        refresh: bool = False,
    ) -> dict[str, Any]:
        page = max(0, int(page))
        page_size = max(1, min(30, int(page_size)))
        cache_key = f"list:{page}:{page_size}:{sort_field}:{sort_type}"
        if not refresh:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        def _do():
            client = self._ensure_client()
            raw = client.fetch_list(
                {
                    "page_index": str(page),
                    "page_size": str(page_size),
                    "sort_field": str(sort_field),
                    "sort_type": str(sort_type),
                }
            )
            if raw.get("code") not in (0, None):
                raise RuntimeError(str(raw.get("message") or f"常读返回异常 code={raw.get('code')}"))
            inner = raw.get("data") or {}
            rows = inner.get("data") or []
            total = int(inner.get("total") or len(rows))
            result = {
                "items": [normalize_drama_item(r) for r in rows],
                "total": total,
                "page": page,
                "page_size": page_size,
            }
            self._set_cache(cache_key, result)
            return result

        return self._submit(_do)

    def search_drama(
        self,
        keyword: str,
        *,
        page: int = 0,
        page_size: int = 15,
        refresh: bool = False,
    ) -> dict[str, Any]:
        kw = (keyword or "").strip()
        if not kw:
            return self.list_dramas(page=page, page_size=page_size, refresh=refresh)
        page = max(0, int(page))
        page_size = max(1, min(30, int(page_size)))
        cache_key = f"search:{kw}:{page}:{page_size}"
        if not refresh:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        def _do():
            client = self._ensure_client()
            raw = client.search_by_name(
                kw, {"page_index": str(page), "page_size": str(page_size)}
            )
            inner = raw.get("data") or {}
            rows = inner.get("data") or []
            total = int(inner.get("total") or len(rows))
            if not rows and page == 0:
                try:
                    raw2 = client._search_by_name_via_ui_trigger(kw)
                    inner2 = raw2.get("data") or {}
                    rows = inner2.get("data") or []
                    total = int(inner2.get("total") or len(rows))
                except Exception:
                    pass
            result = {
                "keyword": kw,
                "items": [normalize_drama_item(r) for r in rows],
                "total": total,
                "page": page,
                "page_size": page_size,
            }
            self._set_cache(cache_key, result)
            return result

        return self._submit(_do)

    def get_episodes(self, book_id: str, *, page_size: int = 100) -> dict[str, Any]:
        bid = str(book_id or "").strip()
        if not bid:
            raise ValueError("book_id 不能为空")
        page_size = max(1, min(200, int(page_size)))
        cache_key = f"eps:{bid}:{page_size}"
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        def _do():
            client = self._ensure_client()
            raw = client.fetch_episode_info(
                bid, {"page_index": "0", "page_size": str(page_size)}
            )
            inner = raw.get("data") or {}
            rows = inner.get("data") or []
            episodes = [normalize_episode_item(r, idx) for idx, r in enumerate(rows)]
            result = {
                "book_id": bid,
                "total": int(inner.get("total") or len(episodes)),
                "episodes": episodes,
            }
            self._set_cache(cache_key, result, ttl=300.0)
            return result

        return self._submit(_do)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout=5)
