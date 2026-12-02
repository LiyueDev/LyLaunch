"""Markdown 阅读器主窗口：一个窗口多标签，阅读 / 编辑 / 分栏三态。

结构：
    ViewerWindow(QDialog)
      ├─ 头部：图标 + 标题 + 打开 / 保存 / 更多
      ├─ 次行：当前文件名 + 阅读|编辑|分栏
      ├─ QStackedWidget：空态 / QTabWidget
      └─ 状态栏：路径 · 编码 · 换行 · 行数 · 字数

红线（照 plugins/_README.md）：
- 主窗口只 show()，不 exec()；窗口单例由 main.py 持有。
- 所有定时器都以控件为父；`deleteLater()` 之后不再碰控件。
- 调试输出走 _dbg_print。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from PySide6.QtCore import QByteArray, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QFontMetrics, QKeySequence,
                           QPainter, QPalette, QShortcut, QTextCursor, QTextFormat, QTextOption)
from PySide6.QtWidgets import (QDialog, QFileDialog, QFrame, QHBoxLayout,
                               QLabel, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
                               QSplitter, QStackedWidget, QTabBar, QTabWidget, QTextBrowser,
                               QTextEdit, QToolButton, QVBoxLayout, QWidget)

from lylaunch.plugins import theme
from lylaunch.plugins.plugin_icons import plugin_icon_svg, render_plugin_svg
from lylaunch.plugins.window_chrome import install_chrome

import mdv_assoc as assoc
import mdv_file
import mdv_render

MAX_TABS = 8
RECENT_MAX = 8
PREVIEW_DELAY_MS = 260

# 窗口几何版本：老版本存的是 1040×720，002 改了默认尺寸，读到旧记录就忽略一次
# （只丢位置/大小，不动用户的阅读偏好与最近文件）。
GEO_VERSION = 2


def _dbg_print(*args, **kwargs) -> None:
    """调试输出开关；正式包保持空实现。"""
    pass


_EXTRA_QSS = """
/* 主题里 `QDialog QTextEdit {...}` 会按「类型选择器匹配子类」挂到 QTextBrowser 上，
   而且 `QTextEdit[readOnly="true"]` 会把阅读区刷成 #F2F6FD。这里同前缀、同特异性
   再写一遍（后写的赢），把边框、圆角、内边距与底色全部归零。 */
