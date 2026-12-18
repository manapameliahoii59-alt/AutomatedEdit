"""三级自适应违规内容检测引擎（L1 粗检 → L3 命中集精检 + L2 其余集加强检）。

强绑定 WorkBuddy + deepseek-v4.1-flash；WorkBuddy 异常由 WorkBuddyClient 抛出
WorkBuddyUnavailableError，本模块不捕获、不降级、不回退任何其他渠道。
"""

from __future__ import annotations

import base64
import bisect
import csv
import html
import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.common.my_logger import my_logger as logger
from app.data.models.content_audit import (
    AuditConfig,
    CATEGORY_LABELS,
    DramaAuditStatus,
    DramaAuditTask,
    EpisodeAuditState,
    ReviewStatus,
    StageStatus,
    ViolationCategory,
    ViolationHit,
    dedupe_hits,
    violation_hit_key,
)
from app.data.models.mask_region import MODE_TIME_RANGE, MaskRegion
from app.data.services.workbuddy_client import (
    WORKBUDDY_MODEL,
    WorkBuddyClient,
    WorkBuddyRequestError,
    WorkBuddyUnavailableError,
)

# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

AUDIT_SYSTEM_PROMPT = (
    "你是视频内容合规检测专家，只负责识别四类指定画面元素并严格输出 JSON。"
    "不要输出 Markdown 代码块以外的任何解释。"
)

CATEGORY_DESCRIPTIONS = {
    ViolationCategory.CURRENCY_CLEAR: "人民币/美元/硬币（须能清晰看到面额数字、头像/图案、文字或币面浮雕；远景模糊无法辨识的不算）",
    ViolationCategory.CASH_STACK: "成沓现金（成捆、成叠、成箱或散落成堆的钞票/现金，形态明确即为命中）",
    ViolationCategory.INSIGNIA: "帽徽/肩章（制服、警服、军服上的帽徽、肩章、领花、臂章徽记）",
    ViolationCategory.NATIONAL_EMBLEM_FLAG: "国旗/国徽（中国国旗、中国国徽，含墙面、桌旗、徽章、屏幕中的清晰出现）",
}


def build_grid_prompt(
    *,
    rows: int,
    cols: int,
    cell_timestamps: list[tuple[int, int]],
    drama_hit_categories: set[str] | None = None,
    episode_label: str = "",
) -> str:
    lines = [
        "这是一张视频抽帧拼图，共 %d 行 %d 列（%d 格）。左上角标签依次为「#序号 时间戳」。"
        % (rows, cols, rows * cols),
        "请逐格检查以下四类违规画面：",
    ]
    if episode_label:
        lines.append(f"当前检测：{episode_label}")
    for category, desc in CATEGORY_DESCRIPTIONS.items():
        lines.append(f"- {category.value}：{desc}")
    lines.append("")
    lines.append("各格对应时间点：")
    for index, (sequence, timestamp_ms) in enumerate(cell_timestamps, start=1):
        lines.append(f"#{sequence} {timestamp_ms // 1000}s")
    if drama_hit_categories:
        labels = "、".join(
            CATEGORY_LABELS.get(c, c) for c in sorted(drama_hit_categories)
        )
        lines.append("")
        lines.append(
            f"本剧其他集已发现【{labels}】，请格外留意该类及其他违规元素。"
        )
    lines.append("")
    lines.append(
        "严格按以下 JSON 返回（不要多余文字）："
        '{"has_violation": true/false, "hits": [{"cell_index": 1, "category": "currency_clear", '
        '"confidence": 0.0~1.0, "clear_face_visible": true/false, "reason": "简短原因"}]}'
    )
    lines.append(
        "cell_index 使用序号（1-based），必须是上面列出的格子；没有违规时 hits 为空数组。"
    )
    return "\n".join(lines)


def build_single_frame_prompt(
    *,
    timestamp_ms: int,
    drama_hit_categories: set[str] | None = None,
    episode_label: str = "",
) -> str:
    seconds_text = f"{timestamp_ms / 1000.0:.1f}".rstrip("0").rstrip(".")
    lines = [
        f"这是视频在 {seconds_text} 秒处的一帧高清画面。",
        "请检查以下四类违规画面：",
    ]
    for category, desc in CATEGORY_DESCRIPTIONS.items():
        lines.append(f"- {category.value}：{desc}")
    if drama_hit_categories:
        labels = "、".join(
            CATEGORY_LABELS.get(c, c) for c in sorted(drama_hit_categories)
        )
        lines.append(f"本剧其他集已发现【{labels}】，请格外留意该类及其他违规元素。")
    if episode_label:
        lines.append(f"当前检测：{episode_label}")
    lines.append(
        "严格返回 JSON："
        '{"has_violation": true/false, "items": [{"category": "insignia", '
        '"confidence": 0.0~1.0, "clear_face_visible": true/false, '
        '"bbox_2d": [x1, y1, x2, y2], "reason": "简短原因"}]}'
    )
    lines.append(
        "bbox_2d 为相对本帧宽高的 0~1000 整数坐标（左上角与右下角）。"
        "若 currency_clear 的票面/币面看不清，请把 clear_face_visible 设为 false。"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# JSON 提取
# ---------------------------------------------------------------------------


def extract_json_object(text: str) -> dict[str, Any] | None:
    import re

    raw = (text or "").strip()
    if not raw:
        return None
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.IGNORECASE)
    if fence:
        raw = fence.group(1).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            return parsed[0]
    except Exception:
        pass
    # 兜底：截取最外层大括号
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _to_bbox_norm(raw: Any) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]] | None:
    """把 0~1000 bbox_2d 转成 (raw_bbox_1000, 归一化 (nx, ny, nw, nh))。"""
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        values = [float(v) for v in raw[:4]]
    except (TypeError, ValueError):
        return None
    peak = max(abs(v) for v in values)
    if peak <= 1.5:
        values = [v * 1000.0 for v in values]
    x1, y1, x2, y2 = values
    x1, x2 = min(x1, x2), max(x1, x2)
    y1, y2 = min(y1, y2), max(y1, y2)
    x1 = max(0.0, min(1000.0, x1))
    y1 = max(0.0, min(1000.0, y1))
    x2 = max(0.0, min(1000.0, x2))
    y2 = max(0.0, min(1000.0, y2))
    if x2 <= x1 or y2 <= y1:
        return None
    nx = max(0.0, min(1.0, x1 / 1000.0))
    ny = max(0.0, min(1.0, y1 / 1000.0))
    nw = max(0.0, min(1.0 - nx, (x2 - x1) / 1000.0))
    nh = max(0.0, min(1.0 - ny, (y2 - y1) / 1000.0))
    if nw <= 0 or nh <= 0:
        return None
    return (x1, y1, x2, y2), (nx, ny, nw, nh)


# ---------------------------------------------------------------------------
# 视频读取 / 抽帧 / 拼图
# ---------------------------------------------------------------------------


@dataclass
class VideoMeta:
    fps: float
    width: int
    height: int
    duration_ms: int

    @property
    def portrait(self) -> bool:
        return self.height > self.width


