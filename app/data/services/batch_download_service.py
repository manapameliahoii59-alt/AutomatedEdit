"""常读平台两阶段批量下载（创建任务 → 轮询转码 → 并行下载 zip）。"""

from __future__ import annotations

import json
import random
import time
import uuid
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.common.error_sanitizer import sanitize_transcribe_error
from app.common.runtime import is_dev_runtime
from app.data.services.changdu_browser import default_headless
from app.data.services.changdu_paths import (
    DEFAULT_DOWNLOAD_DIR,
    DONE_FILE,
    LOG_FILE,
    PENDING_FILE,
    ensure_changdu_dirs,
)
from app.data.services.changdu_rate_guard import (
    AUTH_EXPIRED,
    DAILY_LIMIT,
    DUPLICATE_TASK,
    QUEUE_FULL,
    RATE_LIMIT,
    ChangduApiError,
    classify_changdu_error,
    rate_guard,
)
from app.data.services.drama_folder_service import DramaFolderError, scan_drama_folder
from app.data.services.series_list_client import (
    DOWNLOAD_TASK_STATUS_DONE,
    SeriesListClient,
)
from app.data.services.transcription_service import TranscriptionService
from app.data.models.drama_project import DramaProject

DEFAULT_FROM_EP = 1
DEFAULT_TO_EP = 15
DEFAULT_CONCURRENT_DOWNLOADS = 2
DEFAULT_CREATE_DELAY_SEC = 4.5
DEFAULT_DOWNLOAD_TIMEOUT_MIN = 10
DEFAULT_DOWNLOAD_RETRIES = 2
DEFAULT_MIN_SPEED_KBPS = 300
DEFAULT_WARMUP_SEC = 20
DEFAULT_STALL_SEC = 45
DEFAULT_SLOW_WINDOW_SEC = 30
TRANSCODE_POLL_INTERVALS_SEC = (60, 60, 60)
DEFAULT_TRANSCODE_TIMEOUT_MIN = 15
DEFAULT_TASK_LIST_PAGE_SIZE = 10
BULK_TASK_LIST_MAX_PAGES = 5
TASK_LIST_LOOKBACK_SEC = 600
# 阶段 1 创建任务失败后，末尾再统一重试一轮
PHASE1_CREATE_RETRY_PASSES = 1
# 阶段 2 下载失败后，末尾再统一单线程重试一轮
PHASE2_DOWNLOAD_RETRY_PASSES = 1

LogFn = Callable[[str], None]
DownloadProgressFn = Callable[[str, int, int | None, float], None]
TargetStatusFn = Callable[[str, str], None]
TranscribeDoneFn = Callable[[str], None]


def _format_bytes(size: int) -> str:
    if size >= 1024 * 1024 * 1024:
        return f"{size / 1024 / 1024 / 1024:.2f} GB"
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _format_speed_kbps(speed_kbps: float) -> str:
    if speed_kbps >= 1024:
        return f"{speed_kbps / 1024:.1f} MB/s"
    return f"{int(speed_kbps)} KB/s"