QDialog QTextBrowser, QDialog QTextBrowser[readOnly="true"] {
    background: #FFFFFF; border: none; border-radius: 0; padding: 0;
}
QDialog QPlainTextEdit { background: #FFFFFF; border: none; border-radius: 0; padding: 0; }
QSplitter::handle { background: #EEF3FB; }
QTabBar::tab { background: transparent; color: #5F6570; padding: 6px 10px 6px 10px;
               margin-right: 2px; border: 1px solid transparent;
               border-top-left-radius: 8px; border-top-right-radius: 8px; }
QTabBar::tab:selected { background: #FFFFFF; color: #161C28; border-color: #D8E3F5;
                        border-bottom-color: #FFFFFF; }
QTabBar::tab:hover { color: #161C28; }
QTabBar::tab:!selected { margin-top: 2px; }
QToolButton#modeBtn { border: 1px solid transparent; border-radius: 6px;
                      padding: 5px 12px; color: #5F6570; background: transparent; }
QToolButton#modeBtn:hover { background: #E4EDFC; color: #161C28; }
QToolButton#modeBtn:checked { background: #DCE9FF; color: #2359D6; font-weight: 600; }
"""


def _ask_save(parent, name: str) -> str:
    """三态询问：save / discard / cancel。短确认框允许 exec()。"""
    box = QMessageBox(parent)
    box.setWindowTitle("未保存的修改")
    box.setText(f"「{name}」有未保存的修改。")
    box.setIcon(QMessageBox.Icon.Question)
    box.setStandardButtons(QMessageBox.StandardButton.Save
                           | QMessageBox.StandardButton.Discard
                           | QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Save)
    for std, text in ((QMessageBox.StandardButton.Save, "保存"),
                      (QMessageBox.StandardButton.Discard, "不保存"),
                      (QMessageBox.StandardButton.Cancel, "取消")):
        btn = box.button(std)
        if btn is not None:
            btn.setText(text)
    box.setStyleSheet(theme.DIALOG_QSS)
    try:
        theme.apply_light_titlebar(box)
    except Exception:
        pass
    ret = box.exec()
    if ret == QMessageBox.StandardButton.Save:
        return "save"
    if ret == QMessageBox.StandardButton.Discard:
        return "discard"
    return "cancel"


# ---------- 编辑器（带行号） ----------
class _LineNumbers(QWidget):
    def __init__(self, editor: "CodeEditor") -> None:
        super().__init__(editor)
        self._ed = editor

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._ed.line_number_width(), 0)

    def paintEvent(self, event) -> None:  # noqa: N802
        self._ed.paint_line_numbers(event)


class CodeEditor(QPlainTextEdit):
    """纯文本编辑区：等宽字体、行号、当前行浅底、Tab = 4 空格。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        font = QFont("Cascadia Mono")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPointSize(11)
        self.setFont(font)
        self.setTabStopDistance(QFontMetrics(font).horizontalAdvance(" ") * 4)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setFrameShape(QFrame.Shape.NoFrame)

        self._numbers = _LineNumbers(self)
        self.blockCountChanged.connect(self._refresh_margin)
        self.updateRequest.connect(self._on_update_request)
        self.cursorPositionChanged.connect(self._highlight_current_line)
        self._refresh_margin()

    # ---------- 行号 ----------
    def line_number_width(self) -> int:
        digits = max(3, len(str(max(1, self.blockCount()))))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def _refresh_margin(self, _count: int = 0) -> None:
        self.setViewportMargins(self.line_number_width(), 0, 0, 0)

    def _on_update_request(self, rect: QRect, dy: int) -> None:
        if dy:
            self._numbers.scroll(0, dy)
        else:
            self._numbers.update(0, rect.y(), self._numbers.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._refresh_margin()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._numbers.setGeometry(QRect(cr.left(), cr.top(),
                                        self.line_number_width(), cr.height()))

    def paint_line_numbers(self, event) -> None:
        painter = QPainter(self._numbers)
        try:
            painter.fillRect(event.rect(), QColor("#F8FBFF"))
            block = self.firstVisibleBlock()
            number = block.blockNumber()
            top = self.blockBoundingGeometry(block).translated(self.contentOffset()).top()
            bottom = top + self.blockBoundingRect(block).height()
            height = self.fontMetrics().height()
            width = self._numbers.width() - 8
            while block.isValid() and top <= event.rect().bottom():
                if block.isVisible() and bottom >= event.rect().top():
                    painter.setPen(QColor("#9AA3B2"))
                    painter.drawText(0, int(top), width, height,
                                     int(Qt.AlignmentFlag.AlignRight), str(number + 1))
                block = block.next()
                top = bottom
                bottom = top + self.blockBoundingRect(block).height()
                number += 1
        finally:
            painter.end()

    # ---------- 当前行 ----------
    def _highlight_current_line(self) -> None:
        selection = QTextEdit.ExtraSelection()
        selection.format.setBackground(QColor("#F4F8FF"))
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selection.cursor = self.textCursor()
        selection.cursor.clearSelection()
        self.setExtraSelections([selection])

    # ---------- Tab ----------
    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Tab and not event.modifiers():
            self.insertPlainText("    ")
            return
        super().keyPressEvent(event)

    def goto_line(self, line: int) -> None:
        block = self.document().findBlockByNumber(max(0, line))
        if not block.isValid():
            return
        cursor = QTextCursor(block)
        self.setTextCursor(cursor)
        self.centerCursor()
        self.setFocus()


# ---------- 单文档页 ----------
class _ColumnBrowser(QTextBrowser):
    """阅读区：宽窗口下把正文收成一条居中的阅读栏。

    Qt 富文本没有 `max-width`，用「居中定宽表格」包正文会被内嵌表格（markdown 表格）
    撑坏——QTextDocument 对内嵌表格支持很脆。改用视口左右留白：内容宽度固定，
    两边对称，效果等同于居中正文栏；窗口窄了留白自动归零。
    """

    COLUMN_WIDTH = 960

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._side_margin = -1

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_column()

    def _fit_column(self) -> None:
        avail = self.width() - 2 * self.frameWidth() - 12      # 右侧滚动条
        margin = max(0, (avail - self.COLUMN_WIDTH) // 2)
        if margin != self._side_margin:
            self._side_margin = margin
            self.setViewportMargins(margin, 0, margin, 0)


class DocPage(QWidget):
    modified_changed = Signal()
    status_changed = Signal()
    open_path_requested = Signal(str)

    def __init__(self, doc: mdv_file.MdDoc, parent=None) -> None:
        super().__init__(parent)
        self.doc = doc
        self._mode = "read"
        self._outline: list[dict] = []
        self._degraded = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(1)
        layout.addWidget(self.splitter)

        self.view = _ColumnBrowser()
        self.view.setOpenLinks(False)
        self.view.setOpenExternalLinks(False)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.document().setDocumentMargin(28)
        # 主题的 QDialog 底色是「白 → 浅蓝」的竖向渐变，富文本视口默认透明，
        # 于是文档会透出下面那层蓝。这里把视口 Base/Window 都钉成纯白。
        pal = self.view.palette()
        pal.setColor(QPalette.ColorRole.Base, QColor("#FFFFFF"))
        pal.setColor(QPalette.ColorRole.Window, QColor("#FFFFFF"))
        self.view.setPalette(pal)
        self.view.viewport().setPalette(pal)
        self.view.viewport().setAutoFillBackground(True)
        self.view.anchorClicked.connect(self._on_anchor)
        self.splitter.addWidget(self.view)

        self.editor = CodeEditor()
        self.splitter.addWidget(self.editor)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)

        self.editor.setPlainText(doc.text)
        self.editor.document().setModified(False)
        self.editor.textChanged.connect(self._on_text_changed)
        self.editor.document().modificationChanged.connect(self._on_modified)
        self.editor.cursorPositionChanged.connect(self.status_changed)

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(PREVIEW_DELAY_MS)
        self._preview_timer.timeout.connect(self.refresh_preview)

        self.refresh_preview(keep_scroll=False)
        self.set_mode("read")

    # ---------- 渲染 ----------
    def refresh_preview(self, keep_scroll: bool = True) -> None:
        bar = self.view.verticalScrollBar()
        ratio = (bar.value() / bar.maximum()) if bar.maximum() else 0.0
        text = self.editor.toPlainText()
        result = mdv_render.render(text, title_hint=self.doc.path.stem,
                                   base_dir=str(self.doc.path.parent))
        self._outline = result.outline
        self._degraded = result.degraded
        self.view.setHtml(result.html)
        # setHtml 会把 document 的 baseUrl 清掉，必须在之后设，否则相对图片全裂
        self.view.document().setBaseUrl(QUrl.fromLocalFile(str(self.doc.path.parent) + os.sep))
        if keep_scroll:
            QTimer.singleShot(0, lambda: self._restore_scroll(bar, ratio))
        self.status_changed.emit()

    @staticmethod
    def _restore_scroll(bar, ratio: float) -> None:
        try:
            bar.setValue(int(ratio * bar.maximum()))
        except RuntimeError:
            pass      # 控件已销毁（关标签时可能撞上）

    def _on_text_changed(self) -> None:
        self._preview_timer.start()

    def _on_modified(self, _flag: bool) -> None:
        self.modified_changed.emit()

    # ---------- 模式 ----------
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        if self.doc.too_large_to_edit:
            mode = "read"
            self._mode = "read"
        self.editor.setVisible(mode in ("edit", "split"))
        self.view.setVisible(mode in ("read", "split"))
        if mode == "read":
            self.refresh_preview()
        elif mode == "edit":
            self.editor.setFocus()
        else:
            self.refresh_preview()
            self.editor.setFocus()

    # ---------- 链接 ----------
    def _on_anchor(self, url: QUrl) -> None:
        raw = url.toString()
        if raw.startswith("#"):
            self.view.scrollToAnchor(url.fragment())
            return
        if url.scheme() in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
            return
        raw = raw.split("#", 1)[0]
        # 相对链接：先按文档所在目录解析（QTextBrowser 给的可能是相对 URL）
        target = Path(url.toLocalFile()) if url.isLocalFile() else (self.doc.path.parent / raw)
        try:
            target = target.resolve()
        except OSError:
            pass
        if target.suffix.lower() in (".md", ".markdown") and target.is_file():
            self.open_path_requested.emit(str(target))
            return
        if target.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
            return
        _dbg_print(f"[md_viewer] 链接目标不存在：{target}")

    # ---------- 保存 / 重载 ----------
    def is_modified(self) -> bool:
        return self.editor.document().isModified()

    def current_text(self) -> str:
        return self.editor.toPlainText()

    def mark_saved(self) -> None:
        self.editor.document().setModified(False)
        self.refresh_preview()
        self.status_changed.emit()

    def reload_from_disk(self) -> None:
        doc = mdv_file.MdDoc.load(self.doc.path)
        self.doc = doc
        self.editor.setPlainText(doc.text)
        self.editor.document().setModified(False)
        self.refresh_preview(keep_scroll=False)
        self.status_changed.emit()

    def outline(self) -> list[dict]:
        return self._outline

    def degraded(self) -> bool:
        return self._degraded


# ---------- 主窗口 ----------
class ViewerWindow(QDialog):
    def __init__(self, api, settings, paths=None) -> None:
        super().__init__(None)
        self._api = api
        self._settings = settings
        self._pages: list[DocPage] = []
        self._by_path: dict[str, DocPage] = {}
        self._mode = "read"
        self._recent: list[str] = list(api.settings_get("recent", []) or [])
        self._assoc_busy = False

        self.setWindowTitle("Markdown 阅读器")
        self.setMinimumSize(880, 600)
        self.setAcceptDrops(True)

        self._build_ui()
        self.setStyleSheet(theme.DIALOG_QSS + _EXTRA_QSS)
        install_chrome(self, "Markdown 阅读器", show_minmax=True, resizable=True)
        self._restore_geometry()
        self._install_shortcuts()
        self._sync_all()
        if paths:
            self.open_paths(paths)
        _dbg_print(f"[md_viewer] 窗口就绪，待打开 {len(paths or [])} 个文件")

    # ---------- UI ----------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(12)
        icon = QLabel()
        icon.setFixedSize(40, 40)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        icon.setStyleSheet(f"background:{theme.PLUGIN_BG}; border-radius:10px;")
        icon.setPixmap(render_plugin_svg(plugin_icon_svg("md_viewer"), 24))
        head.addWidget(icon)

        title = QLabel("Markdown 阅读器")
        title.setProperty("role", "title")
        head.addWidget(title)
        head.addStretch(1)

        self.open_btn = QToolButton()
        self.open_btn.setText("打开")
        self.open_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_menu = QMenu(self.open_btn)
        self.open_menu.aboutToShow.connect(self._rebuild_recent_menu)
        self.open_btn.setMenu(self.open_menu)
        self.open_btn.clicked.connect(self._pick_file)
        head.addWidget(self.open_btn)

        self.save_btn = QPushButton("保存")
        self.save_btn.setProperty("role", "primary")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self.save_current)
        head.addWidget(self.save_btn)

        self.more_btn = QToolButton()
        self.more_btn.setText("更多")
        self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_menu = QMenu(self.more_btn)
        self.more_menu.aboutToShow.connect(self._sync_more_menu)
        self.more_btn.setMenu(self.more_menu)
        head.addWidget(self.more_btn)
        root.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.file_label = QLabel("没有打开文件")
        self.file_label.setStyleSheet("color:#161C28;font-size:13px;font-weight:600;")
        bar.addWidget(self.file_label)
        bar.addStretch(1)
        self.mode_btns: dict[str, QToolButton] = {}
        for key, text in (("read", "阅读"), ("edit", "编辑"), ("split", "分栏")):
            btn = QToolButton()
            btn.setObjectName("modeBtn")
            btn.setText(text)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=key: self._set_mode(k))
            self.mode_btns[key] = btn
            bar.addWidget(btn)
        root.addLayout(bar)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)

        self.empty = self._build_empty()
        self.stack.addWidget(self.empty)

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(False)   # 自己放关闭按钮：系统那个红叉太抢眼
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.tabCloseRequested.connect(self._close_index)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.stack.addWidget(self.tabs)

        status = QHBoxLayout()
        status.setSpacing(10)
        self.status_path = QLabel("")
        self.status_path.setProperty("role", "status")
        status.addWidget(self.status_path, 1)
        self.status_info = QLabel("")
        self.status_info.setProperty("role", "status")
        self.status_info.setAlignment(Qt.AlignmentFlag.AlignRight)
        status.addWidget(self.status_info)
        root.addLayout(status)

    def _build_empty(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 30, 0, 30)
        lay.setSpacing(10)
        lay.addStretch(1)

        badge = QLabel()
        badge.setFixedSize(72, 72)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        badge.setStyleSheet(f"background:{theme.PLUGIN_BG}; border-radius:18px;")
        badge.setPixmap(render_plugin_svg(plugin_icon_svg("md_viewer"), 34))
        lay.addWidget(badge, alignment=Qt.AlignmentFlag.AlignHCenter)

        hint = QLabel("把 .md 文件拖进来，或者点下面的按钮")
        hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        hint.setStyleSheet("color:#161C28;font-size:14px;")
        lay.addWidget(hint)

        pick = QPushButton("打开 Markdown 文件")
        pick.setProperty("role", "primary")
        pick.setCursor(Qt.CursorShape.PointingHandCursor)
        pick.clicked.connect(self._pick_file)
        lay.addWidget(pick, alignment=Qt.AlignmentFlag.AlignHCenter)

        sub = QLabel("在「更多」里登记后，双击 .md 就会直接进这里")
        sub.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        sub.setProperty("role", "subtitle")
        lay.addWidget(sub)

        self.recent_box = QVBoxLayout()
        self.recent_box.setSpacing(4)
        self.recent_box.setContentsMargins(0, 12, 0, 0)
        holder = QWidget()
        holder.setLayout(self.recent_box)
        holder.setMaximumWidth(560)
        lay.addWidget(holder, alignment=Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)
        return page

    def _install_shortcuts(self) -> None:
        def add(key: str, fn) -> None:
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(fn)

        add("Ctrl+O", self._pick_file)
        add("Ctrl+S", self.save_current)
        add("Ctrl+Shift+S", self.save_as_current)
        add("Ctrl+W", self._close_current)
        add("Ctrl+Tab", self._next_tab)
        add("F5", self._reload_current)
        add("Ctrl+=", lambda: self._zoom(1))
        add("Ctrl+-", lambda: self._zoom(-1))

    # ---------- 打开 ----------
    def open_paths(self, paths) -> None:
        for one in paths or []:
            if one:
                self.open_path(one)
        if self.isMinimized():
            self.showNormal()

    def open_path(self, path: str) -> bool:
        try:
            p = Path(path).expanduser().resolve()
        except OSError:
            p = Path(path)
        key = str(p).lower()
        exist = self._by_path.get(key)
        if exist is not None:
            try:
                self.tabs.setCurrentWidget(exist)
                exist.view.setFocus()
                return True
            except RuntimeError:
                self._by_path.pop(key, None)

        try:
            doc = mdv_file.MdDoc.load(p)
        except Exception as exc:
            theme.show_warning(self, "打不开这个文件", f"{p}\n\n{exc}")
            return False

        page = DocPage(doc)
        page.modified_changed.connect(lambda pg=page: self._on_page_modified(pg))
        page.status_changed.connect(lambda pg=page: self._on_page_status(pg))
        page.open_path_requested.connect(self.open_path)
        self._pages.append(page)
        self._by_path[key] = page

        index = self.tabs.addTab(page, p.name)
        self.tabs.setTabToolTip(index, str(p))
        self._install_close_button(index, page)
        self.tabs.setCurrentIndex(index)
        page.set_mode(self._mode)
        self._remember_recent(str(p))
        self._enforce_limit()
        self._sync_all()
        return True

    def _install_close_button(self, index: int, page: DocPage) -> None:
        """标签右侧的小 ✕：默认那个系统按钮在浅色主题里是刺眼的红块。"""
        btn = QToolButton()
        btn.setText("✕")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(18, 18)
        btn.setStyleSheet(
            "QToolButton{border:none;background:transparent;color:#9AA3B2;font-size:11px;}"
            "QToolButton:hover{background:#FDECEA;color:#D93A2F;border-radius:9px;}")
        btn.clicked.connect(lambda _=False, pg=page: self._close_page(pg))
        self.tabs.tabBar().setTabButton(index, QTabBar.ButtonPosition.RightSide, btn)

    def _close_page(self, page: DocPage) -> None:
        index = self.tabs.indexOf(page)
        if index >= 0:
            self._close_index(index)

    def _pick_file(self) -> None:
        start = ""
        if self._recent:
            start = str(Path(self._recent[0]).parent)
        if not start:
            start = str(Path.home())
        files, _ = QFileDialog.getOpenFileNames(
            self, "打开 Markdown 文件", start,
            "Markdown 文件 (*.md *.markdown);;所有文件 (*.*)")
        if files:
            self.open_paths(files)

    def _remember_recent(self, path: str) -> None:
        self._recent = [p for p in self._recent if p.lower() != path.lower()]
        self._recent.insert(0, path)
        del self._recent[RECENT_MAX:]
        self._api.settings_set("recent", list(self._recent))
        self._rebuild_recent_buttons()

    def _rebuild_recent_buttons(self) -> None:
        while self.recent_box.count():
            item = self.recent_box.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for path in self._recent[:5]:
            btn = QPushButton(Path(path).name)
            btn.setToolTip(path)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                "QPushButton{border:1px solid #D8E3F5;border-radius:8px;padding:7px 12px;"
                "background:#FFFFFF;color:#161C28;text-align:left;}"
                "QPushButton:hover{background:#E4EDFC;border-color:#BFD3FA;}")
            btn.clicked.connect(lambda _=False, p=path: self.open_path(p))
            self.recent_box.addWidget(btn)

    def _rebuild_recent_menu(self) -> None:
        self.open_menu.clear()
        self.open_menu.addAction("选择文件…", self._pick_file)
        if not self._recent:
            return
        self.open_menu.addSeparator()
        for path in self._recent[:8]:
            act = self.open_menu.addAction(Path(path).name)
            act.setToolTip(path)
            act.triggered.connect(lambda _=False, p=path: self.open_path(p))

    # ---------- 标签 ----------
    def current_page(self) -> DocPage | None:
        widget = self.tabs.currentWidget()
        return widget if isinstance(widget, DocPage) else None

    def _on_tab_changed(self, _index: int) -> None:
        self._sync_all()

    def _close_index(self, index: int) -> None:
        page = self.tabs.widget(index)
        if not isinstance(page, DocPage):
            return
        if not self._confirm_close(page):
            return
        key = str(page.doc.path).lower()
        self.tabs.removeTab(index)
        if page in self._pages:
            self._pages.remove(page)
        self._by_path.pop(key, None)
        page.deleteLater()
        self._sync_all()

    def _close_current(self) -> None:
        page = self.current_page()
        if page is not None:
            self._close_index(self.tabs.indexOf(page))

    def _next_tab(self) -> None:
        if self.tabs.count() > 1:
            self.tabs.setCurrentIndex((self.tabs.currentIndex() + 1) % self.tabs.count())

    def _confirm_close(self, page: DocPage) -> bool:
        if not page.is_modified():
            return True
        answer = _ask_save(self, page.doc.path.name)
        if answer == "cancel":
            return False
        if answer == "discard":
            return True
        return self._save_page(page, ask_encoding=True)

    def _enforce_limit(self) -> None:
        while self.tabs.count() > MAX_TABS:
            for i in range(self.tabs.count()):
                candidate = self.tabs.widget(i)
                if isinstance(candidate, DocPage) and not candidate.is_modified():
                    self._close_index(i)
                    break
            else:
                return

    # ---------- 状态 / 模式 ----------
    def _on_page_modified(self, page: DocPage) -> None:
        index = self.tabs.indexOf(page)
        if index >= 0:
            mark = " ●" if page.is_modified() else ""
            self.tabs.setTabText(index, page.doc.path.name + mark)
        self._sync_all()

    def _on_page_status(self, page: DocPage) -> None:
        if page is self.current_page():
            self._sync_status()

    def _sync_all(self) -> None:
        page = self.current_page()
        has_page = page is not None
        self.stack.setCurrentIndex(1 if self._pages else 0)
        self.save_btn.setEnabled(bool(has_page and page.is_modified()))
        editable = has_page and not page.doc.too_large_to_edit
        for key, btn in self.mode_btns.items():
            btn.setChecked(bool(has_page) and key == self._mode)
            btn.setEnabled(has_page and (editable or key == "read"))
        if not self._recent:
            self._rebuild_recent_buttons()
        self._sync_status()

    def _sync_status(self) -> None:
        page = self.current_page()
        if page is None:
            self.file_label.setText("没有打开文件")
            self.status_path.setText("")
            self.status_info.setText("")
            return
        doc = page.doc
        self.file_label.setText(doc.path.name + (" ●" if page.is_modified() else ""))
        self.status_path.setText(str(doc.path))
        self.status_path.setToolTip(str(doc.path))
        text = page.current_text()
        lines = text.count("\n") + 1 if text else 0
        info = (f"{doc.encoding.upper()}{' + BOM' if doc.bom else ''}"
                f" · {mdv_file.newline_label(doc.newline)}")
        info += f" · {lines} 行 · {len(text):,} 字"
        if doc.too_large_to_edit:
            info += " · 大文件只读"
        elif doc.readonly:
            info += " · 只读"
        if page.is_modified():
            info += " · 未保存"
        elif doc.saved_at:
            info += " · 已保存 " + time.strftime("%H:%M", time.localtime(doc.saved_at))
        self.status_info.setText(info)

    def _set_mode(self, mode: str) -> None:
        self._mode = mode
        for page in self._pages:
            page.set_mode(mode)
        self._api.settings_set("mode", mode)
        self._sync_all()

    def _zoom(self, step: int) -> None:
        page = self.current_page()
        if page is None:
            return
        page.view.zoomIn(step * 10)

    # ---------- 保存 ----------
    def save_current(self) -> None:
        page = self.current_page()
        if page is not None:
            self._save_page(page)

    def save_as_current(self) -> None:
        page = self.current_page()
        if page is None:
            return
        start = str(page.doc.path.parent / (page.doc.path.stem + "-副本.md"))
        target, _ = QFileDialog.getSaveFileName(self, "另存为", start,
                                                "Markdown 文件 (*.md);;所有文件 (*.*)")
        if target:
            if self._save_page(page, target_path=target, ask_encoding=True):
                self._remember_recent(str(page.doc.path))

    def _save_page(self, page: DocPage, target_path: str = "",
                   ask_encoding: bool = False) -> bool:
        text = page.current_text()
        try:
            if target_path:
                old_key = str(page.doc.path).lower()
                self._by_path.pop(old_key, None)
                page.doc.save_as(target_path, text)
                self._by_path[str(page.doc.path.resolve()).lower()] = page
                page.editor.document().setModified(False)
                index = self.tabs.indexOf(page)
                if index >= 0:
                    self.tabs.setTabText(index, page.doc.path.name)
                    self.tabs.setTabToolTip(index, str(page.doc.path))
            else:
                page.doc.save(text)
                page.editor.document().setModified(False)
        except UnicodeEncodeError:
            if not ask_encoding:
                theme.show_warning(
                    self, "保存失败",
                    f"当前编码（{page.doc.encoding.upper()}）表示不了文档里的部分字符。\n"
                    "可以用「另存为」保存成 UTF-8。")
                return False
            if not theme.ask_confirm(self, "改存 UTF-8？",
                                     "文档里有当前编码表示不了的字符。\n改成 UTF-8 保存吗？",
                                     default_yes=True, yes_text="改存 UTF-8"):
                return False
            try:
                page.doc.save(text, encoding="utf-8")
                page.editor.document().setModified(False)
            except Exception as exc:
                theme.show_warning(self, "保存失败", str(exc))
                return False
        except OSError as exc:
            theme.show_warning(self, "保存失败", f"{page.doc.path}\n\n{exc}\n\n"
                                            "文件可能是只读的，或者正被别的程序占用；"
                                            "可以用「另存为」换个位置。")
            return False
        page.refresh_preview()
        page.status_changed.emit()
        self._sync_all()
        return True

    def _reload_current(self) -> None:
        page = self.current_page()
        if page is None:
            return
        if page.is_modified() and not theme.ask_confirm(
                self, "重新载入", "当前改动会丢失，继续吗？", yes_text="重新载入"):
            return
        try:
            page.reload_from_disk()
        except Exception as exc:
            theme.show_warning(self, "载入失败", str(exc))
            return
        self._on_page_modified(page)

    # ---------- 更多菜单 ----------
    def _sync_more_menu(self) -> None:
        self.more_menu.clear()
        page = self.current_page()
        has = page is not None
        self.more_menu.addAction("另存为…", self.save_as_current).setEnabled(has)
        act = self.more_menu.addAction("在资源管理器中显示", self._reveal_current)
        act.setEnabled(has)
        act = self.more_menu.addAction("复制文件路径", self._copy_current_path)
        act.setEnabled(has)
        act = self.more_menu.addAction("重新载入（F5）", self._reload_current)
        act.setEnabled(has)
        self.more_menu.addSeparator()

        reg = self.more_menu.addAction("作为 .md 的默认打开程序")
        reg.setCheckable(True)
        reg.setChecked(assoc.is_default_effective())
        reg.triggered.connect(self._toggle_default)

        note = self.more_menu.addAction(self._assoc_state_text())
        note.setEnabled(False)

        self.more_menu.addAction("选择默认打开程序…", self._choose_default)
        self.more_menu.addAction("系统「默认应用」设置…", assoc.open_default_apps)
        self.more_menu.addSeparator()
        tip = self.more_menu.addAction("当前命令：" + assoc.display_command())
        tip.setEnabled(False)

    def _assoc_state_text(self) -> str:
        """把「到底谁在接管双击」翻译成一句人话。"""
        if assoc.is_default_effective():
            return "状态：双击 .md 直接进这里"
        locked = assoc.user_choice_progid()
        if locked:
            return f"状态：系统锁定为 {locked}（需在系统「打开方式」里改）"
        if not assoc.is_registered():
            return "状态：尚未登记"
        return "状态：已登记，但另一个程序占着 .md 的默认值"

    def _toggle_default(self, checked: bool) -> None:
        """一个开关搞定「双击 .md 用这个打开」。"""
        if self._assoc_busy:
            return
        self._assoc_busy = True
        try:
            if not checked:
                self._unregister_assoc()
                return
            ok, message, backup = assoc.register()
            if not ok:
                theme.show_warning(self, "登记失败", message)
                return
            self._api.settings_set("assoc_enabled", True)
            self._api.settings_set("assoc_backup", backup)
            if assoc.is_default_effective():
                # 本机没有 UserChoice 时，写 ProgID + `.md` 默认值就已经生效了，
                # 不必再把系统那个「你要如何打开」弹窗糊到用户脸上。
                self._api.notify("Markdown 阅读器", "已设为默认：双击 .md 会直接进这里")
            else:
                sample = self._recent[0] if self._recent else ""
                if not assoc.open_with_dialog(sample):
                    theme.show_warning(
                        self, "已登记，但还不是默认",
                        "系统里已经指定了别的程序打开 .md。\n\n"
                        "右键任意 .md →「打开方式」→「选择其他应用」→ 选 LyLaunch，"
                        "勾上「始终使用此应用」即可。")
        finally:
            self._assoc_busy = False

    def _unregister_assoc(self) -> None:
        backup = self._api.settings_get("assoc_backup", {}) or {}
        ok, message = assoc.unregister(backup)
        if ok:
            self._api.settings_set("assoc_enabled", False)
            self._api.settings_set("assoc_backup", {})
            self._api.notify("Markdown 阅读器", "已取消：.md 回到系统原来的打开方式")
        else:
            theme.show_warning(self, "取消登记失败", message)

    def _choose_default(self) -> None:
        page = self.current_page()
        target = str(page.doc.path) if page is not None else ""
        if not assoc.open_with_dialog(target):
            theme.show_warning(self, "打不开系统对话框",
                               "可以手动：右键任意 .md →「打开方式」→「选择其他应用」。")

    def _reveal_current(self) -> None:
        page = self.current_page()
        if page is not None:
            self._api.reveal(str(page.doc.path))

    def _copy_current_path(self) -> None:
        page = self.current_page()
        if page is not None:
            self._api.clipboard_write(str(page.doc.path))
            self._api.notify("Markdown 阅读器", "路径已复制")

    # ---------- 拖拽 ----------
    @staticmethod
    def _dropped_paths(mime) -> list[str]:
        if not mime.hasUrls():
            return []
        out = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            p = url.toLocalFile()
            if p.lower().endswith((".md", ".markdown")):
                out.append(p)
        return out

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._dropped_paths(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = self._dropped_paths(event.mimeData())
        if paths:
            self.open_paths(paths)
            event.acceptProposedAction()

    # ---------- 几何 / 关闭 ----------
    def _preferred_size(self) -> QSize:
        """按屏幕可用区域定默认大小：2K 屏约 1470×930，1080p 约 1380×870。

        原来的 1040×720 在分栏模式下每边只剩 ~500px，中文一行不到 20 个字，
        读起来一直在换行。窗口不该比文档窄。
        """
        screen = self.screen()
        if screen is None:
            from PySide6.QtWidgets import QApplication
            screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1440, 900)
        width = max(1100, min(1600, int(avail.width() * 0.72)))
        height = max(700, min(1000, int(avail.height() * 0.84)))
        return QSize(width, height)

    def _apply_default_geometry(self) -> None:
        size = self._preferred_size()
        self.resize(size)
        screen = self.screen()
        if screen is None:
            from PySide6.QtWidgets import QApplication
            screen = QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.x() + (avail.width() - size.width()) // 2
        y = avail.y() + (avail.height() - size.height()) // 2
        self.move(max(avail.x(), x), max(avail.y(), y))

    def _restore_geometry(self) -> None:
        mode = self._api.settings_get("mode", "read")
        if mode in ("read", "edit", "split"):
            self._mode = mode
        raw = self._api.settings_get("geometry", "")
        version = self._api.settings_get("geo_version", 1)
        restored = False
        if raw and version >= GEO_VERSION:
            try:
                restored = self.restoreGeometry(
                    QByteArray.fromBase64(raw.encode("ascii")))
            except Exception:
                restored = False
        if not restored:
            self._apply_default_geometry()

    def closeEvent(self, event) -> None:  # noqa: N802
        for page in list(self._pages):
            if not self._confirm_close(page):
                event.ignore()
                return
        try:
            geo = bytes(self.saveGeometry().toBase64()).decode("ascii")
            self._api.settings_set("geometry", geo)
            self._api.settings_set("geo_version", GEO_VERSION)
        except Exception:
            pass
        event.accept()
