import sys
import threading
from PySide6.QtCore import QRect, QTimer, Signal, QThreadPool
from PySide6.QtGui import QIcon
from qfluentwidgets import FluentWindow, NavigationItemPosition, FluentIcon as FIF, qconfig

from app.common.config import APP_NAME, cfg
from app.core.container import Container
from app.core.navigation import LazyViewProxy
from app.data.services.access_control_service import access_control
from app.data.services.update_service import prompt_update_on_startup
from app.data.services.usage_service import UsageService
from app.ui.views.clip_edit.view import ClipEditPage
from app.ui.views.content_audit.view import ContentAuditPage
from app.ui.views.main_window import __name__ as _mw_pkg  # noqa: F401
from app.ui.components.remote_pair_dialog import RemotePairDialog
from app.remote.desktop_bridge import DesktopRemoteBridge
from app.remote.remote_agent import RemoteAgent
from app.ui.views.settings.view import SettingInterface
from app.ui.views.video_download.view import VideoDownloadPage

class MainWindow(FluentWindow):
    """ 主界面 (Refactored) """

    session_expired_signal = Signal(str)

    def __init__(self):
        super().__init__()
        self.is_logout = False
        self.remote_agent: RemoteAgent | None = None
        self.remote_bridge: DesktopRemoteBridge | None = None
        self.init_window()
        self.init_navigation()
        self._init_remote_agent()
        self.session_expired_signal.connect(self._handle_session_expired)
        access_control.register_session_expired_callback(self._on_session_expired_cb)
        threading.Thread(target=access_control.refresh, daemon=True).start()

    def init_window(self):
        if sys.platform != "darwin":
            self.setWindowIcon(QIcon(':/resource/images/logo.png'))
            self.setWindowTitle(APP_NAME)
        self.resize(1250, 800)
        
        # Center window
        if self.screen():
            self.move((self.screen().size().width() - self.width()) / 2,
                      (self.screen().size().height() - self.height()) / 2)
            
        if sys.platform == "darwin":
            self.navigationInterface.panel.setReturnButtonVisible(False)
            self.navigationInterface.panel.topLayout.setContentsMargins(4, 24, 4, 0)
        else:
            self.navigationInterface.setExpandWidth(150)

    def init_navigation(self):
        raw = str(cfg.enabled_tabs.value or "").strip()
        if not raw:
            enabled_tab_keys = ["video_download", "clip_edit"]
        else:
            enabled_tab_keys = [t.strip() for t in raw.split(",") if t.strip()]

        # Use LazyViewProxy for lazy loading
        self.contentAuditPage = LazyViewProxy(
            lambda: ContentAuditPage(self), "contentAuditPage"
        )
        self.clipEditPage = LazyViewProxy(lambda: ClipEditPage(self), "clipEditPage")
        self.videoDownloadPage = LazyViewProxy(lambda: VideoDownloadPage(self), "videoDownloadPage")
        self.settingInterface = SettingInterface(self)
        self.settingInterface.logout.connect(self.logout)

        self._access_timer = QTimer(self)
        # 会话探活：不必太勤，降低网络抖动时的刷屏与无效请求
        self._access_timer.setInterval(180_000)  # 3 分钟
        self._access_timer.timeout.connect(self._check_access)
        self._access_timer.start()

        first_page = None
        if "video_download" in enabled_tab_keys:
            self.addSubInterface(self.videoDownloadPage, FIF.DOWNLOAD, '视频下载')
            if first_page is None:
                first_page = self.videoDownloadPage
        if "content_audit" in enabled_tab_keys:
            self.addSubInterface(
                self.contentAuditPage, FIF.SEARCH, '违规检测'
            )
            if first_page is None:
                first_page = self.contentAuditPage
        if "clip_edit" in enabled_tab_keys:
            self.addSubInterface(self.clipEditPage, FIF.VIDEO, '自动化剪辑')
            if first_page is None:
                first_page = self.clipEditPage
        self.navigationInterface.addItem(
            routeKey="mobileRemotePair",
            icon=FIF.PHONE,
            text="手机遥控",
            onClick=self._open_remote_pair_dialog,
            selectable=False,
            position=NavigationItemPosition.BOTTOM,
        )
        self.addSubInterface(self.settingInterface, FIF.SETTING, '设置', NavigationItemPosition.BOTTOM)
        if first_page is None:
            first_page = self.settingInterface

        self.switchTo(first_page)

        QTimer.singleShot(0, lambda: self.navigationInterface.expand(useAni=False))
        QTimer.singleShot(800, lambda: prompt_update_on_startup(self))

    def _check_access(self) -> None:
        # 放到后台，避免探活超时卡住界面
        threading.Thread(target=access_control.refresh, daemon=True).start()

    def handoff_to_clip_edit(
        self,
        folder_paths: list[str],
        *,
        switch_tab: bool = True,
        **kwargs,
    ) -> None:
        """下载解压完成后，切换到自动化剪辑页并开启一键执行全流程。"""
        raw = str(cfg.enabled_tabs.value or "").strip()
        enabled = [t.strip() for t in raw.split(",") if t.strip()] if raw else ["video_download", "clip_edit"]
        if "clip_edit" not in enabled:
            return
        page = self.clipEditPage.ensure_loaded()
        if switch_tab:
            self.switchTo(self.clipEditPage)
        if not folder_paths:
            return
        if hasattr(page, "start_auto_batch_all_from_download"):
            page.start_auto_batch_all_from_download(folder_paths)
        else:
            page.vm.import_and_run_clip_pipeline(folder_paths)

    def import_to_clip_edit(self, folder_paths: list[str]) -> None:
        """将下载目录中的剧目导入自动化剪辑页（不执行后续流程）。"""
        if not folder_paths:
            return
        raw = str(cfg.enabled_tabs.value or "").strip()
        enabled = [t.strip() for t in raw.split(",") if t.strip()] if raw else ["video_download", "clip_edit"]
        if "clip_edit" not in enabled:
            return
        page = self.clipEditPage.ensure_loaded()
        self.switchTo(self.clipEditPage)
        page.vm.import_drama_folders(folder_paths)

    def _on_session_expired_cb(self, reason: str) -> None:
        self.session_expired_signal.emit(reason)

    def _handle_session_expired(self, reason: str) -> None:
        if getattr(self, "is_logout", False):
            return
        if hasattr(self, "_access_timer"):
            self._access_timer.stop()
        try:
            from app.common.utils import show_dialog
            show_dialog(parent=self, content="您的登录状态已过期或已被管理员设为失效，请重新登录！")
        except Exception:
            pass
        self.logout()

    def logout(self):
        qconfig.set(cfg.auto_login, False)
        Container.auth_service().logout()
        self.is_logout = True
        self.close()

    def _init_remote_agent(self) -> None:
        try:
            self.remote_agent = RemoteAgent()
            self.remote_bridge = DesktopRemoteBridge(
                self,
                on_event=self.remote_agent.send_message,
                parent=self,
            )
            self.remote_agent.set_bridge(self.remote_bridge)
            self.remote_agent.start()
        except Exception:
            self.remote_agent = None
            self.remote_bridge = None

    def _open_remote_pair_dialog(self) -> None:
        if self.remote_agent is None:
            self._init_remote_agent()
        if self.remote_agent is None:
            return
        dlg = RemotePairDialog(self.remote_agent, self)
        dlg.exec()

    def closeEvent(self, event):
        if self.remote_agent is not None:
            try:
                self.remote_agent.stop()
            except Exception:
                pass
        access_control.unregister_session_expired_callback(self._on_session_expired_cb)
        UsageService.report_app_close()
        # 守护后台设置同步与退出上报，最多等待 1000ms 刷入网络
        try:
            QThreadPool.globalInstance().waitForDone(1000)
        except Exception:
            pass
        super().closeEvent(event)

    def systemTitleBarRect(self, size):
        return QRect(0, 0, 75, size.height())
