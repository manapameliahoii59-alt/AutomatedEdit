# -*- coding: utf-8 -*-
"""命令行验收：对若干视频跑片尾分析，打印证据与剪点。

用法：python tools/check_tail.py <视频1> [视频2 ...]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.common.ffmpeg_paths import resolve_ffmpeg, resolve_ffprobe
from app.common.tail_anomaly import analyze_tail


def main(paths: list[str]) -> int:
    ffmpeg = resolve_ffmpeg()
    ffprobe = resolve_ffprobe()
    for path in paths:
        t0 = time.time()
        verdict = analyze_tail(ffmpeg=ffmpeg, ffprobe=ffprobe, video_path=path)
        name = f"{os.path.basename(os.path.dirname(path))}/{os.path.basename(path)}"
        print(f"\n=== {name}")
        print(f"  时长 {verdict.duration:.2f}s  用时 {time.time()-t0:.2f}s")
        print(
            "  证据: 定格={} 闪光={} 字样={} 黑屏={} 末人声={}".format(
                verdict.freeze_start,
                verdict.flash_start,
                verdict.text_start,
                verdict.black_start,
                verdict.last_voice_end,
            )
        )
        if verdict.last_sentence:
            print(f"  尾句: {verdict.last_sentence}")
        print(f"  结论: {verdict.decision}  {verdict.describe()}")
        print(f"  依据: {' / '.join(verdict.reasons) or '-'}")
        if verdict.degraded:
            print(f"  降级: {' / '.join(verdict.degraded)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
