"""「违规检测」Tab 页面（MVVM View）。

布局：
- 顶部工具栏：导入剧目 / 移除剧目 / 开始检测 / 暂停 / 设置
- 左右分栏：左侧剧目/分集树 + L1/L2/L3 状态标签与进度；
            右侧违规明细表 + 证据截图预览 + 人工确认/误报 + 原片跳转
- 底部：「自动打码」（对明细中人工确认的违规项自动打码导出）

WorkBuddy 检测服务不可用时直接弹窗提示并中止，绝不回退其他模型渠道。
"""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSplitter,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    Dialog as FluentDialog,
    FluentIcon as FIF,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    TableWidget,
)

from app.common.utils import show_dialog, show_toast
from app.data.models.content_audit import (
    DramaAuditTask,
    ReviewStatus,
    StageStatus,
)
from .settings_dialog import ContentAuditSettingsDialog
from .view_model import ContentAuditViewModel

STAGE_LABELS = {
    StageStatus.NONE: "未检测",
    StageStatus.L1_DONE: "L1 完成",
    StageStatus.L2_DONE: "L2 完成",
    StageStatus.L3_DONE: "L3 完成",
}


def episode_number_from_path(path: str) -> int | None:
    """从文件名提取真实集号；提取不到时返回 None。"""
    stem = Path(path).stem
    match = re.search(r"第\s*(\d+)\s*集", stem)
    if match:
        return int(match.group(1))
    numbers = re.findall(r"\d+", stem)
    if numbers:
        return int(numbers[-1])
    return None


