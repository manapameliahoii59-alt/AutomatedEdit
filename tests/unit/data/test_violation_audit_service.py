"""三级自适应违规检测引擎单元测试（实施报告 7.2 第 2 组）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.data.models.content_audit import (
    AuditConfig,
    DramaAuditStatus,
    DramaAuditTask,
    EpisodeAuditState,
    ReviewStatus,
    StageStatus,
    ViolationCategory,
    ViolationHit,
)
from app.data.services.workbuddy_client import WorkBuddyUnavailableError
from app.data.services.violation_audit_service import (
    ViolationAuditEngine,
    aggregate_mask_regions,
    build_grid_prompt,
    build_l1_timestamps,
    build_l3_timestamps,
    build_mask_plan,
    compose_collage,
    expand_bbox,
    export_report_csv,
    export_report_html,
    extract_json_object,
    filter_invalid_frames,
    resolve_l1_grid,
    sample_video_frames,
    SampledFrame,
    probe_video,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_video(path: Path, *, width: int, height: int, seconds: float = 10.0, fps: int = 5) -> Path:
    """生成带轻微变化的测试视频（避免静态重复帧被全部过滤）。"""
    writer = cv2.VideoWriter(
        str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height)
    )
    total = int(seconds * fps)
    for index in range(total):
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        # 随时间变化的条纹/色块，保证帧间差异 > 2.5
        x = (index * 37) % max(1, width - 80)
        cv2.rectangle(frame, (x, 60), (x + 80, 200), (40 + (index * 11) % 180, 120, 220), -1)
        frame[:, :, 0] = (index * 7) % 255
        writer.write(frame)
    writer.release()
    assert path.is_file()
    return path


class FakeVisionClient:
    """根据 prompt 内容确定性返回检测 JSON，并记录调用。"""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[dict] = []

    def chat_vision(
        self,
        *,
        image_data_urls,
        prompt_text,
        system_prompt,
        model=None,
        should_cancel=None,
    ):
        self.calls.append(
            {
                "prompt": prompt_text,
                "system": system_prompt,
                "model": model,
                "images": len(image_data_urls),
            }
        )
        return self.responder(prompt_text)


def _parse_grid_timestamps(prompt: str) -> list[tuple[int, int]]:
    result = []
    for match in re.finditer(r"#(\d+) (\d+)s", prompt):
        result.append((int(match.group(1)), int(match.group(2)) * 1000))
    return result


def _parse_single_timestamp(prompt: str) -> int | None:
    match = re.search(r"在 ([\d.]+) 秒处的一帧高清画面", prompt)
    if not match:
        return None
    return int(round(float(match.group(1)) * 1000))


def _grid_response(prompt: str, hit_pairs: list[tuple[int, int]]) -> str:
    ts_by_seq = {seq: ts for seq, ts in _parse_grid_timestamps(prompt)}
    hits = []
    for seq, ts in ts_by_seq.items():
        if ts in hit_pairs:
            hits.append(
                {
                    "cell_index": seq,
                    "category": "insignia",
                    "confidence": 0.9,
                    "clear_face_visible": True,
                    "reason": "肩章清晰",
                }
            )
    return json.dumps({"has_violation": bool(hits), "hits": hits})


# ---------------------------------------------------------------------------
# 1. 拼图规格 & 时间戳映射
# ---------------------------------------------------------------------------


def test_l1_grid_resolution_portrait_and_landscape():
    from app.data.services.violation_audit_service import VideoMeta

    portrait = VideoMeta(fps=25, width=1080, height=1920, duration_ms=30000)
    assert resolve_l1_grid(portrait, "auto") == (2, 3, 360, 640)
    landscape = VideoMeta(fps=25, width=1920, height=1080, duration_ms=30000)
    assert resolve_l1_grid(landscape, "auto") == (2, 2, 640, 360)
    assert resolve_l1_grid(portrait, "2x2") == (2, 2, 640, 360)
    assert resolve_l1_grid(portrait, "1x3") == (1, 3, 360, 640)
    assert resolve_l1_grid(landscape, "1x1") == (1, 1, 640, 360)


def test_compose_collage_dimensions_labels_and_separators():
    cell_a = np.full((200, 100, 3), 200, dtype=np.uint8)
    cell_b = np.full((200, 100, 3), 50, dtype=np.uint8)
    collage = compose_collage(
        [cell_a, cell_b],
        rows=1,
        cols=2,
        cell_w=100,
        cell_h=200,
        labels=["#1 00:03", "#2 00:06"],
    )
    assert collage.shape[1] == 2 * 100 + 3 * 4
    assert collage.shape[0] == 200 + 2 * 4
    # 分隔线为灰色
    assert tuple(collage[0, 0]) == (128, 128, 128)
    assert tuple(collage[100, 104]) == (128, 128, 128)
    # 第一格左上角有黑底标签（含白色文字）
    label_region = collage[4:40, 4:120]
    assert (label_region == 0).all(axis=2).any()
    assert (label_region > 200).any()


def test_l1_timestamps_3s_interval():
    assert build_l1_timestamps(10000, 3.0) == [0, 3000, 6000, 9000]


def test_l3_timestamps_window_0_5s_and_base_1s():
    timestamps = build_l3_timestamps(
        60_000,
        [30_000],
        window_ms=6000,
        window_interval_sec=0.5,
        base_interval_sec=1.0,
    )
    assert 30_000 in timestamps
    assert 26_500 in timestamps  # 命中窗口内 0.5s
    assert 33_500 in timestamps
    assert 12_000 in timestamps  # 其余 1.0s
    assert 12_500 not in timestamps
    assert timestamps == sorted(set(timestamps))


def test_sample_video_frames_maps_timestamps(tmp_path):
    video = _make_video(tmp_path / "ep.mp4", width=320, height=240, seconds=8.0, fps=5)
    meta = probe_video(str(video))
    assert meta.width == 320 and meta.height == 240
    assert meta.duration_ms >= 7000
    sampled = sample_video_frames(str(video), [0, 2000, 4000])
    assert [item.timestamp_ms for item in sampled] == [0, 2000, 4000]


def test_filter_invalid_frames_drops_black_and_static(tmp_path):
    black = np.zeros((120, 160, 3), dtype=np.uint8)
    bright = np.full((120, 160, 3), 120, dtype=np.uint8)
    moving = bright.copy()
    moving[10:60, 10:80] = 255
    frames = [
        SampledFrame(0, black),
        SampledFrame(1000, bright),
        SampledFrame(2000, bright.copy()),  # 静态重复
        SampledFrame(8000, bright.copy()),  # 超过 6s 强制保留
        SampledFrame(9000, moving),
    ]
    kept = filter_invalid_frames(frames)
    times = [item.timestamp_ms for item in kept]
    assert 0 not in times  # 黑帧被过滤
    assert 1000 in times
    assert 2000 not in times
    assert 8000 in times
    assert 9000 in times


# ---------------------------------------------------------------------------
# 2. 三级流转
# ---------------------------------------------------------------------------


def _build_three_episode_drama(tmp_path):
    videos = []
    for index in range(3):
        path = _make_video(
            tmp_path / f"ep{index + 1}.mp4", width=360, height=640, seconds=10.0, fps=5
        )
        videos.append(str(path))
    task = DramaAuditTask(
        drama_id="drama-1", name="测试剧", folder_path=str(tmp_path), episode_paths=videos
    )
    return task, videos


def test_all_l1_pass_skips_l2_and_l3(tmp_path):
    task, _videos = _build_three_episode_drama(tmp_path)
    client = FakeVisionClient(lambda prompt: _grid_response(prompt, []))
    engine = ViolationAuditEngine(client=client, config=AuditConfig(), cache_root=str(tmp_path))
    engine.run_drama(task)

    assert task.status == DramaAuditStatus.PASSED
    assert all(state.stage == StageStatus.L1_DONE for state in task.episodes.values())
    assert all(not state.l1_hit for state in task.episodes.values())
    # 全部调用都是拼图 L1（未触发 L3 单帧 / L2 加强检）
    assert client.calls
    assert all("这是一张视频抽帧拼图" in call["prompt"] for call in client.calls)
    assert all("本剧其他集已发现" not in call["prompt"] for call in client.calls)
    # 缓存落盘
    assert (tmp_path / ".audit_cache" / "audit_state.json").is_file()


def test_grid_multi_collage_cell_index_maps_to_correct_timestamp(tmp_path):
    """超过一张拼图时，第二张拼图的 cell_index 仍从 1 开始并映射到正确时间点。"""
    video = _make_video(tmp_path / "ep.mp4", width=640, height=360, seconds=14.0, fps=5)
    task = DramaAuditTask(
        drama_id="multi-grid",
        name="多拼图映射",
        folder_path=str(tmp_path),
        episode_paths=[str(video)],
    )
    calls = []

    def responder(prompt: str) -> str:
        pairs = _parse_grid_timestamps(prompt)
        if not pairs:
            # L3 单帧复核：不确认违规，避免再次触发其它阶段
            return json.dumps({"has_violation": False, "items": []})
        calls.append(pairs)
        # 横屏 2x2：第 1 张为 0/3/6/9s，第二张仅含 12s；让第二张第 1 格命中
        if len(calls) == 2:
            assert pairs and pairs[0][1] == 12000, pairs
            return json.dumps(
                {
                    "has_violation": True,
                    "hits": [
                        {
                            "cell_index": 1,
                            "category": "cash_stack",
                            "confidence": 0.8,
                            "clear_face_visible": True,
                            "reason": "成沓现金",
                        }
                    ],
                }
            )
        return json.dumps({"has_violation": False, "hits": []})

    client = FakeVisionClient(responder)
    engine = ViolationAuditEngine(client=client, config=AuditConfig(), cache_root=str(tmp_path))
    engine.run_drama(task)
    state = task.episodes[str(video)]
    assert len(calls) == 2
    assert state.l1_hit
    assert state.l1_hit_timestamps_ms == [12000]


def test_progress_callback_reports_steps_and_hits(tmp_path):
    task, _videos = _build_three_episode_drama(tmp_path)
    messages: list[str] = []
    client = FakeVisionClient(lambda prompt: _grid_response(prompt, []))
    engine = ViolationAuditEngine(
        client=client,
        config=AuditConfig(),
        cache_root=str(tmp_path),
        progress_callback=messages.append,
    )
    engine.run_drama(task)
    assert any("开始检测" in m for m in messages)
    assert any("L1 粗检 第 1/3 集" in m for m in messages)
    assert any("L1 第 1/3 集完成" in m for m in messages)
    assert any("检测完成" in m for m in messages)
    # 页面进度提示不暴露内部“拼图 #”措辞
    assert all("拼图 #" not in m for m in messages)


def test_rerun_completed_audit_does_not_call_l3_again_or_duplicate_hits(tmp_path):
    """再次点击“开始检测”不应重跑已完成的 L3，也不应追加重复命中。"""
    video = _make_video(tmp_path / "ep.mp4", width=360, height=640, seconds=10.0, fps=5)
    task = DramaAuditTask(
        drama_id="rerun",
        name="重复检测",
        folder_path=str(tmp_path),
        episode_paths=[str(video)],
    )
    all_calls: list[str] = []
    state = {"run": 0}

    def responder(prompt: str) -> str:
        all_calls.append(prompt)
        single_ts = _parse_single_timestamp(prompt)
        if single_ts is not None:
            if single_ts == 3000:
                confidence = 0.9 if state["run"] == 0 else 0.8
                return json.dumps(
                    {
                        "has_violation": True,
                        "items": [
                            {
                                "category": "insignia",
                                "confidence": confidence,
                                "clear_face_visible": True,
                                "bbox_2d": [400, 180, 500, 250],
                                "reason": "帽徽清晰",
                            }
                        ],
                    }
                )
            return json.dumps({"has_violation": False, "items": []})
        pairs = _parse_grid_timestamps(prompt)
        seq_by_ts = {ts: seq for seq, ts in pairs}
        if state["run"] == 0 and 3000 in seq_by_ts:
            return json.dumps(
                {
                    "has_violation": True,
                    "hits": [
                        {
                            "cell_index": seq_by_ts[3000],
                            "category": "cash_stack",
                            "confidence": 0.8,
                            "clear_face_visible": True,
                            "reason": "成沓现金",
                        }
                    ],
                }
            )
        return json.dumps({"has_violation": False, "hits": []})

    engine = ViolationAuditEngine(
        client=FakeVisionClient(responder),
        config=AuditConfig(),
        cache_root=str(tmp_path),
    )
    engine.run_drama(task)
    assert task.status == DramaAuditStatus.HIT
    ep = task.episodes[str(video)]
    first_calls = len(all_calls)
    first_hits = len(ep.hits)
    assert first_hits == 1
    # L3 成功检测过的帧（含未命中帧）都写入缓存，供后续动态边界使用
    assert ep.l3_sample_timestamps_ms
    assert any(t != 3000 for t in ep.l3_sample_timestamps_ms)

    # 正常重复点击：不重复调用模型、不重复命中
    engine.run_drama(task)
    assert len(all_calls) == first_calls
    assert len(ep.hits) == first_hits

    # 即使强制重跑同一集 L3（模拟旧缓存/中途状态），同位置、同类别、不同置信度也只保留一条
    state["run"] = 1
    ep.stage = StageStatus.L1_DONE
    engine.run_drama(task)
    assert len(ep.hits) == 1


def test_l1_hit_episode_goes_l3_others_go_l2_and_l2_hit_upgrades(tmp_path):
    task, videos = _build_three_episode_drama(tmp_path)

    def deterministic(prompt: str) -> str:
        single_ts = _parse_single_timestamp(prompt)
        if single_ts is not None:
            # L3 单帧：命中帧 3000ms 返回 insignia 命中（带 bbox）
            if single_ts == 3000 and "第 2 集" in prompt:
                return json.dumps(
                    {
                        "has_violation": True,
                        "items": [
                            {
                                "category": "insignia",
                                "confidence": 0.93,
                                "clear_face_visible": True,
                                "bbox_2d": [400, 180, 500, 250],
                                "reason": "帽徽清晰",
                            }
                        ],
                    }
                )
            return json.dumps({"has_violation": False, "items": []})
        # 拼图
        pairs = _parse_grid_timestamps(prompt)
        if "本剧其他集已发现" in prompt:
            # L2 仅第 3 集在 3000ms 命中
            seq_by_ts = {ts: seq for seq, ts in pairs}
            if "第 3 集" not in prompt or 3000 not in seq_by_ts:
                return json.dumps({"has_violation": False, "hits": []})
            return json.dumps(
                {
                    "has_violation": True,
                    "hits": [
                        {
                            "cell_index": seq_by_ts[3000],
                            "category": "cash_stack",
                            "confidence": 0.8,
                            "clear_face_visible": True,
                            "reason": "成沓现金",
                        }
                    ],
                }
            )
        # L1 仅第 2 集在 3000ms 命中
        seq_by_ts = {ts: seq for seq, ts in pairs}
        hits = []
        if "第 2 集" in prompt and 3000 in seq_by_ts:
            hits.append(
                {
                    "cell_index": seq_by_ts[3000],
                    "category": "cash_stack",
                    "confidence": 0.8,
                    "clear_face_visible": True,
                    "reason": "成沓现金",
                }
            )
        return json.dumps({"has_violation": bool(hits), "hits": hits})

    client = FakeVisionClient(deterministic)
    engine = ViolationAuditEngine(client=client, config=AuditConfig(), cache_root=str(tmp_path))
    engine.run_drama(task)

    # 第 2 集 L1 命中 → 进 L3；第 1、3 集 L1 未命中 → 进 L2；第 3 集 L2 命中 → 升级 L3
    ep2 = task.episodes[videos[1]]
    ep3 = task.episodes[videos[2]]
    ep1 = task.episodes[videos[0]]
    assert ep2.l1_hit and ep2.stage == StageStatus.L3_DONE
    assert ep1.stage == StageStatus.L2_DONE and not ep1.l1_hit
    assert ep3.stage == StageStatus.L3_DONE
    assert ep3.l2_hit
    assert ep2.l3_hit
    assert task.status == DramaAuditStatus.HIT
    # 已确认类别只来自 L3 确认命中（insignia），L1/L2 的临时命中不进入类别集合
    assert "insignia" in task.drama_hit_categories
    assert "cash_stack" not in task.drama_hit_categories
    assert ep2.hits and ep2.hits[0].category == ViolationCategory.INSIGNIA
    assert ep2.hits[0].bbox_2d is not None
    assert ep2.hits[0].screenshot_path
    # L2 其余集 prompt 注入了本剧已命中类别提示
    l2_calls = [c for c in client.calls if "本剧其他集已发现" in c["prompt"]]
    assert l2_calls
    # 所有调用都使用固定模型
    assert all(call["model"] == "deepseek-v4.1-flash" for call in client.calls)


def test_currency_clear_unclear_face_filtered_in_l3(tmp_path):
    video = _make_video(tmp_path / "ep.mp4", width=320, height=240, seconds=4.0, fps=5)
    task = DramaAuditTask(
        drama_id="d2",
        name="过滤测试",
        folder_path=str(tmp_path),
        episode_paths=[str(video)],
    )
    state = task.ensure_episode(str(video), 0)
    state.stage = StageStatus.L1_DONE
    state.l1_hit = True
    state.l1_hit_timestamps_ms = [1000]
    task.status = DramaAuditStatus.RUNNING
    task.drama_hit_categories = {"currency_clear"}

    def responder(prompt: str) -> str:
        single_ts = _parse_single_timestamp(prompt)
        if single_ts is None:
            return json.dumps({"has_violation": True, "hits": []})
        if single_ts == 1000:
            return json.dumps(
                {
                    "has_violation": True,
                    "items": [
                        {
                            "category": "currency_clear",
                            "confidence": 0.95,
                            "clear_face_visible": False,
                            "bbox_2d": [100, 100, 300, 300],
                            "reason": "远景模糊，看不清票面",
                        }
                    ],
                }
            )
        return json.dumps({"has_violation": False, "items": []})

    client = FakeVisionClient(responder)
    engine = ViolationAuditEngine(client=client, config=AuditConfig(), cache_root=str(tmp_path))
    engine._run_l3(task, state)
    assert state.hits == []
    assert state.stage == StageStatus.L3_DONE
    # 不生成打码区域
    assert aggregate_mask_regions(state.hits) == {}

    # 同样的命中但清晰可见 → 保留
    def clear_responder(prompt: str) -> str:
        single_ts = _parse_single_timestamp(prompt)
        if single_ts == 1000:
            return json.dumps(
                {
                    "has_violation": True,
                    "items": [
                        {
                            "category": "currency_clear",
                            "confidence": 0.95,
                            "clear_face_visible": True,
                            "bbox_2d": [100, 100, 300, 300],
                            "reason": "票面清晰",
                        }
                    ],
                }
            )
        return json.dumps({"has_violation": False, "items": []})

    state2 = EpisodeAuditState(episode_path=str(video), episode_index=0, stage=StageStatus.L1_DONE, l1_hit=True, l1_hit_timestamps_ms=[1000])
    task2 = DramaAuditTask(drama_id="d3", name="清晰", folder_path=str(tmp_path), episode_paths=[str(video)])
    task2.episodes[str(video)] = state2
    engine2 = ViolationAuditEngine(
        client=FakeVisionClient(clear_responder), config=AuditConfig(), cache_root=str(tmp_path)
    )
    engine2._run_l3(task2, state2)
    assert len(state2.hits) == 1
    assert state2.hits[0].category == ViolationCategory.CURRENCY_CLEAR


def test_workbuddy_unavailable_propagates_and_marks_failed(tmp_path):
    video = _make_video(tmp_path / "ep.mp4", width=320, height=240, seconds=4.0, fps=5)
    task = DramaAuditTask(
        drama_id="d4", name="熔断", folder_path=str(tmp_path), episode_paths=[str(video)]
    )

    class DownClient:
        def chat_vision(self, **kwargs):
            raise WorkBuddyUnavailableError("WorkBuddy 检测服务当前不可用，请检查后台凭据或联系管理员")

    engine = ViolationAuditEngine(client=DownClient(), config=AuditConfig(), cache_root=str(tmp_path))
    with pytest.raises(WorkBuddyUnavailableError):
        engine.run_drama(task)
    assert task.status == DramaAuditStatus.FAILED
    assert "WorkBuddy 检测服务当前不可用" in task.error


def test_policy_reject_frame_marked_and_continues(tmp_path):
    # 14s → L1 每 3s 抽帧共 5 帧，横屏 2×2 拼图分两批：首批拦截后仍需继续下一批
    video = _make_video(tmp_path / "ep.mp4", width=320, height=240, seconds=14.0, fps=5)
    task = DramaAuditTask(
        drama_id="d5", name="策略拦截", folder_path=str(tmp_path), episode_paths=[str(video)]
    )

    from app.data.services.workbuddy_client import WorkBuddyRequestError

    class PolicyClient:
        def __init__(self):
            self.calls = 0

        def chat_vision(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise WorkBuddyRequestError("blocked by policy", category="policy_reject", upstream_code="11140")
            return json.dumps({"has_violation": False, "hits": []})

    client = PolicyClient()
    engine = ViolationAuditEngine(client=client, config=AuditConfig(), cache_root=str(tmp_path))
    engine.run_drama(task)
    state = task.episodes[str(video)]
    assert state.stage == StageStatus.L1_DONE
    assert state.l1_hit is False
    assert state.policy_reject_timestamps_ms
    assert task.status == DramaAuditStatus.PASSED
    assert client.calls > 1


# ---------------------------------------------------------------------------
# 3. 轨迹聚合 / 外扩
# ---------------------------------------------------------------------------


def test_expand_bbox_and_clamp():
    nx, ny, nw, nh = expand_bbox(0.45, 0.45, 0.1, 0.1, expand_pct=12.0)
    assert nx < 0.45 and ny < 0.45
    assert nw > 0.1 and nh > 0.1
    assert 0.0 <= nx and nx + nw <= 1.0
    assert 0.0 <= ny and ny + nh <= 1.0

    # 贴边外扩后 clamp
    nx2, ny2, nw2, nh2 = expand_bbox(0.0, 0.0, 0.05, 0.05, expand_pct=50.0)
    assert nx2 == 0.0 and ny2 == 0.0
    assert nw2 <= 1.0 and nh2 <= 1.0
    assert nw2 >= 0.03 and nh2 >= 0.03

    # 最小尺寸 3%
    nx3, ny3, nw3, nh3 = expand_bbox(0.5, 0.5, 0.005, 0.005, expand_pct=0.0)
    assert nw3 >= 0.03 and nh3 >= 0.03


def test_aggregate_merges_consecutive_hits_into_one_region():
    hits = [
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=1000,
            start_ms=1000,
            end_ms=1000,
            category=ViolationCategory.INSIGNIA,
            confidence=0.9,
            bbox_2d=(0.4, 0.4, 0.1, 0.1),
            review_status=ReviewStatus.CONFIRMED,
        ),
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=2000,
            start_ms=2000,
            end_ms=2000,
            category=ViolationCategory.INSIGNIA,
            confidence=0.9,
            bbox_2d=(0.42, 0.4, 0.1, 0.1),
            review_status=ReviewStatus.CONFIRMED,
        ),
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=5000,
            start_ms=5000,
            end_ms=5000,
            category=ViolationCategory.INSIGNIA,
            confidence=0.9,
            bbox_2d=(0.4, 0.4, 0.1, 0.1),
            review_status=ReviewStatus.CONFIRMED,
        ),
    ]
    regions = aggregate_mask_regions(
        hits, duration_ms=10_000, pad_ms=350, expand_pct=12.0, mask_type="mosaic", intensity=70
    )
    assert len(regions["ep.mp4"]) == 2
    first = regions["ep.mp4"][0]
    assert first.start_ms == 650
    assert first.end_ms == 2350
    assert len(first.track_keyframes) == 2
    assert first.mask_type == "mosaic"
    assert first.intensity == 70
    assert 0.0 <= first.nx and first.nx + first.nw <= 1.0
    assert 0.0 <= first.ny and first.ny + first.nh <= 1.0


def test_aggregate_uses_interpolation_gap_and_skips_ignored_or_low_confidence():
    hits = [
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=1000,
            start_ms=1000,
            end_ms=1000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
        # 中间漏检一帧（间隔 1000ms）仍合并
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=2000,
            start_ms=2000,
            end_ms=2000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.22, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
        # 误报项不生成打码
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=5000,
            start_ms=5000,
            end_ms=5000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.IGNORED,
        ),
        # 低置信度且未人工确认 → 不参与聚合
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=6000,
            start_ms=6000,
            end_ms=6000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.3,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.PENDING,
            is_low_confidence=True,
        ),
    ]
    regions = aggregate_mask_regions(hits, duration_ms=10_000)
    assert len(regions["ep.mp4"]) == 1
    region = regions["ep.mp4"][0]
    assert len(region.track_keyframes) == 2
    assert region.start_ms == 650
    assert region.end_ms == 2350
    # bbox_at 能在两关键帧之间做线性插值
    first_nx = region.track_keyframes[0][1]
    last_nx = region.track_keyframes[-1][1]
    mid = region.bbox_at(1500)
    assert mid is not None
    assert min(first_nx, last_nx) < mid[0] < max(first_nx, last_nx)


def test_aggregate_groups_per_category_without_interrupting():
    """同类命中不应被其他类别的命中打断分组。"""
    hits = [
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=1000,
            start_ms=1000,
            end_ms=1000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=1500,
            start_ms=1500,
            end_ms=1500,
            category=ViolationCategory.CURRENCY_CLEAR,
            confidence=0.9,
            bbox_2d=(0.6, 0.6, 0.1, 0.1),
            review_status=ReviewStatus.CONFIRMED,
        ),
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=2000,
            start_ms=2000,
            end_ms=2000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.21, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
    ]
    regions = aggregate_mask_regions(hits, duration_ms=4000)
    assert len(regions["ep.mp4"]) == 2
    cash = [r for r in regions["ep.mp4"] if r.label.startswith("成沓现金")]
    assert len(cash) == 1
    assert len(cash[0].track_keyframes) == 2
    assert cash[0].start_ms == 650
    assert cash[0].end_ms == 2350


def test_aggregate_uses_sampled_boundaries_to_extend_end():
    """最后命中后仍有命中间隔内的采样点时，终点向后取中点而不是只加 350ms。"""
    hits = [
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=1000,
            start_ms=1000,
            end_ms=1000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=2000,
            start_ms=2000,
            end_ms=2000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.21, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
    ]
    regions = aggregate_mask_regions(
        hits,
        duration_ms=5000,
        sample_timestamps_ms=[0, 1000, 2000, 3000, 4000],
    )
    region = regions["ep.mp4"][0]
    assert region.start_ms == 650
    # 下一个已检测帧在 3000ms：取 2000→3000 中点，而不是 2350
    assert region.end_ms == 2500


def test_aggregate_dense_sampling_reduces_early_start():
    """命中前相邻检测帧更近时，起点只往前取间隔一半，避免固定提前 350ms。"""
    hits = [
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=2000,
            start_ms=2000,
            end_ms=2000,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
        ViolationHit(
            episode_path="ep.mp4",
            timestamp_ms=2500,
            start_ms=2500,
            end_ms=2500,
            category=ViolationCategory.CASH_STACK,
            confidence=0.9,
            bbox_2d=(0.21, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        ),
    ]
    regions = aggregate_mask_regions(
        hits,
        duration_ms=5000,
        sample_timestamps_ms=[1000, 1500, 2000, 2500, 3000],
    )
    region = regions["ep.mp4"][0]
    assert region.start_ms == 1750
    assert region.end_ms == 2850


def test_build_mask_plan_aggregates_multiple_hits_per_episode():
    task = DramaAuditTask(
        drama_id="m3", name="聚合", folder_path=".", episode_paths=["ep.mp4"]
    )
    state = task.ensure_episode("ep.mp4", 0)
    state.l3_sample_timestamps_ms = [0, 500, 1000, 1500, 2000, 2500, 3000, 3500, 4000]
    state.hits = [
        _confirmed_hit(ts=1000),
        _confirmed_hit(ts=2000),
        _confirmed_hit(ts=3000),
    ]
    plan = build_mask_plan(
        task,
        AuditConfig(mask_mode="manual_review"),
        episode_durations_ms={"ep.mp4": 5000},
    )
    regions = plan["regions"]["ep.mp4"]
    assert len(regions) == 1
    assert len(regions[0].track_keyframes) == 3
    assert regions[0].start_ms == 750
    assert regions[0].end_ms == 3350


def test_episode_state_persists_l3_sample_timestamps():
    state = EpisodeAuditState(
        episode_path="ep.mp4", l3_sample_timestamps_ms=[3000, 1000, 2000, 1000]
    )
    data = state.to_dict()
    assert data["l3_sample_timestamps_ms"] == [1000, 2000, 3000]
    restored = EpisodeAuditState.from_dict(data)
    assert restored.l3_sample_timestamps_ms == [1000, 2000, 3000]


def test_build_mask_plan_tracking_extends_boundaries(monkeypatch, tmp_path):
    video = tmp_path / "ep.mp4"
    video.write_bytes(b"video-placeholder")
    task = DramaAuditTask(
        drama_id="track", name="追踪补全", folder_path=str(tmp_path), episode_paths=[str(video)]
    )
    state = task.ensure_episode(str(video), 0)
    state.duration_ms = 10_000
    state.hits = [_confirmed_hit(episode=str(video), ts=5000)]

    calls = []

    def fake_track(path, start_ms, end_ms, nx, ny, nw, nh, **kwargs):
        calls.append((start_ms, end_ms, kwargs.get("backward_buffer_seconds")))
        if end_ms > start_ms:
            return [
                (start_ms, nx, ny, nw, nh),
                (7000, nx, ny, nw, nh),
            ]
        return [
            (3000, nx, ny, nw, nh),
            (start_ms, nx, ny, nw, nh),
        ]

    monkeypatch.setattr(
        "app.data.services.object_tracker.track_object_in_video", fake_track
    )
    plan = build_mask_plan(
        task,
        AuditConfig(mask_mode="manual_review"),
        episode_durations_ms={str(video): 10_000},
        enable_tracking=True,
    )
    region = plan["regions"][str(video)][0]
    assert region.start_ms == 2900
    assert region.end_ms == 7100
    keyframe_times = [item[0] for item in region.track_keyframes]
    assert 3000 in keyframe_times
    assert 7000 in keyframe_times
    # 一次前向、一次后向
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 4. 三种打码模式
# ---------------------------------------------------------------------------


def _confirmed_hit(episode="ep.mp4", ts=1000):
    return ViolationHit(
        episode_path=episode,
        timestamp_ms=ts,
        start_ms=ts,
        end_ms=ts,
        category=ViolationCategory.INSIGNIA,
        confidence=0.9,
        bbox_2d=(0.4, 0.4, 0.1, 0.1),
        review_status=ReviewStatus.CONFIRMED,
    )


def test_build_mask_plan_modes():
    task = DramaAuditTask(
        drama_id="m1", name="模式", folder_path=".", episode_paths=["ep.mp4"]
    )
    state = task.ensure_episode("ep.mp4", 0)
    hit = _confirmed_hit()
    state.hits = [hit]

    none_plan = build_mask_plan(task, AuditConfig(mask_mode="none"))
    assert none_plan["mode"] == "none"
    assert none_plan["regions"] == {}

    manual_plan = build_mask_plan(
        task,
        AuditConfig(mask_mode="manual_review", mask_bbox_expand_pct=12, mask_time_pad_ms=350),
        episode_durations_ms={"ep.mp4": 5000},
    )
    assert manual_plan["mode"] == "manual_review"
    assert manual_plan["action"] == "manual_review"
    assert "ep.mp4" in manual_plan["regions"]
    assert len(manual_plan["regions"]["ep.mp4"]) == 1

    auto_plan = build_mask_plan(
        task,
        AuditConfig(mask_mode="auto"),
        episode_durations_ms={"ep.mp4": 5000},
    )
    assert auto_plan["mode"] == "auto"
    assert auto_plan["action"] == "auto"
    assert "ep.mp4" in auto_plan["regions"]


def test_build_mask_plan_only_confirmed_hits():
    task = DramaAuditTask(
        drama_id="m2", name="模式", folder_path=".", episode_paths=["ep.mp4"]
    )
    state = task.ensure_episode("ep.mp4", 0)
    pending = _confirmed_hit(ts=1000)
    pending.review_status = ReviewStatus.PENDING
    ignored = _confirmed_hit(ts=2000)
    ignored.review_status = ReviewStatus.IGNORED
    state.hits = [pending, ignored]
    plan = build_mask_plan(task, AuditConfig(mask_mode="manual_review"))
    assert plan["regions"] == {}
    assert plan["hits"] == []


# ---------------------------------------------------------------------------
# 5. JSON 提取 / 报告导出
# ---------------------------------------------------------------------------


def test_extract_json_object_variants():
    assert extract_json_object('```json\n{"has_violation": false}\n```') == {"has_violation": False}
    assert extract_json_object('说明 {"a": 1} 结束') == {"a": 1}
    assert extract_json_object("[{\"a\": 1}]") == {"a": 1}
    assert extract_json_object("not json") is None


def test_export_reports(tmp_path):
    task = DramaAuditTask(
        drama_id="r1", name="报告剧", folder_path=str(tmp_path), episode_paths=["ep.mp4"]
    )
    state = task.ensure_episode("ep.mp4", 0)
    hit = _confirmed_hit()
    hit.category = ViolationCategory.CASH_STACK
    hit.reason = "成沓现金"
    hit.is_low_confidence = False
    state.hits = [hit]
    html_path = export_report_html(task, str(tmp_path / "report.html"))
    csv_path = export_report_csv(task, str(tmp_path / "report.csv"))
    html_text = Path(html_path).read_text(encoding="utf-8")
    assert "报告剧" in html_text
    assert "成沓现金" in html_text
    csv_text = Path(csv_path).read_text(encoding="utf-8-sig")
    assert "cash_stack" in csv_text
    assert "ep.mp4" in csv_text


def test_grid_prompt_injects_drama_categories():
    prompt = build_grid_prompt(
        rows=2,
        cols=3,
        cell_timestamps=[(1, 0), (2, 3000)],
        drama_hit_categories={"cash_stack"},
    )
    assert "成沓现金" in prompt
    assert "本剧其他集已发现" in prompt
    assert '"cell_index"' in prompt
