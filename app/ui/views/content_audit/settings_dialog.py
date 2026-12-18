"""违规检测设置弹窗（检测参数 + 打码模式）。"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from qfluentwidgets import BodyLabel, PrimaryPushButton, SubtitleLabel, qconfig

from app.common.config import cfg


class ContentAuditSettingsDialog(QDialog):
    """全中文设置弹窗：检测间隔 / 拼图 / 置信度 / 打码模式 / 导出目录。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("违规检测设置")
        self.setMinimumWidth(520)
        self._init_ui()
        self._load_values()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(SubtitleLabel("违规检测设置", self))
        layout.addWidget(
            BodyLabel(
                "检测通道强绑定 WorkBuddy + deepseek-v4.1-flash；服务不可用时直接中止并提示，不会回退其他模型渠道。",
                self,
            )
        )
        form = QFormLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)

        self.l1_interval_spin = QDoubleSpinBox(self)
        self.l1_interval_spin.setRange(0.5, 30.0)
        self.l1_interval_spin.setSingleStep(0.5)
        self.l1_interval_spin.setSuffix(" 秒/帧")
        form.addRow("L1 粗检抽帧间隔：", self.l1_interval_spin)

        self.l1_grid_combo = QComboBox(self)
        self.l1_grid_combo.addItem("自动推荐（竖2×3 / 横2×2）", "auto")
        self.l1_grid_combo.addItem("2×2（4格·高清晰）", "2x2")
        self.l1_grid_combo.addItem("1×3（3格·极清晰）", "1x3")
        self.l1_grid_combo.addItem("1×1（不拼图）", "1x1")
        form.addRow("L1 粗检拼图模式：", self.l1_grid_combo)

        self.l2_interval_spin = QDoubleSpinBox(self)
        self.l2_interval_spin.setRange(0.5, 15.0)
        self.l2_interval_spin.setSingleStep(0.5)
        self.l2_interval_spin.setSuffix(" 秒/帧")
        form.addRow("L2 同剧加强检间隔：", self.l2_interval_spin)

        self.l3_window_spin = QDoubleSpinBox(self)
        self.l3_window_spin.setRange(0.0, 30.0)
        self.l3_window_spin.setSuffix(" 秒")
        form.addRow("L3 命中点前后窗口：", self.l3_window_spin)

        self.l3_window_interval_spin = QDoubleSpinBox(self)
        self.l3_window_interval_spin.setRange(0.1, 5.0)
        self.l3_window_interval_spin.setSingleStep(0.1)
        self.l3_window_interval_spin.setSuffix(" 秒/帧")
        form.addRow("L3 窗口内抽帧间隔：", self.l3_window_interval_spin)

        self.l3_base_interval_spin = QDoubleSpinBox(self)
        self.l3_base_interval_spin.setRange(0.2, 10.0)
        self.l3_base_interval_spin.setSingleStep(0.1)
        self.l3_base_interval_spin.setSuffix(" 秒/帧")
        form.addRow("L3 其余时间抽帧间隔：", self.l3_base_interval_spin)

        self.confidence_spin = QDoubleSpinBox(self)
        self.confidence_spin.setRange(0.0, 1.0)
        self.confidence_spin.setSingleStep(0.05)
        self.confidence_spin.setDecimals(2)
        form.addRow("置信度阈值：", self.confidence_spin)

        self.concurrency_spin = QSpinBox(self)
        self.concurrency_spin.setRange(1, 8)
        form.addRow("最大并发数：", self.concurrency_spin)

        self.mask_type_combo = QComboBox(self)
        self.mask_type_combo.addItem("高斯模糊", "gaussian")
        self.mask_type_combo.addItem("像素马赛克", "mosaic")
        form.addRow("打码样式：", self.mask_type_combo)

        self.intensity_spin = QSpinBox(self)
        self.intensity_spin.setRange(1, 100)
        form.addRow("打码强度：", self.intensity_spin)

        self.expand_spin = QSpinBox(self)
        self.expand_spin.setRange(0, 100)
        self.expand_spin.setSuffix(" %")
        form.addRow("打码框四周外扩：", self.expand_spin)

        self.pad_spin = QSpinBox(self)
        self.pad_spin.setRange(0, 5000)
        self.pad_spin.setSingleStep(50)
        self.pad_spin.setSuffix(" ms")
        form.addRow("打码时间前后延展：", self.pad_spin)

        self.scope_combo = QComboBox(self)
        self.scope_combo.addItem("仅导出有违规的集", "hit_only")
        self.scope_combo.addItem("导出整部剧（无违规集直拷）", "all_episodes")
        form.addRow("打码导出范围：", self.scope_combo)

        layout.addLayout(form)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel_btn = QPushButton("取消", self)
        save_btn = PrimaryPushButton("保存设置", self)
        cancel_btn.clicked.connect(self.reject)
        save_btn.clicked.connect(self._on_save)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(save_btn)
        layout.addLayout(buttons)

    def _load_values(self):
        self.l1_interval_spin.setValue(float(cfg.audit_l1_interval_sec.value))
        self._select_combo(self.l1_grid_combo, str(cfg.audit_l1_grid_mode.value))
        self.l2_interval_spin.setValue(float(cfg.audit_l2_interval_sec.value))
        self.l3_window_spin.setValue(float(cfg.audit_l3_window_sec.value))
        self.l3_window_interval_spin.setValue(
            float(cfg.audit_l3_window_interval_sec.value)
        )
        self.l3_base_interval_spin.setValue(float(cfg.audit_l3_base_interval_sec.value))
        self.confidence_spin.setValue(float(cfg.audit_confidence_threshold.value))
        self.concurrency_spin.setValue(int(cfg.audit_max_concurrency.value))
        self._select_combo(self.mask_type_combo, str(cfg.audit_mask_type.value))
        self.intensity_spin.setValue(int(cfg.audit_mask_intensity.value))
        self.expand_spin.setValue(int(cfg.audit_mask_bbox_expand_pct.value))
        self.pad_spin.setValue(int(cfg.audit_mask_time_pad_ms.value))
        self._select_combo(self.scope_combo, str(cfg.audit_mask_export_scope.value))

    @staticmethod
    def _select_combo(combo: QComboBox, value: str):
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _on_save(self):
        qconfig.set(cfg.audit_l1_interval_sec, float(self.l1_interval_spin.value()))
        qconfig.set(cfg.audit_l1_grid_mode, self.l1_grid_combo.currentData() or "auto")
        qconfig.set(cfg.audit_l2_interval_sec, float(self.l2_interval_spin.value()))
        qconfig.set(cfg.audit_l3_window_sec, float(self.l3_window_spin.value()))
        qconfig.set(
            cfg.audit_l3_window_interval_sec,
            float(self.l3_window_interval_spin.value()),
        )
        qconfig.set(
            cfg.audit_l3_base_interval_sec, float(self.l3_base_interval_spin.value())
        )
        qconfig.set(cfg.audit_confidence_threshold, float(self.confidence_spin.value()))
        qconfig.set(cfg.audit_max_concurrency, int(self.concurrency_spin.value()))
        qconfig.set(cfg.audit_mask_type, self.mask_type_combo.currentData() or "gaussian")
        qconfig.set(cfg.audit_mask_intensity, int(self.intensity_spin.value()))
        qconfig.set(
            cfg.audit_mask_bbox_expand_pct, int(self.expand_spin.value())
        )
        qconfig.set(cfg.audit_mask_time_pad_ms, int(self.pad_spin.value()))
        qconfig.set(cfg.audit_mask_export_scope, self.scope_combo.currentData() or "hit_only")
        self.accept()
