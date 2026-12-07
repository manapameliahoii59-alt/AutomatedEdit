import numpy as np
import pytest

from app.common.continued_card import matches_continued_text
from app.common.tail_anomaly import (
    FRAME_H,
    FRAME_W,
    TailVerdict,
    black_start,
    decide,
    flash_start,
    freeze_start,
)
from app.data.services.render_service import ClipSegment, RenderContext, RenderService


def make_frames(values) -> np.ndarray:
    arr = np.zeros((len(values), FRAME_H, FRAME_W), dtype=np.uint8)
    for i, v in enumerate(values):
        arr[i, :, :] = int(v)
    return arr


class TestFrameDetectors:
    def test_freeze_start_finds_last_change(self):
        frames = make_frames([0, 10, 20, 30, 40, 50, 100, 100, 100, 100])
        assert freeze_start(frames, fps=4.0) == pytest.approx(1.5)

    def test_freeze_start_all_static_returns_zero(self):
        assert freeze_start(make_frames([80] * 8), fps=4.0) == 0.0

    def test_freeze_start_moving_to_end_returns_none(self):
        assert freeze_start(make_frames([0, 10, 20, 30, 40, 50, 60, 70]), fps=4.0) is None

    def test_flash_start_detects_white_transition(self):
        frames = make_frames([30, 30, 30, 200, 200, 200])
        assert flash_start(frames, fps=4.0) == pytest.approx(0.75)

    def test_flash_start_ignores_normal_cut(self):
        frames = make_frames([30, 30, 90, 40, 100, 20])
        assert flash_start(frames, fps=4.0) is None

    def test_black_start(self):
        frames = make_frames([100, 100, 5, 5, 5])
        assert black_start(frames, fps=4.0) == pytest.approx(0.5)

    def test_black_start_when_bright(self):
        assert black_start(make_frames([100] * 6), fps=4.0) is None


class TestDecide:
    def test_no_evidence(self):
        assert decide(100.0, freeze=None, flash=None, text=None, black=None, voice_end=None)[0] == "none"

    def test_cuts_at_freeze_plus_pad(self):
        d, cut, anomaly, reasons = decide(
            100.0, freeze=90.0, flash=None, text=None, black=None, voice_end=85.0
        )
        assert d == "cut"
        assert cut == pytest.approx(90.02)
        assert anomaly == 90.0
        assert "画面定格" in reasons

    def test_defers_cut_when_voice_continues(self):
        d, cut, _, reasons = decide(
            100.0, freeze=90.0, flash=None, text=None, black=None, voice_end=93.0
        )
        assert d == "cut"
        assert cut == pytest.approx(93.12)
        assert "台词延续过异常段，剪点后移" in reasons

    def test_reviews_when_voice_runs_to_end(self):
        d, cut, _, reasons = decide(
            100.0, freeze=90.0, flash=None, text=None, black=None, voice_end=99.9
        )
        assert d == "review"
        assert cut is None
        assert "台词持续到片尾" in reasons

    def test_ignores_too_short_tail(self):
        d, cut, _, _ = decide(
            100.0, freeze=99.8, flash=None, text=None, black=None, voice_end=None
        )
        assert d == "none"
        assert cut is None

    def test_takes_earliest_evidence(self):
        d, cut, anomaly, reasons = decide(
            100.0, freeze=92.0, flash=None, text=89.0, black=None, voice_end=80.0
        )
        assert anomaly == 89.0
        assert cut == pytest.approx(88.86)
        assert "结尾字样" in reasons

    def test_text_cut_lands_before_caption(self):
        _, cut, _, _ = decide(
            100.0, freeze=None, flash=None, text=95.0, black=None, voice_end=70.0
        )
        assert cut < 95.0


class TestVariantMatching:
    @pytest.mark.parametrize(
        "text",
        [
            "未完待续",
            "未完得续",
            "未范待线",
            "未完特续",
            "敬请期待待续",
            "To be continued",
            "下集更精采",
            "关注后继续",
        ],
    )
    def test_hits(self, text):
        assert matches_continued_text(text)

    @pytest.mark.parametrize(
        "text",
        ["我还没完成任务", "待会儿再说", "你是谁为什么每天开我的车", ""],
    )
    def test_misses(self, text):
        assert not matches_continued_text(text)


