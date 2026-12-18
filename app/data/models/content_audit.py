"""违规检测数据模型（与 WorkBuddy 检测结果一一对应）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class ViolationCategory(str, Enum):
    CURRENCY_CLEAR = "currency_clear"
    CASH_STACK = "cash_stack"
    INSIGNIA = "insignia"
    NATIONAL_EMBLEM_FLAG = "national_emblem_flag"

    @property
    def label(self) -> str:
        return CATEGORY_LABELS.get(self.value, self.value)

    @classmethod
    def from_value(cls, value: Any) -> "ViolationCategory | None":
        text = str(value or "").strip().lower()
        for item in cls:
            if item.value == text:
                return item
        return None


CATEGORY_LABELS: dict[str, str] = {
    "currency_clear": "人民币/美元/硬币（票面清晰）",
    "cash_stack": "成沓现金",
    "insignia": "帽徽/肩章",
    "national_emblem_flag": "国旗/国徽",
}


class ReviewStatus(str, Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    IGNORED = "ignored"

    @property
    def label(self) -> str:
        return {
            "pending": "待审核",
            "confirmed": "已确认违规",
            "ignored": "误报（已忽略）",
        }.get(self.value, self.value)


class StageStatus(str, Enum):
    NONE = "none"
    L1_DONE = "l1_done"
    L2_DONE = "l2_done"
    L3_DONE = "l3_done"

    @property
    def label(self) -> str:
        return {
            "none": "未检测",
            "l1_done": "L1 完成",
            "l2_done": "L2 完成",
            "l3_done": "L3 完成",
        }.get(self.value, self.value)


class DramaAuditStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    HIT = "hit"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        return {
            "pending": "待检测",
            "running": "检测中",
            "passed": "通过",
            "hit": "发现违规",
            "failed": "检测失败",
            "cancelled": "已取消",
        }.get(self.value, self.value)


@dataclass
class ViolationHit:
    episode_path: str
    timestamp_ms: int
    start_ms: int
    end_ms: int
    category: ViolationCategory
    confidence: float
    clear_face_visible: bool = True
    bbox_2d: tuple[float, float, float, float] | None = None  # 0~1 归一化 (nx, ny, nw, nh)
    reason: str = ""
    screenshot_path: str = ""
    review_status: ReviewStatus = ReviewStatus.PENDING
    stage: str = ""
    episode_index: int = 0
    raw_bbox_1000: tuple[float, float, float, float] | None = None
    hit_id: str = ""
    is_low_confidence: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.category, ViolationCategory):
            pass
        elif isinstance(self.category, str):
            parsed = ViolationCategory.from_value(self.category)
            if parsed is None:
                raise ValueError(f"未知违规类别: {self.category}")
            self.category = parsed
        else:
            raise ValueError(f"未知违规类别: {self.category}")
        if isinstance(self.review_status, ReviewStatus):
            pass
        elif isinstance(self.review_status, str):
            self.review_status = ReviewStatus(self.review_status)
        if not self.hit_id:
            # 命中 ID 不包含置信度，重复检测时同一处违规结果保持稳定
            bbox_key = ""
            if self.bbox_2d:
                bbox_key = ",".join(f"{float(v):.2f}" for v in self.bbox_2d)
            self.hit_id = (
                f"{self.episode_path}|{self.timestamp_ms}|{self.category.value}|{bbox_key}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "hit_id": self.hit_id,
            "episode_path": self.episode_path,
            "episode_index": self.episode_index,
            "timestamp_ms": self.timestamp_ms,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "category": self.category.value,
            "confidence": self.confidence,
            "clear_face_visible": self.clear_face_visible,
            "bbox_2d": list(self.bbox_2d) if self.bbox_2d else None,
            "bbox_1000": list(self.raw_bbox_1000) if self.raw_bbox_1000 else None,
            "reason": self.reason,
            "screenshot_path": self.screenshot_path,
            "review_status": self.review_status.value,
            "stage": self.stage,
            "is_low_confidence": self.is_low_confidence,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ViolationHit":
        category = ViolationCategory.from_value(data.get("category"))
        if category is None:
            raise ValueError(f"未知违规类别: {data.get('category')}")
        bbox = data.get("bbox_2d")
        raw_bbox = data.get("bbox_1000")
        return cls(
            hit_id=str(data.get("hit_id") or ""),
            episode_path=str(data.get("episode_path") or ""),
            episode_index=int(data.get("episode_index") or 0),
            timestamp_ms=int(data.get("timestamp_ms") or 0),
            start_ms=int(data.get("start_ms") or data.get("timestamp_ms") or 0),
            end_ms=int(data.get("end_ms") or data.get("timestamp_ms") or 0),
            category=category,
            confidence=float(data.get("confidence") or 0.0),
            clear_face_visible=bool(data.get("clear_face_visible", True)),
            bbox_2d=tuple(float(v) for v in bbox) if bbox else None,
            raw_bbox_1000=tuple(float(v) for v in raw_bbox) if raw_bbox else None,
            reason=str(data.get("reason") or ""),
            screenshot_path=str(data.get("screenshot_path") or ""),
            review_status=ReviewStatus(str(data.get("review_status") or "pending")),
            stage=str(data.get("stage") or ""),
            is_low_confidence=bool(data.get("is_low_confidence", False)),
        )


def violation_hit_key(hit: ViolationHit) -> tuple:
    """用于去重的稳定键：同一集、同一时间、同一类别、同一 bbox 视为同一条命中。"""
    bbox = (
        tuple(round(float(v), 2) for v in hit.bbox_2d)
        if hit.bbox_2d
        else None
    )
    return (hit.episode_path, int(hit.timestamp_ms), hit.category.value, bbox)


def dedupe_hits(hits: list[ViolationHit]) -> list[ViolationHit]:
    unique: dict[tuple, ViolationHit] = {}
    for hit in hits:
        unique.setdefault(violation_hit_key(hit), hit)
    return sorted(
        unique.values(), key=lambda h: (h.timestamp_ms, h.category.value)
    )


@dataclass
class EpisodeAuditState:
    episode_path: str
    episode_index: int = 0
    stage: StageStatus = StageStatus.NONE
    duration_ms: int = 0
    l1_hit_timestamps_ms: list[int] = field(default_factory=list)
    l2_hit_timestamps_ms: list[int] = field(default_factory=list)
    l1_hit: bool = False
    l2_hit: bool = False
    l3_hit: bool = False
    hits: list[ViolationHit] = field(default_factory=list)
    # L3 成功检测过的所有帧时间戳（含未命中帧），用于动态计算打码起止边界
    l3_sample_timestamps_ms: list[int] = field(default_factory=list)
    policy_reject_timestamps_ms: list[int] = field(default_factory=list)
    error: str = ""
    checked_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_path": self.episode_path,
            "episode_index": self.episode_index,
            "stage": self.stage.value,
            "duration_ms": self.duration_ms,
            "l1_hit_timestamps_ms": list(self.l1_hit_timestamps_ms),
            "l2_hit_timestamps_ms": list(self.l2_hit_timestamps_ms),
            "l1_hit": self.l1_hit,
            "l2_hit": self.l2_hit,
            "l3_hit": self.l3_hit,
            "hits": [hit.to_dict() for hit in self.hits],
            "l3_sample_timestamps_ms": sorted(set(self.l3_sample_timestamps_ms)),
            "policy_reject_timestamps_ms": list(self.policy_reject_timestamps_ms),
            "error": self.error,
            "checked_at": self.checked_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EpisodeAuditState":
        return cls(
            episode_path=str(data.get("episode_path") or ""),
            episode_index=int(data.get("episode_index") or 0),
            stage=StageStatus(str(data.get("stage") or "none")),
            duration_ms=int(data.get("duration_ms") or 0),
            l1_hit_timestamps_ms=[
                int(v) for v in (data.get("l1_hit_timestamps_ms") or [])
            ],
            l2_hit_timestamps_ms=[
                int(v) for v in (data.get("l2_hit_timestamps_ms") or [])
            ],
            l1_hit=bool(data.get("l1_hit")),
            l2_hit=bool(data.get("l2_hit")),
            l3_hit=bool(data.get("l3_hit")),
            hits=[ViolationHit.from_dict(item) for item in (data.get("hits") or [])],
            l3_sample_timestamps_ms=[
                int(v) for v in (data.get("l3_sample_timestamps_ms") or [])
            ],
            policy_reject_timestamps_ms=[
                int(v) for v in (data.get("policy_reject_timestamps_ms") or [])
            ],
            error=str(data.get("error") or ""),
            checked_at=str(data.get("checked_at") or ""),
        )


@dataclass
class DramaAuditTask:
    drama_id: str
    name: str
    folder_path: str
    episode_paths: list[str] = field(default_factory=list)
    status: DramaAuditStatus = DramaAuditStatus.PENDING
    episodes: dict[str, EpisodeAuditState] = field(default_factory=dict)
    drama_hit_categories: set[str] = field(default_factory=set)
    error: str = ""

    def ensure_episode(self, path: str, index: int) -> EpisodeAuditState:
        state = self.episodes.get(path)
        if state is None:
            state = EpisodeAuditState(episode_path=path, episode_index=index)
            self.episodes[path] = state
        return state

    def all_hits(self) -> list[ViolationHit]:
        hits: list[ViolationHit] = []
        for path in self.episode_paths:
            state = self.episodes.get(path)
            if state is not None:
                hits.extend(state.hits)
        return hits

    def to_dict(self) -> dict[str, Any]:
        return {
            "drama_id": self.drama_id,
            "name": self.name,
            "folder_path": self.folder_path,
            "episode_paths": list(self.episode_paths),
            "status": self.status.value,
            "episodes": {path: state.to_dict() for path, state in self.episodes.items()},
            "drama_hit_categories": sorted(self.drama_hit_categories),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DramaAuditTask":
        return cls(
            drama_id=str(data.get("drama_id") or ""),
            name=str(data.get("name") or ""),
            folder_path=str(data.get("folder_path") or ""),
            episode_paths=[str(p) for p in (data.get("episode_paths") or [])],
            status=DramaAuditStatus(str(data.get("status") or "pending")),
            episodes={
                str(path): EpisodeAuditState.from_dict(state)
                for path, state in (data.get("episodes") or {}).items()
            },
            drama_hit_categories=set(data.get("drama_hit_categories") or []),
            error=str(data.get("error") or ""),
        )


@dataclass
class AuditConfig:
    """检测配置快照；默认值与实施报告第八章一致。"""

    l1_interval_sec: float = 3.0
    l1_grid_mode: str = "auto"
    l2_interval_sec: float = 1.5
    l3_window_interval_sec: float = 0.5
    l3_base_interval_sec: float = 1.0
    l3_window_sec: float = 6.0
    confidence_threshold: float = 0.65
    max_concurrency: int = 2
    mask_mode: str = "manual_review"
    mask_type: str = "gaussian"
    mask_intensity: int = 50
    mask_bbox_expand_pct: float = 12.0
    mask_time_pad_ms: int = 350
    mask_export_dir: str = ""
    mask_export_scope: str = "hit_only"
    # 是否在 L1 命中即触发同剧其余集 L2 加强检（报告 4.3 阶段 3）
    l2_on_l1_hit: bool = True

    @classmethod
    def from_cfg(cls, cfg_obj: Any | None = None) -> "AuditConfig":
        try:
            if cfg_obj is None:
                from app.common.config import cfg as cfg_obj
            return cls(
                l1_interval_sec=max(0.5, float(cfg_obj.audit_l1_interval_sec.value)),
                l1_grid_mode=str(cfg_obj.audit_l1_grid_mode.value or "auto"),
                l2_interval_sec=max(0.5, float(cfg_obj.audit_l2_interval_sec.value)),
                l3_window_interval_sec=max(
                    0.1, float(cfg_obj.audit_l3_window_interval_sec.value)
                ),
                l3_base_interval_sec=max(
                    0.2, float(cfg_obj.audit_l3_base_interval_sec.value)
                ),
                l3_window_sec=max(0.0, float(cfg_obj.audit_l3_window_sec.value)),
                confidence_threshold=max(
                    0.0, min(1.0, float(cfg_obj.audit_confidence_threshold.value))
                ),
                max_concurrency=max(1, int(cfg_obj.audit_max_concurrency.value)),
                mask_mode=str(cfg_obj.audit_mask_mode.value or "manual_review"),
                mask_type=str(cfg_obj.audit_mask_type.value or "gaussian"),
                mask_intensity=max(1, min(100, int(cfg_obj.audit_mask_intensity.value))),
                mask_bbox_expand_pct=max(
                    0.0, float(cfg_obj.audit_mask_bbox_expand_pct.value)
                ),
                mask_time_pad_ms=max(0, int(cfg_obj.audit_mask_time_pad_ms.value)),
                mask_export_dir=str(cfg_obj.audit_mask_export_dir.value or ""),
                mask_export_scope=str(
                    cfg_obj.audit_mask_export_scope.value or "hit_only"
                ),
            )
        except Exception:
            return cls()

    def is_low_confidence(self, confidence: float) -> bool:
        return float(confidence) < float(self.confidence_threshold)
