"""违规检测 UI 测试（实施报告 7.2 第 3 组 UI 部分）。

覆盖：
1. MaskEditDialog 传入 initial_regions 后对应集区域正确预填展示；
2. MainWindow 在 enabled_tabs 含/不含 content_audit 时显示/隐藏「违规检测」。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QWidget

from app.common.config import cfg, qconfig
from app.data.models.content_audit import (
    DramaAuditTask,
    ReviewStatus,
    ViolationCategory,
    ViolationHit,
)
from app.data.models.drama_project import DramaProject
from app.data.models.mask_region import MODE_TIME_RANGE, MaskRegion
from app.ui.components.mask_edit_dialog import MaskEditDialog
from app.ui.views.main_window.view import MainWindow
from app.ui.views.content_audit.view import ContentAuditPage
from app.ui.views.content_audit.view_model import ContentAuditViewModel
from app.ui.views.content_audit.settings_dialog import ContentAuditSettingsDialog


@pytest.fixture(autouse=True)
def _preserve_enabled_tabs():
    """UI 测试会写入 qconfig；结束后还原本地 enabled_tabs，避免污染真实配置。"""
    original = str(cfg.enabled_tabs.value or "")
    yield
    qconfig.set(cfg.enabled_tabs, original)


def _region(start_ms=1000, end_ms=2000) -> MaskRegion:
    return MaskRegion(
        nx=0.2,
        ny=0.2,
        nw=0.2,
        nh=0.2,
        start_ms=start_ms,
        end_ms=end_ms,
        label="成沓现金",
        mask_type="gaussian",
        intensity=50,
        mode=MODE_TIME_RANGE,
        track_keyframes=((start_ms, 0.2, 0.2, 0.2, 0.2),),
    )


# ---------------------------------------------------------------------------
# MaskEditDialog 预填
# ---------------------------------------------------------------------------


class TestMaskEditDialogInitialRegions:
    def test_load_episodes_with_initial_regions_prefills_state(
        self, qapp, tmp_path, monkeypatch
    ):
        _stub_preview_load(monkeypatch)
        video_a = tmp_path / "01.mp4"
        video_b = tmp_path / "02.mp4"
        video_a.write_bytes(b"")
        video_b.write_bytes(b"")
        project = DramaProject(
            "p1", "测试剧", 2, video_files=(str(video_a), str(video_b))
        )
        initial = {str(video_a): [_region()]}
        dialog = MaskEditDialog(project, None, initial_regions=initial)
        try:
            states = dialog.mask_widget.editor._episode_states
            assert str(video_a) in states
            assert len(states[str(video_a)]) == 1
            assert states[str(video_a)][0].label == "成沓现金"
            # 当前集已加载到编辑器 history/时间轴
            assert len(dialog.mask_widget.editor.current_regions()) == 1
            # 未预填的集不产生区域
            assert str(video_b) not in states or states[str(video_b)] == []
        finally:
            try:
                dialog.mask_widget.editor.preview.close()
            except Exception:
                pass
            try:
                dialog.mask_widget.masked_preview.clear()
            except Exception:
                pass
            dialog.deleteLater()

    def test_show_event_keeps_prefilled_regions(self, qapp, tmp_path, monkeypatch):
        _stub_preview_load(monkeypatch)
        video = tmp_path / "01.mp4"
        video.write_bytes(b"")
        project = DramaProject("p2", "测试剧2", 1, video_files=(str(video),))
        initial = {str(video): [_region(3000, 4000)]}
        dialog = MaskEditDialog(project, None, initial_regions=initial)
        monkeypatch.setattr(
            dialog.mask_widget, "reset_stages", lambda: None
        )
        try:
            dialog.showEvent(QShowEvent())
            states = dialog.mask_widget.editor._episode_states
            assert len(states[str(video)]) == 1
            assert states[str(video)][0].start_ms == 3000
        finally:
            try:
                dialog.mask_widget.editor.preview.close()
            except Exception:
                pass
            dialog.deleteLater()

    def test_widget_load_episodes_accepts_initial_regions(
        self, qapp, tmp_path, monkeypatch
    ):
        _stub_preview_load(monkeypatch)
        from app.ui.components.three_stage_mask_widget import ThreeStageMaskWidget

        video = tmp_path / "01.mp4"
        video.write_bytes(b"")
        widget = ThreeStageMaskWidget()
        widget.load_episodes([str(video)], initial_regions={str(video): [_region()]})
        assert len(widget.editor._episode_states[str(video)]) == 1
        assert len(widget.editor.current_regions()) == 1
        widget.deleteLater()


def _stub_preview_load(monkeypatch):
    """避免空/伪视频文件触发模态错误弹窗（offscreen 测试会挂起）。"""
    from app.ui.components.video_preview_player import VideoPreviewPlayer

    monkeypatch.setattr(VideoPreviewPlayer, "load", lambda self, _path: None)


# ---------------------------------------------------------------------------
# MainWindow Tab 显示
# ---------------------------------------------------------------------------


class _MockWidget(QWidget):
    def __init__(self, object_name=""):
        super().__init__()
        self.setObjectName(object_name)


class TestMainWindowContentAuditTab:
    @pytest.fixture
    def mock_lazy_proxy(self, mocker):
        mock_cls = mocker.patch("app.ui.views.main_window.view.LazyViewProxy")

        def side_effect(factory, object_name, parent=None):
            return _MockWidget(object_name)

        mock_cls.side_effect = side_effect
        return mock_cls

    @pytest.fixture
    def mock_settings(self, mocker):
        mock_cls = mocker.patch("app.ui.views.main_window.view.SettingInterface")
        instance = _MockWidget("settingInterface")
        instance.logout = MagicMock()
        mock_cls.return_value = instance
        return mock_cls

    @pytest.fixture(autouse=True)
    def mock_access_control(self, mocker):
        mocker.patch.object(MainWindow, "_check_access")
        mocker.patch("app.ui.views.main_window.view.access_control.refresh")

    def test_tab_visible_when_content_audit_enabled(
        self, mock_lazy_proxy, mock_settings, mocker, qapp
    ):
        mock_add = mocker.patch.object(MainWindow, "addSubInterface")
        mocker.patch.object(MainWindow, "switchTo")
        qconfig.set(cfg.enabled_tabs, "video_download,content_audit")
        window = MainWindow()
        added_widgets = [call.args[0] for call in mock_add.call_args_list]
        added_texts = [call.args[2] for call in mock_add.call_args_list]
        assert window.contentAuditPage in added_widgets
        assert "违规检测" in added_texts

    def test_tab_hidden_when_content_audit_disabled(
        self, mock_lazy_proxy, mock_settings, mocker, qapp
    ):
        mock_add = mocker.patch.object(MainWindow, "addSubInterface")
        mocker.patch.object(MainWindow, "switchTo")
        qconfig.set(cfg.enabled_tabs, "video_download,clip_edit")
        window = MainWindow()
        added_widgets = [call.args[0] for call in mock_add.call_args_list]
        added_texts = [call.args[2] for call in mock_add.call_args_list]
        assert window.contentAuditPage not in added_widgets
        assert "违规检测" not in added_texts

    def test_tab_between_video_download_and_clip_edit(
        self, mock_lazy_proxy, mock_settings, mocker, qapp
    ):
        mock_add = mocker.patch.object(MainWindow, "addSubInterface")
        mocker.patch.object(MainWindow, "switchTo")
        qconfig.set(
            cfg.enabled_tabs,
            "video_download,content_audit,clip_edit,batch_edit",
        )
        MainWindow()
        texts = [call.args[2] for call in mock_add.call_args_list]
        assert texts.index("视频下载") < texts.index("违规检测")
        assert texts.index("违规检测") < texts.index("自动化剪辑")
        assert "批量打码" not in texts


# ---------------------------------------------------------------------------
# 违规检测页面 / ViewModel
# ---------------------------------------------------------------------------


class TestContentAuditPage:
    @pytest.fixture(autouse=True)
    def _stub_dialogs(self, mocker):
        mocker.patch(
            "app.ui.views.content_audit.view.show_toast", lambda *a, **k: None
        )
        mocker.patch(
            "app.ui.views.content_audit.view.show_dialog", lambda *a, **k: None
        )

    def test_page_initializes(self, qapp):
        page = ContentAuditPage(None)
        assert page.objectName() == "content_audit_page"
        assert page.vm.get_tasks() == []
        assert page.tree.topLevelItemCount() == 0
        assert "WorkBuddy" in page.progress_label.text() or page.progress_label.text()
        assert not hasattr(page, "review_mask_btn")
        assert page.auto_mask_btn.text() == "自动打码"
        page.deleteLater()

    def test_import_drama_folder_populates_tree(self, qapp, tmp_path):
        (tmp_path / "01.mp4").write_bytes(b"")
        (tmp_path / "02.mp4").write_bytes(b"")
        page = ContentAuditPage(None)
        try:
            page.vm.import_drama_folder(str(tmp_path))
            page._refresh_tree()
            assert len(page.vm.get_tasks()) == 1
            assert page.tree.topLevelItemCount() == 1
            top = page.tree.topLevelItem(0)
            assert top.childCount() == 2
            assert "L1" not in top.text(0)  # 进度列为分集完成数
        finally:
            page.deleteLater()

    def test_tree_episode_labels_use_filename_numbers(self, qapp, tmp_path):
        (tmp_path / "14.mp4").write_bytes(b"")
        (tmp_path / "15.mp4").write_bytes(b"")
        page = ContentAuditPage(None)
        try:
            page.vm.import_drama_folder(str(tmp_path))
            page._refresh_tree()
            top = page.tree.topLevelItem(0)
            assert "第 14 集" in top.child(0).text(0)
            assert "第 15 集" in top.child(1).text(0)
        finally:
            page.deleteLater()

    def test_unavailable_error_shows_dialog(self, qapp, mocker):
        shown = []
        mocker.patch(
            "app.ui.views.content_audit.view.show_dialog",
            side_effect=lambda parent, content, title="": shown.append((title, content)),
        )
        page = ContentAuditPage(None)
        try:
            page.vm.unavailableError.emit("WorkBuddy 检测服务当前不可用，请检查后台凭据或联系管理员")
            assert shown
            title, content = shown[-1]
            assert "不可用" in title
            assert "不会回退" in content
        finally:
            page.deleteLater()

    def test_remove_drama_from_list(self, qapp, tmp_path, mocker):
        (tmp_path / "01.mp4").write_bytes(b"")
        page = ContentAuditPage(None)
        try:
            page.vm.import_drama_folder(str(tmp_path))
            page._refresh_tree()
            assert page.remove_btn.isEnabled()

            dialog_mock = mocker.patch(
                "app.ui.views.content_audit.view.FluentDialog"
            )
            dialog_mock.return_value.exec.return_value = 1
            page._on_remove_drama()

            assert page.vm.get_tasks() == []
            assert page.tree.topLevelItemCount() == 0
            assert not page.remove_btn.isEnabled()
            # 源视频目录仍然保留，不能被误删
            assert (tmp_path / "01.mp4").is_file()
        finally:
            page.deleteLater()

    def test_episode_selection_filters_hits_and_headers(self, qapp, tmp_path):
        for name in ("1.mp4", "2.mp4"):
            (tmp_path / name).write_bytes(b"")
        page = ContentAuditPage(None)
        try:
            task = page.vm.import_drama_folder(str(tmp_path))
            assert task is not None
            ep1, ep2 = task.episode_paths
            task.episodes[ep1].hits = [
                ViolationHit(
                    episode_path=ep1,
                    timestamp_ms=1000,
                    start_ms=1000,
                    end_ms=1000,
                    category=ViolationCategory.CASH_STACK,
                    confidence=0.9,
                    bbox_2d=(0.1, 0.1, 0.2, 0.2),
                    review_status=ReviewStatus.CONFIRMED,
                )
            ]
            task.episodes[ep2].hits = [
                ViolationHit(
                    episode_path=ep2,
                    timestamp_ms=2000,
                    start_ms=2000,
                    end_ms=2000,
                    category=ViolationCategory.INSIGNIA,
                    confidence=0.9,
                    bbox_2d=(0.2, 0.2, 0.2, 0.2),
                    review_status=ReviewStatus.CONFIRMED,
                ),
                ViolationHit(
                    episode_path=ep2,
                    timestamp_ms=3000,
                    start_ms=3000,
                    end_ms=3000,
                    category=ViolationCategory.CASH_STACK,
                    confidence=0.9,
                    bbox_2d=(0.3, 0.3, 0.2, 0.2),
                    review_status=ReviewStatus.CONFIRMED,
                ),
            ]
            page._refresh_tree()
            page._refresh_hits_table()

            headers = [
                page.table.horizontalHeaderItem(i).text()
                for i in range(page.table.columnCount())
            ]
            assert headers == [
                "剧集",
                "时间",
                "类别",
                "置信度",
                "清晰可见",
                "状态",
                "操作",
            ]
            assert "原因" not in headers

            top = page.tree.topLevelItem(0)
            # 点击整个剧目：显示全部命中
            page.tree.setCurrentItem(top)
            assert len(page._current_hits) == 3
            # 点击第 2 集：只显示当前集命中
            child_ep2 = top.child(1)
            page.tree.setCurrentItem(child_ep2)
            assert len(page._current_hits) == 2
            assert all(
                hit.episode_path == ep2 for hit in page._current_hits
            )
            # 点击第 1 集：只显示第 1 集命中
            child_ep1 = top.child(0)
            page.tree.setCurrentItem(child_ep1)
            assert len(page._current_hits) == 1
            assert page._current_hits[0].episode_path == ep1
        finally:
            page.deleteLater()


class TestContentAuditViewModel:
    @pytest.fixture(autouse=True)
    def _stub_dialogs(self, mocker):
        mocker.patch(
            "app.ui.views.content_audit.view_model.task_manager"
        , create=True).submit_task.side_effect = lambda func, on_success=None, on_error=None, **kw: (
            on_success(func()) if on_success else func()
        )
        yield

    def _vm_with_hit(self, tmp_path, *, review_status=ReviewStatus.CONFIRMED):
        vm = ContentAuditViewModel()
        video = tmp_path / "01.mp4"
        video.write_bytes(b"")
        task = vm.import_drama_folder(str(tmp_path))
        assert task is not None
        state = task.episodes[str(video.resolve())] if str(video.resolve()) in task.episodes else task.episodes[task.episode_paths[0]]
        state.hits = [
            ViolationHit(
                episode_path=task.episode_paths[0],
                timestamp_ms=1000,
                start_ms=1000,
                end_ms=1000,
                category=ViolationCategory.INSIGNIA,
                confidence=0.9,
                bbox_2d=(0.4, 0.4, 0.1, 0.1),
                review_status=review_status,
            )
        ]
        return vm, task

    def test_set_review_status(self, tmp_path):
        vm, task = self._vm_with_hit(tmp_path, review_status=ReviewStatus.PENDING)
        hit = task.all_hits()[0]
        assert vm.set_review_status(task.drama_id, hit.hit_id, ReviewStatus.CONFIRMED)
        assert task.all_hits()[0].review_status == ReviewStatus.CONFIRMED
        assert vm.find_task(task.drama_id) is task

    def test_import_uses_natural_episode_order(self, tmp_path):
        for name in ("1.mp4", "10.mp4", "2.mp4"):
            (tmp_path / name).write_bytes(b"")
        vm = ContentAuditViewModel()
        task = vm.import_drama_folder(str(tmp_path))
        assert task is not None
        names = [Path(p).name for p in task.episode_paths]
        assert names == ["1.mp4", "2.mp4", "10.mp4"]
        assert [task.episodes[p].episode_index for p in task.episode_paths] == [0, 1, 2]

    def test_import_same_folder_twice_keeps_one_task(self, tmp_path):
        (tmp_path / "01.mp4").write_bytes(b"")
        vm = ContentAuditViewModel()
        t1 = vm.import_drama_folder(str(tmp_path))
        t2 = vm.import_drama_folder(str(tmp_path))
        assert t1 is t2
        assert len(vm.get_tasks()) == 1

    def test_reindex_dedupes_duplicate_hits(self, tmp_path):
        (tmp_path / "01.mp4").write_bytes(b"")
        vm = ContentAuditViewModel()
        task = vm.import_drama_folder(str(tmp_path))
        assert task is not None
        ep = task.episode_paths[0]
        base = dict(
            episode_path=ep,
            timestamp_ms=1000,
            start_ms=1000,
            end_ms=1000,
            category=ViolationCategory.CASH_STACK,
            clear_face_visible=True,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.CONFIRMED,
        )
        task.episodes[ep].hits = [
            ViolationHit(confidence=0.9, **base),
            ViolationHit(confidence=0.7, **base),
        ]
        vm._reindex_episodes(task)
        assert len(task.episodes[ep].hits) == 1

    def test_reindex_confirms_all_pending_hits(self, tmp_path):
        (tmp_path / "01.mp4").write_bytes(b"")
        vm = ContentAuditViewModel()
        task = vm.import_drama_folder(str(tmp_path))
        ep = task.episode_paths[0]
        base = dict(
            episode_path=ep,
            timestamp_ms=1000,
            start_ms=1000,
            end_ms=1000,
            category=ViolationCategory.CASH_STACK,
            clear_face_visible=True,
            bbox_2d=(0.2, 0.2, 0.2, 0.2),
            review_status=ReviewStatus.PENDING,
        )
        high = ViolationHit(confidence=0.9, **base)
        low = ViolationHit(
            timestamp_ms=2000,
            start_ms=2000,
            end_ms=2000,
            confidence=0.3,
            is_low_confidence=True,
            **{k: v for k, v in base.items() if k not in ("timestamp_ms", "start_ms", "end_ms")},
        )
        task.episodes[ep].hits = [low, high]
        vm._reindex_episodes(task)
        statuses = {h.confidence: h.review_status for h in task.episodes[ep].hits}
        assert statuses[0.9] == ReviewStatus.CONFIRMED
        assert statuses[0.3] == ReviewStatus.CONFIRMED

    def test_auto_mask_ignores_legacy_none_mode_with_confirmed_hit(
        self, tmp_path, mocker
    ):
        vm, task = self._vm_with_hit(tmp_path)
        vm._config.mask_mode = "none"
        vm._config.mask_export_dir = str(tmp_path / "exports")
        spy = mocker.patch(
            "app.data.services.mask_export_service.export_episodes"
        )
        from app.data.services.mask_export_service import MaskExportResult

        spy.return_value = MaskExportResult(output_dir=str(tmp_path / "exports"))
        vm.auto_mask(task.drama_id)
        spy.assert_called_once()

    def test_auto_mask_requires_confirmed_hits(self, tmp_path, mocker):
        vm, task = self._vm_with_hit(tmp_path, review_status=ReviewStatus.PENDING)
        spy = mocker.patch(
            "app.data.services.mask_export_service.export_episodes"
        )
        messages: list[str] = []
        vm.messageReceived.connect(messages.append)
        vm.auto_mask(task.drama_id)
        spy.assert_not_called()
        assert any("确认" in m for m in messages)

    def test_auto_mask_calls_export_service(self, tmp_path, mocker, qtbot):
        vm, task = self._vm_with_hit(tmp_path)
        vm._config.mask_export_dir = str(tmp_path / "exports")
        calls = []

        def fake_export_episodes(pairs, output_dir, **kwargs):
            calls.append((pairs, output_dir, kwargs))
            from app.data.services.mask_export_service import MaskExportResult

            return MaskExportResult(output_dir=str(output_dir))

        mocker.patch(
            "app.data.services.mask_export_service.export_episodes",
            side_effect=fake_export_episodes,
        )
        # 同步执行任务：直接调用 vm.auto_mask 并等待任务线程完成
        with qtbot.waitSignal(vm.messageReceived, timeout=3000):
            vm.auto_mask(task.drama_id)
        assert calls
        assert calls[0][2]["export_scope"] == vm._config.mask_export_scope

    def test_pause_marks_cancelled_flag(self, tmp_path):
        vm, _task = self._vm_with_hit(tmp_path)
        vm.pause_audit()
        assert vm._cancelled is True


class TestSettingsDialog:
    def test_settings_dialog_loads_defaults(self, qapp):
        dialog = ContentAuditSettingsDialog()
        try:
            assert dialog.l1_interval_spin.value() == pytest.approx(
                float(cfg.audit_l1_interval_sec.value)
            )
            assert dialog.l1_grid_combo.currentData() == str(cfg.audit_l1_grid_mode.value)
            assert dialog.mask_type_combo.currentData() == str(cfg.audit_mask_type.value)
            assert not hasattr(dialog, "mask_mode_combo")
        finally:
            dialog.deleteLater()