def probe_video(path: str) -> VideoMeta:
    import cv2

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频文件：{path}")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        if fps <= 0:
            fps = 30.0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration_ms = int(frame_count / fps * 1000) if frame_count > 0 else 0
        return VideoMeta(fps=fps, width=width, height=height, duration_ms=duration_ms)
    finally:
        cap.release()


def _place_cell(canvas, cell, *, x: int, y: int, cell_w: int, cell_h: int, label: str):
    import cv2

    ch, cw = cell.shape[:2] if hasattr(cell, "shape") else (0, 0)
    if ch <= 0 or cw <= 0:
        return
    # 单格底色先填黑，保证 4px 灰色分隔线与画面留边清晰可分
    canvas[y : y + cell_h, x : x + cell_w] = (0, 0, 0)
    # 等比缩放后居中填满（不拉伸），不足部分黑色填充
    scale = min(cell_w / cw, cell_h / ch)
    new_w = max(1, int(cw * scale))
    new_h = max(1, int(ch * scale))
    resized = cv2.resize(cell, (new_w, new_h), interpolation=cv2.INTER_AREA)
    off_x = x + (cell_w - new_w) // 2
    off_y = y + (cell_h - new_h) // 2
    canvas[off_y : off_y + new_h, off_x : off_x + new_w] = resized
    # 左上角高对比度黑底白字标签
    if label:
        (text_w, text_h), baseline = cv2.getTextSize(
            label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2
        )
        bx1, by1 = x + 2, y + 2
        bx2 = min(x + cell_w - 2, bx1 + text_w + 8)
        by2 = min(y + cell_h - 2, by1 + text_h + baseline + 6)
        cv2.rectangle(canvas, (bx1, by1), (bx2, by2), (0, 0, 0), -1)
        cv2.putText(
            canvas,
            label,
            (bx1 + 4, by1 + text_h + 3),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )


def _format_label(sequence: int, timestamp_ms: int) -> str:
    seconds = max(0, int(timestamp_ms // 1000))
    minutes, sec = divmod(seconds, 60)
    return f"#{sequence} {minutes:02d}:{sec:02d}"


def compose_collage(
    cells: list[Any],
    *,
    rows: int,
    cols: int,
    cell_w: int,
    cell_h: int,
    labels: list[str] | None = None,
    separator: int = 4,
    separator_color: tuple[int, int, int] = (128, 128, 128),
):
    """拼图：行优先填充，格间 4px 灰色分隔线，左上角 #序号 时间戳 标签。"""
    import cv2
    import numpy as np

    total_w = cols * cell_w + (cols + 1) * separator
    total_h = rows * cell_h + (rows + 1) * separator
    canvas = np.full((total_h, total_w, 3), separator_color, dtype=np.uint8)
    for index, cell in enumerate(cells):
        if cell is None:
            continue
        row, col = divmod(index, cols)
        if row >= rows:
            break
        x = separator + col * (cell_w + separator)
        y = separator + row * (cell_h + separator)
        label = labels[index] if labels and index < len(labels) else ""
        _place_cell(canvas, cell, x=x, y=y, cell_w=cell_w, cell_h=cell_h, label=label)
    return canvas


def resolve_l1_grid(meta: VideoMeta, grid_mode: str) -> tuple[int, int, int, int]:
    """返回 (rows, cols, cell_w, cell_h)。grid_mode: auto | 2x2 | 1x3 | 1x1。"""
    mode = (grid_mode or "auto").strip().lower()
    if mode == "2x2":
        return 2, 2, 640, 360
    if mode == "1x3":
        if meta.portrait:
            return 1, 3, 360, 640
        return 1, 3, 640, 360
    if mode == "1x1":
        if meta.portrait:
            return 1, 1, 480, 854
        return 1, 1, 640, 360
    # auto：竖屏 2行3列 360×640；横屏 2行2列 640×360
    if meta.portrait:
        return 2, 3, 360, 640
    return 2, 2, 640, 360


# ---------------------------------------------------------------------------
# 抽帧与无效帧过滤
# ---------------------------------------------------------------------------


@dataclass
class SampledFrame:
    timestamp_ms: int
    frame: Any


def iter_video_frames(
    path: str,
    timestamps_ms: list[int],
    *,
    should_cancel: Callable[[], bool] | None = None,
):
    """按时间点逐帧产出（一次顺序解码，避免反复 seek 与整集帧常驻内存）。"""
    import cv2

    if not timestamps_ms:
        return
    targets = sorted(set(int(max(0, ts)) for ts in timestamps_ms))
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频文件：{path}")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0) or 30.0
        target_index = 0
        frame_index = 0
        while target_index < len(targets):
            if should_cancel is not None and should_cancel():
                break
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            frame_ms = int(frame_index / fps * 1000)
            while target_index < len(targets) and frame_ms >= targets[target_index] - 10:
                yield SampledFrame(timestamp_ms=targets[target_index], frame=frame)
                target_index += 1
            frame_index += 1
    finally:
        cap.release()


def sample_video_frames(
    path: str,
    timestamps_ms: list[int],
    *,
    should_cancel: Callable[[], bool] | None = None,
) -> list[SampledFrame]:
    """按时间点抽帧（列表形式，兼容既有调用/测试）。"""
    return list(
        iter_video_frames(path, timestamps_ms, should_cancel=should_cancel)
    )


def _is_black_frame(frame) -> bool:
    import cv2

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return float(gray.mean()) < 8.0 and float(gray.std()) < 5.0


def iter_valid_frames(
    frames,
    *,
    force_keep_interval_ms: int = 6000,
):
    """逐帧过滤纯黑帧与静止重复帧；静态重复但距上一保留帧超过 6s 则强制保留。"""
    import cv2

    last_gray_small = None
    last_kept_ts = None
    for item in frames:
        frame = item.frame
        if frame is None or getattr(frame, "size", 0) == 0:
            continue
        if _is_black_frame(frame):
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (64, 36))
        if last_gray_small is not None and last_kept_ts is not None:
            import numpy as np

            diff = float(np.mean(np.abs(small.astype("float32") - last_gray_small.astype("float32"))))
            if diff < 2.5 and (item.timestamp_ms - last_kept_ts) < force_keep_interval_ms:
                continue
        yield item
        last_gray_small = small
        last_kept_ts = item.timestamp_ms


def filter_invalid_frames(
    frames: list[SampledFrame],
    *,
    force_keep_interval_ms: int = 6000,
) -> list[SampledFrame]:
    """过滤纯黑帧与静止重复帧（列表形式，兼容既有调用/测试）。"""
    return list(
        iter_valid_frames(frames, force_keep_interval_ms=force_keep_interval_ms)
    )


def build_l1_timestamps(duration_ms: int, interval_sec: float) -> list[int]:
    if duration_ms <= 0:
        return [0]
    step_ms = max(100, int(interval_sec * 1000))
    result = list(range(0, max(1, duration_ms), step_ms))
    return result


def build_l2_timestamps(duration_ms: int, interval_sec: float) -> list[int]:
    return build_l1_timestamps(duration_ms, interval_sec)


def build_l3_timestamps(
    duration_ms: int,
    hit_timestamps_ms: list[int],
    *,
    window_ms: int,
    window_interval_sec: float,
    base_interval_sec: float,
) -> list[int]:
    """命中点 ±window_ms 内 0.5s/帧，其余 1.0s/帧。"""
    if duration_ms <= 0:
        return [0]
    step_window = max(100, int(window_interval_sec * 1000))
    step_base = max(100, int(base_interval_sec * 1000))
    all_timestamps: set[int] = set(range(0, max(1, duration_ms), step_base))
    for ts in hit_timestamps_ms:
        start = max(0, int(ts) - window_ms)
        end = min(max(0, duration_ms - 1), int(ts) + window_ms)
        all_timestamps.update(range(start, end + 1, step_window))
    return sorted(all_timestamps)


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


@dataclass
class EngineOptions:
    """可通过注入 client 替换底层推理客户端（测试替身）。"""

    client: WorkBuddyClient
    config: AuditConfig
    concurrency: int = 2
    sleep_fn: Callable[[float], None] | None = None


class ViolationAuditEngine:
    """三级自适应调度器。"""

    def __init__(
        self,
        *,
        client: WorkBuddyClient,
        config: AuditConfig | None = None,
        progress_callback: Callable[[str], None] | None = None,
        log_callback: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        cache_root: str | None = None,
    ):
        self.client = client
        self.config = config or AuditConfig()
        self._progress_callback = progress_callback
        self._log_callback = log_callback
        self.should_cancel = should_cancel or (lambda: False)
        self.cache_root = cache_root

    # -- 基础工具 -----------------------------------------------------------

    def _progress(self, message: str) -> None:
        if self._progress_callback:
            try:
                self._progress_callback(message)
            except Exception:
                pass

    def _log(self, message: str) -> None:
        logger.info("违规检测: {}", message)
        if self._log_callback:
            try:
                self._log_callback(message)
            except Exception:
                pass

    def _check_cancel(self) -> None:
        if self.should_cancel():
            raise EngineCancelled("检测已取消")

    # -- 对模型的调用 -------------------------------------------------------

    def _ask_model(self, *, image_data_url, prompt: str) -> str:
        self._check_cancel()
        return self.client.chat_vision(
            image_data_urls=[image_data_url],
            prompt_text=prompt,
            system_prompt=AUDIT_SYSTEM_PROMPT,
            model=WORKBUDDY_MODEL,
            should_cancel=self.should_cancel,
        )

    # -- 拼图检测 -----------------------------------------------------------

    def _grid_detect(
        self,
        *,
        episode_path: str,
        timestamps: list[int],
        meta: VideoMeta,
        stage: str,
        grid_mode: str = "auto",
        drama_hit_categories: set[str] | None = None,
        episode_label: str = "",
        progress_prefix: str = "",
    ) -> tuple[list[tuple[int, ViolationCategory, float, bool, str]], list[int]]:
        """逐帧读取并分批拼图送检，避免整集帧常驻内存。

        返回 (命中列表, 策略拦截时间戳列表)。命中项：(timestamp_ms, category,
        confidence, clear_face_visible, reason)。每张拼图的格子序号均从 1 开始，
        与发给模型的标签一致。
        """
        if stage == "l2":
            rows, cols = 2, 2
            cell_w, cell_h = (480, 854) if meta.portrait else (640, 360)
        else:
            rows, cols, cell_w, cell_h = resolve_l1_grid(meta, grid_mode)
        per_collage = rows * cols
        results: list[tuple[int, ViolationCategory, float, bool, str]] = []
        rejected: list[int] = []
        batch: list[tuple[int, Any]] = []
        batch_no = 0
        candidate_count = 0
        hit_count = 0

        def _process_batch(batch_items: list[tuple[int, Any]]) -> None:
            nonlocal batch_no, hit_count
            batch_no += 1
            items = [
                (ts, index + 1, frame)
                for index, (ts, frame) in enumerate(batch_items)
            ]
            images = [item[2] for item in items]
            labels = [_format_label(seq, ts) for ts, seq, _img in items]
            collage = compose_collage(
                images,
                rows=rows,
                cols=cols,
                cell_w=cell_w,
                cell_h=cell_h,
                labels=labels,
            )
            ok, encoded = _imencode_jpeg(collage)
            if not ok:
                return
            data_url = "data:image/jpeg;base64," + base64.b64encode(encoded).decode("ascii")
            prompt = build_grid_prompt(
                rows=rows,
                cols=cols,
                cell_timestamps=[(seq, ts) for ts, seq, _img in items],
                drama_hit_categories=drama_hit_categories,
                episode_label=episode_label,
            )
            started = time.monotonic()
            try:
                text = self._ask_model(image_data_url=data_url, prompt=prompt)
            except WorkBuddyUnavailableError:
                raise
            except WorkBuddyRequestError as exc:
                if exc.category == "policy_reject":
                    rejected.extend(ts for ts, _seq, _img in items)
                    self._log(
                        f"{progress_prefix} 拼图 #{batch_no} 被安全策略拦截，已标记待人工复核"
                    )
                    return
                raise
            elapsed = time.monotonic() - started
            payload = extract_json_object(text)
            if not payload:
                return
            hits = payload.get("hits")
            if not isinstance(hits, list):
                return
            batch_hits = 0
            for item in hits:
                if not isinstance(item, dict):
                    continue
                category = ViolationCategory.from_value(item.get("category"))
                if category is None:
                    continue
                try:
                    cell_index = int(item.get("cell_index") or 0)
                except (TypeError, ValueError):
                    continue
                if not (1 <= cell_index <= len(items)):
                    continue
                try:
                    confidence = max(0.0, min(1.0, float(item.get("confidence") or 0.0)))
                except (TypeError, ValueError):
                    confidence = 0.0
                clear_face = bool(item.get("clear_face_visible", True))
                ts = items[cell_index - 1][0]
                reason = str(item.get("reason") or "")
                results.append((ts, category, confidence, clear_face, reason))
                batch_hits += 1
                hit_count += 1
            self._log(
                f"{progress_prefix} 拼图 #{batch_no}：{len(items)} 格，"
                f"命中 {batch_hits} 处，耗时 {elapsed:.1f}s"
            )
            if progress_prefix:
                self._progress(
                    f"{progress_prefix}：已处理 {candidate_count}/{len(timestamps)} 帧，"
                    f"累计命中 {hit_count} 处"
                )

        frame_stream = iter_valid_frames(
            iter_video_frames(
                episode_path, timestamps, should_cancel=self.should_cancel
            )
        )
        for sampled in frame_stream:
            self._check_cancel()
            batch.append((sampled.timestamp_ms, sampled.frame))
            candidate_count += 1
            if len(batch) >= per_collage:
                _process_batch(batch)
                batch = []
        if batch:
            _process_batch(batch)
        self._log(
            f"{progress_prefix} 抽帧完成：候选 {len(timestamps)} 帧，"
            f"过滤后参与检测 {candidate_count} 帧，共 {batch_no} 张拼图，命中 {hit_count} 处"
        )
        return results, rejected

    # -- 单帧检测 -----------------------------------------------------------

    def _single_detect(
        self,
        *,
        episode_path: str,
        timestamps: list[int],
        meta: VideoMeta,
        drama_hit_categories: set[str] | None = None,
        episode_label: str = "",
        progress_prefix: str = "",
    ) -> tuple[
        list[
            tuple[
                int,
                ViolationCategory,
                float,
                bool,
                tuple[float, float, float, float] | None,
                tuple[float, float, float, float] | None,
                str,
            ]
        ],
        list[int],
        list[int],
    ]:
        results = []
        rejected: list[int] = []
        checked: list[int] = []
        processed = 0
        total_hint = len(timestamps)
        for sampled in iter_video_frames(
            episode_path, timestamps, should_cancel=self.should_cancel
        ):
            self._check_cancel()
            frame = sampled.frame
            if frame is None or getattr(frame, "size", 0) == 0:
                continue
            if _is_black_frame(frame):
                checked.append(sampled.timestamp_ms)
                continue
            processed += 1
            # L3 原片等比缩放，长边 1280px
            max_side = 1280
            h, w = frame.shape[:2]
            if max(h, w) > max_side:
                scale = max_side / max(h, w)
                import cv2

                frame = cv2.resize(frame, (int(w * scale), int(h * scale)))
            ok, encoded = _imencode_jpeg(frame)
            if not ok:
                continue
            data_url = "data:image/jpeg;base64," + base64.b64encode(encoded).decode("ascii")
            prompt = build_single_frame_prompt(
                timestamp_ms=sampled.timestamp_ms,
                drama_hit_categories=drama_hit_categories,
                episode_label=episode_label,
            )
            try:
                text = self._ask_model(image_data_url=data_url, prompt=prompt)
            except WorkBuddyUnavailableError:
                raise
            except WorkBuddyRequestError as exc:
                if exc.category == "policy_reject":
                    rejected.append(sampled.timestamp_ms)
                    self._log(
                        f"{progress_prefix} {sampled.timestamp_ms / 1000:.1f}s "
                        "被安全策略拦截，已标记待人工复核"
                    )
                    continue
                raise
            payload = extract_json_object(text)
            if not payload:
                continue
            items = payload.get("items")
            if not isinstance(items, list):
                continue
            checked.append(sampled.timestamp_ms)
            self._log(
                f"{progress_prefix} {sampled.timestamp_ms / 1000:.1f}s："
                f"返回 {len(items)} 项"
            )
            for item in items:
                if not isinstance(item, dict):
                    continue
                category = ViolationCategory.from_value(item.get("category"))
                if category is None:
                    continue
                try:
                    confidence = max(0.0, min(1.0, float(item.get("confidence") or 0.0)))
                except (TypeError, ValueError):
                    confidence = 0.0
                clear_face = bool(item.get("clear_face_visible", True))
                raw_bbox = _to_bbox_norm(item.get("bbox_2d"))
                norm_bbox = raw_bbox[1] if raw_bbox else None
                raw_1000 = raw_bbox[0] if raw_bbox else None
                reason = str(item.get("reason") or "")
                results.append(
                    (
                        sampled.timestamp_ms,
                        category,
                        confidence,
                        clear_face,
                        norm_bbox,
                        raw_1000,
                        reason,
                    )
                )
            if progress_prefix and processed % 5 == 0:
                self._progress(
                    f"{progress_prefix}：已处理 {processed}/{total_hint} 帧，"
                    f"累计命中 {len(results)} 处"
                )
        self._log(
            f"{progress_prefix} 完成：处理 {processed} 帧，命中 {len(results)} 处，"
            f"策略拦截 {len(rejected)} 帧"
        )
        return results, rejected, checked

    # -- 证据截图 -----------------------------------------------------------

    def _save_screenshot(self, episode_path: str, timestamp_ms: int) -> str:
        try:
            return save_episode_screenshot(
                episode_path, timestamp_ms, cache_root=self.cache_root
            )
        except Exception:
            return ""

    # -- 三级调度 -----------------------------------------------------------

    def run_drama(self, task: DramaAuditTask) -> DramaAuditTask:
        """按剧执行 L1 → L3 命中集 + L2 其余集。"""
        task.status = DramaAuditStatus.RUNNING
        task.error = ""
        try:
            self._run_drama_inner(task)
        except EngineCancelled:
            task.status = DramaAuditStatus.CANCELLED
            raise
        except WorkBuddyUnavailableError as exc:
            task.status = DramaAuditStatus.FAILED
            task.error = str(exc)
            raise
        except WorkBuddyRequestError as exc:
            task.status = DramaAuditStatus.FAILED
            task.error = str(exc)
            raise
        return task

    def _run_drama_inner(self, task: DramaAuditTask) -> None:
        total = len(task.episode_paths)
        self._log(
            f"开始检测《{task.name}》：共 {total} 集，模型 {WORKBUDDY_MODEL}（WorkBuddy）"
        )
        self._progress(f"开始检测《{task.name}》：共 {total} 集，正在抽帧…")
        # 以已完成 L3 的 hits 重建“已确认违规类别”，避免旧缓存/临时命中污染
        task.drama_hit_categories = {
            hit.category.value
            for state in task.episodes.values()
            for hit in state.hits
        }

        # 阶段 1：全剧 L1 粗检
        for index, path in enumerate(task.episode_paths):
            self._check_cancel()
            state = task.ensure_episode(path, index)
            if state.stage in (StageStatus.L1_DONE, StageStatus.L2_DONE, StageStatus.L3_DONE):
                continue
            self._run_l1(task, state)
            self._persist(task)

        any_l1_hit = any(
            state.l1_hit for state in task.episodes.values()
        )
        if not any_l1_hit:
            task.status = DramaAuditStatus.PASSED
            self._persist(task)
            self._log(f"检测完成《{task.name}》：全部 L1 未命中，通过")
            self._progress(f"检测完成《{task.name}》：未发现违规（通过）")
            return

        # 阶段 2：命中集 L3 详细检测
        l3_completed: set[str] = set()
        for index, path in enumerate(task.episode_paths):
            self._check_cancel()
            state = task.ensure_episode(path, index)
            if not state.l1_hit:
                continue
            if state.stage == StageStatus.L3_DONE:
                l3_completed.add(path)
                continue
            self._run_l3(task, state)
            l3_completed.add(path)
            self._persist(task)

        # 阶段 3：同剧其余集 L2 加强检测（需要 L3 确认命中，或开启 L1 命中即触发）
        should_l2 = bool(task.drama_hit_categories) or (
            any_l1_hit and self.config.l2_on_l1_hit
        )
        if should_l2:
            for index, path in enumerate(task.episode_paths):
                self._check_cancel()
                state = task.ensure_episode(path, index)
                if path in l3_completed or state.l1_hit:
                    continue
                if state.stage in (StageStatus.L2_DONE, StageStatus.L3_DONE):
                    if state.l2_hit and state.stage != StageStatus.L3_DONE:
                        self._run_l3(task, state)
                    continue
                self._run_l2(task, state)
                self._persist(task)
                if state.l2_hit:
                    self._run_l3(task, state)
                    self._persist(task)
        else:
            self._log("无 L3 确认命中且未开启“L1 命中即触发同剧加强检”，跳过 L2")

        hit_total = sum(len(state.hits) for state in task.episodes.values())
        task.status = (
            DramaAuditStatus.HIT if hit_total else DramaAuditStatus.PASSED
        )
        self._persist(task)
        self._log(
            f"检测完成《{task.name}》：状态={task.status.label}，"
            f"确认命中 {hit_total} 条，类别={sorted(task.drama_hit_categories)}"
        )
        self._progress(
            f"检测完成《{task.name}》：{task.status.label}，确认命中 {hit_total} 条"
        )

    def _run_l1(self, task: DramaAuditTask, state: EpisodeAuditState) -> None:
        started = time.monotonic()
        index = state.episode_index + 1
        total = len(task.episode_paths)
        name = Path(state.episode_path).name
        meta = probe_video(state.episode_path)
        state.duration_ms = meta.duration_ms
        timestamps = build_l1_timestamps(meta.duration_ms, self.config.l1_interval_sec)
        self._log(
            f"L1 粗检 [{index}/{total}] {name}：时长 {meta.duration_ms / 1000:.1f}s，"
            f"抽帧 {len(timestamps)} 帧"
        )
        self._progress(
            f"L1 粗检 第 {index}/{total} 集：{name}（{len(timestamps)} 帧）"
        )
        hits, rejected = self._grid_detect(
            episode_path=state.episode_path,
            timestamps=timestamps,
            meta=meta,
            stage="l1",
            grid_mode=self.config.l1_grid_mode,
            episode_label=f"{task.name} / 第 {index} 集 / L1 粗检",
            progress_prefix=f"L1 第 {index}/{total} 集",
        )
        state.l1_hit_timestamps_ms = sorted({ts for ts, *_rest in hits})
        state.l1_hit = bool(hits)
        state.policy_reject_timestamps_ms.extend(rejected)
        state.stage = StageStatus.L1_DONE
        state.checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
        elapsed = time.monotonic() - started
        # L1 命中仅记录时间点，最终 Hit/类别由 L3 确认后输出
        if hits:
            pair_text = ", ".join(
                f"{ts / 1000:.1f}s/{category.value}({confidence:.2f})"
                for ts, category, confidence, _clear, _reason in hits
            )
            self._log(f"L1 第 {index} 集疑似命中：{pair_text}")
            self._progress(
                f"L1 第 {index}/{total} 集完成：疑似违规 {len(hits)} 处，"
                f"进入 L3 复核（{elapsed:.1f}s）"
            )
        else:
            self._progress(
                f"L1 第 {index}/{total} 集完成：未命中（{elapsed:.1f}s）"
            )

    def _run_l2(self, task: DramaAuditTask, state: EpisodeAuditState) -> None:
        started = time.monotonic()
        index = state.episode_index + 1
        total = len(task.episode_paths)
        name = Path(state.episode_path).name
        meta = probe_video(state.episode_path)
        state.duration_ms = meta.duration_ms
        timestamps = build_l2_timestamps(meta.duration_ms, self.config.l2_interval_sec)
        self._log(
            f"L2 加强检 [{index}/{total}] {name}：抽帧 {len(timestamps)} 帧"
        )
        self._progress(
            f"L2 加强检 第 {index}/{total} 集：{name}（{len(timestamps)} 帧）"
        )
        hits, rejected = self._grid_detect(
            episode_path=state.episode_path,
            timestamps=timestamps,
            meta=meta,
            stage="l2",
            drama_hit_categories=task.drama_hit_categories,
            episode_label=f"{task.name} / 第 {index} 集 / L2 加强检",
            progress_prefix=f"L2 第 {index}/{total} 集",
        )
        state.l2_hit_timestamps_ms = sorted({ts for ts, *_rest in hits})
        state.l2_hit = bool(hits)
        state.policy_reject_timestamps_ms.extend(rejected)
        state.stage = StageStatus.L2_DONE
        state.checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
        elapsed = time.monotonic() - started
        if hits:
            self._progress(
                f"L2 第 {index}/{total} 集完成：疑似违规 {len(hits)} 处，"
                f"升级 L3 详细检测（{elapsed:.1f}s）"
            )
        else:
            self._progress(
                f"L2 第 {index}/{total} 集完成：未命中（{elapsed:.1f}s）"
            )

    def _run_l3(self, task: DramaAuditTask, state: EpisodeAuditState) -> None:
        started = time.monotonic()
        index = state.episode_index + 1
        total = len(task.episode_paths)
        name = Path(state.episode_path).name
        meta = probe_video(state.episode_path)
        state.duration_ms = meta.duration_ms
        hit_timestamps = list(state.l1_hit_timestamps_ms) + list(state.l2_hit_timestamps_ms)
        timestamps = build_l3_timestamps(
            meta.duration_ms,
            hit_timestamps,
            window_ms=int(self.config.l3_window_sec * 1000),
            window_interval_sec=self.config.l3_window_interval_sec,
            base_interval_sec=self.config.l3_base_interval_sec,
        )
        self._log(
            f"L3 详细检测 [{index}/{total}] {name}：抽帧 {len(timestamps)} 帧"
        )
        self._progress(
            f"L3 详细检测 第 {index}/{total} 集：{name}（{len(timestamps)} 帧）"
        )
        raw_results, rejected, checked_timestamps = self._single_detect(
            episode_path=state.episode_path,
            timestamps=timestamps,
            meta=meta,
            drama_hit_categories=task.drama_hit_categories,
            episode_label=f"{task.name} / 第 {index} 集 / L3 详细检测",
            progress_prefix=f"L3 第 {index}/{total} 集",
        )
        state.policy_reject_timestamps_ms.extend(rejected)
        state.l3_sample_timestamps_ms = sorted(
            set(state.l3_sample_timestamps_ms) | set(checked_timestamps)
        )
        confirmed: list[ViolationHit] = []
        filtered_unclear = 0
        for (
            ts,
            category,
            confidence,
            clear_face,
            norm_bbox,
            raw_bbox,
            reason,
        ) in raw_results:
            # 硬过滤：currency_clear 且票面/币面看不清 → 非违规
            if category == ViolationCategory.CURRENCY_CLEAR and not clear_face:
                filtered_unclear += 1
                continue
            is_low = self.config.is_low_confidence(confidence)
            confirmed.append(
                ViolationHit(
                    episode_path=state.episode_path,
                    episode_index=state.episode_index,
                    timestamp_ms=int(ts),
                    start_ms=int(ts),
                    end_ms=int(ts),
                    category=category,
                    confidence=float(confidence),
                    clear_face_visible=bool(clear_face),
                    bbox_2d=norm_bbox,
                    raw_bbox_1000=raw_bbox,
                    reason=reason,
                    screenshot_path=self._save_screenshot(state.episode_path, int(ts)),
                    stage="l3",
                    is_low_confidence=is_low,
                    # 检测到的命中默认全部参与打码；低置信度仍高亮，人工可标误报
                    review_status=ReviewStatus.CONFIRMED,
                )
            )
        # 合并旧 hit（断点续检保留人工审核状态），并按稳定键去重
        merged: dict[tuple, ViolationHit] = {}
        for old in state.hits:
            merged.setdefault(violation_hit_key(old), old)
        for hit in confirmed:
            merged.setdefault(violation_hit_key(hit), hit)
        state.hits = dedupe_hits(list(merged.values()))
        state.l3_hit = bool(state.hits)
        state.stage = StageStatus.L3_DONE
        state.checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
        for hit in state.hits:
            task.drama_hit_categories.add(hit.category.value)
        elapsed = time.monotonic() - started
        self._log(
            f"L3 完成 [{index}/{total}] {name}：确认命中 {len(state.hits)} 条，"
            f"票面不清过滤 {filtered_unclear} 条，策略拦截 {len(rejected)} 帧，"
            f"耗时 {elapsed:.1f}s"
        )
        self._progress(
            f"L3 第 {index}/{total} 集完成：确认命中 {len(state.hits)} 处（{elapsed:.1f}s）"
        )

    # -- 缓存持久化 ---------------------------------------------------------

    def _cache_dir(self, task: DramaAuditTask) -> Path:
        root = Path(self.cache_root) if self.cache_root else Path(task.folder_path)
        return root / ".audit_cache"

    def _persist(self, task: DramaAuditTask) -> None:
        persist_drama_state(task, self.cache_root)


class EngineCancelled(Exception):
    """检测被用户取消。"""


def persist_drama_state(
    task: DramaAuditTask, cache_root: str | None = None
) -> None:
    """把剧目检测状态（含人工审核状态）写回 .audit_cache/audit_state.json。"""
    try:
        root = Path(cache_root) if cache_root else Path(task.folder_path)
        cache_dir = root / ".audit_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        state_path = cache_dir / "audit_state.json"
        data = task.to_dict()
        if state_path.is_file():
            try:
                old = json.loads(state_path.read_text(encoding="utf-8"))
                old_dramas = old.get("dramas") or {}
                old_dramas[task.drama_id] = data
                data = {"version": 1, "dramas": old_dramas}
            except Exception:
                data = {"version": 1, "dramas": {task.drama_id: data}}
        else:
            data = {"version": 1, "dramas": {task.drama_id: data}}
        state_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入违规检测缓存失败: {}", exc)


def _imencode_jpeg(frame, quality: int = 85):
    import cv2

    return cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])


