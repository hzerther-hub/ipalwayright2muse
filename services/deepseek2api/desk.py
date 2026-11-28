# -*- coding: utf-8 -*-
"""PySide6 桌面壳。一个窗口，用标签切换管理页、DeepSeek、ChatGPT、LongCat、智谱清言、豆包、Gemini、Gmail、即梦、Key。

标签只是切换显示，所有页面都一直留着，不要关这个窗口。右侧标签顺序固定为
DeepSeek、ChatGPT、LongCat、智谱清言、豆包、Gemini、Gmail、即梦、Key。管理页
点「打开登录窗口」后这里把右侧切到对应标签，登录就在右侧做。Gmail 标签用于
查看/复制邮箱验证码（自动读取走 gmail_code.py，同一登录态）。调试端口固定 9342。
"""
from __future__ import annotations

import atexit
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

REMOTE_DEBUG_PORT = 9342
os.environ["QTWEBENGINE_REMOTE_DEBUGGING"] = str(REMOTE_DEBUG_PORT)

import proxy_switch  # noqa: E402

_PROXY = proxy_switch.browser_proxy()
if _PROXY:
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
        "--proxy-server=%s --proxy-bypass-list=" % _PROXY
        + ";".join(proxy_switch.bypass_domains())
    )

from PySide6.QtCore import Qt, QTimer, QUrl  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: E402
from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

API_PORT = 18612
# 管理页点「打开登录窗口」时 web_login 写下的标记，这里轮询它切右侧标签。
OPEN_MARK = os.path.join(HERE, "data", "login_open.json")


def _port_open(port):
    sock = socket.socket()
    try:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


_API_CHILD = None


def _ensure_api():
    """端口空着才拉 API；记下自己拉起的那个进程，关窗时好收走。"""
    global _API_CHILD
    if _port_open(API_PORT):
        return None
    _API_CHILD = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app",
         "--host", "0.0.0.0", "--port", str(API_PORT)],
        cwd=HERE,
    )
    atexit.register(_stop_api)
    return _API_CHILD


