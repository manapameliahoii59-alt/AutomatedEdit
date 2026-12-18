"""违规检测 Tab 的 MVVM ViewModel：导入、队列调度、断点续检、审核、打码联动。"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import Signal, QObject

from app.common.my_logger import my_logger as logger
from app.core.task_manager import task_manager
from app.core.view_model import ViewModel
from app.data.models.content_audit import (
    AuditConfig,
    DramaAuditStatus,
    DramaAuditTask,
    EpisodeAuditState,
    ReviewStatus,
    StageStatus,
    ViolationHit,
    dedupe_hits,
)
from app.data.services.drama_folder_service import DramaFolderError, scan_drama_folder
from app.data.services.workbuddy_client import (
    WorkBuddyClient,
    WorkBuddyUnavailableError,
)
from app.data.services.violation_audit_service import (
    ViolationAuditEngine,
    build_mask_plan,
    export_report_csv,
    export_report_html,
    persist_drama_state,
)


class ContentAuditViewModel(ViewModel):
    """违规检测页 ViewModel。"""

    tasksChanged = Signal(list)
    progressChanged = Signal(str)
    auditFinished = Signal(object)  # DramaAuditTask
    unavailableError = Signal(str)
    messageReceived = Signal(str)
    errorOccurred = Signal(str)
    runningChanged = Signal(bool)
    maskExportStarted = Signal()
    maskExportFinished = Signal(bool, str)

    def __init__(self, parent=None, *, client: WorkBuddyClient | None = None):
        super().__init__(parent)
        self._tasks: list[DramaAuditTask] = []
        self._running = False
        self._cancelled = False
        self._paused = False
        self._mask_exporting = False
        self._client = client or WorkBuddyClient()
        self._config = AuditConfig.from_cfg()
        self._last_export_paths: list[str] = []

    # -- 配置 / 状态 ---------------------------------------------------------

    def config(self) -> AuditConfig:
        return self._config

    def reload_config(self) -> AuditConfig:
        self._config = AuditConfig.from_cfg()
        return self._config

    def get_tasks(self) -> list[DramaAuditTask]:
        return list(self._tasks)

    def is_running(self) -> bool:
        return self._running

    def find_task(self, drama_id: str) -> DramaAuditTask | None:
        return next((t for t in self._tasks if t.drama_id == drama_id), None)

    # -- 导入 ---------------------------------------------------------------

    def import_drama_folder(self, folder_path: str) -> DramaAuditTask | None:
        """导入剧目目录并尝试恢复 .audit_cache 断点续检状态。"""
        try:
            scan = scan_drama_folder(folder_path)
        except DramaFolderError as exc:
            self.errorOccurred.emit(str(exc))
            return None
        normalized = self._normalize_folder_path(scan.folder_path)
        existing = next(
            (
                t
                for t in self._tasks
                if self._normalize_folder_path(t.folder_path) == normalized
            ),
            None,
        )
        # 清理历史遗留的重复剧目（同一目录仅保留第一个）
        if existing is not None:
            self._tasks = [
                t
                for t in self._tasks
                if t is existing
                or self._normalize_folder_path(t.folder_path) != normalized
            ]
        if existing:
            existing.name = scan.name
            existing.episode_paths = list(scan.video_files)
            self._reindex_episodes(existing)
            self.tasksChanged.emit(self._tasks)
            self.messageReceived.emit(f"已更新《{scan.name}》，共 {scan.episode_count} 集。")
            return existing
        task = DramaAuditTask(
            drama_id=scan.folder_path,
            name=scan.name,
            folder_path=scan.folder_path,
            episode_paths=list(scan.video_files),
        )
        self._reindex_episodes(task)
        self._restore_cache(task)
        self._tasks.append(task)
        self.tasksChanged.emit(self._tasks)
        self.messageReceived.emit(f"已导入《{scan.name}》，共 {scan.episode_count} 集。")
        return task

    @staticmethod
    def _normalize_folder_path(path: str) -> str:
        try:
            resolved = str(Path(path).expanduser().resolve())
        except Exception:
            resolved = str(path)
        return os.path.normcase(os.path.normpath(resolved))

    def _reindex_episodes(self, task: DramaAuditTask) -> None:
        """按当前剧集文件顺序重排集号，清理已不存在文件的缓存状态。"""
        valid_paths = set(task.episode_paths)
        task.episodes = {
            path: state
            for path, state in task.episodes.items()
            if path in valid_paths
        }
        for index, path in enumerate(task.episode_paths):
            state = task.episodes.get(path)
            if state is None:
                state = EpisodeAuditState(episode_path=path, episode_index=index)
                task.episodes[path] = state
            else:
                state.episode_index = index
            for hit in state.hits:
                hit.episode_index = index
                # 兼容旧缓存：检测到的命中默认全部参与打码（人工可标误报）
                if hit.review_status == ReviewStatus.PENDING:
                    hit.review_status = ReviewStatus.CONFIRMED
            state.hits = dedupe_hits(state.hits)

    def remove_task(self, drama_id: str) -> None:
        self._tasks = [t for t in self._tasks if t.drama_id != drama_id]
        self.tasksChanged.emit(self._tasks)

    def restore_drama_from_cache(self, folder_path: str) -> DramaAuditTask | None:
        return self.import_drama_folder(folder_path)

    def _restore_cache(self, task: DramaAuditTask) -> None:
        state_path = Path(task.folder_path) / ".audit_cache" / "audit_state.json"
        if not state_path.is_file():
            return
        try:
            import json

            data = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        dramas = data.get("dramas") if isinstance(data, dict) else None
        restored = None
        if isinstance(dramas, dict):
            restored_map = {
                str(k): v for k, v in dramas.items()
            }
            # cache 以 drama_id（folder_path）为键；兼容直接存 task dict 的情况
            candidate = restored_map.get(task.drama_id)
            if candidate is None:
                for value in dramas.values():
                    if isinstance(value, dict) and value.get("folder_path") == task.folder_path:
                        candidate = value
                        break
            restored = candidate
        elif isinstance(data, dict):
            restored = data
        if not isinstance(restored, dict):
            return
        try:
            cached = DramaAuditTask.from_dict(restored)
        except Exception:
            return
        task.episodes = cached.episodes
        task.drama_hit_categories = cached.drama_hit_categories
        self._reindex_episodes(task)
        task.status = (
            DramaAuditStatus.PENDING
            if cached.status == DramaAuditStatus.RUNNING
            else cached.status
        )

    def reset_task(self, drama_id: str) -> None:
        task = self.find_task(drama_id)
        if not task:
            return
        task.episodes = {}
        task.drama_hit_categories = set()
        task.status = DramaAuditStatus.PENDING
        task.error = ""
        for index, path in enumerate(task.episode_paths):
            task.ensure_episode(path, index)
        self._reindex_episodes(task)
        self.tasksChanged.emit(self._tasks)

    # -- 检测 ---------------------------------------------------------------

    def start_audit(self, drama_ids: list[str] | None = None) -> None:
        if self._running:
            self.messageReceived.emit("违规检测正在运行中。")
            return
        targets = [
            task
            for task in self._tasks
            if drama_ids is None or task.drama_id in drama_ids
        ]
        if not targets:
            self.errorOccurred.emit("请先导入要检测的剧目。")
            return
        self._running = True
        self._cancelled = False
        self._paused = False
        self.runningChanged.emit(True)
        config = self.reload_config()

        def _do_audit():
            finished = []
            for task in targets:
                if self._cancelled:
                    break
                engine = ViolationAuditEngine(
                    client=self._client,
                    config=config,
                    progress_callback=self.progressChanged.emit,
                    should_cancel=lambda: self._cancelled,
                )
                engine.run_drama(task)
                finished.append(task)
            return finished

        def _on_success(finished):
            self._running = False
            self.runningChanged.emit(False)
            self.tasksChanged.emit(self._tasks)
            paused = self._paused
            self._paused = False
            for task in finished or []:
                self.auditFinished.emit(task)
            if paused:
                self.messageReceived.emit(
                    "已暂停检测，可稍后点击「开始检测」从断点继续。"
                )
                return
            self.messageReceived.emit("违规检测已完成。")

        def _on_error(message):
            self._running = False
            self.runningChanged.emit(False)
            text = str(message)
            self.tasksChanged.emit(self._tasks)
            if text == "检测已取消" or "检测已取消" in text:
                if self._paused:
                    self.messageReceived.emit(
                        "已暂停检测，可稍后点击「开始检测」从断点继续。"
                    )
                else:
                    self.messageReceived.emit("已取消检测。")
                self._paused = False
                return
            if "WorkBuddy 检测服务当前不可用" in text or "WorkBuddy" in text:
                self.unavailableError.emit(text)
            else:
                self.errorOccurred.emit(f"违规检测失败：{text}")

        task_manager.submit_task(_do_audit, on_success=_on_success, on_error=_on_error)

    def pause_audit(self) -> None:
        """暂停：停止继续抽帧/请求，保留已完成检查点。"""
        self._paused = True
        self._cancelled = True
        self.messageReceived.emit("已暂停检测，可稍后点击「开始检测」从断点继续。")

    def cancel_audit(self) -> None:
        self._paused = False
        self._cancelled = True
        self._running = False
        self.runningChanged.emit(False)
        self.messageReceived.emit("已取消检测。")

    # -- 人工审核 -----------------------------------------------------------

    def set_review_status(
        self, drama_id: str, hit_id: str, status: ReviewStatus
    ) -> bool:
        task = self.find_task(drama_id)
        if not task:
            return False
        for state in task.episodes.values():
            for hit in state.hits:
                if hit.hit_id == hit_id:
                    hit.review_status = ReviewStatus(status)
                    persist_drama_state(task)
                    self.tasksChanged.emit(self._tasks)
                    return True
        return False

    def confirm_all(self, drama_id: str) -> int:
        task = self.find_task(drama_id)
        if not task:
            return 0
        count = 0
        for hit in task.all_hits():
            if hit.review_status == ReviewStatus.PENDING:
                hit.review_status = ReviewStatus.CONFIRMED
                count += 1
        persist_drama_state(task)
        self.tasksChanged.emit(self._tasks)
        return count

    def is_mask_exporting(self) -> bool:
        return self._mask_exporting

    # -- 打码联动 -----------------------------------------------------------

    def _episode_durations(self, task: DramaAuditTask) -> dict[str, int]:
        return {
            path: state.duration_ms
            for path, state in task.episodes.items()
            if state.duration_ms > 0
        }

    def auto_mask(self, drama_id: str) -> None:
        """对人工审核确认后的违规项自动聚合轨迹并后台打码导出。"""
        task = self.find_task(drama_id)
        if not task:
            return
        if self._mask_exporting:
            self.messageReceived.emit("自动打码正在导出中，请稍候…")
            return
        config = self.config()
        # 打码只使用人工在明细中确认（CONFIRMED）的违规项；忽略误报与未确认项。
        # 显式点击“自动打码”按钮时不再受旧 mask_mode 配置限制。
        plan_config = replace(config, mask_mode="manual_review")
        durations = self._episode_durations(task)
        # 主线程先做一次轻量聚合校验，真正的追踪/导出放到后台线程
        base_plan = build_mask_plan(
            task,
            plan_config,
            episode_durations_ms=durations,
            enable_tracking=False,
        )
        epochs = task.episode_paths
        if not base_plan["regions"]:
            message = "没有已确认且带有效框选区域的违规项，请先在明细中点击「确认」。"
            self.messageReceived.emit(message)
            self.maskExportFinished.emit(False, message)
            return
        export_root = self._resolve_export_dir(task, config)
        self._mask_exporting = True
        self.maskExportStarted.emit()
        logger.info(
            "开始自动打码导出：{}（确认命中 {} 条，输出目录 {}）",
            task.name,
            len(base_plan.get("hits") or []),
            export_root,
        )
        last_percent = {"value": -1}

        def _on_progress(fraction: float) -> None:
            percent = max(0, min(100, int(fraction * 100)))
            if percent != last_percent["value"]:
                last_percent["value"] = percent
                self.progressChanged.emit(f"正在自动打码导出：{percent}%")

        def _do_export():
            from app.data.services.mask_export_service import export_episodes

            self.progressChanged.emit("正在画面追踪补全打码区间…")
            plan = build_mask_plan(
                task,
                plan_config,
                episode_durations_ms=durations,
                enable_tracking=True,
            )
            regions_map = plan["regions"]
            pairs = [(path, regions_map.get(path, [])) for path in epochs]
            return export_episodes(
                pairs,
                export_root,
                export_scope=config.mask_export_scope,
                progress=_on_progress,
            )

        def _on_success(result):
            self._mask_exporting = False
            self._last_export_paths = list(result.exported) + list(result.copied)
            failed = list(getattr(result, "failed", []) or [])
            if failed and not result.exported and not result.copied:
                detail = "；".join(
                    f"{Path(p).name}: {str(msg)[:160]}" for p, msg in failed[:4]
                )
                message = f"自动打码导出失败：{detail}"
                logger.warning("自动打码导出失败：{}", detail)
                self.maskExportFinished.emit(False, message)
                return
            message = (
                f"自动打码导出完成：{len(result.exported)} 集已打码，"
                f"{len(result.copied)} 集直拷，输出目录 {export_root}"
            )
            if failed:
                message += f"；{len(failed)} 集失败"
            logger.info("自动打码导出完成：{}", message)
            self.messageReceived.emit(message)
            self.maskExportFinished.emit(True, message)

        def _on_error(message):
            self._mask_exporting = False
            text = f"自动打码导出失败：{message}"
            logger.warning("自动打码导出失败：{}", message)
            self.maskExportFinished.emit(False, text)

        task_manager.submit_task(_do_export, on_success=_on_success, on_error=_on_error)

    def _resolve_export_dir(self, task: DramaAuditTask, config: AuditConfig) -> str:
        base = (config.mask_export_dir or "").strip()
        if base:
            return str(Path(base) / f"{Path(task.folder_path).name}_违规打码")
        folder = Path(task.folder_path)
        return str(folder.parent / f"{folder.name}_违规打码")

    # -- 报告导出 -----------------------------------------------------------

    def export_reports(self, drama_id: str, output_dir: str) -> list[str]:
        task = self.find_task(drama_id)
        if not task:
            return []
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        html_path = export_report_html(task, str(out / f"{task.name}_违规检测报告.html"))
        csv_path = export_report_csv(task, str(out / f"{task.name}_违规清单.csv"))
        self.messageReceived.emit("违规检测报告已导出。")
        return [html_path, csv_path]

    # -- 供只读恢复 ---------------------------------------------------------

    def task_progress_text(self, task: DramaAuditTask) -> str:
        done = sum(
            1
            for state in task.episodes.values()
            if state.stage != StageStatus.NONE
        )
        return f"{done}/{len(task.episode_paths)}"

    def reload_task_from_disk(self, drama_id: str) -> DramaAuditTask | None:
        task = self.find_task(drama_id)
        if task:
            task.episodes = {}
            task.drama_hit_categories = set()
            task.status = DramaAuditStatus.PENDING
            for index, path in enumerate(task.episode_paths):
                task.ensure_episode(path, index)
            self._restore_cache(task)
        return task