# ---------------------------------------------------------------------------
# 报告导出 / 轨迹聚合（独立辅助函数，便于单测 & UI 复用）
# ---------------------------------------------------------------------------


def save_episode_screenshot(
    episode_path: str,
    timestamp_ms: int,
    *,
    cache_root: str | None = None,
) -> str:
    """保存 L3 命中帧证据截图（原图）到 .audit_cache/snapshots/。"""
    import cv2

    src = Path(episode_path)
    root = Path(cache_root) if cache_root else src.parent
    snap_dir = root / ".audit_cache" / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(src))
    if not cap.isOpened():
        return ""
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0) or 30.0
        frame_index = max(0, int(timestamp_ms / 1000.0 * fps))
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
        ok, frame = cap.read()
        if not ok or frame is None:
            return ""
        h, w = frame.shape[:2]
        max_side = 1280
        if max(h, w) > max_side:
            scale = max_side / max(h, w)
            frame = cv2.resize(frame, (int(w * scale), int(h * scale)))
        target = snap_dir / f"{src.stem}_{int(timestamp_ms):07d}ms.jpg"
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            return ""
        target.write_bytes(encoded.tobytes())
        return str(target)
    finally:
        cap.release()


def export_report_html(task: DramaAuditTask, output_path: str) -> str:
    """导出 HTML 图文报告。"""
    rows_html: list[str] = []
    for hit in task.all_hits():
        screenshot = ""
        if hit.screenshot_path and Path(hit.screenshot_path).is_file():
            try:
                image_path = Path(hit.screenshot_path).resolve().as_uri()
            except Exception:
                image_path = hit.screenshot_path
            screenshot = f'<img src="{html.escape(image_path)}" style="max-width:320px;max-height:180px;" />'
        rows_html.append(
            "<tr>"
            f"<td>{html.escape(Path(hit.episode_path).name)}</td>"
            f"<td>{hit.timestamp_ms / 1000:.1f}s</td>"
            f"<td>{html.escape(hit.category.label)}</td>"
            f"<td>{hit.confidence:.2f}</td>"
            f"<td>{html.escape(hit.review_status.label)}</td>"
            f"<td>{html.escape(hit.reason)}</td>"
            f"<td>{screenshot}</td>"
            "</tr>"
        )
    if not rows_html:
        rows_html.append('<tr><td colspan="7">未发现违规画面</td></tr>')
    document = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>违规检测报告 - {html.escape(task.name)}</title>
