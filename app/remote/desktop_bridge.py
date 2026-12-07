"""Qt 主线程桥接器：将手机远程指令安全投递到桌面端 ViewModel，并实时回传任务状态。"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, Signal, Slot
from shiboken6 import isValid

from app.common.my_logger import my_logger as logger
from app.core.render_queue import render_queue
from app.data.services.changdu_login_service import is_auth_file_present


def _loaded_view(proxy: Any) -> Any:
    """获取 LazyViewProxy 已加载的真实视图（未加载返回 None，不触发懒加载）。"""
    if proxy is None:
        return None
    return getattr(proxy, "_real_view", None)


class DesktopRemoteBridge(QObject):
    """在 Qt 主线程与后台 RemoteAgent 线程之间做线程安全通信。"""

    _invokeRequested = Signal(object, object)  # fn, Future

    def __init__(
        self,
        main_window,
        on_event: Callable[[dict[str, Any]], None],
        parent: QObject | None = None,
    ) -> None:
        qt_parent = parent if isinstance(parent, QObject) else (
            main_window if isinstance(main_window, QObject) else None
        )
        super().__init__(qt_parent)
        self._window = main_window
        self._on_event = on_event
        self._wired_download = False
        self._wired_clip = False
        self._tasks: dict[str, dict[str, Any]] = {}
        self._logs: list[str] = []
        self._lock = threading.Lock()
        self._last_broadcast_ts = 0.0
        self._invokeRequested.connect(self._run_on_main, Qt.ConnectionType.QueuedConnection)

    @Slot(object, object)
    def _run_on_main(self, fn: Callable[[], Any], future: Future) -> None:
        try:
            res = fn()
        except Exception as exc:
            future.set_exception(exc)
        else:
            future.set_result(res)

    def call_on_main(self, fn: Callable[[], Any], timeout: float = 15.0) -> Any:
        future: Future[Any] = Future()
        self._invokeRequested.emit(fn, future)
        return future.result(timeout=timeout)

    def _wire_download_vm(self, vd_vm: Any) -> None:
        if self._wired_download:
            return
        self._wired_download = True
        vd_vm.targetsChanged.connect(self._on_download_targets_changed)
        vd_vm.targetProgressChanged.connect(self._on_download_progress_changed)
        vd_vm.logAppended.connect(self._on_download_log)
        vd_vm.errorOccurred.connect(self._on_download_error)

    def _wire_clip_vm(self, ce_vm: Any) -> None:
        if self._wired_clip:
            return
        self._wired_clip = True
        ce_vm.stageProgressChanged.connect(self._on_clip_stage_progress)
        ce_vm.batchExecutionStarted.connect(self._on_batch_started)
        ce_vm.batchExecutionUpdated.connect(self._on_batch_updated)
        ce_vm.batchExecutionTaskAppended.connect(self._on_batch_appended)
        ce_vm.batchExecutionFinished.connect(self._on_batch_finished)

    def _wire_loaded_pages(self) -> tuple[Any, Any]:
        """仅挂载已加载页面的信号（不触发懒加载），用于接管桌面端已启动的任务。"""
        vd_view = _loaded_view(getattr(self._window, "videoDownloadPage", None))
        ce_view = _loaded_view(getattr(self._window, "clipEditPage", None))
        vd_vm = getattr(vd_view, "vm", None) if vd_view is not None else None
        ce_vm = getattr(ce_view, "vm", None) if ce_view is not None else None
        if vd_vm is not None:
            try:
                self._wire_download_vm(vd_vm)
            except Exception:
                pass
        if ce_vm is not None:
            try:
                self._wire_clip_vm(ce_vm)
            except Exception:
                pass
        return vd_vm, ce_vm

    def _ensure_pages_wired(self) -> tuple[Any, Any]:
        vd_page = self._window.videoDownloadPage.ensure_loaded()
        ce_page = self._window.clipEditPage.ensure_loaded()
        vd_vm = vd_page.vm
        ce_vm = ce_page.vm

        self._wire_download_vm(vd_vm)
        self._wire_clip_vm(ce_vm)
        return vd_vm, ce_vm

    def _upsert_task(
        self,
        key: str,
        *,
        name: str,
        stage: str,
        status_text: str,
        book_id: str = "",
        from_ep: int | None = None,
        to_ep: int | None = None,
        done: bool = False,
        failed: bool = False,
        broadcast: bool = True,
    ) -> None:
        now = time.time()
        with self._lock:
            existing = self._tasks.get(key) or {}
            record = {
                "task_id": key,
                "name": name or existing.get("name") or key,
                "book_id": book_id or existing.get("book_id") or "",
                "from_ep": from_ep if from_ep is not None else existing.get("from_ep"),
                "to_ep": to_ep if to_ep is not None else existing.get("to_ep"),
                "stage": stage,
                "status_text": status_text,
                "done": done,
                "failed": failed,
                "updated_at": now,
            }
            self._tasks[key] = record
            # 最多保留最近 40 条任务
            if len(self._tasks) > 40:
                oldest = sorted(self._tasks.items(), key=lambda kv: kv[1].get("updated_at", 0))
                for k, _ in oldest[: len(self._tasks) - 40]:
                    self._tasks.pop(k, None)
        if broadcast:
            self._push_tasks_snapshot()

    def _push_tasks_snapshot(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_broadcast_ts < 0.4:
            return
        self._last_broadcast_ts = now
        self._on_event(
            {
                "type": "event.tasks_snapshot",
                "payload": {"tasks": self.get_tasks_snapshot(), "logs": self.get_recent_logs()},
            }
        )

    def _on_download_targets_changed(self, targets: list) -> None:
        for t in targets or []:
            status = str(getattr(t, "status", "") or "")
            name = str(getattr(t, "name", "") or "")
            bid = str((getattr(t, "extra", None) or {}).get("book_id") or "")
            if not name:
                continue
            done = status == "已完成"
            failed = status in ("失败", "已取消")
            stage = "download_done" if done else ("failed" if failed else "downloading")
            self._upsert_task(
                name,
                name=name,
                book_id=bid,
                from_ep=getattr(t, "from_ep", None),
                to_ep=getattr(t, "to_ep", None),
                stage=stage,
                status_text=status or "待下载",
                done=False,  # 下载完成可能还会进入剪辑阶段，由剪辑结束置 done
                failed=failed,
            )
        self._push_tasks_snapshot(force=True)

    def _on_download_progress_changed(self, label: str, status: str) -> None:
        if not label:
            return
        self._upsert_task(
            label,
            name=label,
            stage="downloading",
            status_text=status,
            done=False,
            failed=status in ("失败", "已取消"),
        )

    def _on_download_log(self, line: str) -> None:
        text = (line or "").strip()
        if not text:
            return
        with self._lock:
            self._logs.append(text)
            if len(self._logs) > 60:
                self._logs = self._logs[-60:]

    def _on_download_error(self, msg: str) -> None:
        self._on_download_log(f"❌ {msg}")
        self._push_tasks_snapshot(force=True)

    def _on_clip_stage_progress(self, project_id: str, step: str, text: str) -> None:
        stage_map = {
            "transcribe": "transcribing",
            "plan": "planning",
            "render": "rendering",
        }
        stage = stage_map.get(step, step or "clipping")
        # 尝试匹配剧名
        name = project_id
        try:
            ce_vm = self._window.clipEditPage.ensure_loaded().vm
            proj = next((p for p in ce_vm.get_projects() if p.id == project_id), None)
            if proj is not None:
                name = proj.name
        except Exception:
            pass
        self._upsert_task(
            name,
            name=name,
            stage=stage,
            status_text=text or stage,
            done="完成" in (text or "") and stage == "rendering",
            failed="失败" in (text or ""),
        )

    def _on_batch_started(self, summary) -> None:
        for rec in getattr(summary, "records", []) or []:
            self._upsert_task(
                rec.project_name,
                name=rec.project_name,
                stage="clip_queued",
                status_text="已进入自动剪辑队列",
            )
        self._push_tasks_snapshot(force=True)

    def _on_batch_updated(self, rec, action_text: str, current_idx: int, total_count: int) -> None:
        name = getattr(rec, "project_name", "") or "剪辑任务"
        statuses = (
            getattr(rec, "transcribe_status", ""),
            getattr(rec, "plan_status", ""),
            getattr(rec, "render_status", ""),
        )
        cancelled = "cancelled" in statuses
        failed = "failed" in statuses
        done = all(s == "done" for s in statuses)
        if getattr(rec, "render_status", "") == "in_progress":
            stage = "rendering"
        elif getattr(rec, "plan_status", "") == "in_progress":
            stage = "planning"
        elif getattr(rec, "transcribe_status", "") == "in_progress":
            stage = "transcribing"
        elif cancelled or failed:
            stage = "failed"
        elif done:
            stage = "done"
        else:
            stage = "clipping"

        status_text = action_text or (
            "已取消" if cancelled else (getattr(rec, "error_msg", "") or f"自动剪辑中 ({current_idx}/{total_count})")
        )
        self._upsert_task(
            name,
            name=name,
            stage=stage,
            status_text=status_text,
            done=done,
            failed=failed or cancelled,
        )

    def _on_batch_appended(self, new_records: list, _total: int) -> None:
        for rec in new_records or []:
            self._upsert_task(
                rec.project_name,
                name=rec.project_name,
                stage="clip_queued",
                status_text="已追加到自动剪辑队尾",
            )
        self._push_tasks_snapshot(force=True)

    def _on_batch_finished(self, summary) -> None:
        task_type = getattr(summary, "task_type", "all")
        summary_cancelled = bool(getattr(summary, "is_cancelled", False))
        records_payload: list[dict[str, Any]] = []
        for rec in getattr(summary, "records", []) or []:
            statuses = (
                getattr(rec, "transcribe_status", ""),
                getattr(rec, "plan_status", ""),
                getattr(rec, "render_status", ""),
            )
            ok = rec.is_success(task_type) if hasattr(rec, "is_success") else all(s == "done" for s in statuses)
            cancelled = "cancelled" in statuses or (summary_cancelled and not ok)
            failed = (not ok) and not cancelled
            if ok:
                stage, text = "done", "自动剪辑完成"
            elif cancelled:
                stage, text = "failed", "已取消"
            else:
                err = getattr(rec, "error_msg", "") or "剪辑失败"
                stage, text = "failed", err
            self._upsert_task(
                rec.project_name,
                name=rec.project_name,
                stage=stage,
                status_text=text,
                done=ok,
                failed=failed or cancelled,
            )
            records_payload.append(
                {
                    "project_id": str(getattr(rec, "project_id", "") or ""),
                    "project_name": str(getattr(rec, "project_name", "") or ""),
                    "episode_count": int(getattr(rec, "episode_count", 0) or 0),
                    "total_time": float(getattr(rec, "total_time", 0.0) or 0.0),
                    "ok": bool(ok),
                    "error_msg": str(getattr(rec, "error_msg", "") or ("" if ok else text)),
                }
            )
        self._push_tasks_snapshot(force=True)

        batch_dlg = None
        try:
            ce_view = _loaded_view(self._window.clipEditPage)
            if ce_view is not None:
                batch_dlg = getattr(ce_view, "_batch_dialog", None)
        except Exception:
            batch_dlg = None

        if batch_dlg is not None and isValid(batch_dlg):
            if not batch_dlg.isVisible():
                return
            if not getattr(batch_dlg, "_remote_close_wired", False):
                batch_dlg._remote_close_wired = True
                batch_dlg.finished.connect(
                    lambda _res: self._on_event({"type": "event.batch_dialog_closed", "payload": {}})
                )

        self._on_event(
            {
                "type": "event.batch_finished",
                "payload": {
                    "task_type": str(task_type or "all"),
                    "task_name": str(getattr(summary, "task_name", "") or "批量任务"),
                    "total_count": int(getattr(summary, "total_count", len(records_payload)) or 0),
                    "success_count": int(getattr(summary, "success_count", 0) or 0),
                    "fail_count": int(getattr(summary, "fail_count", 0) or 0),
                    "is_cancelled": summary_cancelled,
                    "total_elapsed": float(getattr(summary, "total_elapsed", 0.0) or 0.0),
                    "records": records_payload,
                },
            }
        )

    def get_tasks_snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._tasks.values())
        items.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
        return items

    def get_recent_logs(self) -> list[str]:
        with self._lock:
            return list(self._logs[-30:])

    def sync_live_tasks(self) -> None:
        """同步桌面端已启动的下载/剪辑任务，确保手机端连接后能看到并终止正在运行的任务。"""
        def _inspect():
            vd_vm, ce_vm = self._wire_loaded_pages()
            busy_download = bool(vd_vm is not None and getattr(vd_vm, "_active_tasks", 0) > 0)
            busy_clip = bool(
                ce_vm is not None
                and (
                    (hasattr(ce_vm, "is_batch_running") and ce_vm.is_batch_running())
                    or getattr(ce_vm, "_active_tasks", 0) > 0
                    or render_queue.is_busy()
                )
            )

            if busy_download and vd_vm is not None:
                targets = vd_vm.get_targets() if hasattr(vd_vm, "get_targets") else []
                synced_any = False
                for t in targets or []:
                    status = str(getattr(t, "status", "") or "")
                    name = str(getattr(t, "name", "") or "")
                    if not name:
                        continue
                    done = status == "已完成"
                    failed = status in ("失败", "已取消")
                    stage = "download_done" if done else ("failed" if failed else "downloading")
                    self._upsert_task(
                        name,
                        name=name,
                        book_id=str((getattr(t, "extra", None) or {}).get("book_id") or ""),
                        from_ep=getattr(t, "from_ep", None),
                        to_ep=getattr(t, "to_ep", None),
                        stage=stage,
                        status_text=status or "正在下载",
                        done=done,
                        failed=failed,
                        broadcast=False,
                    )
                    if not done and not failed:
                        synced_any = True
                if not synced_any:
                    self._upsert_task(
                        "__desktop_download__",
                        name="电脑端下载任务",
                        stage="downloading",
                        status_text="电脑端正在执行下载任务",
                        done=False,
                        failed=False,
                        broadcast=False,
                    )
            else:
                with self._lock:
                    self._tasks.pop("__desktop_download__", None)

            if busy_clip and ce_vm is not None:
                synced_clip = False
                summary = getattr(ce_vm, "_current_batch_summary", None)
                records = getattr(summary, "records", None) if summary is not None else None
                if not records:
                    records = getattr(ce_vm, "_active_batch_records", None)
                for rec in records or []:
                    name = str(getattr(rec, "project_name", "") or "")
                    if not name:
                        continue
                    statuses = (
                        getattr(rec, "transcribe_status", ""),
                        getattr(rec, "plan_status", ""),
                        getattr(rec, "render_status", ""),
                    )
                    cancelled = "cancelled" in statuses
                    failed = "failed" in statuses
                    done = all(s == "done" for s in statuses)
                    if getattr(rec, "render_status", "") == "in_progress":
                        stage, text = "rendering", "正在渲染导出"
                    elif getattr(rec, "plan_status", "") == "in_progress":
                        stage, text = "planning", "正在 AI 策划"
                    elif getattr(rec, "transcribe_status", "") == "in_progress":
                        stage, text = "transcribing", "正在语音转写"
                    elif cancelled:
                        stage, text = "failed", "已取消"
                    elif failed:
                        stage, text = "failed", str(getattr(rec, "error_msg", "") or "剪辑失败")
                    elif done:
                        stage, text = "done", "自动剪辑完成"
                    else:
                        stage, text = "clip_queued", "排队等待剪辑"
                    self._upsert_task(
                        name,
                        name=name,
                        stage=stage,
                        status_text=text,
                        done=done,
                        failed=failed or cancelled,
                        broadcast=False,
                    )
                    if not done and not failed and not cancelled:
                        synced_clip = True

                if not synced_clip:
                    self._upsert_task(
                        "__desktop_clip__",
                        name="电脑端剪辑任务",
                        stage="clipping",
                        status_text="电脑端正在执行剪辑任务",
                        done=False,
                        failed=False,
                        broadcast=False,
                    )
            else:
                with self._lock:
                    self._tasks.pop("__desktop_clip__", None)

        try:
            self.call_on_main(_inspect, timeout=5.0)
        except Exception:
            pass

    def get_desktop_status(self) -> dict[str, Any]:
        def _inspect():
            vd_vm, ce_vm = self._wire_loaded_pages()
            busy_download = False
            busy_clip = False
            try:
                if vd_vm is not None:
                    busy_download = getattr(vd_vm, "_active_tasks", 0) > 0
            except Exception:
                pass
            try:
                if ce_vm is not None:
                    busy_clip = (
                        (hasattr(ce_vm, "is_batch_running") and ce_vm.is_batch_running())
                        or getattr(ce_vm, "_active_tasks", 0) > 0
                        or render_queue.is_busy()
                    )
            except Exception:
                pass
            snapshot_active = sum(
                1 for t in self.get_tasks_snapshot() if not t.get("done") and not t.get("failed")
            )
            live_active = max(snapshot_active, int(busy_download) + int(busy_clip))
            return {
                "changdu_logged_in": is_auth_file_present(),
                "busy_download": busy_download,
                "busy_clip": busy_clip,
                "active_task_count": live_active,
            }

        try:
            return self.call_on_main(_inspect, timeout=5.0)
        except Exception:
            return {
                "changdu_logged_in": is_auth_file_present(),
                "busy_download": False,
                "busy_clip": False,
                "active_task_count": 0,
            }

    def start_clip_from_mobile(self, payload: dict[str, Any]) -> dict[str, Any]:
        def _do():
            vd_vm, _ = self._ensure_pages_wired()
            res = vd_vm.add_target_by_meta_and_start(
                book_id=str(payload.get("book_id") or ""),
                name=str(payload.get("book_name") or payload.get("series_name") or ""),
                from_ep=payload.get("from_ep"),
                to_ep=payload.get("to_ep"),
                episode_amount=payload.get("episode_amount"),
                auto_clip=bool(payload.get("auto_clip", True)),
            )
            self._upsert_task(
                res["name"],
                name=res["name"],
                book_id=res["book_id"],
                from_ep=res["from_ep"],
                to_ep=res["to_ep"],
                stage="downloading",
                status_text="已提交到电脑下载队列",
            )
            return res

        return self.call_on_main(_do, timeout=20.0)

    def cancel_active_tasks(self, scope: str = "all") -> dict[str, Any]:
        def _do():
            self._wire_loaded_pages()
            cancelled = []
            try:
                vd_view = _loaded_view(self._window.videoDownloadPage)
                if scope in ("all", "download") and vd_view is not None:
                    vd_vm = vd_view.vm
                    if vd_vm._active_tasks > 0:
                        vd_vm.request_cancel()
                        cancelled.append("download")
            except Exception as exc:
                logger.warning("取消下载任务异常: {}", exc)

            try:
                ce_view = _loaded_view(self._window.clipEditPage)
                if scope in ("all", "clip") and ce_view is not None:
                    ce_vm = ce_view.vm
                    clip_busy = (
                        ce_vm.is_batch_running()
                        or getattr(ce_vm, "_active_tasks", 0) > 0
                        or render_queue.is_busy()
                    )
                    if clip_busy:
                        # 同步更新桌面端批量进度弹窗状态（若已打开）
                        batch_dlg = getattr(ce_view, "_batch_dialog", None)
                        if (
                            batch_dlg is not None
                            and not getattr(batch_dlg, "_is_finished", True)
                            and hasattr(batch_dlg, "_on_cancel_clicked")
                        ):
                            batch_dlg._on_cancel_clicked()
                        # 兜底直接调用 ViewModel.request_cancel()（涵盖识别/策划/渲染）
                        ce_vm.request_cancel()
                        cancelled.append("clip")
            except Exception as exc:
                logger.warning("取消剪辑任务异常: {}", exc)

            if cancelled:
                with self._lock:
                    for rec in self._tasks.values():
                        if not rec.get("done") and not rec.get("failed"):
                            rec["status_text"] = "正在取消当前任务，请稍候…"
                self._push_tasks_snapshot(force=True)
            return {"ok": True, "cancelled": cancelled}

        return self.call_on_main(_do, timeout=10.0)

    def close_batch_dialog(self) -> dict[str, Any]:
        """关闭桌面端已完成的批量剪辑结算弹窗。"""
        def _do():
            closed = False
            try:
                ce_view = _loaded_view(self._window.clipEditPage)
                if ce_view is not None:
                    batch_dlg = getattr(ce_view, "_batch_dialog", None)
                    if (
                        batch_dlg is not None
                        and isValid(batch_dlg)
                        and batch_dlg.isVisible()
                        and getattr(batch_dlg, "_is_finished", False)
                    ):
                        batch_dlg.accept()
                        closed = True
            except Exception as exc:
                logger.warning("关闭桌面端结算弹窗异常: {}", exc)
            return {"ok": True, "closed": closed}

        return self.call_on_main(_do, timeout=5.0)
