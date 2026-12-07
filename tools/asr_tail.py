# -*- coding: utf-8 -*-
"""用项目自带 SenseVoice + FSMN VAD，对视频尾部音频做逐字识别，输出句界与关键词命中。

用途：验证 ASR 能否替代/补强 OCR 的结尾异常判定。
"""
import os, sys, json, subprocess, tempfile, time

MODEL_ID = "iic/SenseVoiceSmall"
VAD_MODEL = "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"

_model = None


def get_model():
    global _model
    if _model is not None:
        return _model
    from funasr import AutoModel
    # Nuitka 打包时才需要的显式注册；源码环境直接 AutoModel 即可
    _model = AutoModel(
        model=MODEL_ID,
        device="cpu",
        vad_model=VAD_MODEL,
        vad_kwargs={"max_single_segment_time": 30000},
        disable_update=True,
    )
    return _model


def dur_of(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", p], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def tail_wav(p, sec=10.0, tmpdir=None):
    d = dur_of(p)
    start = max(0.0, d - sec)
    out = os.path.join(tmpdir, "tail.wav")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", f"{start:.3f}", "-i", p, "-vn",
                    "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out],
                   capture_output=True)
    return out, d, start


def asr(p, sec=10.0):
    m = get_model()
    with tempfile.TemporaryDirectory(prefix="asr_") as td:
        wav, d, start = tail_wav(p, sec, td)
        t0 = time.time()
        res = m.generate(input=wav, cache={}, language="zh", use_itn=True,
                         batch_size_s=60, merge_vad=True, merge_length_s=15,
                         output_timestamp=True)
        cost = time.time() - t0
    if not res:
        return {"err": "empty", "dur": d, "start": start, "cost": cost}
    data = res[0]
    words = data.get("words", [])
    ts = data.get("timestamp", [])
    from funasr.utils.postprocess_utils import rich_transcription_postprocess
    items = []
    for w, t in zip(words, ts):
        txt = rich_transcription_postprocess(w).strip()
        if not txt:
            continue
        items.append({"t": txt, "s": round(start + t[0] / 1000, 2), "e": round(start + t[1] / 1000, 2)})
    return {"dur": d, "start": start, "cost": round(cost, 1),
            "text": rich_transcription_postprocess(str(data.get("text", ""))),
            "items": items}


def brief(p, sec=10.0, cut=None):
    r = asr(p, sec)
    items = r.get("items", [])
    last = items[-1]["e"] if items else None
    print(f"\n=== {os.path.basename(os.path.dirname(p))}/{os.path.basename(p)}")
    print(f"  时长 {r['dur']:.2f}  尾部起点 {r['start']:.2f}  ASR耗时 {r['cost']}s")
    print(f"  文本: {r.get('text','')}")
    if last:
        print(f"  最后一个人声结束 {last:.2f}s (距片尾 {r['dur']-last:.2f}s)")
    if cut:
        print(f"  现有剪点 {cut:.2f}s  尾部无人声长度 {r['dur']-last:.2f}s" if last else "")
        if last and cut < last:
            print(f"  ⚠️ 剪点在最后一句语音中（可能断句 {last-cut:.2f}s）")
    return r


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cuts = {}
    for a in sys.argv[1:]:
        if a.startswith("--cut="):
            pass
    for p in args:
        brief(p, sec=10.0)