def _stop_api():
    """停掉自己拉起的 API。复用别人已经在跑的服务时 _API_CHILD 为空，不会误杀。"""
    global _API_CHILD
    child, _API_CHILD = _API_CHILD, None
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _remember_profile(parent):
    """登录记在固定目录。ChatGPT、LongCat、DeepSeek 重启后还在。"""
    root = os.path.join(os.path.expanduser("~"), "muse2api-profiles", "web-login", "qt-desk")
    os.makedirs(os.path.join(root, "cache"), exist_ok=True)
    os.makedirs(os.path.join(root, "storage"), exist_ok=True)
    profile = QWebEngineProfile("qt-desk", parent)
    profile.setCachePath(os.path.join(root, "cache"))
    profile.setPersistentStoragePath(os.path.join(root, "storage"))
    profile.setPersistentCookiesPolicy(
        QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
    profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
    _install_overseas(profile)
    return profile


def _install_overseas(profile):
    """国内页才有微信登录。不要把地区改成 US，否则只剩 Google 和 Apple。"""
    return None


class SameViewPage(QWebEnginePage):
    """target=_blank / window.open 的链接统一在当前标签内打开。

    QtWebEngine 默认忽略新窗口请求——bigmodel 控制台等站点的链接点了没反应
    就是这个原因。返回当前 page 让 URL 直接在本标签导航。
    """
    def createWindow(self, _wtype):
        return self


# Google One Tap / OAuth 的 popup 落在这类真窗口里，不再抢回本标签
_POPUPS = []


class PopPage(QWebEnginePage):
    """带真弹窗的页。OpenMusic 的 Google 登录是 popup 流程：弹窗被抢回本标签时，
    GIS 的 transform 中转页完成登录后会 window.close()，把整个标签弄成白屏死页。"""
    def createWindow(self, _wtype):
        win = QWidget(None)
        win.resize(440, 640)
        lay = QVBoxLayout(win)
        lay.setContentsMargins(0, 0, 0, 0)
        view = QWebEngineView()
        page = PopPage(self.profile(), view)
        view.setPage(page)
        lay.addWidget(view)
        page.windowCloseRequested.connect(win.close)
        win.show()
        _POPUPS.append(win)
        return page


def _pane(profile, url):
    view = QWebEngineView()
    page = SameViewPage(profile, view)
    view.setPage(page)
    view.setUrl(QUrl(url))
    return view


def _popout_pane(profile, url):
    view = QWebEngineView()
    page = PopPage(profile, view)
    view.setPage(page)
    view.setUrl(QUrl(url))
    return view


def _admin_pane(profile):
    view = _pane(profile, "http://127.0.0.1:%d/" % API_PORT)
    home = QUrl("http://127.0.0.1:%d/" % API_PORT)

    def keep(url):
        host = (url.host() or "").lower()
        if host and host not in ("127.0.0.1", "localhost"):
            view.setUrl(home)

    view.urlChanged.connect(keep)
    return view


def _key_pane(profile):
    """Key 标签：打开帮助页/厂商官网。防止误导航到管理页本身（出现重复界面）。"""
    view = _pane(profile, "http://127.0.0.1:%d/help" % API_PORT)

    def keep(url):
        host = (url.host() or "").lower()
        if host in ("127.0.0.1", "localhost") and (url.path() in ("", "/")):
            view.setUrl(QUrl("http://127.0.0.1:%d/help" % API_PORT))

    view.urlChanged.connect(keep)
    return view


class Desk(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("deepseek2api")
        self.resize(1680, 960)
        self.setMinimumSize(1200, 720)
        self.move(20, 20)
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QWidget()
        bar.setObjectName("bar")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(16, 8, 16, 8)
        title = QLabel("deepseek2api")
        title.setObjectName("title")
        lay.addWidget(title)
        hint = QLabel("左边是管理页。右边用标签切换各网站与工具（含 Gmail 验证码）。不要关这个窗口。")
        hint.setObjectName("hint")
        lay.addWidget(hint, 1)
        root.addWidget(bar)

        self.profile = _remember_profile(self)

        deepseek_view = _pane(self.profile, "https://chat.deepseek.com/")
        chatgpt_view = _pane(self.profile, "https://chatgpt.com/")
        longcat_view = _pane(self.profile, "https://longcat.chat/")
        zhipu_view = _pane(self.profile, "https://chatglm.cn/")
        doubao_view = _pane(self.profile, "https://www.doubao.com/chat/")
        gemini_view = _pane(self.profile, "https://gemini.google.com/app")
        gmail_view = _pane(self.profile, "https://mail.google.com/mail/u/0/#inbox")
        jimeng_view = _pane(self.profile, "https://jimeng.jianying.com/ai-tool/home")
        openmusic_view = _popout_pane(self.profile, "https://www.openmusic.ai/")
        mureka_view = _pane(self.profile, "https://www.mureka.cn/")
        sunoapiorg_view = _pane(self.profile, "https://sunoapi.org/")
        reddit_view = _popout_pane(self.profile, "https://www.reddit.com/")
        key_view = _key_pane(self.profile)
        tabs = QTabWidget()
        tabs.setDocumentMode(True)
        # 右侧顺序固定：DeepSeek、ChatGPT、LongCat、智谱清言、豆包、Gemini、Gmail、即梦、OpenMusic、Mureka、Key。
        tabs.addTab(deepseek_view, "DeepSeek")
        tabs.addTab(chatgpt_view, "ChatGPT")
        tabs.addTab(longcat_view, "LongCat")
        tabs.addTab(zhipu_view, "智谱清言")
        tabs.addTab(doubao_view, "豆包")
        tabs.addTab(gemini_view, "Gemini")
        tabs.addTab(gmail_view, "Gmail")
        tabs.addTab(jimeng_view, "即梦")
        tabs.addTab(openmusic_view, "OpenMusic")
        tabs.addTab(mureka_view, "Mureka")
        tabs.addTab(sunoapiorg_view, "SunoAPI.org")
        tabs.addTab(reddit_view, "Reddit")
        tabs.addTab(key_view, "Key")
        self.tabs = tabs
        self.key_view = key_view
        self.site_tabs = {"deepseek": deepseek_view,
                          "chatgpt": chatgpt_view,
                          "longcat": longcat_view,
                          "zhipu": zhipu_view,
                          "doubao": doubao_view,
                          "gemini": gemini_view,
                          "gmail": gmail_view,
                          "jimeng": jimeng_view,
                          "openmusic": openmusic_view,
                          "mureka": mureka_view,
                          "sunoapiorg": sunoapiorg_view,
                          "reddit": reddit_view}
        # 「打开登录窗口」时如果该站标签没加载出来（CDP 里没有 target、页面白屏），重新导航
        self.site_urls = {"deepseek": "https://chat.deepseek.com/",
                          "chatgpt": "https://chatgpt.com/",
                          "longcat": "https://longcat.chat/",
                          "zhipu": "https://chatglm.cn/",
                          "doubao": "https://www.doubao.com/chat/",
                          "gemini": "https://gemini.google.com/app",
                          "gmail": "https://mail.google.com/mail/u/0/#inbox",
                          "jimeng": "https://jimeng.jianying.com/ai-tool/home",
                          "openmusic": "https://www.openmusic.ai/login",
                          "mureka": "https://www.mureka.cn/",
                          "sunoapiorg": "https://sunoapi.org/",
                          "reddit": "https://www.reddit.com/"}
        self._open_seen = None
        poll = QTimer(self)
        poll.setInterval(500)
        poll.timeout.connect(self._check_open_mark)
        poll.start()

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.addWidget(_admin_pane(self.profile))
        split.addWidget(tabs)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 3)
        split.setSizes([420, 1260])
        root.addWidget(split, 1)

    def _has_target(self, host):
        """该站点的页面在 CDP 调试口里有没有 target。查不到就当有，不乱动。"""
        try:
            import urllib.request  # noqa: E402
            data = json.load(urllib.request.urlopen(
                "http://127.0.0.1:%d/json/list" % REMOTE_DEBUG_PORT, timeout=3))
            pages = [str(t.get("url") or "") for t in data if t.get("type") == "page"]
            return any(host in u for u in pages)
        except Exception:  # noqa: BLE001
            return True

    def _check_open_mark(self):
        """管理页点「打开登录窗口」后，把右侧标签切到对应站点。"""
        try:
            with open(OPEN_MARK, encoding="utf-8") as handle:
                mark = json.load(handle)
        except (OSError, ValueError):
            return
        ts = mark.get("ts")
        site_id = mark.get("id") or ""
        if not ts:
            return
        if self._open_seen is None:
            # 启动后的第一次读：老标记只记下位置，新鲜的才切（desk 被拉起时带着刚点的站点）。
            self._open_seen = ts
            if (time.time() * 1000 - ts) >= 15000:
                return
        elif ts == self._open_seen:
            return
        else:
            self._open_seen = ts
        if site_id == "__url__" and mark.get("url"):
            # API Key 申请页等：在右侧「Key」标签里打开
            self.key_view.setUrl(QUrl(str(mark["url"])))
            self.tabs.setCurrentWidget(self.key_view)
            self.raise_()
            self.activateWindow()
            return
        if site_id not in self.site_tabs:
            return
        url = self.site_urls.get(site_id)
        if url:
            host = QUrl(url).host()
            if host and not self._has_target(host):
                self.site_tabs[site_id].setUrl(QUrl(url))
        self.tabs.setCurrentWidget(self.site_tabs[site_id])
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        _stop_api()
        super().closeEvent(event)


def main():
    print("desk: api", flush=True)
    _ensure_api()
    print("desk: app", flush=True)
    app = QApplication(sys.argv)
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyleSheet(
        "QMainWindow, QWidget { background: #0f1420; color: #e8eefc; }"
        "QWidget#bar { background: #121826; border-bottom: 1px solid #243049; }"
        "QLabel#title { color: #8eb6ff; font-weight: 600; }"
        "QLabel#hint { color: #8b98b3; }"
        "QTabWidget::pane { border: 0; }"
        "QTabBar::tab { background: #1a2233; color: #8b98b3; padding: 8px 22px; }"
        "QTabBar::tab:selected { background: #243049; color: #e8eefc; }"
    )
    print("desk: window", flush=True)
    win = Desk()
    win.show()
    print("desk: running", flush=True)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