class TestTrimEpisodeTailAnomaly:
    def _ctx(self, tmp_path) -> RenderContext:
        return RenderContext(
            project_path=str(tmp_path),
            target_w=720,
            target_h=1280,
            use_gpu=False,
            enc_v="libx264",
        )

    def _patch(self, monkeypatch, verdict: TailVerdict):
        import app.common.config as config_mod
        import app.common.tail_anomaly as ta

        class _Cfg:
            value = True

        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_anomaly", _Cfg())
        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_asr", _Cfg())
        monkeypatch.setattr(
            RenderService, "_probe_duration", staticmethod(lambda *a, **k: 100.0)
        )
        monkeypatch.setattr(ta, "analyze_tail", lambda **k: verdict)

    def test_cuts_any_episode_not_just_first(self, monkeypatch, tmp_path):
        (tmp_path / "7.mp4").write_bytes(b"x")
        self._patch(
            monkeypatch,
            TailVerdict(duration=100.0, decision="cut", cut_point=95.5, reasons=("画面定格",)),
        )
        out = RenderService._trim_episode_tail_anomaly(
            "ffmpeg", "ffprobe", self._ctx(tmp_path), [ClipSegment("7.mp4", 10.0, None)]
        )
        assert out == [ClipSegment("7.mp4", 10.0, 95.5)]

    def test_keeps_segment_on_review(self, monkeypatch, tmp_path):
        (tmp_path / "3.mp4").write_bytes(b"x")
        self._patch(
            monkeypatch,
            TailVerdict(
                duration=100.0,
                decision="review",
                last_voice_end=99.9,
                reasons=("画面定格", "台词持续到片尾"),
            ),
        )
        segments = [ClipSegment("3.mp4", 10.0, None)]
        out = RenderService._trim_episode_tail_anomaly(
            "ffmpeg", "ffprobe", self._ctx(tmp_path), segments
        )
        assert out == segments

    def test_skips_when_segment_does_not_reach_tail(self, monkeypatch, tmp_path):
        (tmp_path / "3.mp4").write_bytes(b"x")
        self._patch(
            monkeypatch,
            TailVerdict(duration=100.0, decision="cut", cut_point=95.5, reasons=("画面定格",)),
        )
        segments = [ClipSegment("3.mp4", 0.0, 40.0)]
        out = RenderService._trim_episode_tail_anomaly(
            "ffmpeg", "ffprobe", self._ctx(tmp_path), segments
        )
        assert out == segments

    def test_skips_when_cut_lands_on_start(self, monkeypatch, tmp_path):
        (tmp_path / "3.mp4").write_bytes(b"x")
        self._patch(
            monkeypatch,
            TailVerdict(duration=100.0, decision="cut", cut_point=95.5, reasons=("画面定格",)),
        )
        segments = [ClipSegment("3.mp4", 95.4, None)]
        out = RenderService._trim_episode_tail_anomaly(
            "ffmpeg", "ffprobe", self._ctx(tmp_path), segments
        )
        assert out == segments

    def test_caches_verdict_per_file(self, monkeypatch, tmp_path):
        (tmp_path / "3.mp4").write_bytes(b"x")
        import app.common.config as config_mod
        import app.common.tail_anomaly as ta

        class _Cfg:
            value = True

        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_anomaly", _Cfg())
        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_asr", _Cfg())
        monkeypatch.setattr(
            RenderService, "_probe_duration", staticmethod(lambda *a, **k: 100.0)
        )
        calls = {"n": 0}

        def fake(**kwargs):
            calls["n"] += 1
            return TailVerdict(duration=100.0, decision="none")

        monkeypatch.setattr(ta, "analyze_tail", fake)
        ctx = self._ctx(tmp_path)
        segs = [ClipSegment("3.mp4", 10.0, None)]
        RenderService._trim_episode_tail_anomaly("ffmpeg", "ffprobe", ctx, segs)
        RenderService._trim_episode_tail_anomaly("ffmpeg", "ffprobe", ctx, segs)
        assert calls["n"] == 1


