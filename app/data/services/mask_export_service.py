"""带音轨保留的视频打码导出服务。

供「违规检测」自动/人工审核打码与「批量打码」共用：
- 无打码区域的集：按导出范围跳过或直接 shutil.copy2（零重编）；
- 有打码区域的集：逐帧应用高斯模糊/马赛克写入临时视频，再用项目内置 FFmpeg
  与原片合流（-map 0:v:0 -map 1:a? -c:v libx264 -pix_fmt yuv420p -c:a copy
  -movflags +faststart），无损保留原片音轨；
- 绝不覆盖原视频。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from app.common.my_logger import my_logger as logger
from app.data.models.mask_region import MaskRegion
from app.ui.components.masked_video_preview import _apply_masks_to_frame


class MaskExportError(RuntimeError):
    """打码导出失败。"""


class MaskExportCancelled(RuntimeError):
    """打码导出被取消。"""


@dataclass
class MaskExportResult:
    output_dir: str
    exported: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def _resolve_ffmpeg() -> str:
    from app.common.ffmpeg_paths import resolve_ffmpeg

    return resolve_ffmpeg()


def _apply_regions_with_cv(
    source: Path,
    regions: list[MaskRegion],
    output_video: Path,
    *,
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> None:
    import cv2

    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        raise MaskExportError(f"无法打开视频：{source}")
    writer = None
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        if fps <= 0:
            fps = 30.0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if width <= 0 or height <= 0:
            raise MaskExportError("无法读取视频分辨率")
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(output_video), fourcc, fps, (width, height))
        if not writer.isOpened():
            raise MaskExportError("无法创建临时打码视频")
        frame_index = 0
        while True:
            if should_cancel is not None and should_cancel():
                raise MaskExportCancelled("打码导出已取消")
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            position_ms = int(frame_index / fps * 1000)
            _apply_masks_to_frame(frame, regions, position_ms, width, height)
            writer.write(frame)
            frame_index += 1
            if progress is not None and total_frames > 0:
                try:
                    progress(min(1.0, frame_index / total_frames))
                except Exception:
                    pass
    finally:
        cap.release()
        if writer is not None:
            writer.release()


def _mux_with_audio(masked_video: Path, original: Path, output: Path) -> None:
    ffmpeg = _resolve_ffmpeg()
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(masked_video),
        "-i",
        str(original),
        "-map",
        "0:v:0",
        "-map",
        "1:a?",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(output),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        raise MaskExportError(f"调用 FFmpeg 失败：{exc}") from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")[-500:]
        raise MaskExportError(f"FFmpeg 合流失败（code={proc.returncode}）：{stderr}")


def export_episode(
    source_path: str,
    regions: list[MaskRegion],
    output_dir: str,
    *,
    copy_when_no_regions: bool = False,
    output_name: str | None = None,
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    """导出单集；返回 (输出路径, 方式) ，方式为 masked / copied / skipped。"""
    source = Path(source_path)
    if not source.is_file():
        raise MaskExportError(f"源视频不存在：{source}")
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / (output_name or source.name)
    if os.path.normcase(str(out_path.resolve())) == os.path.normcase(str(source.resolve())):
        raise MaskExportError("输出路径不能覆盖原视频")

    if not regions:
        if copy_when_no_regions:
            shutil.copy2(source, out_path)
            return str(out_path), "copied"
        return "", "skipped"

    with tempfile.TemporaryDirectory(prefix="ae_mask_") as tmp_dir:
        temp_video = Path(tmp_dir) / "masked.mp4"
        _apply_regions_with_cv(
            source,
            regions,
            temp_video,
            progress=progress,
            should_cancel=should_cancel,
        )
        _mux_with_audio(temp_video, source, out_path)
    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise MaskExportError("打码导出结果为空")
    return str(out_path), "masked"


def export_episodes(
    episode_regions: Iterable[tuple[str, list[MaskRegion]]],
    output_dir: str,
    *,
    export_scope: str = "hit_only",
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> MaskExportResult:
    """批量导出；export_scope: hit_only（仅导出有违规的集）| all_episodes。

    无打码区域的集在 all_episodes 模式直接复制原文件，不重编码。
    """
    items = list(episode_regions)
    copy_others = (export_scope or "hit_only").strip().lower() == "all_episodes"
    result = MaskExportResult(output_dir=str(output_dir))
    total = max(1, len(items))
    for index, (path, regions) in enumerate(items):
        if should_cancel is not None and should_cancel():
            raise MaskExportCancelled("打码导出已取消")

        def _sub_progress(fraction: float, _i=index):
            if progress is not None:
                try:
                    progress((_i + fraction) / total)
                except Exception:
                    pass

        try:
            out_path, method = export_episode(
                path,
                list(regions or []),
                str(output_dir),
                copy_when_no_regions=copy_others,
                progress=_sub_progress,
                should_cancel=should_cancel,
            )
        except MaskExportCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("打码导出失败 {}: {}", path, exc)
            result.failed.append((path, str(exc)))
            continue
        if method == "masked":
            result.exported.append(out_path)
        elif method == "copied":
            result.copied.append(out_path)
        else:
            result.skipped.append(path)
        if progress is not None:
            try:
                progress((index + 1) / total)
            except Exception:
                pass
    return result