def format_download_progress(downloaded: int, total: int | None, speed_kbps: float) -> str:
    """格式化下载进度文案，供 UI 日志与表格复用。"""
    downloaded_text = _format_bytes(downloaded)
    speed_text = _format_speed_kbps(speed_kbps)
    if total and total > 0:
        pct = min(100, downloaded * 100 // total)
        return f"下载中 {downloaded_text}/{_format_bytes(total)} ({pct}%) · {speed_text}"
    return f"下载中 {downloaded_text} · {speed_text}"


def _notify_target_status(opts: BatchDownloadOptions, label: str | None, status: str) -> None:
    if opts.on_target_status and label:
        opts.on_target_status(label, status)


def _transcode_poll_interval_sec(poll_round: int, *, with_jitter: bool = False) -> float:
    """转码轮询间隔约 60 秒。启用 with_jitter 时叠加小幅抖动。"""
    if poll_round < 0:
        base = TRANSCODE_POLL_INTERVALS_SEC[0]
    else:
        idx = min(poll_round, len(TRANSCODE_POLL_INTERVALS_SEC) - 1)
        base = TRANSCODE_POLL_INTERVALS_SEC[idx]
    if with_jitter:
        jitter = random.uniform(-3.5, 4.5)
        return max(55.0, round(base + jitter, 1))
    return float(base)


def _calculate_adaptive_poll_interval(
    overview_data: dict[str, Any] | None,
    poll_round: int,
) -> tuple[float, str]:
    """根据平台 task_overview 队列深度自适应计算下一次探测间隔（含随机抖动）。

    返回: (interval_sec, reason_desc)
    """
    if not overview_data:
        base = _transcode_poll_interval_sec(poll_round, with_jitter=False)
        jitter = random.uniform(-3.0, 4.0)
        return max(55.0, round(base + jitter, 1)), "默认轮询"

    pending_count = int(overview_data.get("pending_count") or 0)
    compressing_count = int(overview_data.get("compressing_count") or 0)
    encrypting_count = int(overview_data.get("encrypting_count") or 0)
    estimated_wait = int(overview_data.get("estimated_wait_seconds") or 0)
    auto_refresh_sec = int(overview_data.get("auto_refresh_seconds") or 120)

    # 场景 1: 前方深度排队（排队 > 10 部 或 预估耗时 > 10 分钟）
    if pending_count > 10 or estimated_wait > 600:
        base = float(min(150, max(auto_refresh_sec, 90)))
        jitter = random.uniform(-6.0, 8.0)
        interval = max(60.0, round(base + jitter, 1))
        return interval, f"深度排队({pending_count}部)"

    # 场景 2: 临近完成（排队很少，处于加密或压缩打包阶段）
    if compressing_count > 0 or encrypting_count > 0:
        base = 60.0
        jitter = random.uniform(-4.0, 5.0)
        interval = max(55.0, round(base + jitter, 1))
        return interval, "压缩打包中"

    # 场景 3: 少量排队（1~10 部）— 若服务端明确给出 auto_refresh_seconds（通常为 120s），优先遵从
    if pending_count > 0:
        if "auto_refresh_seconds" in overview_data and auto_refresh_sec >= 90:
            base = float(min(150, auto_refresh_sec))
            jitter = random.uniform(-6.0, 8.0)
            interval = max(60.0, round(base + jitter, 1))
            return interval, f"排队中({pending_count}部)"
        base = 60.0
        jitter = random.uniform(-5.0, 6.0)
        interval = max(55.0, round(base + jitter, 1))
        return interval, f"排队中({pending_count}部)"

    # 场景 4: 默认/常规
    base = 60.0
    jitter = random.uniform(-4.0, 5.0)
    interval = max(55.0, round(base + jitter, 1))
    return interval, "正常转码中"


def _interruptible_sleep(
    seconds: float,
    cancel_check: Callable[[], bool] | None,
    *,
    step: float = 2.0,
) -> None:
    """可中断 sleep：取消时立即抛出 RuntimeError。"""
    if seconds <= 0:
        return
    deadline = time.time() + seconds
    while True:
        if cancel_check and cancel_check():
            raise RuntimeError("任务已取消")
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        time.sleep(min(step, remaining))


def _human_delay(
    base_sec: float,
    cancel_check: Callable[[], bool] | None,
    *,
    jitter_min: float = 0.8,
    jitter_max: float = 2.6,
) -> None:
    """在基础间隔上叠加自适应随机抖动，避免机械节奏。"""
    if base_sec <= 0:
        return
    delay = base_sec + random.uniform(jitter_min, jitter_max)
    _interruptible_sleep(delay, cancel_check)


def _abort_if_cancelled(
    opts: BatchDownloadOptions,
    logger: BatchLogger,
    *,
    transcribe_pipeline: _TranscribePipeline | None = None,
) -> None:
    if opts.cancel_check and opts.cancel_check():
        if transcribe_pipeline is not None:
            transcribe_pipeline.cancel()
        logger.both("任务已取消")
        raise RuntimeError("任务已取消")


class BatchLogger:
    """页面运行日志（简洁）与终端开发日志（详细）双通道。"""

    def __init__(self, ui: LogFn, dev: LogFn | None = None) -> None:
        self.ui = ui
        self.dev = dev if dev is not None else print

    def both(self, msg: str) -> None:
        self.ui(msg)
        self.dev(msg)

    def say(self, ui_msg: str, dev_msg: str) -> None:
        self.ui(ui_msg)
        self.dev(dev_msg)

    def dev_only(self, msg: str) -> None:
        self.dev(msg)


class _TranscribePipeline:
    """串行识别队列：解压后立即入队，同一时刻只跑一部剧的识别。"""

    def __init__(
        self,
        logger: BatchLogger,
        *,
        on_transcribe_done: TranscribeDoneFn | None = None,
    ) -> None:
        self._logger = logger
        self._on_transcribe_done = on_transcribe_done
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Transcribe")
        self._futures: list[Any] = []

    def submit(self, folder_path: Path, *, label: str | None = None) -> None:
        name = label or folder_path.name
        self._logger.dev_only(f"   📋 已加入识别队列: {name}")
        self._futures.append(
            self._executor.submit(_transcribe_drama_folder, folder_path, self._logger)
        )

    def has_pending(self) -> bool:
        return any(not f.done() for f in self._futures)

    def _finish_future(self, future: Any) -> str | None:
        try:
            folder = future.result()
        except Exception:
            return None
        if folder:
            if self._on_transcribe_done is not None:
                try:
                    self._on_transcribe_done(folder)
                except Exception:
                    pass
        return folder

    def poll_completed(self) -> list[str]:
        """收集已完成的识别任务；每完成一部即触发 on_transcribe_done。"""
        completed: list[str] = []
        still_pending: list[Any] = []
        for future in self._futures:
            if future.done():
                folder = self._finish_future(future)
                if folder:
                    completed.append(folder)
            else:
                still_pending.append(future)
        self._futures = still_pending
        return completed

    def wait_all(self) -> list[str]:
        all_completed: list[str] = []
        while self._futures:
            all_completed.extend(self.poll_completed())
            if self._futures:
                wait(self._futures, return_when=FIRST_COMPLETED)
        self._executor.shutdown(wait=True)
        if all_completed:
            self._logger.say("   识别全部完成", "   识别队列已全部处理完毕")
        return all_completed

    def cancel(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._futures.clear()


@dataclass
class BatchDownloadOptions:
    download_dir: Path | str = DEFAULT_DOWNLOAD_DIR
    skip_done: bool = True
    stop_on_error: bool = False
    create_only: bool = False
    download_only: bool = False
    delay_sec: float = DEFAULT_CREATE_DELAY_SEC
    timeout_min: int = DEFAULT_TRANSCODE_TIMEOUT_MIN
    concurrency: int = DEFAULT_CONCURRENT_DOWNLOADS
    download_timeout_min: int = DEFAULT_DOWNLOAD_TIMEOUT_MIN
    download_retries: int = DEFAULT_DOWNLOAD_RETRIES
    min_speed_kbps: int = DEFAULT_MIN_SPEED_KBPS
    from_ep: int = DEFAULT_FROM_EP
    to_ep: int = DEFAULT_TO_EP
    headless: bool = field(default_factory=default_headless)
    cancel_check: Callable[[], bool] | None = None
    auto_unzip_and_delete: bool = True
    auto_transcribe: bool = False
    on_transcribe_done: TranscribeDoneFn | None = None
    on_download_progress: DownloadProgressFn | None = None
    on_target_status: TargetStatusFn | None = None


@dataclass
class DownloadTargetItem:
    name: str = ""
    from_ep: int | None = None
    to_ep: int | None = None
    task_id: str | None = None
    download_dir: str | None = None
    out: str | None = None
    mode: str = "name"
    extra: dict[str, Any] = field(default_factory=dict)


def _target_key(item: DownloadTargetItem | dict[str, Any], index: int, defaults: dict[str, int]) -> str:
    if isinstance(item, dict):
        if item.get("id"):
            return f"id:{item['id']}"
        from_ep = item.get("from", defaults["from"])
        to_ep = item.get("to", defaults["to"])
        name = item.get("name") or item.get("bookName") or f"item_{index}"
        return f"name:{name}|{from_ep}-{to_ep}"
    if item.task_id:
        return f"id:{item.task_id}"
    from_ep = item.from_ep if item.from_ep is not None else defaults["from"]
    to_ep = item.to_ep if item.to_ep is not None else defaults["to"]
    name = item.name or f"item_{index}"
    return f"name:{name}|{from_ep}-{to_ep}"


def _load_done_set() -> set[str]:
    if not DONE_FILE.is_file():
        return set()
    return {line for line in DONE_FILE.read_text(encoding="utf-8").splitlines() if line}


def _mark_done(key: str) -> None:
    with DONE_FILE.open("a", encoding="utf-8") as f:
        f.write(f"{key}\n")


def clear_download_done_records() -> int:
    """清空「已下载」记录，返回清除条数。下次可重新下载相同剧目。"""
    ensure_changdu_dirs()
    count = len(_load_done_set())
    if DONE_FILE.is_file():
        DONE_FILE.unlink()
    return count


def _append_log(entry: dict[str, Any]) -> None:
    if not is_dev_runtime():
        return
    ensure_changdu_dirs()
    log: list[dict[str, Any]] = []
    if LOG_FILE.is_file():
        try:
            log = json.loads(LOG_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log = []
    entry = {**entry, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    log.append(entry)
    LOG_FILE.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")


def _save_pending(jobs: list[dict[str, Any]]) -> None:
    ensure_changdu_dirs()
    PENDING_FILE.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_pending() -> list[dict[str, Any]]:
    if not PENDING_FILE.is_file():
        raise FileNotFoundError(f"未找到 {PENDING_FILE}，请先执行「仅创建任务」")
    return json.loads(PENDING_FILE.read_text(encoding="utf-8"))


def _unzip_zip(zip_path: Path, logger: BatchLogger, *, delete_zip: bool) -> Path | None:
    extract_dir = zip_path.parent / zip_path.stem
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        if delete_zip:
            zip_path.unlink()
            logger.say(
                "   📂 已解压，已删除压缩包",
                f"   📂 已解压至 {extract_dir}，已删除压缩包",
            )
        else:
            logger.say("   📂 已解压", f"   📂 已解压至 {extract_dir}")
        return extract_dir
    except Exception as exc:
        logger.both(f"   ⚠ 解压失败（保留压缩包）: {zip_path.name} — {exc}")
        return None


def _resolve_video_folder(folder_path: Path) -> Path | None:
    """若解压目录根层无视频，尝试进入唯一子目录。"""
    try:
        scan_drama_folder(str(folder_path))
        return folder_path
    except DramaFolderError:
        pass

    subdirs = [p for p in folder_path.iterdir() if p.is_dir()]
    if len(subdirs) == 1:
        try:
            scan_drama_folder(str(subdirs[0]))
            return subdirs[0]
        except DramaFolderError:
            return None
    return None


def _transcribe_drama_folder(folder_path: Path, logger: BatchLogger) -> str | None:
    resolved = _resolve_video_folder(folder_path)
    if resolved is None:
        logger.both(f"   ⚠ 识别跳过: {folder_path.name} 中未找到视频")
        return None

    try:
        scan = scan_drama_folder(str(resolved))
    except DramaFolderError as exc:
        logger.both(f"   ⚠ 识别跳过: {exc}")
        return None

    project = DramaProject(
        id=uuid.uuid4().hex,
        name=scan.name,
        episode_count=scan.episode_count,
        folder_path=scan.folder_path,
        video_files=scan.video_files,
    )
    logger.both(f"   ▶️ 开始识别: {scan.name}（{scan.episode_count} 集）")
    try:
        TranscriptionService.check_environment()
        output_path = TranscriptionService.transcribe(project)
        logger.say("   ✅ 识别完成", f"   ✅ 识别完成: {output_path}")
        return scan.folder_path
    except Exception as exc:
        safe_msg = sanitize_transcribe_error(exc, drama_name=scan.name)
        logger.both(f"   ❌ 识别失败: {safe_msg}")
        return None


def _post_process_downloaded_file(
    file_path: Path,
    opts: BatchDownloadOptions,
    logger: BatchLogger,
    *,
    transcribe_pipeline: _TranscribePipeline | None = None,
    label: str | None = None,
) -> Path | None:
    extract_dir: Path | None = None
    if file_path.suffix.lower() == ".zip":
        need_unzip = opts.auto_unzip_and_delete or opts.auto_transcribe
        if need_unzip:
            extract_dir = _unzip_zip(
                file_path,
                logger,
                delete_zip=opts.auto_unzip_and_delete,
            )
    elif opts.auto_transcribe and file_path.is_dir():
        extract_dir = file_path

    if opts.auto_transcribe:
        if extract_dir is not None:
            if transcribe_pipeline is not None:
                transcribe_pipeline.submit(extract_dir, label=label)
            else:
                _transcribe_drama_folder(extract_dir, logger)
        elif file_path.suffix.lower() == ".zip":
            logger.both("   ⚠ 识别跳过: 压缩包未能解压")

    target_folder = extract_dir or (file_path if file_path.is_dir() else None)
    if target_folder is not None:
        resolved = _resolve_video_folder(target_folder)
        if resolved is not None:
            target_folder = resolved
    return target_folder


def normalize_targets(
    raw: list[dict[str, Any]], defaults: dict[str, int]
) -> list[dict[str, Any]]:
    if not raw:
        raise ValueError("下载列表不能为空")
    result = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index + 1} 项无效")
        if item.get("id"):
            result.append({**item, "mode": "id"})
            continue
        name = item.get("name") or item.get("bookName")
        if not name:
            raise ValueError(f"第 {index + 1} 项缺少剧名或任务 id")
        result.append(
            {
                **item,
                "name": name,
                "from": item.get("from", defaults["from"]),
                "to": item.get("to", defaults["to"]),
                "mode": "name",
            }
        )
    return result


def _resolve_episode_range(
    client: SeriesListClient,
    item: dict[str, Any],
    defaults: dict[str, int],
) -> dict[str, Any]:
    from_ep = item.get("from", defaults["from"])
    to_ep = item.get("to", defaults["to"])
    book_id = item.get("bookId") or item.get("book_id")
    name = item["name"]
    episode_amount = item.get("episodeAmount") or item.get("episode_amount")

    # 若已在添加阶段解析出 book_id 与剧集总量，直接复用，避免下载启动时重复触发全量搜索
    if not book_id or episode_amount is None:
        drama = client.find_drama_by_name(name)
        book_id = book_id or drama.get("book_id")
        name = drama.get("series_name") or name
        episode_amount = episode_amount or drama.get("episode_amount") or to_ep

    if to_ep > episode_amount:
        to_ep = episode_amount
    if to_ep < from_ep:
        raise ValueError(f"无效集数范围: {from_ep}-{to_ep}")

    return {"from": from_ep, "to": to_ep, "bookId": book_id, "name": name}


def _classify_phase1_failure(exc: BaseException) -> tuple[str, str]:
    """对阶段 1 创建任务的异常做结构化分类，返回 (kind, message)。"""
    if isinstance(exc, ChangduApiError):
        return exc.kind, str(exc)
    msg = str(exc)
    code = getattr(exc, "code", None)
    kind = classify_changdu_error(code=code, message=msg, text=msg)
    return kind, msg


def _create_single_download_job(
    client: SeriesListClient,
    item: dict[str, Any],
    index: int,
    total: int,
    ep_defaults: dict[str, int],
    key: str,
    logger: BatchLogger,
    *,
    retry_label: str = "",
) -> dict[str, Any]:
    """创建或登记单个下载任务，成功返回 job 字典。"""
    prefix = f"[{index + 1}/{total}]"
    if retry_label:
        prefix = f"{retry_label}{prefix}"

    if item.get("mode") == "id":
        task_id = str(item["id"])
        logger.say(
            f"{prefix} 使用已有任务",
            f"{prefix} 使用已有任务: download_id={task_id}",
        )
        return {
            "key": key,
            "downloadId": task_id,
            "bookName": None,
            "name": task_id,
            "from": None,
            "to": None,
            "item": item,
        }

    resolved = _resolve_episode_range(client, item, ep_defaults)
    from_ep, to_ep = resolved["from"], resolved["to"]
    book_id, name = resolved["bookId"], resolved["name"]
    logger.both(f"{prefix} 创建任务: {name} ({from_ep}-{to_ep})")

    created = client.batch_download_in_range(book_id, name, from_ep, to_ep)
    if created.get("code") != 0:
        err_msg = str(created.get("message") or json.dumps(created, ensure_ascii=False))
        kind = classify_changdu_error(code=created.get("code"), message=err_msg)
        if kind == RATE_LIMIT:
            rem = rate_guard.trip_cooldown(reason=err_msg or "请求过快")
            raise ChangduApiError(
                f"创建失败: {err_msg}",
                kind=RATE_LIMIT,
                code=created.get("code"),
                cooldown_sec=rem,
            )
        if kind == AUTH_EXPIRED:
            rate_guard.mark_auth_invalid(err_msg or "登录态失效")
        raise ChangduApiError(
            f"创建失败: {err_msg}",
            kind=kind,
            code=created.get("code"),
        )

    task_id = str(created["task_id"])
    logger.dev_only(f"   ✅ download_id={task_id}")
    return {
        "key": key,
        "downloadId": task_id,
        "bookName": name,
        "name": name,
        "from": from_ep,
        "to": to_ep,
        "item": item,
    }


def phase1_create_tasks(
    client: SeriesListClient,
    targets: list[dict[str, Any]],
    opts: BatchDownloadOptions,
    ep_defaults: dict[str, int],
    done_set: set[str],
    logger: BatchLogger,
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    summary = {"created": 0, "skip": 0, "fail": 0}
    failed: list[tuple[int, dict[str, Any], str]] = []
    halt_reason: str | None = None

    logger.both("\n========== 阶段 1/2: 批量创建下载任务 ==========\n")

    rate_guard.set_phase1_active(True)
    try:
        for i, item in enumerate(targets):
            if opts.cancel_check and opts.cancel_check():
                raise RuntimeError("任务已取消")

            key = _target_key(item, i, ep_defaults)

            if opts.skip_done and key in done_set:
                name = item.get("name") or item.get("bookName") or key
                logger.say(f"[{i + 1}/{len(targets)}] ⏩ 跳过（已下载）: {name}", f"[{i + 1}/{len(targets)}] ⏩ 跳过（已下载）: {key}")
                summary["skip"] += 1
                continue

            try:
                rate_guard.ensure_ready()
                jobs.append(
                    _create_single_download_job(
                        client, item, i, len(targets), ep_defaults, key, logger
                    )
                )
                summary["created"] += 1
            except Exception as exc:
                kind, msg = _classify_phase1_failure(exc)
                _append_log({"phase": 1, "key": key, "status": "fail", "error": msg, "kind": kind, "item": item})

                if kind == DUPLICATE_TASK:
                    logger.both(f"   ⏩ 相同任务已在平台队列中，跳过重复提交: {msg}")
                    summary["skip"] += 1
                    continue

                logger.both(f"   ❌ {msg}")
                summary["fail"] += 1

                if kind == AUTH_EXPIRED:
                    rate_guard.mark_auth_invalid(msg)
                    raise

                if kind in (RATE_LIMIT, DAILY_LIMIT, QUEUE_FULL):
                    if kind == RATE_LIMIT:
                        rate_guard.trip_cooldown(reason=msg)
                        halt_reason = "触发平台限流（请求过快），已立即暂停提交后续任务，进入保护冷却"
                    elif kind == DAILY_LIMIT:
                        halt_reason = "今日下载已达平台上限，停止创建后续任务（保留已提交任务继续下载）"
                    else:
                        halt_reason = "平台下载排队已满或并行任务超限，停止继续提交（保留已提交任务继续下载）"
                    logger.both(f"   ⚠ {halt_reason}")
                    if opts.stop_on_error:
                        raise
                    break

                failed.append((i, item, key))
                if opts.stop_on_error:
                    raise

            if i < len(targets) - 1 and opts.delay_sec > 0:
                _human_delay(opts.delay_sec, opts.cancel_check)

        if halt_reason is None:
            for pass_no in range(1, PHASE1_CREATE_RETRY_PASSES + 1):
                if not failed:
                    break
                if opts.cancel_check and opts.cancel_check():
                    raise RuntimeError("任务已取消")

                logger.both(
                    f"\n--- 重试创建失败剧目（第 {pass_no} 轮，共 {len(failed)} 个）---\n"
                )
                still_failed: list[tuple[int, dict[str, Any], str]] = []
                for retry_i, (i, item, key) in enumerate(failed):
                    if opts.cancel_check and opts.cancel_check():
                        raise RuntimeError("任务已取消")
                    try:
                        rate_guard.ensure_ready()
                        jobs.append(
                            _create_single_download_job(
                                client,
                                item,
                                i,
                                len(targets),
                                ep_defaults,
                                key,
                                logger,
                                retry_label="[重试] ",
                            )
                        )
                        summary["created"] += 1
                        summary["fail"] -= 1
                        logger.both("   ✅ 重试创建成功")
                    except Exception as exc:
                        kind, msg = _classify_phase1_failure(exc)
                        logger.both(f"   ❌ 重试仍失败: {msg}")
                        _append_log(
                            {
                                "phase": 1,
                                "key": key,
                                "status": "fail_retry",
                                "error": msg,
                                "kind": kind,
                                "item": item,
                                "retry_pass": pass_no,
                            }
                        )
                        if kind == AUTH_EXPIRED:
                            rate_guard.mark_auth_invalid(msg)
                            raise
                        if kind in (RATE_LIMIT, DAILY_LIMIT, QUEUE_FULL):
                            if kind == RATE_LIMIT:
                                rate_guard.trip_cooldown(reason=msg)
                            logger.both("   ⚠ 重试阶段触发平台限制，停止剩余重试")
                            break
                        still_failed.append((i, item, key))
                        if opts.stop_on_error:
                            raise

                    if retry_i < len(failed) - 1 and opts.delay_sec > 0:
                        _human_delay(max(opts.delay_sec, 6.0), opts.cancel_check)

                failed = still_failed
    finally:
        rate_guard.set_phase1_active(False)

    _save_pending(jobs)
    logger.both(
        f"\n阶段 1 完成: 创建/登记 {summary['created']} 个，"
        f"跳过 {summary['skip']} 个，失败 {summary['fail']} 个"
    )
    logger.dev_only(f"任务列表已保存: {PENDING_FILE}")
    return jobs


def _prepare_download_job(
    client: SeriesListClient,
    job: dict[str, Any],
    opts: BatchDownloadOptions,
) -> dict[str, Any]:
    """在 Playwright 线程准备下载元数据（查询任务 + 获取 URL）。"""
    item = job.get("item") or {}
    prepared = client.prepare_task_zip_download(
        job["downloadId"],
        download_dir=item.get("downloadDir") or opts.download_dir,
        dest_path=item.get("out"),
    )
    return {**prepared, "job": job}


def _download_prepared_with_retry(
    client: SeriesListClient,
    prepared: dict[str, Any],
    opts: BatchDownloadOptions,
    dl_opts: dict[str, Any],
    logger: BatchLogger | None = None,
) -> dict[str, Any]:
    """在线程池中仅执行 requests 流式下载（不触碰 Playwright page）。"""
    label = prepared.get("bookName") or prepared.get("taskName") or prepared["downloadId"]

    def _report_progress(downloaded: int, total: int | None, speed_kbps: float) -> None:
        if opts.on_download_progress:
            opts.on_download_progress(label, downloaded, total, speed_kbps)

    last_err: Exception | None = None
    for attempt in range(1, opts.download_retries + 1):
        try:
            # 并行启动前稍作错峰，避免多条 CDN 请求同时打出
            _human_delay(0.8, opts.cancel_check, jitter_min=0.2, jitter_max=1.5)
            dl_stats = client.download_zip_from_url(
                prepared["downloadUrl"],
                prepared["destPath"],
                timeout_ms=dl_opts["download_timeout_ms"],
                min_speed_kbps=dl_opts["min_speed_kbps"],
                warmup_sec=dl_opts["warmup_sec"],
                stall_sec=dl_opts["stall_sec"],
                slow_window_sec=dl_opts["slow_window_sec"],
                cancel_check=opts.cancel_check,
                progress_callback=_report_progress,
            )
            return {
                "downloadId": prepared["downloadId"],
                "bookName": prepared["bookName"],
                "taskName": prepared["taskName"],
                "filePath": dl_stats["filePath"],
                "downloadUrl": prepared["downloadUrl"],
                "avgSpeedKbps": dl_stats["avgSpeedKbps"],
                "elapsedSec": dl_stats["elapsedSec"],
            }
        except Exception as exc:
            last_err = exc
            if attempt < opts.download_retries:
                if logger is not None:
                    logger.both(
                        f"   ⚠ {label} 下载中断（{exc}），"
                        f"第 {attempt + 1}/{opts.download_retries} 次重试…"
                    )
                time.sleep(2)
    assert last_err is not None
    raise last_err


def phase2_download_files(
    client: SeriesListClient,
    jobs: list[dict[str, Any]],
    opts: BatchDownloadOptions,
    done_set: set[str],
    logger: BatchLogger,
) -> dict[str, Any]:
    summary: dict[str, Any] = {"success": 0, "skip": 0, "fail": 0, "downloaded_folders": []}
    dl_opts = {
        "concurrency": opts.concurrency,
        "download_timeout_ms": opts.download_timeout_min * 60 * 1000,
        "min_speed_kbps": opts.min_speed_kbps,
        "warmup_sec": DEFAULT_WARMUP_SEC,
        "stall_sec": DEFAULT_STALL_SEC,
        "slow_window_sec": DEFAULT_SLOW_WINDOW_SEC,
    }
    pending = [j for j in jobs if not (opts.skip_done and done_set and j["key"] in done_set)]

    if not pending:
        logger.both("\n没有待下载任务")
        return summary

    logger.dev_only("\n========== 阶段 2/2: 等待转码并并行下载 ==========\n")
    logger.dev_only(
        f"待下载 {len(pending)} 个 | 并行 {dl_opts['concurrency']} | "
        f"慢速阈值 {dl_opts['min_speed_kbps']} KB/s | "
        f"最多尝试 {opts.download_retries} 次"
    )
    logger.dev_only(
        f"转码轮询间隔 {'/'.join(str(s) for s in TRANSCODE_POLL_INTERVALS_SEC)}s；"
        f"列表批量查询 page_size={DEFAULT_TASK_LIST_PAGE_SIZE} 最多 {BULK_TASK_LIST_MAX_PAGES} 页；"
        f"转码超时 {opts.timeout_min} 分钟，"
        f"下载总超时兜底 {opts.download_timeout_min} 分钟"
    )

    phase2_started_at = int(time.time())

    for job in pending:
        _notify_target_status(opts, job.get("bookName") or job.get("name"), "转码中")

    transcoding = {j["downloadId"]: j for j in pending}
    transcode_deadlines = {
        j["downloadId"]: time.time() + opts.timeout_min * 60 for j in pending
    }
    queued: set[str] = set()
    download_queue: list[dict[str, Any]] = []
    failed_download_jobs: list[dict[str, Any]] = []
    transcode_poll_round = 0
    transcribe_pipeline = (
        _TranscribePipeline(logger, on_transcribe_done=opts.on_transcribe_done)
        if opts.auto_transcribe
        else None
    )

    def process_download(prepared: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        job = prepared["job"]
        label = job.get("bookName") or job.get("name")
        try:
            result = _download_prepared_with_retry(client, prepared, opts, dl_opts, logger)
            return "ok", {"job": job, "label": label, "result": result}
        except Exception as exc:
            return "fail", {"job": job, "label": label, "error": str(exc)}

    try:
        executor = ThreadPoolExecutor(max_workers=opts.concurrency)
        futures: dict[Any, dict[str, Any]] = {}
        cancelled = False
        last_today_completed: int | None = None
        last_processing_count: int | None = None
        last_detail_fetch_time: float = 0.0
        latest_overview: dict[str, Any] | None = None

        try:
            while (
                transcoding
                or futures
                or download_queue
                or (transcribe_pipeline is not None and transcribe_pipeline.has_pending())
            ):
                _abort_if_cancelled(opts, logger, transcribe_pipeline=transcribe_pipeline)

                task_map: dict[str, dict[str, Any]] = {}
                if transcoding:
                    now = time.time()
                    should_fetch_details = False

                    # 第 1 级门禁：优先拉取轻量级任务总览 (task_overview)
                    try:
                        overview_resp = client.fetch_download_task_overview()
                        if overview_resp.get("code") == 0:
                            latest_overview = overview_resp.get("data") or {}
                    except ChangduApiError as exc:
                        if exc.is_auth_error:
                            raise
                        if exc.is_rate_limit:
                            wait_sec = max(exc.cooldown_sec, 60.0)
                            logger.both(f"   ⚠ 转码探测触发限流，冷却 {int(wait_sec)}s 后继续…")
                            _interruptible_sleep(wait_sec, opts.cancel_check)
                            continue
                        logger.dev_only(f"   ⚠ 获取任务概览失败: {exc}")
                        latest_overview = None
                    except Exception as exc:
                        logger.dev_only(f"   ⚠ 获取任务概览失败: {exc}")
                        latest_overview = None

                    if latest_overview:
                        curr_today_completed = int(latest_overview.get("today_completed_count") or 0)
                        curr_processing_count = int(latest_overview.get("processing_count") or 0)
                        pending_count = int(latest_overview.get("pending_count") or 0)

                        if last_today_completed is None:
                            # 首轮启动，必须拉取一次初始明细
                            should_fetch_details = True
                        elif curr_today_completed > last_today_completed:
                            # 明确有新任务完成，立即拉取明细
                            should_fetch_details = True
                            logger.say("   ⚡ 探测到有新任务转码完成，正在获取任务详情...", "   ⚡ today_completed 递增，拉取明细")
                        elif last_processing_count is not None and curr_processing_count < last_processing_count:
                            # 处理中任务数减少（可能完成或失败），触发明细拉取
                            should_fetch_details = True
                        elif now - last_detail_fetch_time >= 150.0:
                            # 达到 150 秒心跳兜底
                            should_fetch_details = True

                        last_today_completed = curr_today_completed
                        last_processing_count = curr_processing_count
                    else:
                        # 概览接口拉取异常时降级拉取明细
                        should_fetch_details = True

                    # 第 2 级明细拉取：仅在确实需要时才请求重型 task_list
                    if should_fetch_details:
                        query_end = str(int(time.time()))
                        query_start = str(phase2_started_at - TASK_LIST_LOOKBACK_SEC)
                        try:
                            task_map = client.fetch_download_tasks_by_ids(
                                transcoding.keys(),
                                start_time=query_start,
                                end_time=query_end,
                                page_size=DEFAULT_TASK_LIST_PAGE_SIZE,
                                max_bulk_pages=BULK_TASK_LIST_MAX_PAGES,
                            )
                            last_detail_fetch_time = time.time()
                        except ChangduApiError as exc:
                            if exc.is_auth_error:
                                raise
                            if exc.is_rate_limit:
                                wait_sec = max(exc.cooldown_sec, 60.0)
                                logger.both(f"   ⚠ 查询任务明细触发限流，冷却 {int(wait_sec)}s 后继续…")
                                _interruptible_sleep(wait_sec, opts.cancel_check)
                                continue
                            logger.dev_only(f"   ⚠ 批量查询转码状态失败: {exc}")
                        except Exception as exc:
                            logger.dev_only(f"   ⚠ 批量查询转码状态失败: {exc}")
                    else:
                        # 仍在深度排队中，跳过 task_list 并更新细化状态至 UI
                        pending_cnt = int(latest_overview.get("pending_count") or 0)
                        comp_cnt = int(latest_overview.get("compressing_count") or 0)
                        if comp_cnt > 0:
                            queue_status = "压缩打包中"
                        elif pending_cnt > 0:
                            queue_status = f"排队中(前{pending_cnt}部)"
                        else:
                            queue_status = "转码中"
                        for download_id, job in transcoding.items():
                            label = job.get("bookName") or job.get("name")
                            _notify_target_status(opts, label, queue_status)

                for download_id in list(transcoding.keys()):
                    job = transcoding[download_id]
                    if time.time() > transcode_deadlines[download_id]:
                        label = job.get("bookName") or job.get("name")
                        logger.say(
                            f"❌ 转码超时: {label}",
                            f"❌ 转码超时: {label} ({download_id})",
                        )
                        _append_log(
                            {
                                "phase": 2,
                                "key": job["key"],
                                "status": "fail",
                                "error": "转码超时",
                                "downloadId": download_id,
                            }
                        )
                        transcoding.pop(download_id)
                        summary["fail"] += 1
                        _notify_target_status(opts, label, "转码超时")
                        continue

                    task = task_map.get(str(download_id))
                    if not task:
                        continue

                    if task.get("task_status") == 3:
                        label = task.get("book_name") or job.get("name")
                        logger.say(
                            f"❌ 转码失败: {label}",
                            f"❌ 转码失败: {label} ({download_id})",
                        )
                        _append_log(
                            {
                                "phase": 2,
                                "key": job["key"],
                                "status": "fail",
                                "error": "转码失败",
                                "downloadId": download_id,
                            }
                        )
                        transcoding.pop(download_id)
                        summary["fail"] += 1
                        _notify_target_status(opts, label, "转码失败")
                        continue

                    if task.get("task_status") == DOWNLOAD_TASK_STATUS_DONE and download_id not in queued:
                        transcoding.pop(download_id)
                        queued.add(download_id)
                        job["bookName"] = task.get("book_name") or job.get("bookName")
                        download_queue.append(job)
                        logger.dev_only(f"   ✓ 转码完成: {job.get('bookName') or job.get('name')}")

                while download_queue and len(futures) < opts.concurrency:
                    job = download_queue.pop(0)
                    label = job.get("bookName") or job.get("name")
                    try:
                        prepared = _prepare_download_job(client, job, opts)
                    except Exception as exc:
                        msg = str(exc)
                        logger.both(f"   ❌ {label} 准备下载失败: {msg}")
                        _append_log(
                            {
                                "phase": 2,
                                "key": job["key"],
                                "status": "fail",
                                "error": msg,
                                "downloadId": job["downloadId"],
                            }
                        )
                        summary["fail"] += 1
                        _notify_target_status(opts, label, "失败")
                        if opts.stop_on_error:
                            raise RuntimeError(msg)
                        failed_download_jobs.append(job)
                        continue
                    logger.dev_only(
                        f"\n📥 开始下载: {label} (并行 {len(futures) + 1}/{opts.concurrency})"
                    )
                    future = executor.submit(process_download, prepared)
                    futures[future] = job

                done_futures = [f for f in list(futures.keys()) if f.done()]
                for future in done_futures:
                    job = futures.pop(future)
                    status, payload = future.result()
                    if status == "ok":
                        result = payload["result"]
                        label = payload["label"]
                        file_path = Path(result["filePath"])
                        size_mb = file_path.stat().st_size / 1024 / 1024
                        speed_info = ""
                        if result.get("avgSpeedKbps") is not None:
                            speed_info = (
                                f"，均速 {result['avgSpeedKbps']} KB/s，"
                                f"耗时 {result.get('elapsedSec')}s"
                            )
                        ui_speed = f" ({size_mb:.2f} MB)" if size_mb else ""
                        dev_speed = f" ({size_mb:.2f} MB{speed_info})"
                        logger.say(
                            f"   ✅ {label} 下载完成{ui_speed}",
                            f"   ✅ {label} → {result['filePath']}{dev_speed}",
                        )
                        _notify_target_status(opts, label, "已完成")
                        downloaded_folder = _post_process_downloaded_file(
                            file_path,
                            opts,
                            logger,
                            transcribe_pipeline=transcribe_pipeline,
                            label=label,
                        )
                        if downloaded_folder is not None:
                            summary["downloaded_folders"].append(str(downloaded_folder))
                        _mark_done(job["key"])
                        done_set.add(job["key"])
                        _append_log(
                            {
                                "phase": 2,
                                "key": job["key"],
                                "status": "success",
                                "downloadId": job["downloadId"],
                                "bookName": result.get("bookName"),
                                "filePath": result["filePath"],
                                "from": job.get("from"),
                                "to": job.get("to"),
                            }
                        )
                        summary["success"] += 1
                    else:
                        label = payload["label"]
                        msg = payload["error"]
                        logger.both(f"   ❌ {label} 下载失败: {msg}")
                        _notify_target_status(opts, label, "失败")
                        _append_log(
                            {
                                "phase": 2,
                                "key": job["key"],
                                "status": "fail",
                                "error": msg,
                                "downloadId": job["downloadId"],
                            }
                        )
                        summary["fail"] += 1
                        if opts.stop_on_error:
                            raise RuntimeError(msg)
                        failed_download_jobs.append(job)

                if transcribe_pipeline is not None:
                    transcribe_pipeline.poll_completed()

                if transcoding:
                    waiting = "、".join(
                        str(j.get("bookName") or j.get("name") or j.get("downloadId"))
                        for j in transcoding.values()
                    )
                    poll_sec, reason = _calculate_adaptive_poll_interval(
                        latest_overview, transcode_poll_round
                    )
                    tip_str = ""
                    if latest_overview:
                        pending_cnt = int(latest_overview.get("pending_count") or 0)
                        comp_cnt = int(latest_overview.get("compressing_count") or 0)
                        est_sec = int(latest_overview.get("estimated_wait_seconds") or 0)
                        est_min = max(1, round(est_sec / 60))
                        tip_parts = []
                        if pending_cnt > 0:
                            tip_parts.append(f"排队 {pending_cnt} 部")
                        if comp_cnt > 0:
                            tip_parts.append(f"压缩 {comp_cnt} 部")
                        if est_sec > 0:
                            tip_parts.append(f"预计需 {est_min} 分钟")
                        if tip_parts:
                            tip_str = f" [{'，'.join(tip_parts)}]"

                    logger.both(
                        f"⏳ 转码状态探测中（第 {transcode_poll_round + 1} 轮 · {reason}）"
                        f"：{len(transcoding)} 个待完成 — {waiting}{tip_str}"
                        f"（{int(poll_sec)}s 后再次探测）"
                    )
                    _interruptible_sleep(poll_sec, opts.cancel_check)
                    transcode_poll_round += 1
                elif futures or download_queue:
                    _interruptible_sleep(0.5, opts.cancel_check)
                elif transcribe_pipeline is not None and transcribe_pipeline.has_pending():
                    _interruptible_sleep(0.5, opts.cancel_check)

            if (
                failed_download_jobs
                and not cancelled
                and not (opts.cancel_check and opts.cancel_check())
            ):
                for pass_no in range(1, PHASE2_DOWNLOAD_RETRY_PASSES + 1):
                    if not failed_download_jobs:
                        break
                    _abort_if_cancelled(opts, logger, transcribe_pipeline=transcribe_pipeline)

                    logger.both(
                        f"\n--- 重试下载失败剧目（末尾补救第 {pass_no} 轮，共 {len(failed_download_jobs)} 个）---\n"
                    )
                    still_failed: list[dict[str, Any]] = []
                    for job in failed_download_jobs:
                        _abort_if_cancelled(opts, logger, transcribe_pipeline=transcribe_pipeline)
                        label = job.get("bookName") or job.get("name")
                        _notify_target_status(opts, label, "重试下载中")
                        logger.both(f"📥 [末尾补救] 开始单线程下载: {label}")

                        try:
                            prepared = _prepare_download_job(client, job, opts)
                            result = _download_prepared_with_retry(
                                client, prepared, opts, dl_opts, logger
                            )
                            file_path = Path(result["filePath"])
                            size_mb = file_path.stat().st_size / 1024 / 1024
                            speed_info = ""
                            if result.get("avgSpeedKbps") is not None:
                                speed_info = (
                                    f"，均速 {result['avgSpeedKbps']} KB/s，"
                                    f"耗时 {result.get('elapsedSec')}s"
                                )
                            ui_speed = f" ({size_mb:.2f} MB)" if size_mb else ""
                            dev_speed = f" ({size_mb:.2f} MB{speed_info})"
                            logger.say(
                                f"   ✅ [重试成功] {label} 下载完成{ui_speed}",
                                f"   ✅ [重试成功] {label} → {result['filePath']}{dev_speed}",
                            )
                            _notify_target_status(opts, label, "已完成")

                            downloaded_folder = _post_process_downloaded_file(
                                file_path,
                                opts,
                                logger,
                                transcribe_pipeline=transcribe_pipeline,
                                label=label,
                            )
                            if downloaded_folder is not None:
                                summary["downloaded_folders"].append(str(downloaded_folder))
                            _mark_done(job["key"])
                            done_set.add(job["key"])
                            _append_log(
                                {
                                    "phase": 2,
                                    "key": job["key"],
                                    "status": "success",
                                    "downloadId": job["downloadId"],
                                    "bookName": result.get("bookName"),
                                    "filePath": result["filePath"],
                                    "from": job.get("from"),
                                    "to": job.get("to"),
                                    "retry_pass": pass_no,
                                }
                            )
                            summary["success"] += 1
                            summary["fail"] -= 1
                            if transcribe_pipeline is not None:
                                transcribe_pipeline.poll_completed()
                        except Exception as exc:
                            msg = str(exc)
                            logger.both(f"   ❌ [重试仍失败] {label}: {msg}")
                            _notify_target_status(opts, label, "失败")
                            _append_log(
                                {
                                    "phase": 2,
                                    "key": job["key"],
                                    "status": "fail_retry",
                                    "error": msg,
                                    "downloadId": job["downloadId"],
                                    "retry_pass": pass_no,
                                }
                            )
                            still_failed.append(job)
                            if opts.stop_on_error:
                                raise RuntimeError(msg)

                        _interruptible_sleep(1.0, opts.cancel_check)

                    failed_download_jobs = still_failed
        except RuntimeError as exc:
            if str(exc) == "任务已取消":
                cancelled = True
                for future in list(futures.keys()):
                    future.cancel()
                raise
            raise
        finally:
            if cancelled:
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=True)
    finally:
        if transcribe_pipeline is not None and not (
            opts.cancel_check and opts.cancel_check()
        ):
            summary["transcribed_folders"] = transcribe_pipeline.wait_all()
        elif transcribe_pipeline is not None:
            transcribe_pipeline.cancel()

    return summary


def run_batch_download(
    targets: list[dict[str, Any]],
    opts: BatchDownloadOptions | None = None,
    log: LogFn | None = None,
    dev_log: LogFn | None = None,
) -> dict[str, Any]:
    """执行完整或分阶段批量下载，返回汇总信息。"""
    opts = opts or BatchDownloadOptions()
    logger = BatchLogger(log or print, dev_log or print)
    ensure_changdu_dirs()

    ep_defaults = {"from": opts.from_ep, "to": opts.to_ep}
    done_set = _load_done_set() if opts.skip_done else set()

    # 若手机试看预览浏览器正在运行，先关闭以防止同一账号多无头浏览器并发访问常读
    rate_guard.stop_active_previews()
    rate_guard.set_download_active(True)
    try:
        with SeriesListClient(headless=opts.headless) as client:
            logger.both("初始化客户端...")
            logger.say(
                f"应用: {client.app_info['app_name']}",
                f"应用: {client.app_info['app_name']} | distributor={client.app_info['distributor_id']}",
            )
            logger.dev_only(f"默认集数: {ep_defaults['from']}-{ep_defaults['to']}")

            if opts.download_only:
                jobs = _load_pending()
                logger.both(f"\n从缓存加载 {len(jobs)} 个待下载任务")
            else:
                normalized = normalize_targets(targets, ep_defaults)
                logger.both(f"共 {len(normalized)} 个下载目标")
                jobs = phase1_create_tasks(client, normalized, opts, ep_defaults, done_set, logger)

            summary2: dict[str, Any] = {"success": 0, "skip": 0, "fail": 0, "downloaded_folders": []}
            if not opts.create_only:
                summary2 = phase2_download_files(client, jobs, opts, done_set, logger)
    finally:
        rate_guard.set_download_active(False)

    logger.both("\n" + "=" * 50)
    logger.both("批量创建完成（未下载）" if opts.create_only else "批量下载完成")
    if not opts.create_only:
        logger.both(f"  ✅ 下载成功: {summary2['success']}")
        logger.both(f"  ❌ 失败/超时: {summary2['fail']}")
    if is_dev_runtime():
        logger.dev_only(f"  日志: {LOG_FILE}")
    logger.dev_only(f"  进度: {DONE_FILE}")

    return {
        "phase2": summary2,
        "jobs": jobs,
        "transcribed_folders": summary2.get("transcribed_folders", []),
        "downloaded_folders": summary2.get("downloaded_folders", []),
    }