class TestTrimTailForRender:
    def _ctx(self, tmp_path) -> RenderContext:
        return RenderContext(
            project_path=str(tmp_path),
            target_w=720,
            target_h=1280,
            use_gpu=False,
            enc_v="libx264",
        )

    def test_master_switch_off_keeps_segments(self, monkeypatch, tmp_path):
        import app.common.config as config_mod

        class _Off:
            value = False

        class _On:
            value = True

        monkeypatch.setattr(config_mod.cfg, "clip_trim_ep1_continued", _Off())
        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_anomaly", _On())
        segments = [ClipSegment("1.mp4", 0.0, None)]
        assert (
            RenderService._trim_tail_for_render(
                "ffmpeg", "ffprobe", self._ctx(tmp_path), segments
            )
            == segments
        )

    def test_uses_new_logic_for_non_first_episode(self, monkeypatch, tmp_path):
        import app.common.config as config_mod
        import app.common.tail_anomaly as ta

        class _On:
            value = True

        monkeypatch.setattr(config_mod.cfg, "clip_trim_ep1_continued", _On())
        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_anomaly", _On())
        monkeypatch.setattr(config_mod.cfg, "clip_trim_tail_asr", _On())
        monkeypatch.setattr(
            RenderService, "_probe_duration", staticmethod(lambda *a, **k: 100.0)
        )
        monkeypatch.setattr(
            ta,
            "analyze_tail",
            lambda **k: ta.TailVerdict(
                duration=100.0, decision="cut", cut_point=96.0, reasons=("画面定格",)
            ),
        )
        (tmp_path / "9.mp4").write_bytes(b"x")
        out = RenderService._trim_tail_for_render(
            "ffmpeg",
            "ffprobe",
            self._ctx(tmp_path),
            [ClipSegment("9.mp4", 0.0, None)],
        )
        assert out == [ClipSegment("9.mp4", 0.0, 96.0)]


class TestAnalyzeTailAsrDegrade:
    """ASR 不可用时的保守策略：仅凭画面定格不剪，有强证据才剪。

    实测「定格+对白」的片子一旦丢了 ASR，纯视觉会把末句台词切掉 2~8 秒，
    因此 ASR 缺失时必须退到人工复核，而不是照剪。
    """

    def _stub(self, monkeypatch, *, freeze_at, text_at, voice_ok, voice_end):
        from app.common import tail_anomaly as ta

        monkeypatch.setattr(ta, "_probe_duration", lambda ffprobe, path: 100.0)
        monkeypatch.setattr(ta, "read_gray_frames", lambda *a, **k: object())
        monkeypatch.setattr(
            ta, "freeze_start", lambda frames, fps=ta.FRAME_FPS: freeze_at
        )
        monkeypatch.setattr(ta, "flash_start", lambda frames, fps=ta.FRAME_FPS: None)
        monkeypatch.setattr(ta, "black_start", lambda frames, fps=ta.FRAME_FPS: None)
        monkeypatch.setattr(
            ta,
            "text_start",
            lambda *a, **k: (text_at, "未完待续" if text_at is not None else ""),
        )
        monkeypatch.setattr(ta, "_get_ocr", lambda: object())
        monkeypatch.setattr(
            ta, "last_voice_end", lambda *a, **k: (voice_end, "台词", voice_ok)
        )
        return ta

    def test_freeze_only_without_asr_is_held_for_review(self, monkeypatch, tmp_path):
        video = tmp_path / "1.mp4"
        video.write_bytes(b"x")
        ta = self._stub(
            monkeypatch, freeze_at=10.0, text_at=None, voice_ok=False, voice_end=None
        )
        verdict = ta.analyze_tail(
            ffmpeg="ffmpeg", ffprobe="ffprobe", video_path=str(video), duration=100.0
        )
        assert verdict.decision == "review"
        assert verdict.cut_point is None
        assert verdict.trim_seconds == 0.0
        assert any("保守保留" in r for r in verdict.reasons)
        assert "ASR 不可用" in verdict.degraded

    def test_text_evidence_still_cuts_without_asr(self, monkeypatch, tmp_path):
        video = tmp_path / "1.mp4"
        video.write_bytes(b"x")
        ta = self._stub(
            monkeypatch, freeze_at=10.0, text_at=5.0, voice_ok=False, voice_end=None
        )
        verdict = ta.analyze_tail(
            ffmpeg="ffmpeg", ffprobe="ffprobe", video_path=str(video), duration=100.0
        )
        assert verdict.decision == "cut"
        assert verdict.cut_point is not None

    def test_cuts_when_asr_confirms_voice_ended(self, monkeypatch, tmp_path):
        video = tmp_path / "1.mp4"
        video.write_bytes(b"x")
        ta = self._stub(
            monkeypatch, freeze_at=10.0, text_at=None, voice_ok=True, voice_end=89.0
        )
        verdict = ta.analyze_tail(
            ffmpeg="ffmpeg", ffprobe="ffprobe", video_path=str(video), duration=100.0
        )
        assert verdict.decision == "cut"
        assert verdict.cut_point == pytest.approx(90.02)


