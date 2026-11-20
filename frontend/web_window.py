"""Offline WebEngine view: off-record profile, no network/file navigation/downloads."""
import os
from PySide6.QtCore import QUrl, Qt, QTimer, QSettings, QEvent, QByteArray
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QMainWindow, QApplication, QMessageBox
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings, QWebEngineUrlRequestInterceptor
from PySide6.QtWebEngineWidgets import QWebEngineView
from frontend.web_bundle import assemble_page
from frontend.web_engine_runtime import write as webengine_log
from .web_bridge import LibraryBridge

# Only restore ui/geometry when saved by this Qt WebEngine host (avoids corrupt legacy bytes).
_GEOMETRY_OWNER = 'qt-webengine-host-v1'


class OfflineRequests(QWebEngineUrlRequestInterceptor):
    def interceptRequest(self, info):
        url = info.requestUrl()
        allowed = url.scheme() == 'data' or url.toString() == 'qrc:///qtwebchannel/qwebchannel.js'
        info.block(not allowed)


class OfflinePage(QWebEnginePage):
    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        allowed = url.scheme() in ('data', 'about') and navigation_type != QWebEnginePage.NavigationType.NavigationTypeLinkClicked
        if not allowed:
            webengine_log('nav-block', detail=url.toString())
        return allowed

    def createWindow(self, window_type):
        return None

    def javaScriptConsoleMessage(self, level, message, line, source):
        try:
            rank = int(level)
        except (TypeError, ValueError):
            rank = 1
        if rank >= 1:
            webengine_log('js-console', extra={'level': str(level), 'm': str(message)[:160], 'line': line})