class ContentAuditPage(ScrollArea):
    """违规检测 Tab 页面。"""

    def __init__(self, parent=None):
        super().__init__(parent=parent)
        self._parent_window = parent
        self.setObjectName("content_audit_page")
        self.vm = ContentAuditViewModel(self)
        self._selected_drama_id: str | None = None
        self._selected_episode_path: str | None = None
        self._current_hits = []
        self.loading_bar = None
        self._init_ui()
        self._bind_view_model()
        self._refresh_tree()

    # -- UI -----------------------------------------------------------------

    def _init_ui(self):
        self.scroll_widget = QWidget()
        self.scroll_widget.setObjectName("contentAuditScrollWidget")
        self.setWidget(self.scroll_widget)
        self.setWidgetResizable(True)

        layout = QVBoxLayout(self.scroll_widget)
        layout.setContentsMargins(28, 16, 28, 16)
        layout.setSpacing(12)

        # 顶部工具栏（Tab 名称已由侧边导航展示，页面内不再重复标题/通道说明）
        header = QHBoxLayout()
        header.addStretch(1)
        self.import_btn = PrimaryPushButton(FIF.FOLDER_ADD, "导入剧目", self.scroll_widget)
        self.import_btn.clicked.connect(self._pick_drama_folder)
        header.addWidget(self.import_btn)
        self.remove_btn = PushButton(FIF.DELETE, "移除剧目", self.scroll_widget)
        self.remove_btn.setToolTip("从违规检测列表移除选中的剧目（不会删除原视频）")
        self.remove_btn.setEnabled(False)
        self.remove_btn.clicked.connect(self._on_remove_drama)
        header.addWidget(self.remove_btn)
        self.start_btn = PrimaryPushButton(FIF.PLAY, "开始检测", self.scroll_widget)
        self.start_btn.clicked.connect(self._on_start)
        header.addWidget(self.start_btn)
        self.pause_btn = PushButton(FIF.PAUSE, "暂停", self.scroll_widget)
        self.pause_btn.clicked.connect(lambda: self.vm.pause_audit())
        header.addWidget(self.pause_btn)
        self.settings_btn = PushButton(FIF.SETTING, "设置", self.scroll_widget)
        self.settings_btn.clicked.connect(self._open_settings)
        header.addWidget(self.settings_btn)
        layout.addLayout(header)

        self.progress_label = BodyLabel("就绪", self.scroll_widget)
        self.progress_label.setWordWrap(True)
        layout.addWidget(self.progress_label)
        self.busy_bar = QProgressBar(self.scroll_widget)
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setFixedHeight(4)
        self.busy_bar.hide()
        layout.addWidget(self.busy_bar)

        # 左右分栏
        splitter = QSplitter(Qt.Orientation.Horizontal, self.scroll_widget)
        splitter.setChildrenCollapsible(False)

        left = QWidget(self.scroll_widget)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(BodyLabel("剧目 / 分集树", left))
        self.tree = QTreeWidget(left)
        self.tree.setHeaderLabels(["剧目 / 分集", "阶段", "命中"])
        self.tree.setColumnCount(3)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.itemSelectionChanged.connect(self._on_tree_selected)
        left_layout.addWidget(self.tree, 1)
        splitter.addWidget(left)

        right = QWidget(self.scroll_widget)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(BodyLabel("违规明细", right))
        self.table = TableWidget(right)
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ["剧集", "时间", "类别", "置信度", "清晰可见", "状态", "操作"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(TableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(TableWidget.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._on_hit_selected)
        right_layout.addWidget(self.table, 1)

        bottom_row = QHBoxLayout()
        self.screenshot_label = QLabel("选择一条违规记录查看证据截图", right)
        self.screenshot_label.setMinimumHeight(120)
        self.screenshot_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.screenshot_label.setStyleSheet(
            "background:#18181c; color:#b0b0b0; border-radius:4px;"
        )
        bottom_row.addWidget(self.screenshot_label, 1)

        action_col = QVBoxLayout()
        self.confirm_hit_btn = PushButton("确认违规", right)
        self.confirm_hit_btn.clicked.connect(lambda: self._set_selected_review(ReviewStatus.CONFIRMED))
        action_col.addWidget(self.confirm_hit_btn)
        self.ignore_hit_btn = PushButton("标记误报", right)
        self.ignore_hit_btn.clicked.connect(lambda: self._set_selected_review(ReviewStatus.IGNORED))
        action_col.addWidget(self.ignore_hit_btn)
        self.play_btn = PushButton("播放原片", right)
        self.play_btn.clicked.connect(self._play_selected_source)
        action_col.addWidget(self.play_btn)
        action_col.addStretch(1)
        bottom_row.addLayout(action_col)
        right_layout.addLayout(bottom_row)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([300, 860])
        layout.addWidget(splitter, 1)

        # 底部按钮
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.auto_mask_btn = PrimaryPushButton("自动打码", self.scroll_widget)
        self.auto_mask_btn.setToolTip("对明细中已点击「确认」的违规项自动聚合轨迹并打码导出")
        self.auto_mask_btn.clicked.connect(self._on_auto_mask)
        footer.addWidget(self.auto_mask_btn)
        layout.addLayout(footer)

        self._update_action_buttons()

    # -- ViewModel 绑定 -----------------------------------------------------

    def _bind_view_model(self):
        self.vm.tasksChanged.connect(self._on_tasks_changed)
        self.vm.progressChanged.connect(self._on_progress)
        self.vm.auditFinished.connect(self._on_audit_finished)
        self.vm.unavailableError.connect(self._on_unavailable)
        self.vm.messageReceived.connect(self._on_message)
        self.vm.errorOccurred.connect(self._on_error)
        self.vm.runningChanged.connect(self._on_running_changed)
        self.vm.maskExportStarted.connect(self._on_mask_export_started)
        self.vm.maskExportFinished.connect(self._on_mask_export_finished)

    def _on_tasks_changed(self, _tasks):
        self._refresh_tree()
        self._refresh_hits_table()

    def _on_progress(self, message: str):
        self.progress_label.setText(message)
        # 运行中实时刷新左侧树（阶段/命中数），避免用户以为没在执行
        self._refresh_tree()
        self._refresh_hits_table()

    def _on_message(self, message: str):
        self.progress_label.setText(message)
        try:
            show_toast(self, message, level="info")
        except Exception:
            pass

    def _on_error(self, message: str):
        self.progress_label.setText(message)
        show_dialog(self, message, "提示")

    def _on_unavailable(self, message: str):
        self.progress_label.setText(message)
        show_dialog(
            self,
            "WorkBuddy 检测服务当前不可用，请检查后台凭据或联系管理员。\n"
            "检测已中止，系统不会回退到官方 DeepSeek 或其他模型渠道。",
            "WorkBuddy 检测服务不可用",
        )

    def _on_running_changed(self, running: bool):
        self.start_btn.setEnabled(not running)
        self.pause_btn.setEnabled(running)
        self.busy_bar.setVisible(running)
        if running:
            self.progress_label.setText("检测中，正在准备抽帧与调用 WorkBuddy…")
        self._update_action_buttons()

    def _on_mask_export_started(self):
        self.auto_mask_btn.setEnabled(False)
        self.busy_bar.show()
        self.progress_label.setText("正在自动打码导出，请稍候…")

    def _on_mask_export_finished(self, success: bool, message: str):
        self.busy_bar.setVisible(self.vm.is_running())
        self.progress_label.setText(message)
        self._update_action_buttons()
        if not success:
            show_dialog(self, message, "自动打码")

    def _on_audit_finished(self, task: DramaAuditTask):
        self._refresh_tree()
        self._refresh_hits_table()
        if self._selected_drama_id is None:
            self._selected_drama_id = task.drama_id

    # -- 剧目 / 分集树 -------------------------------------------------------

    def _refresh_tree(self):
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            for task in self.vm.get_tasks():
                hit_count = len(task.all_hits())
                top = QTreeWidgetItem(
                    [
                        f"{task.name}（{task.status.label}）",
                        self.vm.task_progress_text(task),
                        str(hit_count),
                    ]
                )
                top.setData(0, Qt.ItemDataRole.UserRole, task.drama_id)
                for index, path in enumerate(task.episode_paths):
                    state = task.episodes.get(path)
                    stage_label = STAGE_LABELS.get(
                        state.stage if state else StageStatus.NONE, "未检测"
                    )
                    hits_label = str(len(state.hits)) if state else "0"
                    episode_number = episode_number_from_path(path)
                    if episode_number is None:
                        episode_number = index + 1
                    child = QTreeWidgetItem(
                        [
                            f"第 {episode_number} 集  {Path(path).name}",
                            stage_label,
                            hits_label,
                        ]
                    )
                    child.setData(0, Qt.ItemDataRole.UserRole, task.drama_id)
                    child.setData(
                        0, Qt.ItemDataRole.UserRole + 1, path
                    )
                    top.addChild(child)
                self.tree.addTopLevelItem(top)
            self.tree.expandAll()
            tasks = self.vm.get_tasks()
            valid_ids = {task.drama_id for task in tasks}
            if self._selected_drama_id not in valid_ids:
                self._selected_drama_id = tasks[0].drama_id if tasks else None
                self._selected_episode_path = None
            if self._selected_drama_id is not None:
                selected_item = None
                for i in range(self.tree.topLevelItemCount()):
                    item = self.tree.topLevelItem(i)
                    if item.data(0, Qt.ItemDataRole.UserRole) != self._selected_drama_id:
                        continue
                    selected_item = item
                    if self._selected_episode_path:
                        for j in range(item.childCount()):
                            child = item.child(j)
                            if (
                                child.data(0, Qt.ItemDataRole.UserRole + 1)
                                == self._selected_episode_path
                            ):
                                selected_item = child
                                break
                        else:
                            self._selected_episode_path = None
                    break
                if selected_item is not None:
                    selected_item.setSelected(True)
            if self._selected_drama_id is None:
                self._selected_episode_path = None
                self._refresh_hits_table()
                self._update_action_buttons()
        finally:
            self.tree.blockSignals(False)

    def _on_tree_selected(self):
        items = self.tree.selectedItems()
        if not items:
            return
        drama_id = items[0].data(0, Qt.ItemDataRole.UserRole)
        if drama_id:
            self._selected_drama_id = str(drama_id)
            episode_path = items[0].data(0, Qt.ItemDataRole.UserRole + 1)
            self._selected_episode_path = (
                str(episode_path) if episode_path else None
            )
            self._reset_screenshot()
            self._refresh_hits_table()
            self._update_action_buttons()

    def _reset_screenshot(self):
        self.screenshot_label.setPixmap(QPixmap())
        self.screenshot_label.setText("选择一条违规记录查看证据截图")

    # -- 明细表 -------------------------------------------------------------

    def _selected_task(self) -> DramaAuditTask | None:
        if not self._selected_drama_id:
            return None
        return self.vm.find_task(self._selected_drama_id)

    def _refresh_hits_table(self):
        task = self._selected_task()
        hits = task.all_hits() if task else []
        if task and self._selected_episode_path:
            hits = [
                hit
                for hit in hits
                if hit.episode_path == self._selected_episode_path
            ]
        self._current_hits = hits
        if not hits:
            self._reset_screenshot()
        self.table.setRowCount(len(hits))
        for row, hit in enumerate(hits):
            episode_name = Path(hit.episode_path).name
            cells = [
                episode_name,
                f"{hit.timestamp_ms / 1000:.1f}s",
                hit.category.label,
                f"{hit.confidence:.2f}",
                "是" if hit.clear_face_visible else "否",
                hit.review_status.label,
            ]
            for col, text in enumerate(cells):
                self.table.setItem(row, col, QTableWidgetItem(text))
            cell = QWidget()
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(4, 0, 4, 0)
            confirm_btn = PushButton("确认", cell)
            confirm_btn.clicked.connect(
                lambda _=False, h=hit: self._set_review(h, ReviewStatus.CONFIRMED)
            )
            ignore_btn = PushButton("误报", cell)
            ignore_btn.clicked.connect(
                lambda _=False, h=hit: self._set_review(h, ReviewStatus.IGNORED)
            )
            cell_layout.addWidget(confirm_btn)
            cell_layout.addWidget(ignore_btn)
            self.table.setCellWidget(row, 6, cell)
            if hit.is_low_confidence:
                for col in range(6):
                    item = self.table.item(row, col)
                    if item:
                        item.setForeground(Qt.GlobalColor.darkYellow)
        self.table.resizeColumnsToContents()
        self._update_action_buttons()

    def _on_hit_selected(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self._current_hits):
            self.screenshot_label.setPixmap(QPixmap())
            self.screenshot_label.setText("选择一条违规记录查看证据截图")
            return
        hit = self._current_hits[row]
        if hit.screenshot_path and Path(hit.screenshot_path).is_file():
            pixmap = QPixmap(hit.screenshot_path)
            if not pixmap.isNull():
                self.screenshot_label.setPixmap(
                    pixmap.scaled(
                        420,
                        220,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                return
        self.screenshot_label.setPixmap(QPixmap())
        self.screenshot_label.setText(
            f"{Path(hit.episode_path).name} @ {hit.timestamp_ms / 1000:.1f}s\n{hit.reason}"
        )

    def _set_selected_review(self, status: ReviewStatus):
        row = self.table.currentRow()
        if row < 0 or row >= len(self._current_hits):
            return
        self._set_review(self._current_hits[row], status)

    def _set_review(self, hit, status: ReviewStatus):
        if not self._selected_drama_id:
            return
        self.vm.set_review_status(self._selected_drama_id, hit.hit_id, status)
        self._refresh_hits_table()

    def _update_action_buttons(self):
        task = self._selected_task()
        has_hits = bool(task and task.all_hits())
        self.auto_mask_btn.setEnabled(
            has_hits
            and not self.vm.is_running()
            and not self.vm.is_mask_exporting()
        )
        self.remove_btn.setEnabled(
            task is not None
            and not self.vm.is_running()
            and not self.vm.is_mask_exporting()
        )

    # -- 操作 ---------------------------------------------------------------

    def _pick_drama_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "选择剧集文件夹",
            "",
            QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks,
        )
        if folder:
            task = self.vm.import_drama_folder(folder)
            if task:
                self._selected_drama_id = task.drama_id
                self._refresh_tree()
                self._refresh_hits_table()

    def _on_remove_drama(self):
        task = self._selected_task()
        if task is None:
            return
        if self.vm.is_running():
            show_dialog(self, "检测正在运行中，请先停止检测后再移除剧目。", "提示")
            return
        dialog = FluentDialog(
            "移除剧目",
            f"确定从违规检测列表移除《{task.name}》吗？\n"
            "仅移除列表记录，不会删除原视频或已生成的检测缓存。",
            self.window(),
        )
        dialog.yesButton.setText("移除")
        dialog.cancelButton.setText("取消")
        if not dialog.exec():
            return
        name = task.name
        self.vm.remove_task(task.drama_id)
        self._selected_drama_id = None
        self._refresh_tree()
        self._refresh_hits_table()
        self._update_action_buttons()
        self.progress_label.setText(f"已从列表移除《{name}》")

    def _on_start(self):
        self.vm.start_audit()

    def _open_settings(self):
        dialog = ContentAuditSettingsDialog(self.window())
        if dialog.exec():
            self.vm.reload_config()
            show_toast(self, "违规检测设置已保存")

    def _play_selected_source(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self._current_hits):
            show_dialog(self, "请先选择一条违规记录。", "提示")
            return
        hit = self._current_hits[row]
        source = Path(hit.episode_path)
        if not source.is_file():
            show_dialog(self, f"原片不存在：{source}", "提示")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(source)))

    def _on_auto_mask(self):
        if not self._selected_drama_id:
            return
        self.vm.auto_mask(self._selected_drama_id)