class TestAnalyzeTailAsrDegrade:
    """ASR 不可用时的保守策略：仅凭画面定格不剪，有强证据才剪。

    实测「定格+对白」的片子一旦丢了 ASR，纯视觉会把末句台词切掉 2~8 秒，
    因此 ASR 缺失时必须退到人工复核，而不是照剪。
    """

    def _stub(self, monkeypatch, *, freeze_at, text_at, voice_ok, voice_end):
        from app.common import tail_anomaly as ta

        monkeypatch.setattr(ta, "_probe_duration", lambda ffprobe, path: 100.0)
        monkeypatch.setattr(ta, "read_gray_frames", lambda *a, **k: object())
        monkeypatch.setattr(
            ta, "freeze_start", lambda frames, fps=ta.FRAME_FPS: freeze_at
        )
        monkeypatch.setattr(ta, "flash_start", lambda frames, fps=ta.FRAME_FPS: None)
        monkeypatch.setattr(ta, "black_start", lambda frames, fps=ta.FRAME_FPS: None)
        monkeypatch.setattr(
            ta,
            "text_start",
            lambda *a, **k: (text_at, "未完待续" if text_at is not None else ""),
        )
        monkeypatch.setattr(ta, "_get_ocr", lambda: object())
        monkeypatch.setattr(
            ta, "last_voice_end", lambda *a, **k: (voice_end, "台词", voice_ok)
        )
        return ta

    def test_freeze_only_without_asr_is_held_for_review(self, monkeypatch, tmp_path):
        video = tmp_path / "1.mp4"
        video.write_bytes(b"x")
        ta = self._stub(
            monkeypatch, freeze_at=10.0, text_at=None, voice_ok=False, voice_end=None
        )
        verdict = ta.analyze_tail(
            ffmpeg="ffmpeg", ffprobe="ffprobe", video_path=str(video), duration=100.0
        )
        assert verdict.decision == "review"
        assert verdict.cut_point is None
        assert verdict.trim_seconds == 0.0
        assert any("保守保留" in r for r in verdict.reasons)
        assert "ASR 不可用" in verdict.degraded

    def test_text_evidence_still_cuts_without_asr(self, monkeypatch, tmp_path):
        video = tmp_path / "1.mp4"
        video.write_bytes(b"x")
        ta = self._stub(
            monkeypatch, freeze_at=10.0, text_at=5.0, voice_ok=False, voice_end=None
        )
        verdict = ta.analyze_tail(
            ffmpeg="ffmpeg", ffprobe="ffprobe", video_path=str(video), duration=100.0
        )
        assert verdict.decision == "cut"
        assert verdict.cut_point is not None

    def test_cuts_when_asr_confirms_voice_ended(self, monkeypatch, tmp_path):
        video = tmp_path / "1.mp4"
        video.write_bytes(b"x")
        ta = self._stub(
            monkeypatch, freeze_at=10.0, text_at=None, voice_ok=True, voice_end=89.0
        )
        verdict = ta.analyze_tail(
            ffmpeg="ffmpeg", ffprobe="ffprobe", video_path=str(video), duration=100.0
        )
        assert verdict.decision == "cut"
        assert verdict.cut_point == pytest.approx(90.02)