class WebLibraryWindow(QMainWindow):
    def __init__(self, adapter, *, resources=None):
        super().__init__()
        self.setWindowIcon(QApplication.instance().windowIcon())
        self.setWindowTitle('SMM · 资产库 · ' + ('隔离可写验收' if adapter.writable else '只读'))
        ratio = QApplication.primaryScreen().devicePixelRatio()
        self.resize(round(1600 / ratio), round(900 / ratio))
        self._production_session = bool(getattr(resources, 'production', False))
        self._pending_geometry = None
        if self._production_session:
            ui_settings = QSettings('SteamModManager', 'WorkshopLibrary')
            if ui_settings.value('ui/geometry_owner') == _GEOMETRY_OWNER:
                geometry = ui_settings.value('ui/geometry')
                if isinstance(geometry, QByteArray) and not geometry.isEmpty():
                    self._pending_geometry = geometry
                elif geometry is not None:
                    webengine_log('geometry-skip', detail='unexpected-type')
            elif ui_settings.contains('ui/geometry'):
                webengine_log('geometry-skip', detail='legacy-owner')
        # Qt destroys sibling children in creation order: Page/View must die before Profile.
        self.view = QWebEngineView(self)
        self.profile = QWebEngineProfile(self)
        self.interceptor = OfflineRequests(self.profile)
        self.profile.setUrlRequestInterceptor(self.interceptor)
        self.profile.downloadRequested.connect(lambda item: item.cancel())
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.page = OfflinePage(self.profile, self.view)
        self.page.setBackgroundColor(QColor('#171e22'))
        settings = self.page.settings()
        for attribute in (QWebEngineSettings.LocalContentCanAccessRemoteUrls,
                          QWebEngineSettings.LocalContentCanAccessFileUrls,
                          QWebEngineSettings.JavascriptCanOpenWindows,
                          QWebEngineSettings.PluginsEnabled,
                          QWebEngineSettings.FullScreenSupportEnabled):
            settings.setAttribute(attribute, False)
        self.view.setPage(self.page)
        self.setCentralWidget(self.view)
        self.channel = QWebChannel(self.page)
        self.bridge = LibraryBridge(adapter, self.channel, resources=resources)
        self.channel.registerObject('library', self.bridge)
        self.page.setWebChannel(self.channel)
        self.page.featurePermissionRequested.connect(lambda origin, feature:
            self.page.setFeaturePermission(origin, feature, QWebEnginePage.PermissionDeniedByUser))
        self._renderer_restores = 0
        self._page_html = assemble_page(channel='qt')
        self.page.loadStarted.connect(lambda: webengine_log('load-started', detail=self.page.url().toString()))
        self.page.loadFinished.connect(self._on_load_finished)
        self.page.renderProcessTerminated.connect(self._on_render_terminated)
        self.view.setHtml(self._page_html, QUrl('about:blank'))
        webengine_log('set-html', extra={
            'dpr': ratio,
            'view': f'{self.view.width()}x{self.view.height()}',
            'pid': self._render_pid(),
        })

    def _render_pid(self):
        getter = getattr(self.page, 'renderProcessPid', None)
        try:
            return int(getter()) if getter else 0
        except Exception:
            return 0

    def _on_load_finished(self, ok):
        webengine_log('load-finished', extra={'ok': bool(ok), 'url': self.page.url().toString(), 'pid': self._render_pid()})
        if not ok:
            return
        self.page.runJavaScript(
            "({ready:document.readyState,hasApp:!!document.getElementById('app'),"
            "hidden:!!(document.getElementById('app')&&document.getElementById('app').hidden),"
            "href:location.href,bridge:typeof QWebChannel==='function'})",
            lambda result: webengine_log('dom-probe', extra=result if isinstance(result, dict) else {'result': str(result)[:120]}),
        )

    def _on_render_terminated(self, status, code):
        webengine_log('render-terminated', extra={
            'status': str(status), 'code': int(code), 'restores': self._renderer_restores,
            'workActive': self.bridge.frontend_work_active(), 'replay': False,
        })
        if self._renderer_restores >= 1:
            webengine_log('render-restore-refused', detail='already restored once')
            return
        self._renderer_restores += 1
        QTimer.singleShot(0, lambda: self._restore_renderer(status, code))

    def _restore_renderer(self, status, code):
        """Controlled page reload after Chromium renderer death.

        Python workers keep running; this never requeues deploy/register/archive.
        Unsaved in-page form state is discarded only after an explicit confirm
        (or SMM_WEBENGINE_AUTO_RECOVER=1 for isolated automation).
        """
        abandoned = self.bridge.abandon_frontend_session(reason='render-terminated')
        webengine_log('render-abandon', extra=abandoned)
        work = self.bridge.frontend_work_active()
        message = (
            '页面渲染进程已退出，当前网页内容无法继续显示。\n\n'
            '后台部署、注册或压缩若已开始会继续执行，不会自动重试。\n'
            '页面内未保存的编辑会丢失；重新加载后从数据库读取已持久化状态。'
        )
        if work:
            message += '\n\n检测到仍有后台任务在运行。请等待任务结束后再核对界面状态。'
        auto = os.environ.get('SMM_WEBENGINE_AUTO_RECOVER', '').strip() == '1'
        if auto:
            accepted = True
        else:
            accepted = QMessageBox.warning(
                self,
                'SMM 页面异常',
                message + '\n\n是否重新加载页面？',
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Ok,
            ) == QMessageBox.StandardButton.Ok
        webengine_log('render-restore-prompt', extra={
            'accepted': accepted, 'auto': auto, 'status': str(status), 'code': int(code), 'replay': False,
        })
        if not accepted:
            return
        webengine_log('render-restore', detail='setHtml after confirm; commands are not replayed')
        self.view.setHtml(self._page_html, QUrl('about:blank'))

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange:
            webengine_log('window-state', extra={'state': int(self.windowState()), 'visible': self.isVisible()})
        super().changeEvent(event)

    def hideEvent(self, event):
        webengine_log('hide', extra={'minimized': self.isMinimized()})
        super().hideEvent(event)

    def showEvent(self, event):
        pending = self._pending_geometry
        if pending is not None:
            self._pending_geometry = None
            self.restoreGeometry(pending)
            webengine_log('geometry-restore')
        webengine_log('show', extra={'size': f'{self.width()}x{self.height()}'})
        super().showEvent(event)

    def closeEvent(self, event):
        if not self.bridge.shutdown():
            event.ignore()
            QTimer.singleShot(200, self.close)
            return
        webengine_log('close')
        if self._production_session:
            ui_settings = QSettings('SteamModManager', 'WorkshopLibrary')
            ui_settings.setValue('ui/geometry', self.saveGeometry())
            ui_settings.setValue('ui/geometry_owner', _GEOMETRY_OWNER)
        super().closeEvent(event)
