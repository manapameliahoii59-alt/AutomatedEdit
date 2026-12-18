"""打码导出服务单元测试（实施报告 7.2 第 3 组）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.common.ffmpeg_paths import resolve_ffmpeg, resolve_ffprobe
from app.data.models.mask_region import MaskRegion
from app.data.services.mask_export_service import (
    MaskExportError,
    export_episode,
    export_episodes,
)


def _make_video_with_audio(path: Path, *, seconds: float = 2.0) -> Path:
    """用内置 FFmpeg 生成带正弦音轨的测试视频。"""
    ffmpeg = resolve_ffmpeg()
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=320x240:rate=10:duration={seconds}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={seconds}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert path.is_file() and path.stat().st_size > 0
    return path


def _has_audio_stream(path: Path) -> bool:
    ffprobe = resolve_ffprobe()
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _region() -> MaskRegion:
    return MaskRegion(
        nx=0.2,
        ny=0.2,
        nw=0.3,
        nh=0.3,
        start_ms=0,
        end_ms=2000,
        label="test",
        mask_type="gaussian",
        intensity=50,
    ).clamped()


def test_export_episode_keeps_original_audio(tmp_path):
    source = _make_video_with_audio(tmp_path / "source.mp4")
    assert _has_audio_stream(source)

    out_dir = tmp_path / "out"
    out_path, method = export_episode(str(source), [_region()], str(out_dir))
    assert method == "masked"
    out_file = Path(out_path)
    assert out_file.is_file() and out_file.stat().st_size > 0
    assert out_file != source
    # 输出必须包含原片音轨（FFmpeg 合流）
    assert _has_audio_stream(out_file)
    # 绝不覆盖原视频
    assert source.is_file()


def test_export_episode_without_regions_skip_or_copy(tmp_path):
    source = _make_video_with_audio(tmp_path / "a.mp4")
    out_dir = tmp_path / "out"
    out_path, method = export_episode(str(source), [], str(out_dir))
    assert method == "skipped"
    assert out_path == ""
    assert list(out_dir.glob("*")) == []

    out_path2, method2 = export_episode(
        str(source), [], str(out_dir), copy_when_no_regions=True
    )
    assert method2 == "copied"
    copied = Path(out_path2)
    assert copied.is_file()
    assert copied.read_bytes() == source.read_bytes()

    # 显式指定同名输出覆盖原路径 → 拒绝
    with pytest.raises(MaskExportError):
        export_episode(
            str(source),
            [],
            str(tmp_path),
            copy_when_no_regions=True,
        )


def test_export_episodes_scope_hit_only_vs_all_episodes(tmp_path):
    source_a = _make_video_with_audio(tmp_path / "ep1.mp4")
    source_b = _make_video_with_audio(tmp_path / "ep2.mp4")

    out_hit = tmp_path / "out_hit"
    result_hit = export_episodes(
        [(str(source_a), [_region()]), (str(source_b), [])],
        str(out_hit),
        export_scope="hit_only",
    )
    assert len(result_hit.exported) == 1
    assert result_hit.exported[0].endswith("ep1.mp4")
    assert result_hit.skipped == [str(source_b)]
    assert result_hit.copied == []
    assert _has_audio_stream(Path(result_hit.exported[0]))

    out_all = tmp_path / "out_all"
    result_all = export_episodes(
        [(str(source_a), [_region()]), (str(source_b), [])],
        str(out_all),
        export_scope="all_episodes",
    )
    assert len(result_all.exported) == 1
    assert len(result_all.copied) == 1
    assert result_all.copied[0].endswith("ep2.mp4")
    assert _has_audio_stream(Path(result_all.exported[0]))
    assert Path(result_all.copied[0]).read_bytes() == source_b.read_bytes()


def test_export_progress_callback_called(tmp_path):
    source = _make_video_with_audio(tmp_path / "p.mp4")
    values: list[float] = []
    export_episode(
        str(source), [_region()], str(tmp_path / "out_p"), progress=values.append
    )
    assert values
    assert values[-1] == pytest.approx(1.0)
    assert all(0.0 <= v <= 1.0 for v in values)


def test_export_cancel_aborts(tmp_path):
    source = _make_video_with_audio(tmp_path / "c.mp4")
    from app.data.services.mask_export_service import MaskExportCancelled

    with pytest.raises(MaskExportCancelled):
        export_episode(
            str(source),
            [_region()],
            str(tmp_path / "out_c"),
            should_cancel=lambda: True,
        )
