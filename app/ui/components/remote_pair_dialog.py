"""桌面端「手机遥控」配对弹窗：展示在线状态、配对二维码、6 位配对码与一键解绑。"""

from __future__ import annotations

import io
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    InfoBar,
    InfoBarPosition,
    MessageBoxBase,
    PrimaryPushButton,
    PushButton,
    StrongBodyLabel,
    SubtitleLabel,
)

from app.core.task_manager import task_manager
from app.remote.remote_agent import RemoteAgent


def _render_qr_pixmap(text: str, size: int = 210) -> QPixmap:
    try:
        import qrcode

        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue(), "PNG")
        return pix.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    except Exception:
        return QPixmap()


class RemotePairDialog(MessageBoxBase):
    """展示手机 H5 扫码配对信息与设备在线状态的 Fluent 弹窗。"""

    _mobile_paired_signal = Signal(int)

    def __init__(self, agent: RemoteAgent, parent=None) -> None:
        super().__init__(parent)
        self._agent = agent
        self._pair_url = ""
        self._mobile_url = ""
        self._pair_code = ""
        self._initial_mobile_count = int(getattr(agent, "mobile_count", 0) or 0)
        self._initial_connect_seq = int(getattr(agent, "mobile_connect_seq", 0) or 0)
        self._closing = False

        self.titleLabel = SubtitleLabel("手机远程操控", self)
        self.statusLabel = BodyLabel("", self)
        self.qrLabel = QLabel(self)
        self.qrLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qrLabel.setFixedSize(220, 220)
        self.qrLabel.setStyleSheet(
            "background: #ffffff; border: 1px solid rgba(0,0,0,0.08); border-radius: 10px;"
        )
        self.codeLabel = StrongBodyLabel("正在获取配对码…", self)
        self.codeLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.urlHintLabel = CaptionLabel(
            "手机浏览器可直接打开网址并用电脑端账号密码登录（30 天免重登，无需每次扫码）；\n"
            "也可直接扫码或输入上方 6 位配对码快速绑定，不会把电脑端踢下线。",
            self,
        )
        self.urlHintLabel.setWordWrap(True)
        self.urlHintLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)

        btn_row = QHBoxLayout()
        self.refreshBtn = PrimaryPushButton("刷新配对码", self)
        self.copyBtn = PushButton("复制手机访问链接", self)
        self.revokeBtn = PushButton("解绑所有手机", self)
        btn_row.addWidget(self.refreshBtn)
        btn_row.addWidget(self.copyBtn)
        btn_row.addWidget(self.revokeBtn)

        qr_wrap = QHBoxLayout()
        qr_wrap.addStretch(1)
        qr_wrap.addWidget(self.qrLabel)
        qr_wrap.addStretch(1)

        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.statusLabel)
        self.viewLayout.addSpacing(6)
        self.viewLayout.addLayout(qr_wrap)
        self.viewLayout.addWidget(self.codeLabel)
        self.viewLayout.addWidget(self.urlHintLabel)
        self.viewLayout.addSpacing(8)
        self.viewLayout.addLayout(btn_row)

        self.yesButton.setText("关闭")
        self.cancelButton.hide()
        self.widget.setMinimumWidth(420)

        self.refreshBtn.clicked.connect(self._fetch_pair_code)
        self.copyBtn.clicked.connect(self._copy_url)
        self.revokeBtn.clicked.connect(self._revoke_all)

        self._mobile_paired_signal.connect(self._on_mobile_paired)
        if hasattr(self._agent, "add_connection_listener"):
            self._agent.add_connection_listener(self._on_agent_connection_changed)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(2000)
        self._status_timer.timeout.connect(self._refresh_status_label)
        self._status_timer.start()

        self._refresh_status_label()
        self._fetch_pair_code()

    def _has_new_mobile_connection(self, mobile_count: int) -> bool:
        if mobile_count <= 0:
            return False
        seq = int(getattr(self._agent, "mobile_connect_seq", 0) or 0)
        return seq > self._initial_connect_seq or self._initial_mobile_count == 0

    def _on_agent_connection_changed(self, _connected: bool, mobile_count: int) -> None:
        # 可能从 RemoteAgent 后台线程触发，通过 Signal 切回 Qt 主线程处理
        if not self._closing and self._has_new_mobile_connection(int(mobile_count or 0)):
            self._mobile_paired_signal.emit(int(mobile_count or 0))

    def _on_mobile_paired(self, _mobile_count: int) -> None:
        if self._closing:
            return
        self._closing = True
        self._cleanup_listeners()
        parent_win = self.parent()
        self.accept()
        if parent_win is not None:
            try:
                InfoBar.success(
                    "手机遥控已连接",
                    "扫码配对成功，手机端已上线",
                    parent=parent_win,
                    position=InfoBarPosition.TOP,
                    duration=3000,
                )
            except Exception:
                pass

    def _cleanup_listeners(self) -> None:
        if hasattr(self, "_status_timer"):
            self._status_timer.stop()
        if hasattr(self._agent, "remove_connection_listener"):
            self._agent.remove_connection_listener(self._on_agent_connection_changed)

    def _refresh_status_label(self) -> None:
        conn_text = "🟢 已连接云端信令" if self._agent.connected else "🟡 正在连接云端信令…"
        mobile_count = int(getattr(self._agent, "mobile_count", 0) or 0)
        mobile_text = f"当前在线手机：{mobile_count} 台"
        self.statusLabel.setText(f"{conn_text}   |   {mobile_text}   |   本机：{self._agent.machine_name}")
        if not self._closing and self._has_new_mobile_connection(mobile_count):
            self._on_mobile_paired(mobile_count)

    def _fetch_pair_code(self) -> None:
        self.refreshBtn.setEnabled(False)
        self.codeLabel.setText("正在生成 6 位配对码…")

        def _do():
            return self._agent.create_pair_code()

        def _on_ok(data: dict):
            self.refreshBtn.setEnabled(True)
            code = str(data.get("code") or "")
            pair_url = str(data.get("pair_url") or "")
            mobile_url = str(data.get("mobile_url") or "")
            self._pair_code = code
            self._pair_url = pair_url
            self._mobile_url = mobile_url
            self.codeLabel.setText(f"配对码：{code}（5 分钟内有效）")
            if mobile_url:
                self.urlHintLabel.setText(
                    f"手机访问地址：{mobile_url}\n"
                    "支持直接用电脑端账号密码登录（30 天免重登，无需每次扫码），也可扫码绑定。"
                )
            pix = _render_qr_pixmap(pair_url or code)
            if not pix.isNull():
                self.qrLabel.setPixmap(pix)
            else:
                self.qrLabel.setText(code)

        def _on_err(msg: str):
            self.refreshBtn.setEnabled(True)
            self.codeLabel.setText("获取配对码失败")
            InfoBar.error(
                "获取配对码失败",
                str(msg),
                parent=self,
                position=InfoBarPosition.TOP,
                duration=4000,
            )

        task_manager.submit_task(_do, on_success=_on_ok, on_error=_on_err)

    def _copy_url(self) -> None:
        target_url = self._mobile_url or self._pair_url
        if not target_url:
            return
        QApplication.clipboard().setText(target_url)
        InfoBar.success(
            "已复制",
            f"已复制手机访问地址：{target_url}",
            parent=self,
            position=InfoBarPosition.TOP,
            duration=2500,
        )

    def _revoke_all(self) -> None:
        self.revokeBtn.setEnabled(False)

        def _do():
            return self._agent.revoke_mobiles()

        def _on_ok(res: dict):
            self.revokeBtn.setEnabled(True)
            self._initial_mobile_count = 0
            n = int(res.get("disconnected") or 0)
            InfoBar.success(
                "已解绑",
                f"已吊销所有手机端配对令牌（断开 {n} 台在线手机）",
                parent=self,
                position=InfoBarPosition.TOP,
                duration=3000,
            )
            self._fetch_pair_code()

        def _on_err(msg: str):
            self.revokeBtn.setEnabled(True)
            InfoBar.error(
                "解绑失败",
                str(msg),
                parent=self,
                position=InfoBarPosition.TOP,
                duration=3500,
            )

        task_manager.submit_task(_do, on_success=_on_ok, on_error=_on_err)

    def done(self, code):
        self._closing = True
        self._cleanup_listeners()
        super().done(code)

    def closeEvent(self, event):
        self._closing = True
        self._cleanup_listeners()
        super().closeEvent(event)