<style>
body {{ font-family: Arial, "Microsoft YaHei", sans-serif; margin: 24px; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #ddd; padding: 8px; font-size: 13px; vertical-align: top; }}
th {{ background: #f5f7fa; }}
</style></head><body>
<h1>违规检测报告</h1>
<p>剧目：{html.escape(task.name)} ｜ 状态：{html.escape(task.status.label)} ｜ 违规类别：{html.escape("、".join(sorted(task.drama_hit_categories)) or "无")}</p>
<table><thead><tr><th>剧集</th><th>时间</th><th>类别</th><th>置信度</th><th>审核</th><th>原因</th><th>证据截图</th></tr></thead>
<tbody>{"".join(rows_html)}</tbody></table>
</body></html>
"""
    Path(output_path).write_text(document, encoding="utf-8")
    return output_path


def export_report_csv(task: DramaAuditTask, output_path: str) -> str:
    """导出 CSV 违规清单。"""
    with open(output_path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["剧集", "时间(ms)", "类别", "置信度", "票面清晰", "审核状态", "原因", "截图路径", "bbox_2d"]
        )
        for hit in task.all_hits():
            writer.writerow(
                [
                    Path(hit.episode_path).name,
                    hit.timestamp_ms,
                    hit.category.value,
                    f"{hit.confidence:.3f}",
                    "是" if hit.clear_face_visible else "否",
                    hit.review_status.value,
                    hit.reason,
                    hit.screenshot_path,
                    json.dumps(list(hit.bbox_2d)) if hit.bbox_2d else "",
                ]
            )
    return output_path


def expand_bbox(
    nx: float, ny: float, nw: float, nh: float, *, expand_pct: float = 12.0, min_size: float = 0.03
) -> tuple[float, float, float, float]:
    """四周按比例外扩，最小宽/高不小于画面 3%，再 clamp 到 [0,1]。"""
    margin_x = nw * (expand_pct / 100.0)
    margin_y = nh * (expand_pct / 100.0)
    nx2 = nx - margin_x
    ny2 = ny - margin_y
    nw2 = nw + margin_x * 2
    nh2 = nh + margin_y * 2
    nw2 = max(nw2, min_size)
    nh2 = max(nh2, min_size)
    # 居中补齐
    nx2 -= (nw2 - (nw + margin_x * 2)) / 2
    ny2 -= (nh2 - (nh + margin_y * 2)) / 2
    nx2 = max(0.0, min(1.0, nx2))
    ny2 = max(0.0, min(1.0, ny2))
    nw2 = max(0.0, min(1.0 - nx2, nw2))
    nh2 = max(0.0, min(1.0 - ny2, nh2))
    return nx2, ny2, nw2, nh2


def aggregate_mask_regions(
    hits: list[ViolationHit],
    *,
    duration_ms: int | None = None,
    expand_pct: float = 12.0,
    pad_ms: int = 350,
    merge_gap_ms: int = 1500,
    max_center_shift: float = 0.25,
    mask_type: str = "gaussian",
    intensity: int = 50,
    sample_timestamps_ms: list[int] | None = None,
) -> dict[str, list[MaskRegion]]:
    """把 L3 命中帧聚合成每集 MaskRegion 列表。

    规则：
    - 同集、同类别分别聚合，避免不同类别命中互相打断；
    - 相邻命中帧间隔按局部 L3 采样间隔自适应，且框中心位移 <0.25
      （或 IoU 足够高）时合并；
    - 起止边界优先使用相邻已检测帧时间戳（未命中帧也记录在
      sample_timestamps_ms 中），取命中帧与相邻检测帧的中点并保留安全边距；
      没有相邻检测信息时回退到 pad_ms。
    """
    samples = sorted({int(v) for v in (sample_timestamps_ms or [])})
    by_episode: dict[str, list[ViolationHit]] = {}
    for hit in hits:
        # 低置信度命中仅在“自动聚合/未人工确认”时跳过；人工确认过的以用户判断为准
        if hit.is_low_confidence and hit.review_status != ReviewStatus.CONFIRMED:
            continue
        if hit.category == ViolationCategory.CURRENCY_CLEAR and not hit.clear_face_visible:
            continue
        if hit.review_status == ReviewStatus.IGNORED:
            continue
        # auto 模式仅使用 L3 带有效 bbox 的命中
        if hit.bbox_2d is None:
            continue
        by_episode.setdefault(hit.episode_path, []).append(hit)

    result: dict[str, list[MaskRegion]] = {}
    for episode_path, episode_hits in by_episode.items():
        by_category: dict[ViolationCategory, list[ViolationHit]] = {}
        for hit in episode_hits:
            by_category.setdefault(hit.category, []).append(hit)
        groups: list[list[ViolationHit]] = []
        for category in sorted(by_category, key=lambda item: item.value):
            ordered = sorted(by_category[category], key=lambda h: h.timestamp_ms)
            current: list[ViolationHit] = []
            for hit in ordered:
                if not current:
                    current = [hit]
                    continue
                last = current[-1]
                gap = int(hit.timestamp_ms) - int(last.timestamp_ms)
                if gap <= 0:
                    groups.append(current)
                    current = [hit]
                    continue
                local_interval = _local_sample_interval(
                    samples, int(last.timestamp_ms), int(hit.timestamp_ms)
                )
                allowed_gap = max(
                    int(merge_gap_ms), int(round(local_interval * 2.5))
                )
                if gap <= allowed_gap and _boxes_continuous(
                    last.bbox_2d, hit.bbox_2d, max_center_shift
                ):
                    current.append(hit)
                else:
                    groups.append(current)
                    current = [hit]
            if current:
                groups.append(current)
        regions: list[MaskRegion] = []
        for group in groups:
            first = group[0]
            last = group[-1]
            keyframes: list[tuple[int, float, float, float, float]] = []
            for hit in group:
                if hit.bbox_2d is None:
                    continue
                nx, ny, nw, nh = expand_bbox(
                    hit.bbox_2d[0],
                    hit.bbox_2d[1],
                    hit.bbox_2d[2],
                    hit.bbox_2d[3],
                    expand_pct=expand_pct,
                )
                keyframes.append((int(hit.timestamp_ms), nx, ny, nw, nh))
            if not keyframes:
                continue
            first_ts = int(first.timestamp_ms)
            last_ts = int(last.timestamp_ms)
            prev_idx = bisect.bisect_left(samples, first_ts) - 1
            prev_sample = samples[prev_idx] if prev_idx >= 0 else None
            next_idx = bisect.bisect_right(samples, last_ts)
            next_sample = samples[next_idx] if next_idx < len(samples) else None
            if prev_sample is not None:
                prev_gap = max(0, first_ts - prev_sample)
                start_ms = first_ts - min(int(pad_ms), prev_gap // 2)
            else:
                start_ms = first_ts - int(pad_ms)
            if next_sample is not None:
                next_gap = max(0, next_sample - last_ts)
                end_ms = last_ts + max(int(pad_ms), min(next_gap // 2, 1000))
            else:
                end_ms = last_ts + int(pad_ms)
            start_ms = max(0, start_ms)
            if duration_ms and duration_ms > 0:
                end_ms = min(duration_ms, end_ms)
            if end_ms <= start_ms:
                end_ms = start_ms + 34
            first_kf = keyframes[0]
            region = MaskRegion(
                nx=first_kf[1],
                ny=first_kf[2],
                nw=first_kf[3],
                nh=first_kf[4],
                start_ms=start_ms,
                end_ms=end_ms,
                label=f"{first.category.label}" + (f"（{first.confidence:.0%}）" if first.confidence < 1 else ""),
                mask_type=mask_type,
                intensity=intensity,
                mode=MODE_TIME_RANGE,
                track_keyframes=tuple(keyframes),
            ).clamped()
            regions.append(region)
        regions.sort(key=lambda region: (region.start_ms, region.label))
        if regions:
            result[episode_path] = regions
    return result


def build_mask_plan(
    task: DramaAuditTask,
    config: AuditConfig,
    *,
    episode_durations_ms: dict[str, int] | None = None,
    enable_tracking: bool = False,
) -> dict[str, Any]:
    """按 audit_mask_mode 生成打码计划。

    - none：不生成预填区域，仅保留报告；
    - manual_review：把已确认违规项预填为每集 MaskRegion，供 MaskEditDialog 核对；
    - auto：生成同样的预填区域，由调用方自动交给 mask_export_service 渲染导出。
    """
    mode = (config.mask_mode or "manual_review").strip().lower()
    if mode not in ("none", "manual_review", "auto"):
        mode = "manual_review"
    # auto 模式自动打码所有 L3 确认命中（排除误报/低置信度）；manual_review/none 仅用人工确认项
    if mode == "auto":
        confirmed = [
            hit
            for hit in task.all_hits()
            if hit.review_status != ReviewStatus.IGNORED
            and not hit.is_low_confidence
            and hit.bbox_2d is not None
            and not (
                hit.category == ViolationCategory.CURRENCY_CLEAR
                and not hit.clear_face_visible
            )
        ]
    else:
        confirmed = [
            hit
            for hit in task.all_hits()
            if hit.review_status == ReviewStatus.CONFIRMED
        ]
    if mode == "none":
        return {"mode": "none", "action": "none", "regions": {}, "hits": confirmed}
    durations = episode_durations_ms or {}
    hits_by_episode: dict[str, list[ViolationHit]] = {}
    for hit in confirmed:
        hits_by_episode.setdefault(hit.episode_path, []).append(hit)
    regions: dict[str, list[MaskRegion]] = {}
    for path, episode_hits in hits_by_episode.items():
        state = task.episodes.get(path)
        duration = durations.get(path) or (state.duration_ms if state else None)
        sample_timestamps = list(state.l3_sample_timestamps_ms) if state else []
        if not sample_timestamps and state and duration:
            # 兼容旧缓存：按当前配置重建当时 L3 的采样时间表
            sample_timestamps = build_l3_timestamps(
                duration,
                list(state.l1_hit_timestamps_ms) + list(state.l2_hit_timestamps_ms),
                window_ms=int(config.l3_window_sec * 1000),
                window_interval_sec=config.l3_window_interval_sec,
                base_interval_sec=config.l3_base_interval_sec,
            )
        per_episode = aggregate_mask_regions(
            episode_hits,
            duration_ms=duration,
            expand_pct=config.mask_bbox_expand_pct,
            pad_ms=config.mask_time_pad_ms,
            mask_type=config.mask_type,
            intensity=config.mask_intensity,
            sample_timestamps_ms=sample_timestamps,
        )
        for region_path, items in per_episode.items():
            if enable_tracking and region_path == path and duration and items:
                items = _extend_regions_with_tracking(
                    region_path, int(duration), items
                )
            regions.setdefault(region_path, []).extend(items)
    return {
        "mode": mode,
        "action": "manual_review" if mode == "manual_review" else "auto",
        "regions": regions,
        "hits": confirmed,
    }


def _center_shift(a, b) -> float:
    if a is None or b is None:
        return 1.0
    ax, ay = a[0] + a[2] / 2.0, a[1] + a[3] / 2.0
    bx, by = b[0] + b[2] / 2.0, b[1] + b[3] / 2.0
    return math.hypot(ax - bx, ay - by)


def _local_sample_interval(
    samples: list[int], left_ms: int, right_ms: int, default_ms: int = 1000
) -> int:
    """估计两个命中帧附近的 L3 采样间隔（0.5s 窗口 / 1.0s 常规）。"""
    if not samples:
        return default_ms
    inner = [s for s in samples if left_ms <= s <= right_ms]
    diffs = [b - a for a, b in zip(inner, inner[1:]) if b > a]
    if not diffs:
        idx = bisect.bisect_left(samples, left_ms)
        if idx > 0:
            diffs.append(samples[idx] - samples[idx - 1])
        if idx < len(samples) - 1:
            diffs.append(samples[idx + 1] - samples[idx])
    diffs = [d for d in diffs if d > 0]
    if not diffs:
        return default_ms
    diffs.sort()
    return diffs[len(diffs) // 2]


def _bbox_iou(a, b) -> float:
    if a is None or b is None:
        return 0.0
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1 = max(ax, bx)
    iy1 = max(ay, by)
    ix2 = min(ax + aw, bx + bw)
    iy2 = min(ay + ah, by + bh)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0.0 else 0.0


def _boxes_continuous(a, b, max_center_shift: float) -> bool:
    if a is None or b is None:
        return False
    if _center_shift(a, b) < max_center_shift:
        return True
    return _bbox_iou(a, b) >= 0.15


def _merge_tracking_keyframes(
    base_keyframes: list[tuple[int, float, float, float, float]],
    tracked_keyframes: list[tuple[int, float, float, float, float]],
    *,
    step_ms: int = 200,
) -> list[tuple[int, float, float, float, float]]:
    """合并原始跟踪关键帧与 CV 追踪结果，按固定时间步抽稀追踪点。"""
    merged: dict[int, tuple[int, float, float, float, float]] = {
        int(item[0]): (int(item[0]), *item[1:5]) for item in base_keyframes
    }
    ordered_tracked = sorted(tracked_keyframes, key=lambda item: int(item[0]))
    last_added: int | None = None
    for index, item in enumerate(ordered_tracked):
        t_ms = int(item[0])
        if t_ms in merged:
            continue
        if (
            last_added is None
            or t_ms - last_added >= step_ms
            or index == len(ordered_tracked) - 1
        ):
            merged[t_ms] = (t_ms, *item[1:5])
            last_added = t_ms
    return [merged[t_ms] for t_ms in sorted(merged)]


def _extend_regions_with_tracking(
    episode_path: str,
    duration_ms: int,
    regions: list[MaskRegion],
    *,
    max_forward_ms: int = 6000,
    max_backward_ms: int = 6000,
    sample_interval_ms: int = 200,
) -> list[MaskRegion]:
    """用项目内现有 CV 追踪器在首/末命中帧外继续跟踪，补全漏检时段。

    只使用本机 OpenCV 追踪，不增加大模型调用；跟踪失败或丢失时
    静默退回原先聚合出的区域。
    """
    if duration_ms <= 0 or not Path(episode_path).is_file():
        return regions
    try:
        from app.data.services.object_tracker import track_object_in_video
    except Exception as exc:  # noqa: BLE001
        logger.debug("加载画面追踪器失败: {}", exc)
        return regions

    refined: list[MaskRegion] = []
    for region in regions:
        base_keyframes = [
            (int(item[0]), *item[1:5]) for item in region.track_keyframes
        ]
        if not base_keyframes:
            refined.append(region)
            continue
        ordered = sorted(base_keyframes, key=lambda item: item[0])
        first = ordered[0]
        last = ordered[-1]
        tracked: list[tuple[int, float, float, float, float]] = []
        if int(last[0]) < duration_ms:
            try:
                forward = track_object_in_video(
                    episode_path,
                    int(last[0]),
                    min(duration_ms, int(last[0]) + max_forward_ms),
                    *last[1:5],
                    sample_interval_ms=sample_interval_ms,
                    backward_buffer_seconds=0.0,
                )
                tracked.extend(
                    (int(item[0]), *item[1:5])
                    for item in forward
                    if int(item[0]) > int(last[0])
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "L3 前向追踪未扩展 {} @ {}: {}",
                    Path(episode_path).name,
                    last[0],
                    exc,
                )
        if int(first[0]) > 0:
            try:
                backward = track_object_in_video(
                    episode_path,
                    int(first[0]),
                    int(first[0]),
                    *first[1:5],
                    sample_interval_ms=sample_interval_ms,
                    backward_buffer_seconds=max_backward_ms / 1000.0,
                )
                tracked.extend(
                    (int(item[0]), *item[1:5])
                    for item in backward
                    if int(item[0]) < int(first[0])
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "L3 后向追踪未扩展 {} @ {}: {}",
                    Path(episode_path).name,
                    first[0],
                    exc,
                )
        if not tracked:
            refined.append(region)
            continue
        merged = _merge_tracking_keyframes(
            ordered, tracked, step_ms=sample_interval_ms
        )
        earliest = int(merged[0][0])
        latest = int(merged[-1][0])
        new_start = min(region.start_ms, max(0, earliest - 100))
        new_end = min(duration_ms, max(region.end_ms, latest + 100))
        if new_end <= new_start:
            new_end = min(duration_ms, new_start + 34)
        first_kf = merged[0]
        revised = MaskRegion(
            nx=first_kf[1],
            ny=first_kf[2],
            nw=first_kf[3],
            nh=first_kf[4],
            start_ms=new_start,
            end_ms=new_end,
            label=region.label,
            mask_type=region.mask_type,
            intensity=region.intensity,
            mode=MODE_TIME_RANGE,
            track_keyframes=tuple(merged),
        ).clamped()
        refined.append(revised)
    return refined
