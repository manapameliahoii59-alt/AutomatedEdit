"""片尾异常检测与剪点裁决。

把「画面」和「语音」两路证据合起来判断片尾是否有多余内容，并给出剪点：

- 画面侧：末帧相似度找定格起点、亮度跳变找闪光转场、OCR 找字幕首现、黑屏检测
- 语音侧：SenseVoice 逐字时间戳，取最后一个非标点字结束点，并识别「未完待续」念白
- 裁决：台词延续到异常段内时剪点后移，避免切断台词；台词说到片尾则判为定格对白，不剪

所有时间均为原片绝对秒。本模块只做判断，不写文件、不改片段。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from app.common.continued_card import matches_continued_text
from app.common.win_subprocess import run as win_run

# 尾部扫描窗口（秒）。卡片最长见过 14.3s，留余量。
WINDOW_SECONDS = 20.0
# 灰度帧采样率与尺寸：96x170 足够看出定格，单帧 16KB，20 秒约 1.3MB
FRAME_FPS = 4.0
FRAME_W = 96
FRAME_H = 170
# 与末帧的灰度均差超过该值视为「画面仍在变化」
STATIC_THRESHOLD = 2.0
# 判定静止所需的最少连续帧数，抑制单帧毛刺
MIN_STATIC_FRAMES = 2
# 相邻帧灰度均值跳变超过该值视为闪光/白场转场
FLASH_JUMP = 25.0
# 闪光后画面波动需低于该值（否则是正常镜头切换）
FLASH_STABLE_STD = 6.0
# 帧均值低于该值视为黑屏
BLACK_LEVEL = 12.0
# 字幕扫描：尾部 4 秒、8fps，共 32 帧；用二分定位首现，实际只识别 6~9 帧
TEXT_WINDOW = 4.0
TEXT_FPS = 8.0
# 剪点安全余量（秒）。定格/闪光/黑屏的起点已对齐到「最后一帧有变化」之后，只需极小余量
CUT_PAD = 0.02
VOICE_PAD = 0.12
# 字幕证据的剪点要落在字样之前：一个字幕采样间隔 + 一点余量
TEXT_LEAD = 0.14
# 剪完至少要剩这么长，否则不剪
MIN_REMAIN = 0.50
# 台词结束点距片尾小于该值时，视为「说到片尾」
VOICE_TO_END = 0.35

# 标点集合：用于过滤 ASR 输出里的纯标点项
_PUNCT = set("。！？，、；：,.?!;:…—-~～·\"'“”‘’()（）[]【】《》 \n\t\r")

_OCR = None
_OCR_LOCK = threading.Lock()
_OCR_FAILED = False


@dataclass(frozen=True)
class TailVerdict:
    """一次片尾分析的结论。"""

    duration: float
    decision: str  # none=正常；cut=按 cut_point 剪；review=疑似定格对白，交人工
    cut_point: float | None = None
    anomaly_start: float | None = None
    reasons: tuple[str, ...] = ()
    freeze_start: float | None = None
    flash_start: float | None = None
    text_start: float | None = None
    black_start: float | None = None
    last_voice_end: float | None = None
    last_sentence: str = ""
    # 各环节是否因环境缺失而降级（ASR/OCR 不可用）
    degraded: tuple[str, ...] = field(default_factory=tuple)

    @property
    def trim_seconds(self) -> float:
        if self.cut_point is None:
            return 0.0
        return max(0.0, self.duration - self.cut_point)

    def describe(self) -> str:
        if self.decision == "none":
            return "无异常"
        if self.decision == "review":
            return "疑似定格对白（台词说到片尾），交人工"
        return f"剪至 {self.cut_point:.2f}s（去掉 {self.trim_seconds:.2f}s）"


def _probe_duration(ffprobe: str, path: str) -> float:
    try:
        proc = win_run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return float((proc.stdout or "").strip())
    except Exception:
        return 0.0


def read_gray_frames(
    ffmpeg: str,
    video_path: str,
    start: float,
    window: float,
    fps: float = FRAME_FPS,
) -> "object | None":
    """抽尾部灰度帧，返回 (n, FRAME_H, FRAME_W) 的 uint8 数组；失败返回 None。"""
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, start):.3f}",
        "-t",
        f"{window:.3f}",
        "-i",
        video_path,
        "-an",
        "-vf",
        f"fps={fps},scale={FRAME_W}:{FRAME_H},gblur=sigma=0.8,format=gray",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-",
    ]
    try:
        proc = win_run(cmd, capture_output=True, timeout=120)
        raw = proc.stdout or b""
    except Exception:
        return None
    frame_size = FRAME_W * FRAME_H
    n = len(raw) // frame_size
    if n < 4:
        return None
    try:
        import numpy as np
    except Exception:
        return None
    arr = np.frombuffer(raw[: n * frame_size], dtype=np.uint8)
    return arr.reshape(n, FRAME_H, FRAME_W)


def freeze_start(frames, fps: float = FRAME_FPS) -> float | None:
    """画面定格的起点（相对帧序列的秒）。整段静止返回 0.0，尾部未静止返回 None。"""
    import numpy as np

    last = frames[-1].astype(np.int16)
    diff = np.abs(frames.astype(np.int16) - last).mean(axis=(1, 2))
    moving = diff > STATIC_THRESHOLD
    idx = -1
    for i in range(len(moving) - 1, -1, -1):
        if moving[i]:
            idx = i
            break
    if idx < 0:
        return 0.0
    tail_static = len(moving) - 1 - idx
    if tail_static < MIN_STATIC_FRAMES:
        return None
    return (idx + 1) / fps


def flash_start(frames, fps: float = FRAME_FPS) -> float | None:
    """闪光/白场转场起点：亮度骤变且之后画面趋于稳定。"""
    import numpy as np

    means = frames.mean(axis=(1, 2))
    if len(means) < 3:
        return None
    jumps = np.abs(np.diff(means))
    for j in range(len(jumps) - 1, -1, -1):
        if jumps[j] <= FLASH_JUMP:
            continue
        after = means[j + 1 :]
        if len(after) >= 2 and float(after.std()) <= FLASH_STABLE_STD:
            return (j + 1) / fps
        return None
    return None


def black_start(frames, fps: float = FRAME_FPS) -> float | None:
    """黑屏起点：末尾连续低于黑色阈值的第一帧。"""
    import numpy as np

    means = frames.mean(axis=(1, 2))
    dark = means < BLACK_LEVEL
    if not dark[-1]:
        return None
    i = len(dark) - 1
    while i > 0 and dark[i - 1]:
        i -= 1
    if len(dark) - i < MIN_STATIC_FRAMES:
        return None
    return i / fps


def _get_ocr():
    """低阈值 RapidOCR 单例；竖排、半透明、花字要靠低 text_score 才读得到。"""
    global _OCR, _OCR_FAILED
    if _OCR is not None or _OCR_FAILED:
        return _OCR
    with _OCR_LOCK:
        if _OCR is not None or _OCR_FAILED:
            return _OCR
        try:
            from rapidocr_onnxruntime import RapidOCR

            try:
                _OCR = RapidOCR(text_score=0.05)
            except TypeError:
                _OCR = RapidOCR()
        except Exception as exc:
            _OCR_FAILED = True
            print(f"⚠️ 片尾字样检测不可用（OCR 初始化失败）: {exc}", flush=True)
    return _OCR


def _ocr_texts(engine, image_path: str) -> str:
    try:
        result, _elapse = engine(image_path)
    except Exception:
        return ""
    parts: list[str] = []
    for item in result or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            parts.append(str(item[1]))
        else:
            parts.append(str(item))
    return "".join(parts)


def text_start(
    ffmpeg: str,
    video_path: str,
    start: float,
    window: float = TEXT_WINDOW,
    fps: float = TEXT_FPS,
) -> tuple[float | None, str]:
    """扫描尾部帧，返回首次出现「未完待续」类字样的绝对秒与命中文本。

    先验最后一帧，命中后二分逼近首现帧，正常只需识别 5~8 帧；
    末帧不命中时按 4 帧步长回退抽样，兼顾「卡片中途出现又消失」的情况。
    """
    engine = _get_ocr()
    if engine is None or window <= 0:
        return None, ""
    with tempfile.TemporaryDirectory(prefix="tail_ocr_") as tmp:
        pattern = str(Path(tmp) / "f_%03d.png")
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{max(0.0, start):.3f}",
            "-t",
            f"{window:.3f}",
            "-i",
            video_path,
            "-vf",
            f"fps={fps}",
            pattern,
        ]
        try:
            win_run(cmd, capture_output=True, timeout=120)
        except Exception:
            return None, ""
        images = sorted(Path(tmp).glob("*.png"))
        n = len(images)
        if n == 0:
            return None, ""

        cache: dict[int, tuple[bool, str]] = {}

        def hit(i: int) -> tuple[bool, str]:
            if i not in cache:
                text = _ocr_texts(engine, str(images[i]))
                cache[i] = (matches_continued_text(text), text)
            return cache[i]

        def first_from(lo: int, hi: int) -> int:
            while lo < hi:
                mid = (lo + hi) // 2
                if hit(mid)[0]:
                    hi = mid
                else:
                    lo = mid + 1
            return lo

        if hit(n - 1)[0]:
            idx = first_from(0, n - 1)
            return start + idx / fps, hit(idx)[1]

        for i in range(n - 1 - 4, -1, -4):
            if hit(i)[0]:
                idx = first_from(i, min(i + 4, n - 1))
                return start + idx / fps, hit(idx)[1]
    return None, ""


def _last_voice_from_result(result_items, offset: float) -> tuple[float | None, str]:
    last = None
    texts: list[str] = []
    for item in result_items:
        raw = str(item.get("text") or "")
        if not raw.strip():
            continue
        texts.append(raw)
        core = "".join(ch for ch in raw if ch not in _PUNCT)
        if core:
            last = offset + float(item.get("end") or 0.0)
    return last, "".join(texts)[-60:]


def last_voice_end(
    ffmpeg: str,
    video_path: str,
    start: float,
    window: float,
) -> tuple[float | None, str, bool]:
    """尾部音频识别，返回 (最后一个非标点字结束的绝对秒, 文本尾部, 是否可用)。

    ASR 不可用时返回 (None, "", False)，调用方退回纯视觉判定。
    """
    wav = ""
    try:
        from app.data.services.transcription_service import TranscriptionService
    except Exception as exc:
        print(f"⚠️ 片尾语音判定不可用（识别模块导入失败）: {exc}", flush=True)
        return None, "", False
    with tempfile.TemporaryDirectory(prefix="tail_asr_") as tmp:
        wav = os.path.join(tmp, "tail.wav")
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{max(0.0, start):.3f}",
            "-t",
            f"{window:.3f}",
            "-i",
            video_path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            wav,
        ]
        try:
            win_run(cmd, capture_output=True, timeout=120)
        except Exception as exc:
            print(f"⚠️ 片尾音频抽取失败: {exc}", flush=True)
            return None, "", False
        if not os.path.isfile(wav) or os.path.getsize(wav) < 2000:
            print("⚠️ 片尾无音轨或音频过短，跳过语音判定", flush=True)
            return None, "", False
        try:
            items = TranscriptionService.transcribe_audio(wav)
        except Exception as exc:
            print(f"⚠️ 片尾语音识别失败: {exc}", flush=True)
            return None, "", False
    last, text = _last_voice_from_result(items, start)
    return last, text, True


def decide(
    duration: float,
    *,
    freeze: float | None,
    flash: float | None,
    text: float | None,
    black: float | None,
    voice_end: float | None,
) -> tuple[str, float | None, float | None, tuple[str, ...]]:
    """纯函数：由各路证据给出 (decision, cut_point, anomaly_start, reasons)。

    不同证据的余量方向不同：定格/闪光/黑屏是「这类内容从此刻开始」，剪点略往后取，
    避免把前一帧的有效画面切掉；字幕是「多余内容的标志已经出现」，剪点必须落在它之前。
    """
    candidates: list[tuple[float, float, str]] = []
    if freeze is not None:
        candidates.append((freeze, CUT_PAD, "画面定格"))
    if flash is not None:
        candidates.append((flash, CUT_PAD, "闪光转场"))
    if text is not None:
        candidates.append((text, -TEXT_LEAD, "结尾字样"))
    if black is not None:
        candidates.append((black, CUT_PAD, "黑屏"))

    if not candidates:
        return "none", None, None, ()

    anomaly, pad, _ = min(candidates, key=lambda item: item[0])
    reasons = [why for t, _, why in candidates if abs(t - anomaly) < 0.35]

    if duration - anomaly < MIN_REMAIN:
        return "none", None, anomaly, tuple(reasons)

    if voice_end is not None:
        if voice_end >= duration - VOICE_TO_END:
            reasons.append("台词持续到片尾")
            return "review", None, anomaly, tuple(reasons)
        if voice_end > anomaly:
            reasons.append("台词延续过异常段，剪点后移")
            cut = voice_end + VOICE_PAD
        else:
            cut = anomaly + pad
    else:
        cut = anomaly + pad

    if duration - cut < MIN_REMAIN:
        return "none", None, anomaly, tuple(reasons)
    return "cut", round(cut, 3), anomaly, tuple(reasons)


def analyze_tail(
    *,
    ffmpeg: str,
    ffprobe: str,
    video_path: str,
    duration: float | None = None,
    window: float = WINDOW_SECONDS,
    use_asr: bool = True,
    use_text: bool = True,
) -> TailVerdict:
    """扫描片尾，返回结论。任一环节不可用时降级，不抛异常。"""
    dur = float(duration or 0.0) or _probe_duration(ffprobe, video_path)
    if dur <= 3.0 or not os.path.isfile(video_path):
        return TailVerdict(duration=dur, decision="none")

    win = min(window, dur)
    start = dur - win
    degraded: list[str] = []

    frames = read_gray_frames(ffmpeg, video_path, start, win)
    if frames is None:
        return TailVerdict(duration=dur, decision="none", degraded=("画面采样失败",))

    fz = freeze_start(frames)
    fl = flash_start(frames)
    bk = black_start(frames)
    fz_abs = None if fz is None else round(start + fz, 3)
    fl_abs = None if fl is None else round(start + fl, 3)
    bk_abs = None if bk is None else round(start + bk, 3)

    tx_abs = None
    tx_text = ""
    if use_text:
        text_win = min(TEXT_WINDOW, win)
        tx_rel, tx_text = text_start(ffmpeg, video_path, dur - text_win, text_win)
        if tx_rel is not None:
            tx_abs = round(tx_rel, 3)
        if _get_ocr() is None:
            degraded.append("OCR 不可用")

    voice_end = None
    sentence = ""
    if use_asr:
        voice_end, sentence, ok = last_voice_end(ffmpeg, video_path, start, win)
        if not ok:
            degraded.append("ASR 不可用")
        elif voice_end is not None:
            voice_end = round(voice_end, 3)

    decision, cut, anomaly, reasons = decide(
        dur, freeze=fz_abs, flash=fl_abs, text=tx_abs, black=bk_abs, voice_end=voice_end
    )
    if tx_text and "结尾字样" in reasons:
        reasons = tuple(r + f"「{tx_text}」" if r == "结尾字样" else r for r in reasons)

    # ASR 不可用时无法确认台词是否仍在继续。此时若只有「画面定格」这一条弱证据，
    # 按视觉直接剪就会把「定格+对白」的末句台词切掉（实测单条 2~8 秒）。
    # 有字样/黑屏这类强证据时可以照剪；否则转人工，宁可少剪也不断戏。
    if decision == "cut" and "ASR 不可用" in degraded:
        strong = any(r.startswith(("结尾字样", "黑屏")) for r in reasons)
        if not strong:
            decision = "review"
            cut = None
            reasons = reasons + ("ASR 不可用，仅凭画面定格，保守保留",)

    return TailVerdict(
        duration=dur,
        decision=decision,
        cut_point=cut,
        anomaly_start=anomaly,
        reasons=reasons,
        freeze_start=fz_abs,
        flash_start=fl_abs,
        text_start=tx_abs,
        black_start=bk_abs,
        last_voice_end=voice_end,
        last_sentence=sentence,
        degraded=tuple(degraded),
    )


__all__ = [
    "TailVerdict",
    "analyze_tail",
    "decide",
    "freeze_start",
    "flash_start",
    "black_start",
    "read_gray_frames",
    "text_start",
    "last_voice_end",
]
